# API

Todas as rotas `/v1/*` e `/metrics` exigem `Authorization: Bearer <token>`, com um token de
`MENSAGEIRO_API_TOKENS` (lista separada por vírgula, para trocar o token sem derrubar o serviço).
`/health`, `/ready` e a casca HTML de `/dashboard` são abertos; os dados do painel usam o token.

Timestamps são inteiros em **milissegundos desde a época (UTC)**. A documentação interativa
fica em `/docs` (OpenAPI).

## Cadastrar ou sobrescrever

```http
PUT /v1/webhooks/{key}
Content-Type: application/json
```

```json
{
  "url": "https://example.com/callback",
  "payload": {"order_id": "123", "task_status": "entregue"},
  "source_version": 5,
  "event": "order.entregue",
  "labels": {"user_id": "42"},
  "delivery": {"success_status_codes": [200, 204], "ttl_seconds": 259200},
  "secret": "whsec_..."
}
```

| Campo | Obrigatório | Regra |
|---|---|---|
| `key` (caminho) | sim | `[A-Za-z0-9._:-]`, até 255 caracteres. Identidade da solicitação. |
| `url` | sim | `http` ou `https` (configurável), até 2048 caracteres. Destino da versão atual. |
| `payload` | sim | Objeto JSON livre, até `MENSAGEIRO_MAX_PAYLOAD_BYTES` (1 MiB por padrão). |
| `source_version` | não | Inteiro crescente da origem (≥ 0), para impedir sobrescrita por atualização atrasada. |
| `event` | não | Tipo do evento, para filtros e para o cabeçalho `x-mensageiro-event`. |
| `labels` | não | Até 16 pares `nome → valor` livres (ex.: `user_id`), para filtros e agrupamentos. |
| `delivery` | não | Sobrescreve a política de entrega desta chave (ver abaixo). |
| `secret` | não | Secret Standard Webhooks próprio (`whsec_` + base64 de 24 a 64 bytes). Sem ele, o serviço gera um no cadastro. |

Resposta `201` (criado) ou `200`:

```json
{"key": "order:123", "revision": 7, "status": "pending", "changed": true,
 "source_version": 5, "message_id": "msg_..."}
```

A resposta confirma **persistência**, não entrega: o serviço só responde depois do commit.

### `202`: aceito pelo spool local

Se o banco principal estiver travado ou fora do ar, o pedido é gravado de forma durável
(`fsync`) num SQLite auxiliar local e a resposta é `202`:

```json
{"key": "order:123", "revision": null, "status": "queued", "changed": null,
 "source_version": 5, "message_id": null, "spooled": true}
```

Trate `202` como confirmação: o pedido não se perde e será aplicado automaticamente quando o
banco voltar, com as mesmas regras de sobrescrita. Diferenças em relação ao `200`/`201`:

- a revisão e o `message_id` só existem depois da consolidação;
- um conflito de `source_version` só é detectado na consolidação: a entrada vai para a lista de
  rejeitadas (`GET /v1/spool`) e dispara o alerta `spool_rejected`;
- sem `source_version`, um pedido que ficou no spool e é mais antigo que a revisão atual da
  chave é descartado como obsoleto (a versão mais nova prevalece).

Enquanto houver pedidos do processo no spool, os PUTs seguintes também vão para lá, para que a
ordem de chegada seja respeitada.

### Erros

| Código | Quando |
|---|---|
| `400`/`422` | Corpo inválido, URL não permitida, limites excedidos. Nunca vai para o spool. |
| `401` | Token ausente ou inválido. |
| `409` | Regra de `source_version` (ver abaixo), com `current_source_version`. |
| `413` | Corpo maior que `MENSAGEIRO_MAX_BODY_BYTES`. |
| `503` | Banco principal **e** spool local indisponíveis (ex.: disco cheio). Tente de novo. |

Nas rotas de leitura (`GET`, listagens, estatísticas), banco indisponível responde
`503 {"error": "database_unavailable"}` com `Retry-After`.

### Regras de sobrescrita

O hash canônico é o SHA-256 de `{"url": <url normalizada>, "payload": <payload com chaves
ordenadas>}`. A normalização da URL coloca esquema e host em minúsculas e remove a porta padrão.

| Situação | Resultado |
|---|---|
| Chave nova | `201`, revisão 1, envio imediato |
| Mesmo hash que o atual | `200`, `changed: false`. Nada muda e não há reenvio, nem de algo já entregue. |
| Conteúdo diferente | Nova revisão: substitui URL e payload, zera tentativas e erros, gera novo `message_id`, agenda envio imediato e reinicia o prazo |
| `source_version` maior | Aceita (nova revisão se o conteúdo mudou; se o conteúdo for igual, só avança a versão) |
| `source_version` igual e mesmo conteúdo | Repetição, sem efeito |
| `source_version` igual e conteúdo diferente | `409` |
| `source_version` menor | `409` |
| Chave já usa `source_version` e o PUT veio sem ela | `409` |
| Chave cancelada, conteúdo idêntico | `changed: false`, continua `cancelled` |
| Chave cancelada, conteúdo novo ou versão maior | Nova revisão, volta para `pending` |
| Chave `expired`, conteúdo idêntico | `changed: false`. Use `/retry` para reabrir. |

O `409` traz a versão atual:

```json
{"error": "conflict", "message": "source_version menor que a atual", "current_source_version": 6}
```

`source_version` é a versão do pedido na origem; `revision` é controlada pelo serviço e conta as
mudanças de conteúdo aceitas. `event`, `labels`, `delivery` e `secret` são atualizados quando
uma nova revisão é aceita; se omitidos, os valores anteriores são mantidos.

### Política de entrega (`delivery`)

Tudo opcional. O que faltar vem da configuração do servidor, e os limites do servidor sempre
valem.

