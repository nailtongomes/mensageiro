"""Métricas Prometheus: contadores do processo + gauges lidos do banco (com cache curto)."""

from __future__ import annotations

import time
from collections.abc import Iterable
from typing import TYPE_CHECKING

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram
from prometheus_client.core import GaugeMetricFamily, Metric
from prometheus_client.registry import Collector

from .recycle import read_rss_bytes

if TYPE_CHECKING:
    from .alerts import Alerts
    from .backup import AutoBackup
    from .config import Settings
    from .spool import Spool
    from .stats import Stats


class Metrics:
    def __init__(self) -> None:
        self.registry = CollectorRegistry(auto_describe=True)
        self.puts = Counter(
            "mensageiro_puts_total",
            "Solicitações PUT por resultado",
            ["result"],
            registry=self.registry,
        )
        self.deliveries = Counter(
            "mensageiro_delivery_attempts_total",
            "Tentativas de entrega por resultado",
            ["outcome"],
            registry=self.registry,
        )
        self.delivery_duration = Histogram(
            "mensageiro_delivery_duration_seconds",
            "Duração das chamadas HTTP de entrega",
            buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60),
            registry=self.registry,
        )
        self.ingest_batch = Histogram(
            "mensageiro_ingest_batch_size",
            "PUTs gravados por transação no commit em grupo da ingestão",
            buckets=(1, 2, 4, 8, 16, 32, 64, 128, 256, 512),
            registry=self.registry,
        )
        self.ingest_queue = Gauge(
            "mensageiro_ingest_queue",
            "PUTs esperando o escritor da ingestão neste processo",
            registry=self.registry,
        )
        self.http_requests = Counter(
            "mensageiro_http_requests_total",
            "Requisições recebidas pela API",
            ["method", "route", "status"],
            registry=self.registry,
        )
        self.http_latency = Histogram(
            "mensageiro_http_request_duration_seconds",
            "Latência da API",
            ["route"],
            buckets=(0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5),
            registry=self.registry,
        )
        self.auth_failures = Counter(
            "mensageiro_auth_failures_total",
            "Tentativas com token inválido (invalid), IPs banidos (banned) e requisições "
            "recusadas de IP banido (blocked)",
            ["result"],
            registry=self.registry,
        )
        self.maintenance_runs = Counter(
            "mensageiro_maintenance_items_total",
            "Itens processados pela manutenção",
            ["kind"],
            registry=self.registry,
        )

        self.spool_consolidated = Counter(
            "mensageiro_spool_consolidated_total",
            "Entradas do spool aplicadas no banco principal, por resultado",
            ["result"],
            registry=self.registry,
        )
        self.db_errors = Counter(
            "mensageiro_db_errors_total",
            "Falhas previsíveis do banco tratadas com spool ou backoff, por operação",
            ["operation"],
            registry=self.registry,
        )

        self.admin_actions = Counter(
            "mensageiro_admin_actions_total",
            "Ações administrativas auditadas (API e CLI) neste processo, por ação",
            ["action"],
            registry=self.registry,
        )
        self.admin_items = Counter(
            "mensageiro_admin_items_total",
            "Itens afetados por ações administrativas neste processo, por ação",
            ["action"],
            registry=self.registry,
        )

        # Worker supervisionado no modo serve (a API reinicia o laço se ele cair).
        self.worker_running = Gauge(
            "mensageiro_worker_running",
            "1 se o worker deste processo (modo serve) está rodando; 0 se caiu e aguarda reinício",
            registry=self.registry,
        )
        self.worker_crashes = Counter(
            "mensageiro_worker_crashes_total",
            "Quedas do worker no modo serve (cada uma é reiniciada com espera crescente)",
            registry=self.registry,
        )
        self.http_body_timeouts = Counter(
            "mensageiro_http_body_timeouts_total",
            "Requisições cortadas com 408 por não enviarem o corpo no prazo",
            registry=self.registry,
        )
        # Destinos degradados no worker deste processo (D-72).
        self.degraded_hosts = Gauge(
            "mensageiro_degraded_hosts",
            "Destinos degradados agora no worker deste processo: um envio por vez, com recuo",
            registry=self.registry,
        )
        # Reciclagem do processo (D-71). Zeram com o processo: o log registra cada uma.
        self.recycles = Counter(
            "mensageiro_recycles_total",
            "Reciclagens disparadas neste processo, por motivo (requests, deliveries, rss)",
            ["reason"],
            registry=self.registry,
        )
        self.process_rss = Gauge(
            "mensageiro_process_rss_bytes",
            "Memória residente (RSS) deste processo; NaN fora do Linux",
            registry=self.registry,
        )
        self.process_rss.set_function(_rss_or_nan)

    def record_admin(self, action: str, count: int) -> None:
        self.admin_actions.labels(action).inc()
        if count:
            self.admin_items.labels(action).inc(count)

    def attach_db(self, stats: Stats, alerts: Alerts, cache_seconds: float = 5.0) -> None:
        self.registry.register(_DbCollector(stats, alerts, cache_seconds))

    def attach_spool(self, spool: Spool) -> None:
        self.registry.register(_SpoolCollector(spool))

    def attach_host(self, settings: Settings, backup: AutoBackup) -> None:
        self.registry.register(_HostCollector(settings, backup))


def _rss_or_nan() -> float:
    rss = read_rss_bytes()
    return float("nan") if rss is None else float(rss)


