# Integração: app Flask (caso FlaskHub)

> Caso de uso principal ([issue #10](https://github.com/nailtongomes/mensageiro/issues/10) e
> [issue #13](https://github.com/nailtongomes/mensageiro/issues/13)): o
> FlaskHub (Flask 3 + SQLAlchemy 2 + MySQL, 8 webworkers) avisa o cliente sempre que uma
> petição (`Order`) muda de estado. Ele **só registra o último estado** no mensageiro e não
> espera retorno; entrega, retentativas por 7 dias, assinatura e observabilidade ficam aqui. O
> serviço funciona igual para qualquer cliente HTTP.

Código de referência, testado contra a API real em todo PR
(`tests/test_flaskhub_client.py`): [`examples/flaskhub/mensageiro_client.py`](../examples/flaskhub/mensageiro_client.py).

## Helper mínimo (recomendado: sem migração, sem job novo)

Decisão final da [issue #15](https://github.com/nailtongomes/mensageiro/issues/15): no FlaskHub
entra **só uma função helper**, chamada depois do commit nas rotas que mudam o status. Não há
coluna, tabela ou job novo. O fallback usa a fila que já existe (`TempData(webhook-request)` e o
`api_watchdog`) pela rota de ingestão ([D-49](decisoes.md)).

```text
publicar_status_pedido(order):                       # chamado depois do COMMIT
  se não houver client_prefs.webhook_url → retorna
  corpo = montar(order)                               # função pura do pedido persistido
  PUT {MENSAGEIRO_URL}/v1/webhooks/{user_id}:{order_id}   (conexão 1 s, total 3 s; nunca levanta)
    2xx ou 409 → fim                                  # 409 = o serviço já tem algo mais novo
    qualquer outra coisa (timeout, rede, 401, 403, 5xx...) →
      TempData(category='webhook-request', data={
        'webhook_url': MENSAGEIRO_URL + '/v1/ingest/' + MENSAGEIRO_INGEST_TOKEN,
        'method': 'POST', 'status': 'pending',
        'payload': {'items': [{'key': '{user_id}:{order_id}', **corpo}]}})
      # o api_watchdog que já roda entrega isso a cada 60 s

publicar_status_pedidos(orders):                     # lotes: POST /v1/webhooks:batch,
                                                     # mesma regra por item (status_code)
```

**Regra:** `2xx` ou `409` encerra. O resto vai para a fila legada, que entrega pela rota de
ingestão. Lá a resposta é `200` para tudo o que foi resolvido (inclusive item inválido, registrado
em `/v1/ignored?reason=invalid` e com alerta) e `503` só para condição temporária, então o job
apaga o que não deve repetir.

Montagem do corpo:

| Campo | Regra |
|---|---|
| chave | `{user_id}:{order_id}` |
| `source_version` | `order.updated_at` (hora local sem fuso no MySQL) com `-03:00`, ex. `"2026-12-05T10:00:07-03:00"` |
| `terminal` | `true` só em `entregue` e `cancelado`; `falhou` é reativável, então não é final |
| `event` | `order.{task_status}` |
| `payload` | formato legado + `data.updated_at`; no `entregue`, mais `data.order = Order.serialize` |
| `message` | sai de `task_status` e `last_result_msg`, nunca de quem chamou |
| `sensitive_paths` | `["verify_code", "data.signer_adv_cpf", "data.order"]` |

Configuração **no servidor** do mensageiro, para o corpo ficar mínimo (já em
`deploy/.env.example`):

```text
MENSAGEIRO_VERSION_TIE=replace
MENSAGEIRO_SUCCESS_STATUS_CODES=200,201,202,204
MENSAGEIRO_USER_AGENT=Worker-Pet-N3/v1.0
MENSAGEIRO_INGEST_TOKENS=<token longo, diferente do token da API>
MENSAGEIRO_CLIENT_IP_HEADER=CF-Connecting-IP
```

Exemplo, `executando` → `entregue` com o pedido serializado (os exemplos completos de cada
transição estão na issue #15, seção 5):

```json
{"key": "42:123", "source_version": "2026-12-05T10:21:05-03:00", "terminal": true,
 "event": "order.entregue", "url": "https://cliente.exemplo/callback", "user_id": "42",
 "labels": {"court": "TJRN-1G-PJE"},
 "sensitive_paths": ["verify_code", "data.signer_adv_cpf", "data.order"],
 "payload": {"status": "success", "message": "Petição entregue com sucesso.",
             "verify_code": "…",
             "data": {"id": 123, "task_status": "entregue", "img_url": "https://…/123.png",
                      "updated_at": "2026-12-05T10:21:05-03:00", "order": {"…": "…"}}}}
```

O que o serviço faz com isso:

| A origem manda | O serviço |
|---|---|
| vários estados seguidos sem esperar a entrega | envia só o mais novo; os anteriores ficam `superseded` |
| `entregue` com o `executando` ainda em voo | espera o envio em voo terminar e envia o `entregue` (D-47) |
| `executando` atrasado depois do `entregue` | não muda a chave: ignorado (`terminal`, mesmo segundo ou data menor) |
| `pendente` no mesmo segundo do `executando` | nova revisão, vence o último a chegar (`replace`, auditado) |
| `entregue` com o recibo em PDF depois | complemento aceito com data igual ou maior (D-39) |
| `falhou` e depois `pendente` reativado | nova revisão: `falhou` não fecha a chave |
| `cancelado` com `pendente` não entregue | só o `cancelado` é enviado |
| o mesmo PUT de novo (fallback, duplicidade) | sem efeito, nada reenviado |

**Risco aceito sem migração:** se o webworker morrer entre o commit e o PUT, aquele aviso se
perde. O próximo estado do pedido corrige, porque só o último importa. Atrás do Caddy dos
compose, um mensageiro reiniciando ou fora do ar não responde `502` na hora: o Caddy segura a
requisição e tenta de novo por até 30 s ([operação](operacao.md#proxy-reverso-obrigatório-em-produção)).
O helper desiste no timeout total (3 s) e manda para o outbox; se o Caddy ainda entregar aquele
PUT, o outbox depois é só uma repetição sem efeito. Com o serviço fora por mais tempo, cada
chamada custa os 3 s até o circuit breaker abrir: mantenha-o.

**Banimento de IP ([D-51 e D-58](decisoes.md)):** token errado deixa o IP do FlaskHub em
observação (alerta `auth_failures`, aba Bloqueios); 50 tentativas erradas em 24 horas banem o IP
até alguém remover pelo painel. Ao trocar o token, troque nos dois lados antes de reiniciar. Se o
FlaskHub publica pela internet com IP fixo, ponha esse IP em `MENSAGEIRO_AUTH_BAN_ALLOWLIST`. Enquanto o IP estiver banido, o helper recebe `403` e o aviso vai para
a fila legada, que drena quando o banimento sai.

### Conferir antes de mexer no FlaskHub: adequação e smoke

O roteiro de adequação ([D-50](decisoes.md)) roda as sequências que o helper usa (A a L), com
destinos `test://` sob o `user_id` de teste. Ele não depende do código do FlaskHub e roda da
própria imagem:

```bash
docker run --rm ghcr.io/nailtongomes/mensageiro:1.18.1 adequacy \
  --url https://mensageiro.exemplo.com --token "$MENSAGEIRO_TOKEN" \
  --ingest-token "$MENSAGEIRO_INGEST_TOKEN"
```

Ele sai com `0` (conforme) ou `1`, e avisa se a configuração do servidor não é a esperada (com
`--strict`, o aviso também falha). No CI do FlaskHub, rode a imagem como sidecar e acrescente
`--check-bad-token`: de uma rede privada ele não conta para o banimento.

Para um teste rápido de ponta a ponta em produção (gravar, reservar, enviar e gravar o
resultado), use `POST /v1/smoke`. A resposta é `200` com os tempos, ou `503` com o passo que
falhou:

```bash
curl -fsS -X POST -H "Authorization: Bearer $MENSAGEIRO_TOKEN" https://mensageiro.exemplo.com/v1/smoke
```

## Cliente completo (alternativa com outbox próprio)

O restante deste guia descreve o cliente completo de
[`examples/flaskhub/mensageiro_client.py`](../examples/flaskhub/mensageiro_client.py), com outbox
próprio, job e circuit breaker. Ele continua válido para outras origens que podem ter um job
novo.

## Fluxo

```text
Rota do FlaskHub muda Order.task_status (onupdate: updated_at muda junto)
  └─ COMMIT no MySQL
  └─ se client_prefs.webhook_url existir, depois do commit:
       PUT /v1/webhooks/{user_id}:{order_id}   (conexão 1 s, total 3 s, nunca levanta exceção)
         source_version = updated_at como data RFC 3339, on_version_tie = "replace"
         ├─ 200/201/202, ou 200 com ignored=true          → fim
         ├─ 409 com current_source_version > a nossa      → fim (o mensageiro já tem algo mais novo)
         ├─ 409 com a mesma versão (mensageiro sem D-46)   → outbox (não descarta o aviso)
         ├─ 413, ou 400 "payload maior que o limite"       → repete sem o pedido serializado + alerta
         ├─ 400/422                                        → URL ou corpo inválido: log + alerta
         └─ timeout, rede, 401/403, 429, 5xx               → outbox (TempData)

Job do FlaskHub (a cada minuto)
  └─ lê TempData(category='mensageiro-outbox') e repete o PUT com o mesmo corpo
  └─ apaga com 2xx ou 409 de versão maior; para no 503 (Retry-After)
```

O FlaskHub **não guarda versões nem envios anteriores**: manda a data de atualização do pedido e
o mensageiro decide qual aviso é o mais novo, resolve empates e entrega em ordem.

O worker RPA não envia nada (`DISABLE_SEND_WEBHOOK=true`). Quem publica é sempre o backend,
**depois do commit**: nunca se avisa um estado que não existe.

## Contrato do PUT

```http
PUT /v1/webhooks/42:123
Authorization: Bearer <token publisher da aplicação ou token global de MENSAGEIRO_API_TOKENS>
```

```json
{
  "url": "<Order.client_prefs.webhook_url>",
  "user_id": "42",
  "source_version": "2026-12-05T10:00:00.000000-03:00",
  "on_version_tie": "replace",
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
      "signer_adv_cpf": "000.000.000-00", "img_url": "",
      "updated_at": "2026-12-05T10:00:00.000000-03:00"
    }
  }
}
```

| Item | Regra |
|---|---|
| Chave | `{user_id}:{order_id}`, uma por pedido ([D-02](decisoes.md)). Só o último estado importa ([D-01](decisoes.md)). |
| `source_version` | `orders.updated_at` como data RFC 3339 **com fuso** (o `updated_at` do FlaskHub é hora local sem fuso: `-03:00`), até microssegundos. O mensageiro converte para epoch em µs ([D-46](decisoes.md)). Alternativa sem data: um inteiro crescente (`status_version`). Não misture os dois na mesma chave. |
| `on_version_tie` | `"replace"`: mesma data com conteúdo diferente vira nova revisão (vence o último a chegar), auditada como `version_tie` ([D-46](decisoes.md)). O operador pode ligar para todos com `MENSAGEIRO_VERSION_TIE=replace`. |
| `terminal` | `true` **só** em `entregue` e `cancelado`. `falhou` não é terminal: `/orders/requeue-failed` restaura o pedido e o cliente recebe o aviso novo. |
| `event` | `order.{task_status}` |
| `payload` | Formato legado (compatível com os clientes atuais) + `data.updated_at` (ou `data.status_version`). No `entregue`, `data.order` com o `Order.serialize()`. |
| Sucesso | `[200, 201, 202, 204]`: os códigos que os receptores usam. Sem o campo, vale o padrão do serviço, qualquer `2xx`. |
| `sensitive_paths` | `verify_code`, CPF e, no `entregue`, a subárvore `data.order` inteira ficam cifrados no mensageiro e aparecem como `***` no painel, na API, no CSV e para tokens só de leitura; o cliente recebe o valor real ([D-36](decisoes.md)). |
| Entrega | Ordenada por chave, padrão do mensageiro ([D-47](decisoes.md)): nunca dois estados do mesmo pedido em voo ao mesmo tempo. |

### Versão por data e empate

Com a versão vinda de `updated_at`, qualquer mudança no pedido muda a versão. A regra de
determinismo fica assim: **o corpo é uma função do pedido persistido naquela data**. O PUT
imediato, o outbox e uma reconciliação repetem o mesmo corpo para a mesma data, e o mensageiro
responde "repetição sem efeito":

- `message` sai de `task_status` e `last_result_msg`, nunca de quem chamou;
- `img_url` sai de `img_confirm_url` (entregue) ou `img_error_url`;
- o `updated_at` dentro do serializado acompanha a versão e não gera conflito.

`updated_at` sem fração de segundo (`DATETIME` no MySQL) empata quando duas mudanças caem no
mesmo segundo (reserva e liberação sem execução; volta à fila e nova reserva; `entregue` e o
recibo em PDF). Com `on_version_tie: "replace"` o mensageiro aceita o segundo PUT como nova
revisão: **vence o último a chegar**. Não é perfeito: dois webworkers que gravam no mesmo segundo
podem fazer os PUTs em ordem trocada. Mesmo assim, o cliente recebe sempre um estado real, em vez
de o estado mais novo ser recusado. Para reduzir empates, use precisão de microssegundos na origem
(`DATETIME(6)` em `updated_at` ou uma coluna `status_changed_at`): o mensageiro já aceita.

Sem `on_version_tie` (e com `MENSAGEIRO_VERSION_TIE=reject`, o padrão), o empate continua `409`
([D-05](decisoes.md)): o cliente de referência guarda no outbox, não descarta.

### Estados finais e o pedido serializado

`entregue` e `cancelado` fecham a chave ([D-10](decisoes.md)). O pedido encerrado nunca reabre
na origem: um pedido novo é uma **chave nova** (e pode ter outro `webhook_url`). Um `executando`
atrasado depois do `entregue`, mesmo no mesmo segundo, vira ignorado (painel › Ignorados).

O recibo em PDF (`/orders/success-proof`) chega depois do `entregue`, às vezes no mesmo segundo.
Publique de novo com `terminal: true` e o mesmo `event` (`order.entregue`): é um **complemento
do estado final** ([D-39](decisoes.md)); com data maior, ou com a mesma data e
`on_version_tie: "replace"` ([D-46](decisoes.md)), vira nova revisão.

O `entregue` leva `Order.serialize()` em `data.order`. Ele carrega `access_files_token`,
`client_prefs.webhook_verify_code`, `signer_adv_cpf`, `signer_adv_info`, `signer_adv_clients`
(CPFs), `lawsuit_info` e `results`: proteja a **subárvore inteira** com `"data.order"` em
`sensitive_paths` (o valor mascarado pode ser objeto ou lista). Proteger campo por campo quebra
quando o serializado ganha campos. O tamanho típico (~3 KB) fica longe do limite de 1 MiB
(`MAX_PAYLOAD_BYTES`); se um pedido com muitos anexos passar do limite, o mensageiro responde
`413` (corpo HTTP) ou `400` ("payload maior que o limite configurado"), e o cliente de referência
reenvia o mesmo aviso **sem** `data.order` e alerta. Repetir o mesmo corpo não adiantaria.

### Entrega ordenada

Com o destino lento, um `executando` ainda em voo podia chegar depois do `entregue` enviado em
paralelo, e os clientes atuais aplicam o que chega por último. Agora o mensageiro **não envia a
revisão nova da mesma chave enquanto a anterior está em voo** ([D-47](decisoes.md)): quando a
tentativa termina (sucesso, falha ou timeout), sai só a revisão mais nova. O atraso máximo é o
`timeout_seconds` da tentativa em voo. O único caso restante fora de ordem é a queda do worker no
meio de um envio (a reserva expira e a revisão nova sai).

## Estados reversíveis

| Transição | Aviso |
|---|---|
| Criação → `pendente`; reserva → `executando`; liberação/reserva presa → `pendente` | PUT com versão nova |
| Falha → `pendente` (volta à fila) ou → `falhou` (limite de tentativas) | PUT com versão nova; `falhou` não fecha a chave |
| `falhou` → `pendente` (restaurar) | PUT com versão nova: o cliente recebe o aviso de que voltou à fila |
| → `suporte`, `pausado`, retomar | PUT com versão nova |
| → `entregue`, → `cancelado` | PUT com `terminal: true`; reenvios atrasados viram ignorados (painel › Ignorados) |

Antes da primeira entrega, estados intermediários são descartados: se `executando` ainda estava
pendente quando chegou `entregue`, só `entregue` é enviado. Com a entrega ordenada
([D-47](decisoes.md)), um aviso em voo termina antes de o mais novo sair. `data.updated_at` no
payload continua útil para o cliente que quiser ignorar avisos antigos sem ler cabeçalhos (queda
do worker no meio de um envio).

## Transições em massa: `UPDATE` e lote

Pausar ou retomar por tribunal (centenas de pedidos num `UPDATE`), cancelar (até 50) e
restaurar falhas (até 100) mudam muitos pedidos de uma vez. Use a rota de lote
([D-37](decisoes.md)) depois do commit, com os pedidos relidos do banco:

```python
ids = [...]  # pedidos afetados pelo UPDATE em massa
db.session.execute(
    update(Order).where(Order.id.in_(ids)).values(task_status="pausado", updated_at=brazil_date())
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
  decisão é pela `source_version`. Para comparar datas no outbox use `version_number(...)` do
  exemplo (a data vira epoch em µs, como no mensageiro).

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
- **Tokens**: um token de aplicação com papel `publisher` permite publicar e consultar na
  própria aplicação. Criar, listar ou revogar links de clientes, executar smoke e ler secrets
  exigem token global administrativo de `MENSAGEIRO_API_TOKENS`, usado em cliente separado.
  O smoke padrão sem URL também aceita token global só de leitura; qualquer URL explícita
  exige administração. Tokens só de leitura atendem o painel interno, o n8n e, no futuro, o painel do `/peticionar`
  (sem ver `verify_code` nem CPF).

## Compatibilidade com os receptores atuais

- **Redirecionamento não é seguido** ([D-07](decisoes.md), [D-40](decisoes.md)): um
  `webhook_url` em `http://` que redireciona para `https://` falha até expirar, com a causa no
  painel (`HTTP 301: redirecionamento não seguido (D-07) para https://...`). Valide e normalize a
  URL na criação do pedido.
- **User-Agent**: `MENSAGEIRO_USER_AGENT=Worker-Pet-N3/v1.0` manda exatamente esse valor
  ([D-38](decisoes.md)).
- **IP de origem** passa a ser o do servidor do mensageiro: avise clientes com lista de IPs.
- **Pelo menos uma vez**: os clientes atuais não deduplicam por `webhook-id`; a entrega
  ordenada evita estados fora de ordem, e `data.updated_at` permite ignorar versões antigas.
- **Assinatura**: os envios saem assinados (Standard Webhooks) além do `verify_code` no corpo.
  Para migrar um cliente, gere o secret do destino dele na aba Destinos e mande o link de uso único:
  não é preciso mudar o FlaskHub ([D-85](decisoes.md)). Se dois clientes usam a mesma URL, guarde
  um `whsec_` por cliente no FlaskHub e mande em todo PUT (`secret`) ([D-41](decisoes.md)).

## Painel do cliente no FlaskHub

Cada cliente pode acompanhar as próprias entregas num link só leitura ([D-44](decisoes.md)).
Use uma instância separada de `MensageiroClient`, chamada `admin_client` abaixo, com
`Authorization: Bearer <token global de MENSAGEIRO_API_TOKENS>`. O token de aplicação
`publisher` recebe 403 ao criar, listar ou revogar links. Para uma aplicação diferente da
padrão, configure `X-Mensageiro-Source-Id: <id>` no cliente administrativo.
Gere **uma vez** por cliente e guarde a URL (gerar de novo substitui o link anterior).
Mantenha a credencial administrativa no backend do FlaskHub; o navegador recebe só a URL.

Exemplo usando esse cliente administrativo:

```python
url = admin_client.share_link(order["user_id"])           # POST /v1/shares/{user_id}
user.client_prefs["mensageiro_share_url"] = url      # guarde no FlaskHub
snippet = iframe_html(url)                           # <iframe src="...?tema=claro" ...>
```

Mostre o `snippet` na tela de integrações do cliente. Ajuste `MENSAGEIRO_SHARE_FRAME_ANCESTORS`
para o domínio do painel do FlaskHub (ex.: `https://app.flaskhub.com.br`). A visão fica em cache
por 5 minutos por cliente e tem limite de requisições por IP ([D-48](decisoes.md)). No painel do
mensageiro, filtre pelo `user_id` e use **Compartilhar painel deste cliente…**, ou a aba
**Links compartilhados**, para gerar, trocar e revogar.

## Do lado de quem recebe

[`examples/receiver_flask.py`](../examples/receiver_flask.py): verificar a assinatura,
deduplicar por `webhook-id` e ignorar `source_version` menor que a já aplicada.

Para conferir o caminho inteiro em produção (FlaskHub → mensageiro → n8n), com uma rota de
administrador no FlaskHub e um fluxo do n8n que confere a assinatura e a ordem, veja o
[teste de ponta a ponta](teste-ponta-a-ponta.md).

## Troca gradual do token do FlaskHub na versão 1.9

1. Faça backup do banco e das chaves de criptografia. Reserve espaço para a cópia de tabelas
   no SQLite. Para dar o nome `flaskhub` à aplicação padrão, defina
   `MENSAGEIRO_DEFAULT_SOURCE=flaskhub` antes da primeira migração para 1.9.
   Essa variável só é lida ao criar a aplicação padrão na migração 0007. Sem ela, o
   identificador será `default`. Depois da migração não há operação de renomeação de
   identificador ou nome pela API ou painel; alterar a variável não renomeia o cadastro.
   Atualize API e workers juntos.
2. Mantenha os tokens atuais. Em **Aplicações**, abra a linha **padrão** (ID 1).
   Ela já tem o histórico do FlaskHub. Gere um token de publicação e guarde-o imediatamente.
3. Antes de trocar o Bearer, mantenha um cliente administrativo separado com token global
   de `MENSAGEIRO_API_TOKENS` para `share_link`, `POST /v1/smoke` e leitura de
   `/v1/webhooks/{key}/secret`. Essas chamadas recebem 403 com `publisher`; criar, listar
   e revogar links continuam administrativos. Troque o Bearer apenas no cliente de
   publicação e consulta. Confirme em `GET /v1/whoami` que `role` é `publisher`,
   `can_publish` é `true` e `can_write` é `false` (este último significa administração).
   Consulte uma chave conhecida, confira o último uso no painel e monitore as entregas.
   Verifique também os links, smoke e secrets pelo cliente administrativo. O smoke padrão
   sem URL também aceita token global só de leitura; qualquer URL explícita exige administração.
   Enquanto o token anterior estiver ativo, basta restaurá-lo para desfazer a troca.
4. A fila de contingência usa outra credencial. Mantenha a de ambiente ou gere uma de ingestão
   na mesma aplicação. Deixe URLs antigas funcionarem até esvaziar a fila que as contém.
5. Remova tokens antigos de ambiente na configuração após confirmar a transição, preservando
   um token administrativo separado. Use **Revogar** para tokens emitidos no painel.

Se o banco estiver inacessível para validar revogação, tokens do painel recebem 503 com
`Retry-After`. Mantenha o reenvio da fila de contingência. Uma falha de escrita após
autenticação ainda pode ir para o spool. Operações administrativas como criar links,
ler secrets e executar smoke continuam exigindo credenciais globais com as permissões adequadas.


## Espera solicitada pelo servidor

O cliente de exemplo interpreta `Retry-After` em segundos ou data HTTP, inclusive nas falhas
HTTP do lote. Valores negativos, não finitos e inválidos são ignorados. Datas passadas indicam
zero segundos. `Decision.retry_after` informa o atraso ao chamador; o cliente não dorme nem
agenda reenvios por conta própria. O outbox continua sendo responsabilidade do FlaskHub.