| Campo | Padrão | Limite do servidor |
|---|---|---|
| `success_status_codes` | `[200]` (`MENSAGEIRO_SUCCESS_STATUS_CODES`) | 100 a 599 |
| `retry_schedule` | `[60, 300, 1800, 7200, 21600]` segundos; depois repete o último | ≥ `MENSAGEIRO_MIN_RETRY_INTERVAL` |
| `max_interval` | 21600 | — |
| `max_attempts` | sem limite (só o prazo) | 10000 |
| `ttl_seconds` | 604800 (7 dias) | `MENSAGEIRO_MAX_TTL_SECONDS` (30 dias) |
| `timeout_seconds` | 10 | `MENSAGEIRO_MAX_TIMEOUT_SECONDS` (60) |
| `jitter` | 0.2 (±20%) | 0 a 1 |

## Consultar

`GET /v1/webhooks/{key}?attempts=20` devolve o estado atual, o payload, a política efetiva, as
últimas tentativas e o histórico resumido de revisões. Secrets nunca aparecem aqui.

Estados: `pending`, `delivered`, `expired` (`finish_reason`: `ttl` ou `max_attempts`) e
`cancelled`. `in_flight: true` indica um envio em andamento.

## Listar com filtros

`GET /v1/webhooks` com paginação por cursor (`limit` até 500, `cursor` = `next_cursor` da
página anterior, `include_total=true` para contar).

| Filtro | Exemplo |
|---|---|
| `status` (repetível ou separado por vírgula) | `status=pending,expired` |
| `label` (repetível, `nome:valor`) | `label=user_id:42` |
| `event`, `host`, `key_prefix` | `host=api.cliente.com`, `key_prefix=order:` |
| `min_attempts` | `min_attempts=3` |
| `in_flight`, `has_error` | `has_error=true` |
| `overdue_seconds` | pendentes cuja revisão é mais velha que N segundos |
| `created_after/before`, `updated_after/before` | em milissegundos |

Exemplo: quantos webhooks o usuário 42 ainda tem para receber?

```http
GET /v1/webhooks?label=user_id:42&status=pending&include_total=true&limit=1
```

## Antecipar, reenviar, cancelar

| Rota | Efeito |
|---|---|
| `POST /v1/webhooks/{key}/retry` | `pending`: tenta agora (sem nova revisão). `expired`: reabre a mesma revisão com o mesmo `message_id` e prazo novo. `delivered`/`cancelled`: `409`. |
| `POST /v1/bulk/retry?<filtros>&limit=10000` | Antecipa para agora todas as pendentes filtradas (ex.: `host=...` depois que um destino voltou). Devolve `{"updated": n}`. |
| `POST /v1/webhooks/{key}/replay` | Só para `delivered`. Reenvia a revisão entregue com **novo** `message_id` e `x-mensageiro-replay-of-revision`, para o receptor não descartar como duplicata. Uma nova revisão que chegue antes descarta o replay. |
| `DELETE /v1/webhooks/{key}` | `pending` vira `cancelled`. Um envio já em trânsito não é desfeito, mas seu resultado é ignorado. |

## Secrets

| Rota | Efeito |
|---|---|
| `GET /v1/webhooks/{key}/secret` | Secret atual (e o anterior, enquanto válido). `Cache-Control: no-store`. |
| `POST /v1/webhooks/{key}/secret/rotate` | Corpo opcional `{"secret": "whsec_...", "grace_seconds": 86400}`. Durante a carência, cada envio leva **duas** assinaturas (nova e antiga), para o receptor trocar sem perder mensagens. |

Secrets são cifrados em repouso (Fernet, chave em `MENSAGEIRO_ENCRYPTION_KEYS`) e nunca
aparecem em listagens nem em logs. Sobrescrever o payload preserva o secret.

## Entrega

- Método `POST`, corpo = `payload` em JSON compacto (ordem das chaves preservada).
- Sucesso **somente** com os códigos de `success_status_codes` (padrão: só `200`). Qualquer
  outro código, timeout ou erro de rede mantém a revisão pendente. Redirecionamentos não são
  seguidos.
- Cabeçalhos:

| Cabeçalho | Valor |
|---|---|
| `webhook-id` | Estável entre tentativas da mesma revisão; novo a cada revisão e a cada replay |
| `webhook-timestamp` | Segundos Unix, renovado a cada tentativa |
| `webhook-signature` | `v1,<base64 HMAC-SHA256>` de `"{id}.{timestamp}.{corpo}"`, renovada a cada tentativa |
| `x-mensageiro-key` | A chave |
| `x-mensageiro-revision` | Revisão enviada |
| `x-mensageiro-source-version` | `source_version` da revisão, se houver |
| `x-mensageiro-attempt` | Número da tentativa desta revisão |
| `x-mensageiro-event` | `event`, se houver |
| `x-mensageiro-replay-of-revision` | Presente em replays |

### O que o receptor deve fazer

1. Verificar a assinatura com qualquer biblioteca Standard Webhooks.
2. Deduplicar por `webhook-id` (retentativas repetem o mesmo id).
3. Ignorar `x-mensageiro-source-version` menor que a já aplicada: uma versão anterior que estava
   em trânsito pode chegar depois da nova. O serviço descarta versões intermediárias ainda não
   enviadas, mas não consegue desfazer uma chamada HTTP já iniciada.
4. Responder `200` só depois de aplicar.

Exemplo: [`examples/receiver_flask.py`](../examples/receiver_flask.py).

## Observabilidade

Ver [observabilidade.md](observabilidade.md): `GET /v1/stats/summary`, `GET /v1/stats/groups`,
`GET /v1/alerts`, `GET /v1/spool`, `GET /metrics`, `GET /health` e `GET /ready`.
