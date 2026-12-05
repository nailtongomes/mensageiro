# Integração sugerida: app Flask

> O mensageiro não conhece o remetente. Esta é **uma** forma de usá-lo a partir de um app
> Flask + SQLAlchemy (MySQL). O serviço funciona igual para qualquer cliente HTTP.

## Objetivo

O Flask grava o pedido e delega ao mensageiro a responsabilidade de avisar o cliente final, com
retentativas por até 7 dias. O Flask fica leve: nada de fila de transições, worker de entregas ou
tabela de tentativas.

```text
Mudou task_status
→ commit da Order no MySQL (com status_version + 1 e a marca de sincronização)
→ PUT /v1/webhooks/{user_id}:{id} com payload atual, user_id, terminal e source_version = status_version
→ mensageiro confirma persistência → remove a marca (se a versão ainda for a atual)
```

## Por que uma marca durável

Se o mensageiro estiver fora do ar no momento do commit, o PUT falha. Para não perder o aviso, o
Flask guarda **uma marca por pedido** (`webhook_sync`), na mesma transação da mudança de estado.
Como só o último estado importa, não é preciso guardar cada transição: o job lê a Order atual,
monta o payload e publica de novo.

A marca só sai se a versão confirmada pelo mensageiro **ainda for a atual** da Order:

```sql
DELETE FROM webhook_sync WHERE order_id = :id AND version <= :versao_confirmada
```

Se o pedido mudou de novo enquanto o PUT estava em andamento, a marca (já com a versão nova)
fica, e o job publica a versão nova.

## Código

Exemplo completo em [`examples/flask/mensageiro_sync.py`](../examples/flask/mensageiro_sync.py):

```python
from mensageiro_sync import mark_pending, publish_now, sync_pending

def mudar_status(order, novo_status):
    order.task_status = novo_status
    order.status_version += 1          # versão da origem, crescente
    mark_pending(order)                # mesma transação
    db.session.commit()
    publish_now(order.id)              # melhor esforço; se falhar, o job resolve
```

E um job a cada minuto, via cron:

```bash
flask mensageiro-sync
```

Ou com APScheduler ou Celery beat chamando `sync_pending()`.

## Detalhes que importam

- **Chave estável:** `{user_id}:{id}`, com `user_id` também no campo próprio. Uma chave por
  pedido; a última versão prevalece.
- **`terminal: true`** nos estados finais (`entregue`, `cancelado`). Se um reenvio atrasado de um
  estado anterior chegar depois, o mensageiro responde `200` com `"ignored": true`, guarda o
  pedido com o motivo e não o envia. Falso positivo se resolve no painel (aba Ignorados).
- **`source_version` = `status_version`**, incrementado na mesma transação da mudança. Assim um
  PUT atrasado (de um processo lento ou de uma retentativa) nunca sobrescreve um estado mais novo:
  ele recebe `409`.
- **`409` com `current_source_version` maior** que a sua significa que o mensageiro já tem um
  estado mais novo: a marca pode sair.
- **`409` com a mesma versão** significa conteúdo diferente na mesma versão, ou seja, o pedido
  mudou sem incrementar `status_version`. É bug no app; o exemplo mantém a marca e registra o erro.
- **`user_id`** e **`event`** habilitam os filtros, grupos e ações em lote do painel ("quantos
  webhooks o usuário X tem para receber", "abortar tudo do usuário X", "que evento não está
  sendo entregue").
- **URL por pedido:** cada PUT carrega a `url` do pedido; trocar a URL também é conteúdo novo.
- **Política por pedido**, se precisar: `"delivery": {"success_status_codes": [200, 202],
  "ttl_seconds": 259200}`.

## Do lado de quem recebe

Explique ao seu cliente final (ou use em seus próprios receptores):
[`examples/receiver_flask.py`](../examples/receiver_flask.py). Em resumo: verificar a
assinatura, deduplicar por `webhook-id` e ignorar `x-mensageiro-source-version` menor que a já
aplicada.
