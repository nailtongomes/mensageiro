# API

As rotas `/v1/*` e `/metrics` usam `Authorization: Bearer <token>`, exceto a ingestão
por token na URL. Tokens globais administrativos vêm de `MENSAGEIRO_API_TOKENS`
(lista separada por vírgula, para trocar sem derrubar o serviço). Tokens de aplicação
`publisher` e `reader` têm o escopo descrito na seção de aplicações e credenciais abaixo.
`/health`, `/ready` e a casca HTML de `/dashboard` são abertos; os dados do painel usam o token.

**Tokens só de leitura** (`MENSAGEIRO_API_READONLY_TOKENS`, D-28): servem para o painel de
consulta, monitoramento e automações que só leem (ex.: o relatório do n8n). Acessam todos os
`GET` (inclusive payloads, CSV e `/metrics`), menos exportação e secrets; recebem `403` em `PUT`,
`POST` e `DELETE`, exceto o smoke padrão sem URL descrito abaixo.
`GET /v1/whoami` responde `{"role": "admin" | "read", "actor": "token:…",
"can_write": true | false}` para tokens globais. Para credenciais de aplicação, veja
`can_publish` e o significado administrativo de `can_write` na seção de aplicações abaixo.

**CSV** (D-32): `format=csv` em `/v1/webhooks`, `/v1/ignored`, `/v1/audit` e
`/v1/reports/failures` devolve planilha (UTF-8 com BOM; instantes `*_at` em ISO 8601 UTC;
objetos em JSON na célula; `sep=;` para o Excel em português). Até 5.000 linhas por página
(em JSON, 500); a próxima página vem no cabeçalho `x-next-cursor`.

**Erros** vêm como `{"error": "<código>", "message": "<texto>"}`, mais campos do caso
(ex.: `current_source_version`). Os de autenticação, permissão, rota e limite (`401`, `403`,
`404`, `405`, `429`) também trazem `detail`, o formato antigo. Erro de validação (`422`) vem como
`{"error": "validation_error", "message": "parâmetro since: campo obrigatório", "detail": [...]}`:
`message` resume em uma linha e `detail` mantém a lista do FastAPI (`type`, `loc`, `msg`), com o
`msg` em português ([D-75](decisoes.md)). Texto com NUL (`\u0000`) em `url`, `user_id` ou `labels` é
recusado (`422`), assim como `url` com espaço ou caractere de controle (`\r`, `\n`, `\t`,
`\x7f`). Corpo acima de `MAX_BODY_BYTES` responde `413`, com ou sem `Content-Length`, e corpo que
não chega inteiro em `HTTP_BODY_TIMEOUT_SECONDS` (30 s) responde `408 request_timeout`
([D-70](decisoes.md)). Texto com surrogate solto (`\ud800`) responde `400` com mensagem clara.

**Parâmetro que não existe** ([D-86](decisoes.md)): nas ações em lote (`/v1/bulk/*`,
`/v1/export/handoff`, `/v1/ignored/release` e `dismiss`) a chamada é recusada com `400` e nada é
feito: `parâmetro desconhecido: dryrun (quis dizer dry_run?); nada foi feito`. Nas listagens e no
export a resposta vem normal, com o aviso em `warnings`, ou no cabeçalho `x-mensageiro-aviso` em CSV
e NDJSON.

Timestamps são inteiros em **milissegundos desde a época (UTC)**. A documentação interativa
fica em `/docs` (OpenAPI). Em **Authorize**, cole apenas o token, sem o prefixo
`Bearer`. O Swagger UI envia o cabeçalho nas operações protegidas. Use **Logout**
antes de trocar de perfil. Teste primeiro `GET /v1/whoami` para verificar o escopo.

## Cadastrar ou sobrescrever

```http
PUT /v1/webhooks/42:123
Content-Type: application/json
```

```json
{
  "url": "https://example.com/callback",
  "payload": {"order_id": "123", "task_status": "entregue"},
  "user_id": "42",
  "source_version": 5,
  "terminal": true,
  "event": "order.entregue",
  "labels": {"canal": "app"},
  "delivery": {"success_status_codes": [200, 204], "ttl_seconds": 259200},
  "secret": "whsec_...",
  "sensitive_paths": ["verify_code", "data.cpf"]
}
```

| Campo | Obrigatório | Regra |
|---|---|---|
| `key` (caminho) | sim | `[A-Za-z0-9._:-]`, até 255 caracteres. Identidade da solicitação. Recomendado: `{user_id}:{order_id}` ([D-02](decisoes.md)). |
| `url` | sim | `http` ou `https` (configurável), até 2048 caracteres. Destino da versão atual. |
| `payload` | sim | Objeto JSON livre, até `MENSAGEIRO_MAX_PAYLOAD_BYTES` (1 MiB por padrão). |
| `user_id` | não | Dono do pedido na origem (o cliente que recebe). Indexado: filtros, grupos, abort em lote, exportação e relatório de falhas. Omitido: mantém o anterior. |
| `source_version` | não | Versão da origem, para impedir sobrescrita por atualização atrasada: inteiro crescente (≥ 0) **ou** data RFC 3339 com fuso, até microssegundos (`"2026-12-05T10:00:00.123456-03:00"`), convertida para epoch em µs; a resposta traz o inteiro ([D-46](decisoes.md)). Sem fuso: `422`. Não misture inteiro e data na mesma chave. |
| `on_version_tie` | não | Mesma `source_version` com conteúdo diferente: `"reject"` (`409`) ou `"replace"` (nova revisão, vence o último a chegar, auditado como `version_tie`). Omitido: `MENSAGEIRO_VERSION_TIE` (padrão `reject`) ([D-46](decisoes.md)). |
| `terminal` | não | `true` quando este é um estado final do pedido (ex.: pago, entregue, cancelado). Fecha a chave: PUTs seguintes com conteúdo diferente são ignorados (ver abaixo). |
| `event` | não | Tipo do evento, para filtros e para o cabeçalho `x-mensageiro-event`. Só ASCII imprimível (sem acento): vai num cabeçalho HTTP ([D-60](decisoes.md)). |
| `labels` | não | Até 16 pares `nome → valor` livres (ex.: `user_id`), para filtros e agrupamentos. |
| `delivery` | não | Sobrescreve a política de entrega desta chave (ver abaixo). |
| `secret` | não | Secret Standard Webhooks próprio (`whsec_` + base64 de 24 a 64 bytes). Sem ele, o serviço gera um no cadastro. |
| `sensitive_paths` | não | Até 32 caminhos do payload (nomes separados por `.`, ex.: `data.cpf`) guardados cifrados e mostrados como `***` em toda leitura; o destino e a exportação recebem o valor real ([D-36](decisoes.md)). Omitido: mantém os da chave; `[]` desliga. Caminho ausente no payload é ignorado. |

Resposta `201` (criado) ou `200`:

```json
{"key": "order:123", "revision": 7, "status": "pending", "changed": true,
 "source_version": 5, "message_id": "msg_..."}
```

A resposta confirma **persistência**, não entrega: o serviço só responde depois do commit.

### Estado terminal e pedidos ignorados

Se a origem falha e repete um pedido antigo depois que o pedido já chegou a um estado final,
esse reenvio não tem mais valor (ex.: "falha no pagamento" depois de "pago" entregue). Marque o
estado final com `"terminal": true`. A partir daí, um PUT com **conteúdo diferente** para a
mesma chave não é aplicado e responde `200`:

```json
{"key": "42:123", "revision": 3, "status": "ignored", "changed": false,
 "source_version": 5, "message_id": "msg_...", "spooled": false,
 "ignored": true, "reason": "terminal", "ignored_id": 17, "warnings": []}
```

- Vale com a revisão terminal ainda pendente ou já entregue, e com qualquer `source_version`
  (até maior): o fechamento tem precedência sobre o `409`.
