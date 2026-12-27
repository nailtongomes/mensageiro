# Observabilidade

Tudo o que o painel mostra vem dos mesmos endpoints JSON, para você poder montar painéis
externos (Grafana, Metabase, Uptime Kuma, planilhas) sem depender do `/dashboard`.

## Painel (`/dashboard`)

- Selo de saúde (saudável, atenção ou crítico) e workers ativos.
- Indicadores: pendentes, vencidas aguardando worker, em trânsito, em retentativa, perto de
  expirar, idade da pendente mais antiga, entregues e expiradas na janela, taxa de falha,
  atraso p95 até a entrega, latência HTTP p95 e tamanho do banco.
- Alertas ativos, com o horário de início.
- Agrupamento por situação, usuário (`user_id`), destino, último código HTTP, evento, status ou
  qualquer label, ordenável e com a opção "só com problemas". Os grupos respeitam os filtros da
  lista; clicar num grupo filtra a lista.
- Aba **Webhooks**: lista paginada (25 por página, com total) e filtros por período, status,
  situação, `user_id`, prefixo de URL, chave, evento, host, código HTTP, label e flag terminal. Para o
  filtro atual: baixar CSV, relatório de falhas dos últimos 7 dias em CSV, tentar pendentes
  agora, reenviar expirados, abortar pendentes (conta antes e pede uma nota), exportar NDJSON e exportar assumindo o
  envio.
- Detalhe por chave: payload (campos protegidos aparecem como `***`, D-36), tentativas (código, erro, trecho da resposta), revisões (com a
  marca de terminal) e botões de tentar agora, reativar (expirado/cancelado), replay e cancelar.
- Aba **Ignorados**: pedidos não aplicados, com motivo, detalhe e repetições; liberar (falso
  positivo) ou descartar um a um ou todos os do filtro (conta antes e pede uma nota); CSV.
- Aba **Destinos** (token completo): cabeçalhos adicionais por destino, teste de envio, pausar e
  retomar, um a um ou os selecionados juntos ([D-82](decisoes.md), [D-84](decisoes.md)). Na aba
  Webhooks, com host ou URL no filtro, **Pausar destino…** faz o mesmo sem cadastrar antes.
- Aba **Bloqueios**: IPs banidos por token inválido, com tentativas, última rota e user agent;
  remover o banimento ([D-51](decisoes.md)). Os itens inválidos da rota de ingestão aparecem em
  **Ignorados** com o motivo "inválido (rota de ingestão)".
- Selo **DEMO** quando o serviço roda com `mensageiro demo` (dados fictícios).
- Aba **Auditoria**: quem fez cada ação administrativa (token ou `cli`), quando, sobre o quê e
  com qual nota; CSV.
- **Links com filtros:** aba, filtros e agrupamento ficam no fragmento da URL
  (`/dashboard#tab=webhooks&user=42&situation=retrying&gby=host`). Salve ou compartilhe o
  endereço; o fragmento não vai ao servidor e o token nunca entra na URL.
- **Somente leitura:** com um token de `MENSAGEIRO_API_READONLY_TOKENS`, o painel mostra o selo
  "somente leitura" e esconde as ações; consulta e CSV continuam.

