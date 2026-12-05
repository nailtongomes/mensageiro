# Integração: app Flask (caso FlaskHub)

> Caso de uso principal ([issue #10](https://github.com/nailtongomes/mensageiro/issues/10)): o
> FlaskHub (Flask 3 + SQLAlchemy 2 + MySQL, 8 webworkers) avisa o cliente sempre que uma
> petição (`Order`) muda de estado. Ele **só registra o último estado** no mensageiro e não
> espera retorno; entrega, retentativas por 7 dias, assinatura e observabilidade ficam aqui. O
> serviço funciona igual para qualquer cliente HTTP.

Código de referência, testado contra a API real em todo PR
(`tests/test_flaskhub_client.py`): [`examples/flaskhub/mensageiro_client.py`](../examples/flaskhub/mensageiro_client.py).

## Fluxo

```text
Rota do FlaskHub muda Order.task_status
  └─ mesma transação: status_version = status_version + 1
  └─ COMMIT no MySQL
  └─ se client_prefs.webhook_url existir, depois do commit:
       PUT /v1/webhooks/{user_id}:{order_id}   (conexão 1 s, total 3 s, nunca levanta exceção)
         ├─ 200/201/202, ou 200 com ignored=true          → fim
         ├─ 409 com current_source_version > a nossa      → fim (o mensageiro já tem algo mais novo)
         ├─ 409 com a mesma versão                         → bug no FlaskHub: log + alerta
         ├─ 400/422                                        → URL ou corpo inválido: log + alerta
         └─ timeout, rede, 401/403, 413, 429, 5xx          → outbox (TempData)

Job do FlaskHub (a cada minuto)
  └─ lê TempData(category='mensageiro-outbox') e repete o PUT com o mesmo corpo
  └─ apaga com 2xx ou 409 de versão maior; para no 503 (Retry-After)
```

O worker RPA não envia nada (`DISABLE_SEND_WEBHOOK=true`). Quem publica é sempre o backend,
**depois do commit**: nunca se avisa um estado que não existe.

## Contrato do PUT

```http
PUT /v1/webhooks/42:123
Authorization: Bearer <token de escrita do FlaskHub>
```

```json
{
  "url": "<Order.client_prefs.webhook_url>",
  "user_id": "42",
  "source_version": 7,
  "terminal": false,
  "event": "order.pendente",
  "labels": {"court": "TJRN-1G-PJE"},
  "delivery": {"success_status_codes": [200, 201, 202, 204]},
  "sensitive_paths": ["verify_code", "data.signer_adv_cpf"],
  "payload": {
    "status": "success",
    "message": "<derivada de task_status e last_result_msg>",
    "verify_code": "<client_prefs.webhook_verify_code>",
    "data": {
      "id": 123, "integration_id": "abc", "task_status": "pendente",
      "court_acronym": "TJRN-1G-PJE", "cnj_number": "0801513-93.2022.8.20.5133",
      "signer_adv_cpf": "000.000.000-00", "img_url": "", "status_version": 7
    }
  }
}
```

| Item | Regra |
|---|---|
| Chave | `{user_id}:{order_id}`, uma por pedido ([D-02](decisoes.md)). Só o último estado importa ([D-01](decisoes.md)). |
| `source_version` | `orders.status_version BIGINT NOT NULL DEFAULT 0`, com `+1` na mesma transação de **toda** mudança de `task_status`, inclusive no `UPDATE` em massa (`SET status_version = status_version + 1`). No MySQL 8: `ADD COLUMN ... ALGORITHM=INSTANT`. |
| `terminal` | `true` **só** em `entregue` e `cancelado`. `falhou` não é terminal: `/orders/requeue-failed` restaura o pedido e o cliente recebe o aviso novo. |
| `event` | `order.{task_status}` |
| `payload` | Formato legado (compatível com os clientes atuais) + `data.status_version`. |
| Sucesso | `[200, 201, 202, 204]`: com só `200`, um cliente que responde `204` receberia retentativas por 7 dias. |
| `sensitive_paths` | `verify_code` e CPF ficam cifrados no mensageiro e aparecem como `***` no painel, na API, no CSV e para tokens só de leitura; o cliente recebe o valor real ([D-36](decisoes.md)). |

### Payload como função pura do estado persistido

A mesma `status_version` precisa gerar sempre o mesmo corpo: o PUT imediato, o outbox e uma
reconciliação repetem o PUT, e o mensageiro responde "repetição sem efeito". Se o conteúdo
variar na mesma versão, a resposta é `409` (e é bug):

- `message` sai de `task_status` e `last_result_msg`, nunca de quem chamou;
- `img_url` sai de `img_confirm_url` (entregue) ou `img_error_url`;
- nada que mude sem subir `status_version` (ex.: `updated_at`).

### Recibo em PDF depois de `entregue`

O pedido fica `entregue` (terminal) e minutos depois chega o recibo
(`/orders/success-proof`). Suba `status_version` também nessa rota e publique de novo com
`terminal: true` e o mesmo `event` (`order.entregue`): é um **complemento do estado final** e é
aceito como nova revisão ([D-39](decisoes.md)). Um `executando` atrasado continua ignorado.

## Estados reversíveis

| Transição | Aviso |
|---|---|
| Criação → `pendente`; reserva → `executando`; liberação/reserva presa → `pendente` | PUT com versão nova |
| Falha → `pendente` (volta à fila) ou → `falhou` (limite de tentativas) | PUT com versão nova; `falhou` não fecha a chave |
| `falhou` → `pendente` (restaurar) | PUT com versão nova: o cliente recebe o aviso de que voltou à fila |
| → `suporte`, `pausado`, retomar | PUT com versão nova |
| → `entregue`, → `cancelado` | PUT com `terminal: true`; reenvios atrasados viram ignorados (painel › Ignorados) |

Antes da primeira entrega, estados intermediários são descartados: se `executando` ainda estava
pendente quando chegou `entregue`, só `entregue` é enviado. Um aviso em trânsito pode chegar
depois de um mais novo ([D-06](decisoes.md)): por isso `data.status_version` no payload, para o
cliente ignorar versões menores sem ler cabeçalhos.

## Transições em massa: `UPDATE` e lote

Pausar ou retomar por tribunal (centenas de pedidos num `UPDATE`), cancelar (até 50) e
restaurar falhas (até 100) mudam muitos pedidos de uma vez. Use a rota de lote
([D-37](decisoes.md)) depois do commit, com os pedidos relidos do banco:

```python
ids = [...]  # pedidos afetados pelo UPDATE em massa
db.session.execute(
    update(Order)
    .where(Order.id.in_(ids))
    .values(task_status="pausado", status_version=Order.status_version + 1)
)
db.session.commit()
orders = db.session.scalars(select(Order).where(Order.id.in_(ids))).all()
client.publish_many(order_dict(o) for o in orders)  # POST /v1/webhooks:batch
```

Uma chamada com até 1.000 itens; resultado por item, na ordem. O cliente de exemplo aplica a
mesma tabela de decisão a cada item e manda para o outbox só o que falhou. Medido: ~0,3 s para
500 pedidos (SQLite, [benchmarks](benchmarks.md#rajadas)).

## Fallback: outbox em `TempData`

O outbox guarda **a chamada ao mensageiro**, não ao cliente:

- categoria nova `TempData(category='mensageiro-outbox')` (não reaproveite `webhook-request`,
  que assina com `X-N3W-*` e só usa POST/DELETE);
- `unique_key = 'mensageiro:{user_id}:{order_id}'` (coluna `UNIQUE`): **um registro por
  pedido**, sobrescrito pela versão mais nova (nunca por uma mais velha);
- `data = {"key", "source_version", "body": <corpo completo do PUT>, "attempts", "last_error"}`;
- o job repete o PUT com `Authorization: Bearer`, respeita o `Retry-After` do `503` e apaga o
  registro com `2xx` ou `409` de versão maior. Reenviar um registro velho não regride nada: a
  decisão é pela `source_version`.

`drain_outbox(...)` no exemplo implementa isso.

### Circuit breaker por processo

Depois de N falhas seguidas (5 no exemplo), o PUT imediato é pulado por 60 s e a chamada vai
direto ao outbox. Um mensageiro fora do ar não custa um timeout por requisição em cada um dos 8
webworkers.

### Janela de perda conhecida

Se o processo morrer entre o commit e o PUT (ou a gravação no outbox), aquele aviso se perde.
Duas formas de fechar:

1. gravar a marca no outbox **na mesma transação** da mudança e apagá-la após o `2xx` (exemplo
   genérico em [`examples/flask/mensageiro_sync.py`](../examples/flask/mensageiro_sync.py), com
   uma tabela própria `webhook_sync`);
2. reconciliação periódica: refazer o PUT dos pedidos com `updated_at` recente e `webhook_url`.
   É barata porque mesma versão + mesmo conteúdo é repetição sem efeito.

## O que o mensageiro garante para este caso

- **Latência do PUT**: rota `async` com commit em grupo ([D-35](decisoes.md)); p50 de ~8 ms
  sem disputa e rajada de 1.000 PUTs simultâneos com p99 de ~450 ms numa máquina de 4 vCPU. A
  demanda do FlaskHub (1 a 3 req/s em média) fica duas ordens de grandeza abaixo da capacidade
  de uma instância SQLite.
- **Disponibilidade**: banco do mensageiro travado ou fora do ar → spool local (`202`), nada
  recusado. Queda da máquina ou do túnel → outbox do FlaskHub.
- **Tokens**: um token de escrita para o FlaskHub; tokens só de leitura para o painel interno, o
  n8n e, no futuro, o painel do `/peticionar` (sem ver `verify_code` nem CPF).

## Compatibilidade com os receptores atuais

- **Redirecionamento não é seguido** ([D-07](decisoes.md), [D-40](decisoes.md)): um
  `webhook_url` em `http://` que redireciona para `https://` falha até expirar, com a causa no
  painel (`HTTP 301: redirecionamento não seguido (D-07) para https://...`). Valide e normalize a
  URL na criação do pedido.
- **User-Agent**: `MENSAGEIRO_USER_AGENT=Worker-Pet-N3/v1.0` manda exatamente esse valor
  ([D-38](decisoes.md)).
- **IP de origem** passa a ser o do servidor do mensageiro: avise clientes com lista de IPs.
- **Pelo menos uma vez**: os clientes atuais não deduplicam por `webhook-id`;
  `data.status_version` permite ignorar versões antigas.
- **Assinatura**: os envios saem assinados (Standard Webhooks) além do `verify_code` no corpo.
  Para migrar os clientes para a assinatura, guarde um `whsec_` por cliente no FlaskHub e mande
  em todo PUT (`secret`) ([D-41](decisoes.md)).

## Do lado de quem recebe

[`examples/receiver_flask.py`](../examples/receiver_flask.py): verificar a assinatura,
deduplicar por `webhook-id` e ignorar `source_version` menor que a já aplicada.