- Repetir o próprio estado terminal é repetição sem efeito. Repetir o mesmo conteúdo com
  `terminal: true` marca a chave como terminal, sem nova revisão.
- O pedido ignorado fica guardado com o motivo; a mesma repetição só incrementa
  `repeat_count`. Se foi falso positivo, **libere-o** (`POST /v1/ignored/{id}/release`): ele
  vira nova revisão e é enviado. Ver [Pedidos ignorados](#pedidos-ignorados).

- **Complemento do mesmo estado final** ([D-39](decisoes.md)): com `terminal: true`, o mesmo
  `event` e `source_version` maior que a atual, o PUT é aceito como nova revisão e enviado (ex.:
  `entregue` e depois `entregue` com o recibo). Outro estado, versão menor ou igual, ou sem
  `terminal`, continua ignorado.

### Campos protegidos (`sensitive_paths`)

Para dados que o destino precisa receber mas que não devem aparecer no painel, na API nem em
planilhas (ex.: código de verificação do cliente, CPF):

- no banco (e no spool local), o payload fica com `***` nesses caminhos e os valores reais ficam
  cifrados à parte, com as chaves de `ENCRYPTION_KEYS`;
- `GET /v1/webhooks/{key}`, listas, CSV, ignorados, relatório e painel mostram `***` e a lista
  em `sensitive_paths`, para qualquer token;
- o destino recebe o payload original (mesmos bytes), assinado; `GET /v1/export` também devolve
  o corpo real;
- mudar só a lista (mesmo conteúdo) regrava a máscara sem nova revisão e sem reenvio.

O hash do conteúdo não sai na API (com o resto do payload, um valor curto como CPF seria
adivinhável).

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
- um conflito de `source_version` só é detectado na consolidação: o pedido vira **ignorado**
  com motivo `spool_conflict` (`GET /v1/ignored`) e dispara o alerta `spool_ignored`;
- sem `source_version`, um pedido que ficou no spool e é mais antigo que a revisão atual da
  chave vira ignorado com motivo `spool_stale` (a versão mais nova prevalece);
- em ambos os casos o pedido pode ser liberado se a decisão estiver errada.

Enquanto houver pedidos do processo no spool, os PUTs seguintes também vão para lá, para que a
ordem de chegada seja respeitada.

### Erros

| Código | Quando |
|---|---|
| `400`/`422` | Corpo inválido, URL não permitida (inclusive destino em rede interna, [D-57](decisoes.md)), limites excedidos. Nunca vai para o spool. |
| `401` | Token ausente ou inválido. |
| `409` | Regra de `source_version` (ver abaixo), com `current_source_version`. |
| `413` | Corpo maior que `MENSAGEIRO_MAX_BODY_BYTES`. |
| `403` | Token só de leitura ([D-28](decisoes.md)). |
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
| `source_version` igual e conteúdo diferente | `409`; com `on_version_tie: "replace"`, nova revisão (auditada) |
| `source_version` menor | `409` |
| Chave já usa `source_version` e o PUT veio sem ela | `409` |
| Chave cancelada, conteúdo idêntico | `changed: false`, continua `cancelled` |
| Chave cancelada, conteúdo novo ou versão maior | Nova revisão, volta para `pending` |
| Chave `expired`, conteúdo idêntico | `changed: false`. Use `/retry` para reabrir. |
| Chave terminal, conteúdo diferente | `200` com `status: "ignored"` (qualquer `source_version`), salvo o complemento do mesmo estado final ([D-39](decisoes.md)) |
| Revisão nova com a anterior em voo | Aceita na hora; o envio sai quando a tentativa em voo termina (entrega ordenada, [D-47](decisoes.md)) |

O `409` traz a versão atual:

```json
{"error": "conflict", "message": "source_version menor que a atual", "current_source_version": 6}
```

`source_version` é a versão do pedido na origem; `revision` é controlada pelo serviço e conta as
mudanças de conteúdo aceitas. `event`, `user_id`, `labels`, `delivery` e `secret` são atualizados
quando uma nova revisão é aceita; se omitidos, os valores anteriores são mantidos. `terminal`
vale para cada revisão (omitido = `false`).

## Cadastrar em lote

Para transições em massa (ex.: pausar centenas de pedidos de um tribunal), uma chamada:

```http
POST /v1/webhooks:batch
Content-Type: application/json
```

```json
{"items": [
  {"key": "42:123", "url": "https://cliente/cb", "payload": {"...": "..."}, "source_version": 8},
  {"key": "42:124", "url": "https://cliente/cb", "payload": {"...": "..."}, "source_version": 3}
]}
```

Cada item tem os campos do PUT unitário mais `key`, e as mesmas regras. Até
`MENSAGEIRO_MAX_BATCH_ITEMS` itens (1.000) e `MENSAGEIRO_MAX_BODY_BYTES` no corpo. Só token
completo. A resposta é `200` com um resultado por item, na ordem enviada:

```json
{"total": 3, "counts": {"201": 1, "409": 1, "422": 1},
 "results": [
  {"index": 0, "status_code": 201, "key": "42:123", "revision": 1, "status": "pending",
   "changed": true, "source_version": 8, "message_id": "msg_...", "spooled": false,
   "ignored": false, "reason": null, "ignored_id": null, "warnings": []},
  {"index": 1, "status_code": 409, "key": "42:124", "error": "conflict",
   "message": "source_version menor que a atual", "current_source_version": 5},
  {"index": 2, "status_code": 422, "key": "42:125", "error": "validation_error",
   "message": "url: campo obrigatório",
   "detail": [{"type": "missing", "loc": ["url"], "msg": "campo obrigatório"}]}
 ]}
```

- Não é uma transação única: cada item vale por si ([D-37](decisoes.md)). Trate cada
  `status_code` como trataria a resposta do PUT unitário.
- Itens da mesma chave são aplicados na ordem em que aparecem.
- Banco indisponível: os itens vão para o spool (`202` em cada um). Sem spool: `503` no item.
- O erro de validação não repete o conteúdo recebido (o payload pode ter dados sensíveis).

### Política de entrega (`delivery`)

Tudo opcional. O que faltar vem da configuração do servidor, e os limites do servidor sempre
valem.

| Campo | Padrão | Limite do servidor |
|---|---|---|
| `success_status_codes` | 200 a 299 (`MENSAGEIRO_SUCCESS_STATUS_CODES`) | até 20 códigos, de 100 a 599 |
| `retry_schedule` | `[60, 300, 1800, 7200, 21600]` segundos; depois repete o último | ≥ `MENSAGEIRO_MIN_RETRY_INTERVAL` |
| `max_interval` | 21600 | — |
| `max_attempts` | sem limite (só o prazo) | 10000 |
| `ttl_seconds` | 604800 (7 dias) | `MENSAGEIRO_MAX_TTL_SECONDS` (30 dias) |
| `timeout_seconds` | 10 | `MENSAGEIRO_MAX_TIMEOUT_SECONDS` (60) |
| `jitter` | 0.2 (±20%) | 0 a 1 |
| `ordered` | `true` | Entrega ordenada por chave ([D-47](decisoes.md)): a revisão nova espera a tentativa em voo da anterior terminar. `false`: sai na hora, em paralelo. |

## Consultar

`GET /v1/webhooks/{key}?attempts=20` devolve o estado atual, o payload, a política efetiva, as
últimas tentativas e o histórico resumido de revisões. Secrets nunca aparecem aqui.

Estados: `pending`, `delivered`, `expired` (`finish_reason`: `ttl`, `max_attempts` ou `gone`,
quando o destino respondeu `410`, [D-59](decisoes.md)) e
`cancelled` (`finish_reason`: `cancelled`, `aborted` ou `exported`). `in_flight: true` indica um
envio em andamento.

`situation` resume status e motivo para filtrar e agrupar: `pending` (aguardando o primeiro
envio), `retrying` (pendente com falha), `paused` (pendente de destino pausado), `delivered`, `expired:ttl`, `expired:max_attempts`,
`expired:gone`, `cancelled`, `aborted` e `exported`.

`explanation` diz numa frase por que o pedido ainda não chegou, ou como terminou
([D-86](decisoes.md)):

```json
{"code": "destination_failing",
 "text": "O destino api.cliente.com está falhando há 12 min; próximo teste em 40 s. Quando ele voltar, os pedidos que esperam saem em seguida."}
```

`code` é estável; o `text` pode mudar de redação. Pendente: `queued`, `queued_late`, `scheduled`,
`sending`, `retrying`, `destination_failing`, `destination_paused` e `worker_down`. Encerrado:
`delivered`, `expired`, `max_attempts`, `gone`, `undecryptable`, `cancelled`, `aborted` e `exported`.
`destination_failing` só aparece quando a API roda junto do worker (`serve`); separados, o mesmo
pedido aparece como `retrying` ou `queued_late`.

## Listar com filtros

`GET /v1/webhooks` com paginação por cursor (`limit` até 500, ou 5.000 com `format=csv`;
`cursor` = `next_cursor` da página anterior, `include_total=true` para contar).

| Filtro | Exemplo |
|---|---|
| `status` (repetível ou separado por vírgula) | `status=pending,expired` |
| `situation` (repetível ou por vírgula; `expired` casa todos os motivos: `ttl`, `max_attempts`, `gone`, `undecryptable`) | `situation=retrying,expired` |
| `user_id` | `user_id=42` |
| `url_prefix` (com esquema e host, também filtra pelo host indexado) | `url_prefix=https://api.cliente.com/hooks` |
| `terminal` | `terminal=true` |
| `finished_after/before` | em milissegundos (entregues, expirados e cancelados no período) |
| `label` (repetível, `nome:valor`) | `label=user_id:42` |
| `event`, `host`, `key_prefix` | `host=api.cliente.com`, `key_prefix=order:` |
| `min_attempts` | `min_attempts=3` |
| `status_code` (último código HTTP; repetível ou por vírgula) | `status_code=401,403` |
| `paused` | `paused=true`: pendentes de [destino pausado](#destinos-cabeçalhos-adicionais-e-pausa) |
| `in_flight`, `has_error` | `has_error=true` |
| `overdue_seconds` | pendentes cuja revisão é mais velha que N segundos |
| `created_after/before`, `updated_after/before` | em milissegundos |

Exemplo: quantos webhooks o usuário 42 ainda tem para receber?

```http
GET /v1/webhooks?user_id=42&status=pending&include_total=true&limit=1
```

## Antecipar, reativar, reenviar, cancelar

| Rota | Efeito |
|---|---|
| `POST /v1/webhooks/{key}/retry` | `pending`: tenta agora (sem nova revisão). `expired` ou `cancelled` (inclusive abortado e exportado): **reativa** a mesma revisão com o mesmo `message_id` e prazo novo, enquanto o payload existir. `delivered`: `409` (use `/replay`). |
| `POST /v1/bulk/retry?<filtros>&limit=10000` | Antecipa para agora todas as pendentes filtradas (ex.: `host=...` depois que um destino voltou). Devolve `{"updated": n, "paused": p, "remaining": r, "next_cursor": c}`: `paused` são as pendentes de destino pausado, que esperam ele voltar. No `serve`, este e o `/retry` de uma chave também tiram o destino do recuo ([D-72](decisoes.md)): ele é testado de novo na hora. Com `status=expired` (e outro filtro), **reabre** as expiradas que ainda têm payload, com prazo novo. `dry_run=true` só conta: `total` é quantas casam, e `matched`, quantas uma chamada com esse `limit` altera. |
| `POST /v1/webhooks/{key}/replay` | Só para `delivered`. Reenvia a revisão entregue com **novo** `message_id` e `x-mensageiro-replay-of-revision`, para o receptor não descartar como duplicata. Uma nova revisão que chegue antes descarta o replay. |
| `DELETE /v1/webhooks/{key}` | `pending` vira `cancelled`. Um envio já em trânsito não é desfeito, mas seu resultado é ignorado. |

Uma chamada em lote altera até `limit` (padrão 10.000, máximo 100.000). Se sobrar, `remaining` diz
quantas faltam: repita com os mesmos filtros e `cursor=<next_cursor>` até `next_cursor` vir nulo. O
cursor não volta às que já passaram, mesmo que tenham falhado de novo. O painel faz isso sozinho.
Vale também para [abortar](#abortar-em-lote).

Todas as ações desta seção e das seguintes são registradas na [auditoria](#auditoria).

## Destinos: cabeçalhos adicionais e pausa

Para o cliente que exige uma chave no cabeçalho, ou para parar os envios a um destino
([D-82](decisoes.md)). Sem cadastro, nada muda. Só token completo, inclusive para consultar: a
resposta traz os valores.

```http
POST /v1/destinations
{"pattern": "sistema.cliente.com.br",
 "headers": [{"name": "X-Api-Key", "value": "chave-combinada"}]}
```

A resposta (`201`) traz `advanced`: quantas pendentes foram antecipadas e já saem com os
cabeçalhos. São até 3 por destino, sem nome repetido. `Content-Length` e `Transfer-Encoding` são
recusados: são calculados a cada envio.

| Padrão | Alcança |
|---|---|
| `sistema.cliente.com.br` | Tudo nesse host, em `http` e `https` |
| `*.cliente.com.br` | Qualquer subdomínio (não o próprio `cliente.com.br`) |
| `sistema.cliente.com.br/cliente-a/*` | Só esse trecho do caminho |
| `https://sistema.cliente.com.br/api/webhook` | Só essa URL, com qualquer query |
| `sistema.cliente.com.br:8443` | Só essa porta. `:443` e `:80` valem para a URL sem porta, em `https` e `http` |

Um domínio com acento vale igual nas duas formas (`café.com.br` e `xn--caf-dma.com.br`).

Se dois padrões alcançam a mesma URL, valem os cabeçalhos do mais específico; os dois não se
somam. Um nome igual ao de um cabeçalho do Mensageiro o substitui: não use os `webhook-*` se o
cliente confere a assinatura. O destino também pode ter um
[secret de assinatura](#secret-por-destino); `signed` diz se tem.

| Rota | Efeito |
|---|---|
| `GET /v1/destinations` | Lista, com `pending`, `paused_pending`, `refused_pending` (401 ou 403), `urls` e `users` |
| `GET /v1/destinations/preview?pattern=...` | O que o padrão alcança, sem gravar |
| `PUT /v1/destinations/{id}` | Troca o padrão e os cabeçalhos (o corpo inteiro) |
| `DELETE /v1/destinations/{id}` | Remove; se estava pausado, as pendentes voltam para a fila |
| `POST /v1/destinations/{id}/pause` | Pausa. Corpo opcional: `{"reason": "...", "until": 1798200000000}` (retoma sozinho, em até um ciclo de manutenção) |
| `POST /v1/destinations/{id}/resume` | Retoma: as pendentes saem agora, com o prazo que restava |
| `POST /v1/destinations/{id}/test` | Envia um POST real de teste (`{"teste": true, ...}`) e devolve código e resposta. Usa a URL do webhook mais recente, ou `{"url": "..."}`. Não entra na fila nem no histórico |

Vários destinos de uma vez, com o mesmo motivo e a mesma data de retorno:

```http
POST /v1/bulk/destinations/pause
{"ids": [3, 7], "patterns": ["api.cliente.com.br"], "reason": "manutenção", "until": 1798200000000}

POST /v1/bulk/destinations/resume
{"ids": [3, 7], "patterns": ["api.cliente.com.br"]}
```

Informe `ids`, `patterns` ou os dois, até 500 de cada. Na pausa, um padrão ainda não cadastrado é
cadastrado sem cabeçalhos; na retomada, `404`. É tudo ou nada: se um item não existe, nenhum muda.
A resposta traz `items`, no formato da lista. Uma URL alcançada por dois cadastros pausados só
volta quando os dois forem retomados.

Durante a pausa, o `PUT` continua respondendo `201`; a pendente aparece com `"paused": true` e
sem `next_attempt_at` nem `expires_at`, e `/retry` nela responde `409`. Reabrir uma expirada ou
cancelada e reenviar uma entregue funcionam, mas elas também esperam a retomada.

## Abortar em lote

```http
POST /v1/bulk/abort?user_id=42&dry_run=true      → {"dry_run": true, "matched": 12, "total": 12}
POST /v1/bulk/abort?url_prefix=https://api.cliente.com/hooks
Content-Type: application/json

{"note": "cliente desativou a integração"}       → {"dry_run": false, "aborted": 12, "remaining": 0, "next_cursor": null}
```

Aceita os filtros da listagem (`user_id`, `url_prefix`, `host`, `key_prefix`, `event`,
`label`...) e só age sobre `pending`. **Sem nenhum filtro a chamada é recusada**, a menos que
venha `all=true`. As abortadas viram `cancelled` com `finish_reason=aborted`; um envio já em
trânsito não é desfeito, mas o resultado é ignorado. `/retry` reativa uma delas; um PUT novo
para a chave também a reabre. `limit` padrão 10.000.

## Exportar para envio externo

`GET /v1/export?<filtros>` devolve as requisições prontas para outro processo enviar, sem mudar
nada no serviço. NDJSON (uma por linha; a próxima página vem no cabeçalho `x-next-cursor`) ou
`format=json`. `limit` até 5.000.

```json
{"key": "42:123", "user_id": "42", "status": "pending", "revision": 3, "source_version": 5,
 "message_id": "msg_...", "terminal": false, "method": "POST",
 "url": "https://api.cliente.com/hooks/pedidos",
 "headers": {"content-type": "application/json", "webhook-id": "msg_...",
             "webhook-timestamp": "1764900000", "webhook-signature": "v1,...",
             "x-mensageiro-key": "42:123", "x-mensageiro-revision": "3",
             "x-mensageiro-source-version": "5"},
 "body": "{\"order_id\":\"123\",\"task_status\":\"entregue\"}",
 "success_status_codes": [200]}
```

- Envie `body` exatamente como está (a assinatura cobre esses bytes).
- Os cabeçalhos foram assinados no momento da exportação; receptores costumam aceitar alguns
  minutos de diferença no `webhook-timestamp`. Para enviar mais tarde, peça
  `include_secret=true` (fica na auditoria) e reassine com qualquer biblioteca Standard Webhooks.
- O `webhook-id` é o mesmo do serviço: se o serviço também enviar, o receptor deduplica.

`POST /v1/export/handoff?<filtros>` faz o mesmo e **transfere a responsabilidade**: na mesma
transação, as pendentes e expiradas exportadas viram `cancelled` com `finish_reason=exported`, e
o worker não as envia mais. Exige filtro (ou `all=true`), aceita `{"note": "..."}` no corpo. Para
devolver uma ao serviço, `/retry` (mesmo `webhook-id`).

## Pedidos ignorados

| Rota | Efeito |
|---|---|
| `GET /v1/ignored` | Lista paginada (`cursor`, `limit`, `include_total`). Filtros: `status` (`ignored`, `released`, `dismissed`), `reason` (`terminal`, `spool_conflict`, `spool_stale`), `user_id`, `key_prefix`, `since`/`until` (última repetição, ms). |
| `GET /v1/ignored/{id}` | Detalhe com o payload, labels e política do pedido. |
| `POST /v1/ignored/{id}/release` | Falso positivo: aplica o pedido como nova revisão e agenda o envio. Passa por cima do fechamento terminal e do `source_version`, sem regredir a versão da chave. Corpo opcional `{"note": "..."}`. |
| `POST /v1/ignored/{id}/dismiss` | Revisado: ignorar estava certo. |
| `POST /v1/ignored/release?<filtros>` | Libera em lote os que aguardam revisão e casam com o filtro, do mais antigo para o mais novo. Exige `user_id`, `reason`, `key_prefix` ou `since`/`until` (ou `all=true`); `dry_run=true` só conta; `limit` (padrão 1.000). Responde `{"released": n, "changed": n}`. |
| `POST /v1/ignored/dismiss?<filtros>` | Descarta em lote, com as mesmas regras. Responde `{"dismissed": n}`. |

Exemplo: um deploy da origem marcou como terminal por engano os pedidos do cliente 42 ontem.

```http
POST /v1/ignored/release?user_id=42&reason=terminal&since=1764900000000&dry_run=true
→ {"dry_run": true, "matched": 17}
POST /v1/ignored/release?user_id=42&reason=terminal&since=1764900000000
{"note": "falso positivo do deploy 2026-12-04"}
→ {"dry_run": false, "released": 17, "changed": 17}
```

Cada item traz `reason`, `detail` (ex.: "chave fechada pela revisão terminal 3 (delivered)"),
`current_revision` (revisão da chave quando foi ignorado), `repeat_count`, `received_at`,
`last_seen_at` e, depois de resolvido, `resolved_at`, `resolved_by` e `release_revision`.

## Relatório de falhas por cliente

`GET /v1/reports/failures?since=<ms>[&until=<ms>][&user_id=42][&kinds=expired,ignored][&include_payload=true][&tz_offset_minutes=-180][&format=csv]`

Agrupa por `user_id` o que falhou no período, para um processo externo avisar cada cliente
(exemplo com n8n em [integracao-n8n.md](integracao-n8n.md)). `kinds`: `expired` (padrão),
`ignored` (padrão; exceto os já liberados), `aborted`, `exported`.

Cada grupo traz `summary_text`, um texto pronto em português para colar no e-mail ao cliente
(D-33): horários no fuso `tz_offset_minutes` (padrão -180, Brasília), até 20 itens e "e mais N",
sem payload, URL nem detalhes internos. Com `format=csv`, uma linha por item.

```json
{"since": 1764500000000, "until": 1765100000000, "kinds": ["expired", "ignored"],
 "tz_offset_minutes": -180, "total": 3, "truncated": false,
 "users": [{"user_id": "42", "total": 2, "counts": {"expired": 1, "ignored": 1},
            "summary_text": "Entre 30/11/2026 08:00 e 07/12/2026 08:00 (UTC-03:00), 2 notificações tiveram problema: 1 não entregue, 1 atualização ignorada.\n\n- 06/12 14:32 · 42:123 (pedido.pago): não confirmado pelo seu endpoint após 31 tentativas (última resposta HTTP 500)\n- 05/12 09:10 · 42:124: atualização chegou depois de um estado final do pedido e foi ignorada",
            "items": [{"kind": "expired", "key": "42:123", "url": "https://...",
                       "attempts": 31, "last_status_code": 500, "detail": "HTTP 500",
                       "at": 1765000000000}, ...]}]}
```

## Auditoria

`GET /v1/audit?limit=50&cursor=&action=&actor=` lista as ações administrativas feitas pela API,
pelo painel ou pela linha de comando: `retry`, `replay`, `cancel`, `bulk_retry`, `bulk_abort`,
`export_with_secret`, `export_handoff`, `release_ignored`, `dismiss_ignored`,
`bulk_release_ignored`, `bulk_dismiss_ignored`, `destination_secret_create`,
`destination_secret_rotate`, `destination_secret_delete`, `secret_link_create`,
`secret_link_revoke`, `secret_link_open` (ator `link`, com o IP), `share_create`, `share_replace`, `share_revoke`,
`test_run`, `version_tie` (empate resolvido pelo serviço, ator `origem`, [D-46](decisoes.md)) e, da CLI (D-29), `maintenance`, `reencrypt_secrets` e `test_run`. Cada item traz `at`, `actor` (impressão digital do token, nunca o token, ou
`cli`), `target` (chave, id ou filtros em JSON), `count` e `note`. Aceita `format=csv`.

## Painel compartilhado por cliente ou destino

Um link único, sem token, para acompanhar as entregas ou incorporar num iframe do painel interno:
por `user_id` ([D-44](decisoes.md)) ou por destino ([D-84](decisoes.md)).

| Rota | Token | Efeito |
|---|---|---|
| `POST /v1/shares/{user_id}` | completo | Cria o link; se já existe, **substitui** (o anterior para na hora). Responde `201` com `url`, `path`, `token`, `created_at` e `replaced`. O token só aparece nesta resposta. |
| `GET /v1/shares` | qualquer | Links ativos, sem o token. `items`: `user_id`, `created_at`, `created_by`, `last_used_at`. `destinations`: o mesmo, com `id` e `pattern` no lugar de `user_id`. |
| `DELETE /v1/shares/{user_id}` | completo | Revoga (`204`); `404` se não há link. |
| `POST /v1/destination-shares` | completo | O link de um destino. Corpo: `{"pattern": "sistema.cliente.com.br"}`, com os mesmos padrões de [Destinos](#destinos-cabeçalhos-adicionais-e-pausa) e sem precisar cadastrar. Mesma resposta, com `id` e `pattern`. |
| `DELETE /v1/destination-shares/{id}` | completo | Revoga o link do destino. |
| `GET /share/{token}` | nenhum | Página do painel (HTML). `404` com link inválido, substituído ou revogado. |
| `GET /share/{token}/data` | nenhum | Os dados da página em JSON. |

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" https://mensageiro.exemplo.com/v1/shares/42
# {"user_id": "42", "url": "https://mensageiro.exemplo.com/share/shr_...", "replaced": false, ...}
```

```html
<iframe src="https://mensageiro.exemplo.com/share/shr_...?atualizar=60" style="width:100%;height:720px;border:0"></iframe>
```

O link do destino mostra os pedidos de **todos os clientes** para ele, com a chave de cada um. Se a
chave identifica o cliente, quem recebe o link vê isso. A query do padrão não aparece na página.

A página mostra, para aquele cliente ou destino (últimas 24 h): entregues, aguardando, em retentativa,
expirados, taxa de falha das tentativas, tempo até entregar (p95) e o pendente mais antigo; a
lista "precisam de atenção" (em retentativa ou expirados) e as 50 chaves mais recentes, com
situação, evento, tentativas, último retorno e o **host** do destino. Nunca mostra payload, URL
completa, cabeçalhos nem secrets, e não tem ações; no último retorno, URLs aparecem sem query
nem usuário/senha (`?***`). Atualiza sozinha a cada 60 s (`?atualizar=120` muda; mínimo 10) e
segue o tema do sistema (`?tema=escuro` ou `?tema=claro`). Os dados ficam em cache por até 5 min
por link (`MENSAGEIRO_SHARE_VIEW_CACHE_SECONDS`); revogar vale na hora. Cada IP faz até 120
requisições por minuto em `/share/*` (`MENSAGEIRO_SHARE_RATE_LIMIT_PER_MINUTE`), depois `429`
com `Retry-After` ([D-48](decisoes.md)).

No painel interno: filtre por `user_id`, ou por host ou URL de destino, e use **Compartilhar
painel…**, ou a aba **Links compartilhados** (gerar, gerar de novo, revogar).

- Quem pode incorporar: `MENSAGEIRO_SHARE_FRAME_ANCESTORS` (padrão `*`; ex.:
  `https://painel.cliente.com`; `'none'` proíbe iframe).
- O link usa `MENSAGEIRO_PUBLIC_URL` quando definido (atrás de proxy); senão, o endereço da
  requisição.
- O banco guarda só o SHA-256 do token; o log de acesso grava `/share/***`. A resposta tem
  `Referrer-Policy: no-referrer`, `Cache-Control: no-store` e `X-Robots-Tag: noindex`.

## Testes em produção

Destinos `test://` são resolvidos pelo worker **sem rede**, pelo mesmo caminho de uma entrega real
(reserva, tentativa, backoff, prazo, registro) ([D-45](decisoes.md)):

| URL | Resposta simulada |
|---|---|
| `test://ok` | `200` |
| `test://status/500` | o código do caminho (100 a 599) |
| `test://flaky/2` | `503` nas 2 primeiras tentativas, depois `200` |
| `test://timeout` | estoura o `timeout_seconds` da política (sem esperar de verdade) |
| `test://delay/2000` | espera 2.000 ms **de verdade** e responde `200` (até 60.000; acima do timeout, vira timeout) ([D-50](decisoes.md)) |

`POST /v1/test-run` (token completo, auditado como `test_run`) cria uma execução de cenários sob o
`user_id` de teste (`MENSAGEIRO_TEST_USER_ID`, padrão `teste-mensageiro`, ou
`{"user_id": "..."}` no corpo), com chaves `{user_id}:{cenário}-{AAAAMMDDTHHMMSS}`:

| Cenário | O que aparece no painel |
|---|---|
| `ok` | entregue na primeira tentativa |
| `instavel` | duas falhas (`HTTP 503`) e entregue na terceira, em ~10 s |
| `erro` | `HTTP 500` em toda tentativa; expira em ~1 min |
| `timeout` | timeout em toda tentativa; expira em ~1 min |
| `terminal` | entregue com estado final; um aviso atrasado vira ignorado |

Pela linha de comando: `mensageiro test-run [--user-id ...]`. Filtre por `user_id` no painel e
gere um link compartilhado do `user_id` de teste para ver a visão do cliente. O `user_id` de
teste tem retenção curta (`MENSAGEIRO_TEST_RETENTION_SECONDS`, 1 dia) e fica fora dos alertas
(`MENSAGEIRO_ALERTS_IGNORE_TEST_USER`) ([D-48](decisoes.md)). `MENSAGEIRO_TEST_DESTINATIONS=false`
desliga `test://` e a rota.

Canário: com `MENSAGEIRO_TEST_CANARY_INTERVAL=300`, a manutenção cria um `test://ok` a cada 5 min
na chave `{user_id de teste}:canario`; o alerta crítico `canary` acende se ele não for entregue em
`MENSAGEIRO_TEST_CANARY_MAX_SECONDS` (120 s).

### Smoke de ponta a ponta: `POST /v1/smoke`

Grava um `test://ok` sob o `user_id` de teste e espera a entrega ([D-52](decisoes.md)). Aceita
token global só de leitura de `MENSAGEIRO_API_READONLY_TOKENS`. Tokens de aplicação
`publisher` ou `reader` recebem 403. Corpo opcional: `{"timeout_seconds": 15}` (1 a 60) e `{"url": "https://..."}`
para uma entrega real (exige token global administrativo de `MENSAGEIRO_API_TOKENS`).
Qualquer `url` explícita no corpo exige administração, inclusive `test://ok`.

```json
200 {"ok": true, "status": "delivered", "attempts": 1, "accepted_ms": 1.3, "total_ms": 109.6,
     "key": "teste-mensageiro:smoke-20261205T173835-ed426d", "version": "1.0.0", "url": "test://ok"}
503 {"ok": false, "failed": "worker", "message": "nenhuma tentativa no prazo: worker parado ou atrasado", ...}
```

`failed` diz o passo: `database` (não gravou), `worker` (nenhuma tentativa no prazo) ou
`destination` (tentou e o destino não confirmou).

### Roteiro de adequação: `mensageiro adequacy`

Roda as sequências A a L da [issue #15](https://github.com/nailtongomes/mensageiro/issues/15)
contra uma URL e sai com `0` ou `1` ([D-50](decisoes.md)):

```bash
docker run --rm ghcr.io/nailtongomes/mensageiro:1.18.1 adequacy --url https://mensageiro.exemplo.com --token "$TOKEN" --ingest-token "$INGEST"
```

Opções: `--check-bad-token` (testa também o token de ingestão errado, que conta para o
banimento do seu IP), `--json`, `--strict` (avisos de configuração também falham) e `--wait 30`.

## Informações do servidor: `GET /v1/info`

Versão, `demo`, banco, `sqlite_version`, `version_tie`, `ordered_delivery`, `success_status_codes`, `user_agent`,
`timeout_seconds`, limites, `spool_enabled`, `test_destinations`, `test_user_id`,
`block_private_destinations`, `allowed_hosts_restricted` ([D-57](decisoes.md)), `ingest_enabled`
e a configuração do banimento. Não traz segredos. Aceita qualquer token.

## Link de análise: `GET /v1/analysis-link`

Link público, diário e anonimizado com dados de produção para diagnóstico por uma IA ou pelo
`scripts/backtest.py` ([D-74](decisoes.md)). Desligado por padrão: `MENSAGEIRO_ANALYSIS_LINK=true`.

| Rota | Quem | O que faz |
|---|---|---|
| `GET /v1/analysis-link` | token de administração | `url` e `path` de hoje, `expires_at` (meia-noite UTC), `rotations_today`, `accesses_today` (IP, primeiro acesso, rota) e `max_ips`. Desligado: `{"enabled": false, "how_to_enable": ...}` |
| `POST /v1/analysis-link/rotate` | token de administração | Troca o link de hoje: o anterior para na hora (auditado). `409` se desligado |
| `GET /analysis/{token}?dias=7` | sem token | Texto em Markdown que explica os dados, com os endereços abaixo, os destaques e perguntas sugeridas |
| `GET /analysis/{token}/resumo.json?dias=7` | sem token | Agregados: configuração, situação agora, por dia, por hora (48 h), carga, destinos, clientes |
| `GET /analysis/{token}/eventos.json?tipo=tentativas&dias=7` | sem token | Eventos em páginas (`limite` até 5000, `cursor`); `proximo` traz o endereço da página seguinte. `tipo`: `tentativas`, `revisoes` ou `chaves` |

`dias` vai de 1 a 15. O token é `anl_` + 32 caracteres, um HMAC do dia (UTC) e do número de
trocas, com uma chave derivada da primeira chave de criptografia: muda à meia-noite UTC, ao
trocar e ao trocar a chave de criptografia. Token errado ou vencido: `404`. As rotas públicas têm o
limite por IP de `SHARE_RATE_LIMIT_PER_MINUTE` e os cabeçalhos do painel compartilhado
(`no-store`, `no-referrer`, `noindex`); o token não aparece no log de acesso.

Fica de fora: payload, secret, chave, URL, labels, nome de evento, `user_id`, texto de erro e
corpo de resposta. Destinos, clientes e chaves viram apelidos estáveis (`destino-…`, `cliente-…`,
`chave-…`, HMAC com a mesma chave); o erro vira a classe (`error_class`). O `user_id` de teste
fica fora dos agregados e marcado nos eventos.

Cada acesso vai para o log; o primeiro de cada IP no dia vai também para a auditoria
(`analysis_link_view`). Mais de `ANALYSIS_LINK_MAX_IPS` IPs no dia levanta o alerta
`analysis_link_misuse`. O resumo fica em cache por `ANALYSIS_CACHE_SECONDS` (600 s).

Na linha de comando: `mensageiro analysis-link` mostra o link de hoje (com `PUBLIC_URL`, o
endereço completo) e `mensageiro analysis-link --rotate` troca.

## Ingestão de filas legadas: `POST /v1/ingest/{token}`

Para filas que não mandam `Authorization` e só apagam o item com 2xx, como o
`TempData(webhook-request)` + `api_watchdog` do FlaskHub ([D-49](decisoes.md)). O token vem de
`MENSAGEIRO_INGEST_TOKENS` (16+ caracteres, diferente dos tokens da API). Ele só cria e atualiza
webhooks, e no log de acesso aparece como `/v1/ingest/***`.

O corpo é igual ao do lote: `{"items": [{"key": "42:123", ...corpo do PUT...}]}`.

| Item | `outcome` | Conta como resolvido |
|---|---|---|
| aplicado / repetição | `applied` / `unchanged` | sim |
| aceito pelo spool (banco fora) | `queued` | sim |
| versão menor | `stale` | sim |
| chave fechada (terminal) | `ignored` | sim |
| inválido (formato, URL, tamanho...) | `invalid`, com `ignored_id` e `message` | sim: registrado em `/v1/ignored?reason=invalid` |
| banco fora sem spool, erro inesperado | `temporary` | não |

A resposta é `200` com `{"total", "resolved", "counts", "results"}` quando tudo foi resolvido, e
`503` com `Retry-After: 30` (mesmo corpo) se algum item for `temporary`. Repetir a chamada inteira
é seguro. Um corpo que não é `{"items": [...]}` também responde `200` (`invalid_body: true`) e
fica registrado. Token errado: `401`, que conta para o banimento.

O item inválido **não pode ser liberado** (`400`): corrija na origem e envie de novo, ou
descarte depois de revisar. O alerta `ingest_invalid` acende enquanto houver inválidos das
últimas 24 h aguardando revisão (o `user_id` de teste fica de fora).

## Banimento de IP

Quem erra o token fica **em observação** desde a primeira tentativa: alerta `auth_failures` e
lista na aba Bloqueios. O banimento automático só vem com 50 tentativas erradas em 24 horas
(`MENSAGEIRO_AUTH_BAN_MAX_FAILURES`, `MENSAGEIRO_AUTH_BAN_WINDOW_SECONDS`; `0` desliga só o
automático) e vale **até alguém remover** ([D-51, D-58 e D-68](decisoes.md)). Antes disso dá para corrigir o token
na origem, dispensar ou banir à mão. O IP banido recebe `403` com `{"error": "ip_banned"}` em
tudo, menos `/health` e `/ready`. Contam o token errado em qualquer rota e o token de ingestão
errado; a falta de token não conta.

| Rota | Efeito |
|---|---|
| `GET /v1/bans` | `items`: IPs banidos (`ip`, `banned_at`, `failures`, `last_route`, `user_agent`, `reason`). `watching`: IPs em observação (`ip`, `failures`, `ban_at`, `exempt`, `first_at`, `last_at`, `last_route`, `user_agent`). Mais `enabled`, `max_failures` e `window_seconds`. |
| `POST /v1/bans/{ip}` | bane agora (token completo, auditado como `ip_banned`). `400` para IP inválido ou isento. |
| `DELETE /v1/bans/{ip}` | remove o banimento ou tira da observação (token completo, auditado como `ip_unbanned` quando havia banimento). `404` se não estava em nenhum dos dois. |

Pela linha de comando, no servidor (útil se o seu próprio IP foi banido):
`mensageiro bans` e `mensageiro unban <ip>`. Loopback e redes privadas nunca são banidos
(`MENSAGEIRO_AUTH_BAN_ALLOWLIST`); aparecem em observação, sem limite. Atrás do Cloudflare
Tunnel, defina `MENSAGEIRO_CLIENT_IP_HEADER=CF-Connecting-IP`. O cabeçalho só vale quando a
conexão vem de loopback ou rede privada (o proxy); de IP público, vale o IP da conexão.

## Secrets

| Rota | Efeito |
|---|---|
| `GET /v1/webhooks/{key}/secret` | Secret atual (e o anterior, enquanto válido). `Cache-Control: no-store`. |
| `POST /v1/webhooks/{key}/secret/rotate` | Corpo opcional `{"secret": "whsec_...", "grace_seconds": 86400}`. Durante a carência, cada envio leva **duas** assinaturas (nova e antiga), para o receptor trocar sem perder mensagens. |

Secrets são cifrados em repouso (Fernet, chave em `MENSAGEIRO_ENCRYPTION_KEYS`) e nunca
aparecem em listagens nem em logs. Sobrescrever o payload preserva o secret.

Um `PUT` com o mesmo conteúdo e outro `secret` não troca o secret: a resposta traz o aviso em
`warnings`. Use a rota de rotação.

### Secret por destino

Um secret único para o cliente validar todos os webhooks que recebe ([D-85](decisoes.md)). No
painel: aba **Destinos**, coluna **assinatura**. Pela API, com token completo:

| Rota | Efeito |
|---|---|
| `POST /v1/destinations/{id}/secret` | Gera ou troca. Corpo opcional `{"secret": "whsec_...", "grace_seconds": 86400}`; na troca, o anterior assina junto pela carência |
| `GET /v1/destinations/{id}/secret` | `secret` (`null` se não há), `since`, `previous` e `link` (`created_at`, `expires_at`, `used_at`) |
| `DELETE /v1/destinations/{id}/secret` | Desativa: os próximos envios saem só com a assinatura da chave |
| `POST /v1/destinations/{id}/secret/link` | Link que mostra o secret **uma vez**, com instruções. Corpo opcional `{"hours": 72}` (1 a 168). Responde `url` e `expires_at`; substitui o anterior |
| `DELETE /v1/destinations/{id}/secret/link` | Revoga o link |
| `POST /v1/destinations/{id}/secret/check` | Confere um envio: `{"headers": "...", "body": "...", "computed": null}`. Responde `ok` e `notes` (`code` e `message`). Nada é gravado |

- Vale para todos os envios que o padrão alcança, inclusive os pendentes. A assinatura da chave
  continua indo junto: `webhook-signature` passa a ter mais de uma, separadas por espaço, e o
  receptor aceita se **qualquer uma** conferir. As bibliotecas Standard Webhooks já fazem isso.
- `headers` aceita linhas `nome: valor`, JSON ou um comando curl. `computed` é a assinatura que o
  código do cliente calculou: a resposta diz qual foi o erro de conta.
- As instruções para o cliente, com exemplos em Python, Node.js e PHP, são públicas e não têm
  segredos: `/assinatura` (página) e `/assinatura.md`.
- O link funciona no endereço de `MENSAGEIRO_PUBLIC_URL`. O proxy precisa liberar `/assinatura`,
  `/assinatura.md`, `/assinatura/abrir` e `/assinatura/conferir`.

## Entrega

- Método `POST`, corpo = `payload` em JSON compacto (ordem das chaves preservada).
- Sucesso **somente** com os códigos de `success_status_codes` (padrão: qualquer `2xx`,
  [D-88](decisoes.md)). Qualquer outro código, timeout ou erro de rede mantém a revisão pendente. Redirecionamentos não são
  seguidos: o erro da tentativa diz para onde ia (`HTTP 301: redirecionamento não seguido
  (D-07) para https://...`), e o painel mostra isso no detalhe ([D-40](decisoes.md)).
- `User-Agent`: `mensageiro/<versão>` por padrão. `MENSAGEIRO_USER_AGENT=Nome` vira
  `Nome/<versão>`; com `/` (ex.: `Worker-Pet-N3/v1.0`) vai exatamente como configurado
  ([D-38](decisoes.md)).
- Campos protegidos (`sensitive_paths`) vão com o valor real.
- Se o destino fechou uma conexão ociosa no instante em que ela seria reaproveitada, o envio é
  repetido na hora em conexão nova, na mesma tentativa e com o mesmo `webhook-id`
  ([D-88](decisoes.md)).
- Cabeçalhos:

| Cabeçalho | Valor |
|---|---|
| `webhook-id` | Estável entre tentativas da mesma revisão; novo a cada revisão e a cada replay |
| `webhook-timestamp` | Segundos Unix, renovado a cada tentativa |
| `webhook-signature` | `v1,<base64 HMAC-SHA256>` de `"{id}.{timestamp}.{corpo}"`, renovada a cada tentativa. Uma por secret válido, separadas por espaço |
| `x-mensageiro-key` | A chave |
| `x-mensageiro-revision` | Revisão enviada |
| `x-mensageiro-source-version` | `source_version` da revisão, se houver |
| `x-mensageiro-attempt` | Número da tentativa desta revisão |
| `x-mensageiro-event` | `event`, se houver |
| `x-mensageiro-replay-of-revision` | Presente em replays |
| até 3 à sua escolha | Os cadastrados para o [destino](#destinos-cabeçalhos-adicionais-e-pausa) |

### O que o receptor deve fazer

1. Verificar a assinatura com qualquer biblioteca Standard Webhooks, ou com os exemplos de
   `/assinatura`.
2. Deduplicar por `webhook-id` (retentativas repetem o mesmo id).
3. Ignorar `x-mensageiro-source-version` menor que a já aplicada. Com a entrega ordenada
   ([D-47](decisoes.md)), a revisão nova só sai depois que a tentativa da anterior termina; mas,
   se o worker cair no meio de um envio, a anterior pode ser repetida depois. O serviço descarta
   versões intermediárias ainda não enviadas.
4. Guardar o webhook, responder `2xx` dentro do prazo (`TIMEOUT_SECONDS`, 10 s) e só então
   processar. Responder antes de guardar arrisca perder o webhook, porque o confirmado não é
   reenviado. Processar antes de responder arrisca passar do prazo e receber de novo.

Exemplo: [`examples/receiver_flask.py`](../examples/receiver_flask.py).

## Observabilidade

Ver [observabilidade.md](observabilidade.md): `GET /v1/stats/summary`, `GET /v1/stats/groups`,
`GET /v1/alerts`, `GET /v1/spool`, `GET /metrics`, `GET /health` e `GET /ready`.
`/v1/stats/summary` e `/v1/alerts` podem estar até `STATS_CACHE_SECONDS` (5 s) atrasados.

## Retenção

Por quanto tempo o detalhe (payload, tentativas, histórico) continua disponível na API e no
painel depois do desfecho: entregues 7 dias, expirados/cancelados/abortados/exportados 15 dias,
ignorados 15 dias da última repetição, auditoria 90 dias. Tudo configurável; ver
[operacao.md](operacao.md#retenção-auto-prune-e-janela-de-deduplicação).

## Análise para humanos e agentes (1.8.0)

O documento do link diário aponta para `/painel` (HTML), `/compacto.md` (texto para copiar) e
`/schema.json` (dicionário versionado). Todas essas rotas usam o token diário, expiração,
limite por IP e cabeçalhos de privacidade do link original. O botão de copiar inclui a URL de
leitura e informa sua validade. O painel funciona sem dependências externas.

O resumo ganha `schema_version=1`, `cobertura`, `metodologia`, `totais`, `comparacao` e `achados`.
Percentis ganham `amostras`; destinos ganham `denominadores`, `primeiras_tentativas` e
`primeiras_com_sucesso`. A comparação usa a janela imediatamente anterior, com duração igual.
Variação percentual com base zero é null. A cobertura histórica é desconhecida, pois retenção e
compactação removem dados. As latências incluem somente amostras com cadastro e entrega
observáveis. Achados são sugestões de investigação com evidências, sem alterar a entrega.

Eventos aceitam `corte` (epoch ms, limite superior exclusivo), `destino`, `cliente` e `chave`
(apelidos HMAC recebidos no resumo/eventos) e `classe` (somente `tipo=tentativas`). A primeira
página fixa o corte e `proximo` preserva corte e filtros. `gerado_em` continua indicando a
consulta atual. Retenção e atualizações concorrentes podem alterar dados entre páginas.

`GET /agents.md` oferece um guia público sem dados de produção. `/v1/info` anuncia esse guia,
OpenAPI, versão do contrato de análise e caminho da validação.

`POST /v1/webhooks/{key}/validate` aceita publisher da aplicação ou token global administrativo e recebe o mesmo corpo do PUT. Usa as
mesmas validações de formato e configuração e retorna `valid`, `key`, `delivery` e `warnings`.
Não confirma DNS, disponibilidade do receptor ou conflitos com o estado atual da chave.
Erros tratados por ServiceError, HTTP e validação ganham `retryable` e `next_action`.
`retryable` orienta a repetição da chamada à API, independentemente da política de entrega.

## Aplicações e tokens

O servidor obtém a aplicação pela credencial. A identidade do pedido combina aplicação e
`key`. A identidade do cliente combina aplicação e `user_id`. IP, domínio e User-Agent não
definem a aplicação. O corpo de PUT, lote e ingestão permanece igual, assim como as assinaturas
e os cabeçalhos enviados aos destinos.

| Operação | Acesso |
|---|---|
| `GET /v1/sources` | Administrador e leitor global. Só o administrador vê metadados dos tokens |
| `POST /v1/sources` com `{"slug":"loja","name":"Loja"}` | Administrador |
| `PATCH /v1/sources/{id}?enabled=false` ou `true` | Administrador. A aplicação 1 permanece ativa |
| `POST /v1/sources/{id}/tokens` com `{"name":"produção","role":"publisher"}` | Administrador. `expires_at` opcional em ms desde a época Unix |
| `DELETE /v1/sources/{id}/tokens/{token_id}` | Administrador. Revogação definitiva |
| `GET /v1/reports/efficiency` | Consulta da aplicação nas últimas 24 h. Pendentes são a posição atual |

Apenas a criação retorna o token. O banco guarda o hash SHA-256 de um valor aleatório de
256 bits, nome, papel, validade, revogação e amostra de uso com horário, IP e User-Agent.
Pode haver vários tokens ativos. Desativar uma aplicação bloqueia suas credenciais e mantém
as entregas aceitas e os links compartilhados. Revogue os links separadamente se necessário.

- `publisher` aceita PUT, lote, validação e as consultas do leitor da aplicação.
  Não cria, lista ou revoga links (`POST /v1/shares/{user_id}`, `GET /v1/shares`,
  `DELETE /v1/shares/{user_id}` e `/v1/destination-shares`), não executa `POST /v1/smoke` e não lê
  `GET /v1/webhooks/{key}/secret`. Essas operações retornam 403 e exigem token global
  administrativo de `MENSAGEIRO_API_TOKENS`. Também não administra aplicações ou tokens.
  O smoke padrão sem URL aceita também token global só de leitura, conforme a seção de smoke.

- `reader` consulta pedidos, ignorados, grupos, resumo, falhas, eficiência, info e whoami.
  As duas credenciais são para a API. O painel administrativo exige acesso global.
- `ingest` só funciona em `POST /v1/ingest/{token}`. Oculte a URL nos logs.
- Tokens globais continuam nas variáveis de ambiente. O painel usa `X-Mensageiro-Source-Id`
  para selecionar a aplicação em consultas e ações administrativas. A publicação com token
  global permanece na aplicação 1. Tokens de aplicação não aceitam esse seletor na API Bearer.

Em `GET /v1/whoami`, `can_write` significa permissão administrativa global, preservada
para compatibilidade com o painel. Um `publisher` retorna `can_write: false` e
`can_publish: true`, podendo publicar normalmente. Confira `role`, `source_id` e
`source` para identificar o escopo. `global_access` indica acesso global.

O painel mostra novas chaves retidas, tentativas, falhas, entregas, entregas recuperadas
(sucesso após a primeira tentativa) e tentativas extras (número da tentativa maior que um).
As contagens dependem da retenção. A análise anônima usa a janela selecionada, exclui o usuário
de testes e omite a saúde global quando existe mais de uma aplicação. O campo
`agora.inclui_saude_global` indica se os alertas globais estão disponíveis.

## Prevenção e diagnóstico de entregas

| Rota | Acesso e finalidade |
|---|---|
| `GET /v1/reports/diagnosis` | Leitor ou publicador da aplicação, ou token global na aplicação selecionada |
| `GET /v1/reports/health` | Leitor global ou administrador. Mapa de diagnósticos por ID de aplicação |
| `GET /v1/reports/usage` | Administrador. Consumo de todas as aplicações |
| `PUT /v1/sources/{id}/monitor?max_silence_minutes=60` | Administrador. Ativa o aviso de silêncio. Use 0 para desligar |
| `GET /analysis/{token}/diagnostico.json` e `diagnostico.md` | Mesmo acesso temporário, rotação e limite por IP do resumo anônimo |

A versão 1 do diagnóstico informa o instante em milissegundos UTC, a tendência, as amostras
e os achados. Cada achado apresenta código estável, gravidade, medida, unidade, valor anterior
quando aplicável, hipótese e ação recomendada. Não contém identificadores de cliente, URL,
credencial, payload ou mensagens do receptor. Mede a entrega da aplicação. Para verificar
a infraestrutura use também `/ready` e `/v1/alerts` com acesso apropriado.

- A janela atual de 15 min é comparada à hora imediatamente anterior. Cada metade de 7,5 min
  precisa de 10 tentativas e a hora anterior de 20. Ambas as metades devem confirmar a mudança.
  Sem amostra suficiente o campo `trend` fica `unknown`, salvo crescimento observado da fila.
- Aumento de p95 da duração da tentativa HTTP em pelo menos 3 vezes e 250 ms, falhas em pelo
  menos 1,5 vez e 5 pontos percentuais ou tentativas por entrega em 1,5 vez e 0,5 adicional.
  Queda de vazão exige pelo menos 20 entregas anteriores, redução de 50% e fila vencida.
- Até 20 mil tentativas mais recentes por aplicação em cada uma das três faixas. Se atingir o
  limite, `sample_limit_reached` indica contagens potencialmente parciais e desliga o sinal
  de queda de vazão. As taxas usam frações de 0 a 1. A retenção pode reduzir o histórico.
- Com menos de 20 tentativas recentes o estado é `insufficient_data`, salvo evidência de problema.
  Os demais estados são `healthy`, `warning` e `critical`. Os limites configurados de fila,
  atraso e falhas continuam valendo. O crescimento exige três leituras crescentes com pelo menos
  um minuto entre elas e dez pedidos vencidos. A série é local ao processo e reinicia após
  cinco minutos sem amostra. Cache do diagnóstico de até 30 s quando o cache está ativo.
- Consumo estima bytes UTF-8 da coluna de payload retida, sem dados cifrados em coluna separada,
  índices ou espaço livre. A variação mede revisões retidas nas últimas 24 h menos as das 24 h
  anteriores. Repetições idempotentes não geram novas revisões. A participação nas tentativas
  cobre as últimas 24 h e a participação na fila usa as pendências atuais.


## Capacidades e recusas de permissão (1.11)

`GET /v1/whoami` acrescenta `capabilities`, um objeto de booleanos com `publish`, `read`,
`manage_shares`, `read_secrets`, `run_smoke`, `run_smoke_with_url` e `manage_applications`.
`can_write`, `can_publish`, `global_access`, papel e aplicação continuam disponíveis.
As capacidades descrevem autorização; não garantem disponibilidade, configuração ou sucesso.
O smoke e a publicação com token global permanecem na aplicação padrão. Ao selecionar outra
aplicação, as capacidades correspondentes ficam falsas. Shares e secrets podem usar o seletor.

Recusas de autorização acrescentam `required_permission` e uma orientação em `next_action`.
Valores de permissão são `publisher`, `application_publisher`, `application_scope`,
`global_access`, `global_admin` e `default_application`. O status 403, `error: forbidden`, `message` e `detail`
continuam presentes. `application_scope` orienta retirar o seletor de um token de aplicação.
As capacidades e as recusas não revelam credenciais e não concedem novas permissões.
