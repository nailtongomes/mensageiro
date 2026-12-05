# Observabilidade

Tudo o que o painel mostra vem dos mesmos endpoints JSON, para você poder montar painéis
externos (Grafana, Metabase, Uptime Kuma, planilhas) sem depender do `/dashboard`.

## Painel (`/dashboard`)

- Selo de saúde (saudável, atenção ou crítico) e workers ativos.
- Indicadores: pendentes, vencidas aguardando worker, em trânsito, em retentativa, perto de
  expirar, idade da pendente mais antiga, entregues e expiradas na janela, taxa de falha,
  atraso p95 até a entrega, latência HTTP p95 e tamanho do banco.
- Alertas ativos, com o horário de início.
- Agrupamento por destino, evento, status ou qualquer label (ex.: `label:user_id`), ordenável
  por pendentes, falhas, expiradas ou idade, com a opção "só com problemas". Clicar num grupo
  filtra a lista.
- Lista filtrável e um detalhe por chave, com payload, tentativas (código, erro, trecho da
  resposta), revisões e botões de tentar agora, replay e cancelar.

O token fica no `localStorage` do navegador. O painel atualiza a cada 10 s.

## Endpoints

### `GET /v1/stats/summary?window=3600`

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

Parâmetros: `by` (`host`, `event`, `status` ou `label:<nome>`), `sort` (`pending`, `failing`,
`expired`, `total`, `delivered`, `oldest_pending_age`), `only_problems`, `limit`, e os mesmos
filtros da listagem (`status`, `label`, `event`, `host`...).

Perguntas comuns:

| Pergunta | Chamada |
|---|---|
| Quantos webhooks o usuário 42 tem para receber? | `/v1/stats/groups?by=label:user_id&status=pending&label=user_id:42` |
| Quais usuários têm mais pendências? | `/v1/stats/groups?by=label:user_id&status=pending&sort=pending` |
| Que tipo de evento não está sendo entregue? | `/v1/stats/groups?by=event&only_problems=true&sort=failing` |
| Quais clientes (destinos) estão com anomalia? | `/v1/stats/groups?by=host&only_problems=true&sort=failing` |
| Quem acumulou expirações? | `/v1/stats/groups?by=label:user_id&sort=expired` |

Cada grupo traz `total`, `pending`, `delivered`, `expired`, `cancelled`, `failing` (pendentes
com falha), `stuck` (pendentes há mais de `ALERT_STUCK_PENDING_SECONDS`), `max_attempts`,
`oldest_pending_age_seconds`, `sample_error` e `problem`. Com `by=host`, vem também `recent`:
tentativas, falhas e último sucesso na janela de alerta.

Contagens por label refletem chaves dentro da retenção: após `TERMINAL_RETENTION_SECONDS` as
labels de chaves finalizadas são removidas.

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
| `failure_rate` | aviso | Mais de 50% de falhas na janela (com mínimo de 20 tentativas) | `ALERT_FAILURE_RATE`, `ALERT_FAILURE_WINDOW_SECONDS` |
| `destination_failing:<host>` | aviso | Destino com pendentes que já falharam 3+ vezes | `ALERT_DESTINATION_MIN_ATTEMPTS` |
| `db_size` | aviso | Banco acima de 5 GiB | `ALERT_DB_SIZE_BYTES` |
| `database_unavailable` | crítico | O banco principal não respondeu; pedidos novos vão para o spool | — |
| `spool_backlog` | aviso/crítico | Pedidos no spool local há mais de 60s (crítico com 600s) | `ALERT_SPOOL_AGE_SECONDS` |
| `spool_rejected` | aviso | Pedidos do spool rejeitados na consolidação nas últimas 24h | — |

O worker grava o início de cada alerta (`since`) e, se configurado, notifica por webhook (ver
[operacao.md](operacao.md#alertas-no-celular)).

Os alertas do spool valem para o container que responde (cada réplica da API tem o seu
spool). Com o banco fora, `/v1/alerts` continua respondendo com `database_unavailable` e os
alertas do spool.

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
cache de 5 s, e valem para o serviço inteiro. Os contadores são do processo.

| Métrica | Tipo |
|---|---|
| `mensageiro_webhooks{status}` | gauge |
| `mensageiro_pending_due`, `_in_flight`, `_retrying`, `_expiring_soon` | gauge |
| `mensageiro_pending_oldest_age_seconds`, `mensageiro_pending_oldest_due_lag_seconds` | gauge |
| `mensageiro_workers_alive`, `mensageiro_db_size_bytes` | gauge |
| `mensageiro_alerts_firing{severity}` | gauge |
| `mensageiro_puts_total{result}` (`created`, `changed`, `unchanged`, `spooled`, `conflict`, `unavailable`...) | counter |
| `mensageiro_delivery_attempts_total{outcome}` (`delivered`, `failed`, `expired`, `superseded`) | counter |
| `mensageiro_delivery_duration_seconds` | histogram |
| `mensageiro_http_requests_total{method,route,status}`, `mensageiro_http_request_duration_seconds{route}` | counter, histogram |
| `mensageiro_maintenance_items_total{kind}` | counter |
| `mensageiro_db_up` | gauge (0 quando o banco não responde à coleta) |
| `mensageiro_db_errors_total{operation}` (`put`, `claim`, `record_attempts`, `spool_consolidate`, ...) | counter |
| `mensageiro_spool_pending`, `mensageiro_spool_oldest_age_seconds`, `mensageiro_spool_rejected_24h` | gauge |
| `mensageiro_spool_consolidated_total{result}` (`applied`, `unchanged`, `stale`, `rejected`) | counter |

### Saúde

- `GET /health`: processo vivo (liveness).
- `GET /ready`: banco acessível e migrations aplicadas (readiness). Com o banco fora e o spool
  ativo, responde `200 {"status": "degraded"}` (o serviço continua aceitando pedidos); com
  migrations pendentes ou sem spool, `503`.