Prints atualizados automaticamente: [GitHub Pages do projeto](https://nailtongomes.github.io/mensageiro/).

O token fica no `localStorage` do navegador. O painel atualiza a cada 10 s.

## Endpoints

### `GET /v1/stats/summary?window=3600`

Além do abaixo, traz `ignored` (`awaiting_review`, `in_window`, `spool_last_24h`, `by_reason`) e
`retention_seconds` (retenções configuradas).

```json
{
  "by_status": {"pending": 12, "delivered": 9031, "expired": 0, "cancelled": 3},
  "pending": {"total": 12, "due": 0, "in_flight": 2, "retrying": 4, "scheduled": 10,
              "expiring_soon": 0, "oldest_age_seconds": 5400.2,
              "oldest_due_lag_seconds": null, "max_attempts": 6},
  "window": {"delivered": 830, "expired": 0, "attempts": 851, "attempts_failed": 21,
             "failure_rate": 0.025, "attempt_duration_ms": {"p50": 41, "p95": 230, "p99": 900},
             "delivery_lag_seconds": {"p50": 0.2, "p95": 1.1, "p99": 62.0}},
  "workers": [{"id": "w_...", "mode": "serve", "alive": true, "heartbeat_age_seconds": 3.1}],
  "db_size_bytes": 7340032
}
```

### `GET /v1/stats/groups`

Parâmetros: `by` (`situation`, `user_id`, `host`, `status_code`, `error_class`,
`finish_reason`, `event`, `status` ou `label:<nome>`), `sort` (`pending`, `failing`, `expired`, `total`, `delivered`,
`oldest_pending_age`), `only_problems`, `limit`, e os mesmos filtros da listagem (`status`,
`situation`, `user_id`, `url_prefix`, `label`, `event`, `host`...).

Perguntas comuns:

| Pergunta | Chamada |
|---|---|
| Quais são as principais situações agora? | `/v1/stats/groups?by=situation&sort=total` |
| Quantos webhooks o usuário 42 tem para receber? | `/v1/webhooks?user_id=42&status=pending&include_total=true&limit=1` |
| Quais usuários têm mais pendências? | `/v1/stats/groups?by=user_id&status=pending&sort=pending` |
| Que códigos HTTP os destinos estão devolvendo? | `/v1/stats/groups?by=status_code&situation=retrying` |
| As falhas são do destino ou da rede (DNS, TLS, timeout)? | `/v1/stats/groups?by=error_class&situation=retrying` |
| Que tipo de evento não está sendo entregue? | `/v1/stats/groups?by=event&only_problems=true&sort=failing` |
| Quais clientes (destinos) estão com anomalia? | `/v1/stats/groups?by=host&only_problems=true&sort=failing` |
| Quem acumulou expirações? | `/v1/stats/groups?by=user_id&sort=expired` |
| O que falhou na última semana, por cliente? | `/v1/reports/failures?since=<ms>` (ver [api.md](api.md#relatório-de-falhas-por-cliente)) |

Cada grupo traz `total`, `pending`, `delivered`, `expired`, `cancelled`, `failing` (pendentes
com falha), `stuck` (pendentes há mais de `ALERT_STUCK_PENDING_SECONDS`), `max_attempts`,
`oldest_pending_age_seconds`, `sample_error`, `avg_delivery_lag_seconds` (média entre a revisão e
a entrega, das entregues; `null` sem entregas) e `problem`. Com `by=host`, vem também `recent`:
tentativas, falhas e último sucesso na janela de alerta.

`error_class` é a classe do último erro ([D-74](decisoes.md)): `http_429`, `http_410`, `http_3xx`,
`http_4xx`, `http_5xx`, `http_outro` (com resposta HTTP), `timeout`, `bloqueado` (D-57), `dns`,
`tls`, `conexao` ou `outro`; sem erro, `null`. A mesma classe aparece em cada tentativa do
detalhe (`attempt_log[].error_class`) e no relatório de falhas (coluna `error_class`, a última
do CSV).

`/v1/stats/summary` traz também `degraded_hosts`: os destinos em recuo agora (D-72), com
`failures`, `since` e `next_test_at`. Só o worker do mesmo processo sabe (modo `serve`); com o
worker separado, vem `null`.

Contagens por label refletem chaves dentro da retenção: depois de `RETENTION_DELIVERED_SECONDS`
(entregues) ou `RETENTION_FAILED_SECONDS` (demais) as labels de chaves finalizadas são removidas.
`user_id` é coluna própria e continua no registro mínimo até a janela de deduplicação.

### `GET /v1/alerts`

```json
{"status": "warning",
 "alerts": [{"id": "destination_failing:api.cliente.com", "severity": "warning",
             "title": "Destino falhando: api.cliente.com",
             "message": "7 webhooks pendentes com falha para api.cliente.com (até 5 tentativas). Último erro: HTTP 503",
             "value": 7, "threshold": 0, "labels": {"host": "api.cliente.com"},
             "since": 1764900000000}]}
```

`status` é `ok`, `warning` ou `critical`: um bom alvo para monitor de disponibilidade (ex.: Uptime
Kuma procurando `"status":"ok"`).

| Alerta | Severidade | Dispara quando | Ajuste |
|---|---|---|---|
| `worker_down` | crítico | Nenhum worker com heartbeat recente: nada está sendo entregue | `ALERT_WORKER_STALE_SECONDS` (90) |
| `delivery_lag` | aviso/crítico | Entrega vencida esperando worker há mais que o limite (falta capacidade ou worker travado) | `ALERT_DELIVERY_LAG_SECONDS` (300) |
| `backlog_due` | aviso | Muitas entregas vencidas ao mesmo tempo | `ALERT_BACKLOG_DUE` (1000) |
| `stuck_pending` | aviso | Pendentes há mais de 24h sem confirmação | `ALERT_STUCK_PENDING_SECONDS` |
| `expiring_soon` | aviso | Pendentes que expiram nas próximas 24h | `ALERT_EXPIRING_WITHIN_SECONDS` |
| `expired_recently` | crítico | Alguma expirou sem confirmação nas últimas 24h | — |
| `undecryptable` | crítico | Entregas encerradas (`expired:undecryptable`) nas últimas 24 h porque o secret não decifra com `MENSAGEIRO_ENCRYPTION_KEYS`: chave removida ou trocada. Restaure a chave e use `/retry` ([D-63](decisoes.md)) | — |
| `failure_rate` | aviso | Mais de 50% de falhas na janela (com mínimo de 20 tentativas) | `ALERT_FAILURE_RATE`, `ALERT_FAILURE_WINDOW_SECONDS` |
| `destination_failing:<host>` | aviso | Destino com pendentes que já falharam 3+ vezes. Se a resposta é 401 ou 403, o título diz que o destino recusou a credencial | `ALERT_DESTINATION_MIN_ATTEMPTS` |
| `destination_paused:<id>` | aviso | Destino pausado há mais de 24 h ([D-82](decisoes.md)) | `ALERT_DESTINATION_PAUSED_SECONDS` |
| `client_failing:<user_id>` | aviso | Cliente com 5+ entregas falhando há mais de 30 min; a mensagem aponta o relatório de falhas com o texto pronto ([D-48](decisoes.md)) | `ALERT_CLIENT_FAILING_MIN`, `ALERT_CLIENT_FAILING_SECONDS` |
| `canary` | crítico | O canário `test://ok` não foi entregue a tempo (só com `TEST_CANARY_INTERVAL`) | `TEST_CANARY_MAX_SECONDS` (120) |
| `auth_failures` | aviso | IP errou o token nas últimas 24 h e está em observação, ainda sem banimento; corrija o token na origem, dispense ou bana à mão na aba Bloqueios ([D-58](decisoes.md)). Em memória, por processo da API | `AUTH_BAN_WINDOW_SECONDS` |
| `ip_banned` | aviso | Há IP banido por token inválido; revise na aba Bloqueios ([D-51](decisoes.md)) | `AUTH_BAN_MAX_FAILURES`, `AUTH_BAN_WINDOW_SECONDS` |
| `ingest_invalid` | aviso | Itens inválidos na rota de ingestão nas últimas 24 h (a fila de origem não repete) ([D-49](decisoes.md)) | — |
| `db_size` | aviso | Banco acima de 5 GiB | `ALERT_DB_SIZE_BYTES` |
| `disk_low` | aviso/crítico | Menos de 10% livre no volume de `DATA_DIR` (crítico abaixo de 5%) ([D-55](decisoes.md)) | `ALERT_DISK_FREE_PERCENT` |
| `backup_failed` | aviso | A última tentativa de backup automático do SQLite falhou; nova tentativa em até 1 h ([D-54](decisoes.md)) | — |
| `maintenance_failed` | aviso | Um passo da manutenção (limpeza, backup, alertas...) está falhando; a mensagem diz qual ([D-86](decisoes.md)) | — |
| `backup_stale` | crítico | Sem backup automático bom há mais de 2 intervalos | `BACKUP_INTERVAL_SECONDS` |
| `config_warning` | aviso | Configuração que quebra algo em silêncio (token fraco, chave só no volume, `PUBLIC_URL` ou `CLIENT_IP_HEADER` faltando, backup desligado, destinos internos liberados, variável com nome errado); `labels.codes` lista os códigos ([D-55](decisoes.md)) | `CONFIG_WARNINGS_IGNORE` |
| `database_corrupt` | crítico | O SQLite acusou corrupção, numa consulta ou na conferência do backup; a mensagem traz o último backup bom e o comando `mensageiro restore` ([D-86](decisoes.md)) | — |
| `database_unavailable` | crítico | O banco principal não respondeu; pedidos novos vão para o spool | — |
| `spool_backlog` | aviso/crítico | Pedidos no spool local há mais de 60s (crítico com 600s) | `ALERT_SPOOL_AGE_SECONDS` |
| `spool_ignored` | aviso | Pedidos aceitos pelo spool (202) que viraram ignorados na consolidação nas últimas 24h (versão antiga ou obsoletos); revise em `GET /v1/ignored` | — |
| `spool_rejected` | aviso | Rede de segurança: entrada do spool recusada por outro motivo (registro local do contêiner, `GET /v1/spool`) | — |

O `user_id` de teste (`TEST_USER_ID`, D-45) fica fora de `expiring_soon`, `expired_recently`,
`failure_rate`, `destination_failing` e `client_failing` (`ALERTS_IGNORE_TEST_USER`, [D-48](decisoes.md)).

O worker grava o início de cada alerta (`since`) e, se configurado, notifica por webhook (ver
[operacao.md](operacao.md#alertas-no-celular)). Um alerta que some só é dado como resolvido depois
de `ALERT_RESOLVE_SECONDS` (5 min) sem aparecer, e a piora só notifica acima da gravidade já
avisada ([D-66](decisoes.md)).

Os alertas do spool, de disco, de backup e de configuração valem para o container que
responde (no compose do PostgreSQL, as réplicas da API e o worker compartilham o volume
`api-data`, e cada processo tem o seu arquivo de spool). O aviso `client_ip_header`
depende das requisições que aquele processo recebeu. Com o banco fora, `/v1/alerts` continua respondendo com `database_unavailable` e os
alertas do spool, e a manutenção notifica `ALERT_WEBHOOK_URL` depois de 60 s fora (a partir da
1.2.1).

### `GET /v1/spool`

```json
{"enabled": true, "pending": 0, "oldest_age_seconds": null, "rejected_last_24h": 1,
 "files": 1, "size_bytes": 32768, "process_pending": 0,
 "rejected": [{"key": "order:1", "received_at": 1764900000000,
               "rejected_at": 1764900005000,
               "reason": "conflict: source_version menor que a atual"}]}
```

`/v1/stats/summary` inclui o mesmo resumo em `spool`.

### `GET /metrics` (Prometheus)

Exige token, a menos que `METRICS_PUBLIC=true`. Os gauges são lidos do banco a cada coleta, com
cache de 5 s, e valem para o serviço inteiro. Os contadores são do processo e zeram quando ele
recicla ([D-71](decisoes.md)): use `increase()`/`rate()`, e para a reciclagem prefira o log
(`reciclando o processo ...`, `reciclagem adiada (...)`). A rodada de manutenção, o `/metrics`
e o `/v1/alerts` usam o mesmo instantâneo dos alertas por `STATS_CACHE_SECONDS`; somado ao cache
do `/metrics`, o gauge de alertas pode ter até ~10 s.

| Métrica | Tipo |
|---|---|
| `mensageiro_webhooks{status}` | gauge |
| `mensageiro_pending_due`, `_in_flight`, `_retrying`, `_expiring_soon` | gauge |
| `mensageiro_pending_oldest_age_seconds`, `mensageiro_pending_oldest_due_lag_seconds` | gauge |
| `mensageiro_workers_alive`, `mensageiro_db_size_bytes` | gauge |
| `mensageiro_alerts_firing{severity}` | gauge |
| `mensageiro_puts_total{result}` (`created`, `changed`, `unchanged`, `spooled`, `conflict`, `unavailable`, `ignored_terminal`...; um por item, também no lote) | counter |
| `mensageiro_delivery_attempts_total{outcome}` (`delivered`, `failed`, `expired`, `superseded`) | counter |
| `mensageiro_delivery_duration_seconds` | histogram |
| `mensageiro_http_requests_total{method,route,status}`, `mensageiro_http_request_duration_seconds{route}` | counter, histogram |
| `mensageiro_maintenance_items_total{kind}` | counter |
| `mensageiro_db_up` | gauge (0 quando o banco não responde à coleta) |
| `mensageiro_db_errors_total{operation}` (`put`, `claim`, `record_attempts`, `spool_consolidate`, ...) | counter |
| `mensageiro_spool_pending`, `mensageiro_spool_oldest_age_seconds`, `mensageiro_spool_rejected_24h` | gauge |
| `mensageiro_spool_consolidated_total{result}` (`applied`, `unchanged`, `stale`, `rejected`) | counter |
| `mensageiro_ignored_awaiting_review{reason}` (`terminal`, `spool_conflict`, `spool_stale`) | gauge |
| `mensageiro_admin_actions_total{action}`, `mensageiro_admin_items_total{action}` (ações auditadas e itens afetados) | counter |
| `mensageiro_ingest_batch_size` (PUTs por transação no commit em grupo, D-35) | histogram |
| `mensageiro_ingest_queue` (PUTs esperando o escritor da ingestão neste processo) | gauge |
| `mensageiro_disk_free_bytes`, `mensageiro_disk_free_ratio` (volume de `DATA_DIR`) | gauge |
| `mensageiro_backup_last_success_timestamp_seconds` (SQLite, backup automático) | gauge |
| `mensageiro_auth_failures_total{result}` (`invalid`: token errado; `banned`: IP banido; `blocked`: requisição recusada de IP banido) | counter |
| `mensageiro_worker_running`, `mensageiro_worker_crashes_total` (worker do `serve` supervisionado, [D-67](decisoes.md)) | gauge, counter |
| `mensageiro_http_body_timeouts_total` (corpo que não chegou a tempo, `408`) | counter |
| `mensageiro_process_rss_bytes` (memória do processo que respondeu, lida na coleta) | gauge |
| `mensageiro_recycles_total{reason}` (`requests`, `deliveries`, `rss`; [D-71](decisoes.md)) | counter |
| `mensageiro_degraded_hosts` (destinos degradados agora no worker deste processo: um envio por vez, com recuo; [D-72](decisoes.md)) | gauge |

Exemplo de regra: avisar quando há ignorados esperando revisão há mais de um dia
(`max_over_time(sum(mensageiro_ignored_awaiting_review)[1d:]) > 0 and
sum(mensageiro_ignored_awaiting_review) > 0`), ou quando alguém abortou ou transferiu envios
(`increase(mensageiro_admin_items_total{action=~"bulk_abort|export_handoff"}[1h]) > 0`).

### Saúde

- `GET /health`: processo vivo (liveness), com a versão. Aberto até para IP banido. Responde
  no laço de eventos, sem esperar o pool de threads: leituras lentas não o atrasam.
- `POST /v1/smoke`: ponta a ponta (grava um `test://ok` e espera a entrega); `200` ou `503` com
  o passo que falhou ([D-52](decisoes.md)). Aceita token só de leitura: bom para o n8n e outros
  monitores.
- `GET /ready`: banco acessível e migrations aplicadas (readiness). Com o banco fora e o spool
  ativo, responde `200 {"status": "degraded"}` (o serviço continua aceitando pedidos); com
  migrations pendentes ou sem spool, `503`.
  O corpo traz `worker` (no `serve`: `state`, `crashes` e o último erro), `spool_pending` e
  `ingest_db_failure_at` (última vez que um PUT foi ao spool). Com o worker do `serve` fora (caiu
  e espera para subir de novo), responde `503` com `reason: worker_down` ([D-67](decisoes.md)).
  SQLite travado com spool ativo continua `ready`: os pedidos são aceitos.

## Capacidade do spool

Monitore também `mensageiro_spool_max_file_ratio` (fração por arquivo),
`mensageiro_spool_unreadable_files` e `mensageiro_spool_no_progress_seconds`.
Com leitura incompleta, um total de zero pendências não confirma fila vazia.