class _HostCollector(Collector):
    """Disco do DATA_DIR e idade do último backup bom (D-54, D-55)."""

    def __init__(self, settings: Settings, backup: AutoBackup) -> None:
        self.settings = settings
        self.backup = backup

    def describe(self) -> Iterable[Metric]:
        return []

    def collect(self) -> Iterable[Metric]:
        from .upkeep import disk_status

        out: list[Metric] = []
        disk = disk_status(self.settings.data_dir)
        if disk:
            out.append(
                GaugeMetricFamily(
                    "mensageiro_disk_free_bytes",
                    "Espaço livre no volume de DATA_DIR",
                    value=disk["free_bytes"],
                )
            )
            out.append(
                GaugeMetricFamily(
                    "mensageiro_disk_free_ratio",
                    "Fração livre do volume de DATA_DIR",
                    value=disk["free_bytes"] / disk["total_bytes"] if disk["total_bytes"] else 1,
                )
            )
        if self.backup.enabled:
            last_ok = (self.backup.status() or {}).get("last_ok_at")
            if last_ok:
                out.append(
                    GaugeMetricFamily(
                        "mensageiro_backup_last_success_timestamp_seconds",
                        "Momento do último backup automático bom",
                        value=int(last_ok) / 1000,
                    )
                )
        return out


class _SpoolCollector(Collector):
    def __init__(self, spool: Spool) -> None:
        self.spool = spool

    def describe(self) -> Iterable[Metric]:
        return []

    def collect(self) -> Iterable[Metric]:
        sp = self.spool.stats()
        return [
            GaugeMetricFamily(
                "mensageiro_spool_max_file_ratio",
                "Maior fração do limite por arquivo",
                value=sp["max_file_percent"] / 100,
            ),
            GaugeMetricFamily(
                "mensageiro_spool_unreadable_files",
                "Arquivos com leitura incompleta",
                value=sp["unreadable_files"],
            ),
            GaugeMetricFamily(
                "mensageiro_spool_no_progress_seconds",
                "Tempo sem avanço do primeiro item",
                value=sp["no_progress_seconds"],
            ),
            GaugeMetricFamily(
                "mensageiro_spool_pending", "Pedidos no spool local", value=sp["pending"]
            ),
            GaugeMetricFamily(
                "mensageiro_spool_oldest_age_seconds",
                "Idade do pedido mais antigo no spool",
                value=sp["oldest_age_seconds"] or 0,
            ),
            GaugeMetricFamily(
                "mensageiro_spool_rejected_24h",
                "Pedidos do spool rejeitados na consolidação (24h)",
                value=sp["rejected_last_24h"],
            ),
        ]


class _DbCollector(Collector):
    def __init__(self, stats: Stats, alerts: Alerts, cache_seconds: float) -> None:
        self.stats = stats
        self.alerts = alerts
        self.cache_seconds = cache_seconds
        self._cached: tuple[float, list[Metric]] | None = None

    def describe(self) -> Iterable[Metric]:
        return []

    def collect(self) -> Iterable[Metric]:
        now = time.monotonic()
        if self._cached and now - self._cached[0] < self.cache_seconds:
            return self._cached[1]
        metrics = self._build()
        self._cached = (now, metrics)
        return metrics

    def _build(self) -> list[Metric]:
        from .spool import DB_ERRORS

        try:
            # O mesmo instantâneo da manutenção e do /v1/alerts (STATS_CACHE_SECONDS).
            summary = self.alerts.summary_snapshot()
            alerts = self.alerts.snapshot()
        except DB_ERRORS:
            return [GaugeMetricFamily("mensageiro_db_up", "Banco principal respondendo", value=0)]
        out: list[Metric] = [
            GaugeMetricFamily("mensageiro_db_up", "Banco principal respondendo", value=1)
        ]
        g = GaugeMetricFamily("mensageiro_webhooks", "Chaves por status", labels=["status"])
        for status, count in summary["by_status"].items():
            g.add_metric([status], count)
        out.append(g)
        p = summary["pending"]
        for name, help_, value in (
            ("mensageiro_pending_due", "Pendentes vencidos aguardando worker", p["due"]),
            ("mensageiro_pending_in_flight", "Entregas em trânsito", p["in_flight"]),
            ("mensageiro_pending_retrying", "Pendentes com ao menos uma falha", p["retrying"]),
            ("mensageiro_pending_expiring_soon", "Pendentes perto de expirar", p["expiring_soon"]),
            (
                "mensageiro_pending_oldest_age_seconds",
                "Idade da revisão pendente mais antiga",
                p["oldest_age_seconds"] or 0,
            ),
            (
                "mensageiro_pending_oldest_due_lag_seconds",
                "Espera da entrega vencida mais antiga",
                p["oldest_due_lag_seconds"] or 0,
            ),
            (
                "mensageiro_workers_alive",
                "Workers com heartbeat recente",
                sum(1 for w in summary["workers"] if w["alive"]),
            ),
            ("mensageiro_db_size_bytes", "Tamanho do banco", summary["db_size_bytes"] or 0),
        ):
            out.append(GaugeMetricFamily(name, help_, value=value))
        r = GaugeMetricFamily(
            "mensageiro_ignored_awaiting_review",
            "Pedidos ignorados ainda não liberados nem descartados, por motivo",
            labels=["reason"],
        )
        for reason, count in ((summary.get("ignored") or {}).get("by_reason") or {}).items():
            r.add_metric([reason], count)
        out.append(r)
        a = GaugeMetricFamily("mensageiro_alerts_firing", "Alertas ativos", labels=["severity"])
        for sev in ("critical", "warning"):
            a.add_metric([sev], sum(1 for x in alerts if x.severity == sev))
        out.append(a)
        return out
