"""Alertas calculados do estado do banco, com histórico de início e notificação opcional."""

from __future__ import annotations

import hashlib
import json
import logging
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from typing import TYPE_CHECKING, Any

import httpx
from sqlalchemy import delete, func, insert, or_, select, update
from sqlalchemy.engine import Connection

from . import __version__
from .backup import AutoBackup, latest_backup
from .diagnostics import Diagnostics
from .hashing import canary_key, mask_urls
from .repository import EXPIRED, PENDING, UNDECRYPTABLE, Filters
from .schema import (
    alert_state,
    attempts,
    audit_log,
    destinations,
    incidents,
    source_tokens,
    sources,
    webhooks,
)
from .stats import Stats, TtlCache
from .texts import plural
from .upkeep import config_warnings, disk_status

if TYPE_CHECKING:
    from .bans import Bans
    from .spool import Spool

log = logging.getLogger(__name__)


def not_user(user_id: str) -> Any:
    return or_(
        webhooks.c.source_id != 1, webhooks.c.user_id.is_(None), webhooks.c.user_id != user_id
    )


SEVERITY_ORDER = {"critical": 0, "warning": 1, "info": 2}
# Banco fora por mais que isto vira notificação (o spool segura os PUTs no meio tempo).
OUTAGE_NOTIFY_SECONDS = 60
# Notificações por rodada da manutenção: no máximo N envios, dentro de um prazo total. Com o
# webhook de alertas fora do ar ou sem resposta, a rodada (que também faz a retenção e o
# heartbeat dos alertas) não fica presa N × 10 s; o resto sai na rodada seguinte.
NOTIFY_MAX_PER_ROUND = 10
NOTIFY_ROUND_SECONDS = 15.0
NOTIFY_TIMEOUT_SECONDS = 10.0
# Um "resolvido" que não consegue sair (webhook fora) é abandonado depois disto.
RESOLVE_GIVE_UP_MS = 86_400_000


# Nomes das etapas da manutenção no alerta maintenance_failed.
MAINTENANCE_STEPS = {
    "destinations": "retomada de destinos (e a expiração, que depende dela)",
    "expired": "expiração",
    "canary": "canário",
    "prune": "limpeza",
    "sqlite": "manutenção do SQLite",
    "backup": "backup",
}


def _rank(severity: str | None) -> int:
    """Menor = mais grave."""
    return SEVERITY_ORDER.get(severity or "", 9)


@dataclass
class Alert:
    id: str
    severity: str
    title: str
    message: str
    value: float | int | None = None
    threshold: float | int | None = None
    labels: dict[str, str] = field(default_factory=dict)
    since: int | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _close_incidents(conn: Connection, ids: list[str], now: int, cutoff: int) -> None:
    # Arquivar apenas as linhas realmente removidas, inclusive após notificação concorrente.
    t = alert_state.c
    rows = conn.execute(
        delete(alert_state)
        .where(t.id.in_(ids), t.last_seen <= cutoff)
        .returning(t.id, t.severity, t.since, t.last_seen)
    ).all()
    if rows:
        conn.execute(
            insert(incidents),
            [
                dict(
                    code=row.id.partition(":")[0],
                    severity=row.severity,
                    since=row.since,
                    last_seen=row.last_seen,
                    resolved_at=now,
                )
                for row in rows
            ],
        )


class Alerts:
    def __init__(self, stats: Stats, spool: Spool | None = None, bans: Bans | None = None) -> None:
        self.stats = stats
        self.diagnostics = Diagnostics(stats)
        self.spool = spool
        self.bans = bans
        self.settings = stats.settings
        self.db = stats.db
        self.clock = stats.clock
        self.backup = AutoBackup(self.db.sqlite_path(), self.settings, self.clock)
        # Passos da manutenção que falharam na última rodada deste processo (D-86).
        self.maintenance_errors: Callable[[], dict[str, str]] = dict
        # Banco fora: o estado não pode ir para alert_state (é o banco que caiu), fica aqui.
        self._outage_since: int | None = None
        self._outage_notified: int | None = None
        # Resumo na janela dos alertas + alertas avaliados, por STATS_CACHE_SECONDS: a rodada
        # de manutenção, o /metrics e o /v1/alerts calculavam cada um a mesma avaliação.
        self._snapshots = TtlCache(self.settings.stats_cache_seconds)

    def snapshot(self) -> list[Alert]:
        """Alertas avaliados, compartilhados por ``STATS_CACHE_SECONDS``. Devolve cópias: quem
        recebe pode alterar (ex.: ``since``) sem mexer no que está em cache."""
        self._snapshots.seconds = self.settings.stats_cache_seconds
        alerts = self._snapshots.get("alerts", self.evaluate)
        return [replace(a, labels=dict(a.labels)) for a in alerts]

    def summary_snapshot(self) -> dict[str, Any]:
        """Resumo na janela dos alertas (o que ``evaluate`` e o ``/metrics`` usam), no mesmo
        cache. Só leitura: o dicionário é compartilhado."""
        self._snapshots.seconds = self.settings.stats_cache_seconds
        window = self.settings.alert_failure_window_seconds
        summary: dict[str, Any] = self._snapshots.get(
            ("summary", window), lambda: self.stats.summary(window_seconds=window)
        )
        return summary

    def evaluate(self, summary: dict[str, Any] | None = None) -> list[Alert]:
        s = self.settings
        now = self.clock.now_ms()
        summary = summary or self.summary_snapshot()
        pending = summary["pending"]
        window = summary["window"]
        alerts: list[Alert] = []
        # O user_id de teste (D-45) expira e falha de propósito: fora das contas dos alertas.
        excluded = self.excluded_user()
        test = self._test_counts(excluded, now) if excluded else {}
        expiring_soon = pending["expiring_soon"] - test.get("expiring_soon", 0)
        window_attempts = window["attempts"] - test.get("attempts", 0)
        window_failed = window["attempts_failed"] - test.get("failed", 0)
        rate = window_failed / window_attempts if window_attempts > 0 else None

        alive = [w for w in summary["workers"] if w["alive"]]
        if not alive:
            alerts.append(
                Alert(
                    "worker_down",
                    "critical",
                    "Nenhum worker ativo",
                    f"Nenhum worker enviou heartbeat nos últimos {s.alert_worker_stale_seconds}s. "
                    "Nada está sendo entregue.",
                    value=0,
                    threshold=1,
                )
            )

        lag = pending["oldest_due_lag_seconds"]
        if lag is not None and lag > s.alert_delivery_lag_seconds:
            alerts.append(
                Alert(
                    "delivery_lag",
                    "critical" if lag > 4 * s.alert_delivery_lag_seconds else "warning",
                    "Entregas atrasadas na fila",
                    f"A entrega vencida mais antiga espera há {lag:.0f}s por um worker "
                    "(capacidade insuficiente ou worker travado).",
                    value=round(lag, 1),
                    threshold=s.alert_delivery_lag_seconds,
                )
            )

        if pending["due"] > s.alert_backlog_due:
            alerts.append(
                Alert(
                    "backlog_due",
                    "warning",
                    "Backlog de entregas vencidas",
                    f"{pending['due']} entregas aguardando envio agora.",
                    value=pending["due"],
                    threshold=s.alert_backlog_due,
                )
            )

        oldest = pending["oldest_age_seconds"]
        if oldest is not None and oldest > s.alert_stuck_pending_seconds:
            stuck = self._count_stuck(now)
            alerts.append(
                Alert(
                    "stuck_pending",
                    "warning",
                    "Webhooks pendentes há muito tempo",
                    plural(stuck, "webhook segue", "webhooks seguem")
                    + f" sem confirmação há mais de {s.alert_stuck_pending_seconds // 3600}h.",
                    value=stuck,
                    threshold=0,
                )
            )

        if expiring_soon > 0:
            alerts.append(
                Alert(
                    "expiring_soon",
                    "warning",
                    "Webhooks perto de expirar",
                    f"{plural(expiring_soon, 'webhook expira', 'webhooks expiram')} nas próximas "
                    f"{s.alert_expiring_within_seconds // 3600}h sem confirmação.",
                    value=expiring_soon,
                    threshold=0,
                )
            )

        expired_recent = self._count_expired_since(now - 86_400_000, excluded)
        if expired_recent:
            alerts.append(
                Alert(
                    "expired_recently",
                    "critical",
                    "Webhooks expirados sem entrega",
                    f"{plural(expired_recent, 'webhook expirou', 'webhooks expiraram')} sem "
                    "confirmação nas últimas 24h. "
                    "Use /retry para reabrir se ainda fizer sentido.",
                    value=expired_recent,
                    threshold=0,
                )
            )

        undecryptable = self._count_undecryptable_since(now - 86_400_000)
        if undecryptable:
            alerts.append(
                Alert(
                    "undecryptable",
                    "critical",
                    "Entregas encerradas: segredo não decifra",
                    plural(undecryptable, "entrega encerrada", "entregas encerradas")
                    + " nas últimas 24h: segredo não decifra "
                    "com MENSAGEIRO_ENCRYPTION_KEYS (chave removida ou trocada). Nada foi "
                    "enviado. Restaure a chave antiga na lista (depois da atual) e reabra com "
                    "/retry as de GET /v1/webhooks?situation=expired:undecryptable.",
                    value=undecryptable,
                    threshold=0,
                )
            )

        if (
            rate is not None
            and window_attempts >= s.alert_failure_rate_min_attempts
            and rate > s.alert_failure_rate
        ):
            alerts.append(
                Alert(
                    "failure_rate",
                    "warning",
                    "Taxa de falha alta",
                    f"{rate:.0%} das {window_attempts} tentativas falharam nos últimos "
                    f"{s.alert_failure_window_seconds // 60} min.",
                    value=round(rate, 3),
                    threshold=s.alert_failure_rate,
                )
            )

        groups = self.stats.groups(
            "host",
            Filters(status=[PENDING], exclude_user_id=excluded, paused=False),
            limit=20,
            sort="failing",
            only_problems=True,
            scoped=False,
        )
        failing = [
            g for g in groups["items"] if g["max_attempts"] >= s.alert_destination_min_attempts
        ]
        refused = self._refused([g["group"] for g in failing], excluded)
        for g in failing:
            host = g["group"]
            message = (
                plural(g["failing"], "webhook pendente", "webhooks pendentes")
                + f" com falha para {host} "
                f"(até {g['max_attempts']} tentativas). Último erro: {g['sample_error']}"
            )
            labels = {"host": str(host)}
            n = refused.get(host, 0)
            if n:
                message += (
                    f". {plural(n, 'recebeu', 'receberam')} 401 ou 403: confira com o cliente se "
                    "ele exige uma chave no cabeçalho e cadastre em Destinos"
                )
                labels["refused"] = str(n)
            alerts.append(
                Alert(
                    f"destination_failing:{host}",
                    "warning",
                    f"Destino recusou a credencial: {host}" if n else f"Destino falhando: {host}",
                    message,
                    value=g["failing"],
                    threshold=0,
                    labels=labels,
                )
            )
        alerts += self.paused_alerts(now)

        alerts += self.client_alerts(now, excluded)
        alerts += self.canary_alerts(now)
        alerts += self.ban_alerts()

        size = summary.get("db_size_bytes")
        if size is not None and size > s.alert_db_size_bytes:
            alerts.append(
                Alert(
                    "db_size",
                    "warning",
                    "Banco de dados grande",
                    f"O banco ocupa {size / 1024**2:.0f} MiB. Revise a retenção.",
                    value=size,
                    threshold=s.alert_db_size_bytes,
                )
            )

        invalid = summary.get("ignored", {}).get("invalid_last_24h", 0)
        if invalid:
            alerts.append(
                Alert(
                    "ingest_invalid",
                    "warning",
                    "Itens inválidos na rota de ingestão",
                    plural(invalid, "item recebido", "itens recebidos")
                    + " por POST /v1/ingest nas últimas 24h "
                    + ("era inválido" if invalid == 1 else "eram inválidos")
                    + ": a fila de origem recebeu 200 e não vai repetir. Revise em "
                    "GET /v1/ignored?reason=invalid (o motivo está em detail), corrija a "
                    "origem e descarte os revisados.",
                    value=invalid,
                    threshold=0,
                )
            )

        spool_ignored = summary.get("ignored", {}).get("spool_last_24h", 0)
        if spool_ignored:
            alerts.append(
                Alert(
                    "spool_ignored",
                    "warning",
                    "Pedidos do spool ignorados na consolidação",
                    f"{plural(spool_ignored, 'pedido aceito', 'pedidos aceitos')} pelo spool (202) "
                    f"{'não foi aplicado' if spool_ignored == 1 else 'não foram aplicados'} nas "
                    "últimas 24h: source_version antiga ou mais antigos que a revisão atual. "
                    "Revise em GET /v1/ignored?reason=spool_conflict,spool_stale e libere os "
                    "falsos positivos.",
                    value=spool_ignored,
                    threshold=0,
                )
            )

        alerts += self.publisher_alerts(now)
        for sid, report in self.diagnostics.reports().items():
            for f in report["findings"]:
                if f["code"] in {
                    "queue_growing",
                    "failures_rising",
                    "latency_rising",
                    "retries_rising",
                    "throughput_down",
                }:
                    alerts.append(
                        Alert(
                            f"{f['code']}:{sid}",
                            "warning",
                            f"Tendência de piora na aplicação {sid}",
                            f"{f['current']} {f['unit']}. {f['recommended_action']}",
                            labels={"source_id": str(sid)},
                        )
                    )
        alerts += self.spool_alerts()
        alerts += self.host_alerts(now)
        alerts += self.analysis_alerts(now)
        self._attach_since(alerts)
        alerts.sort(key=lambda a: (SEVERITY_ORDER.get(a.severity, 9), a.id))
        return alerts

    def publisher_alerts(self, now: int) -> list[Alert]:
        day = 86400000
        out = []
        with self.db.read() as conn:
            apps = conn.execute(select(sources).where(sources.c.enabled == 1)).all()
            t = source_tokens.c
            tokens = conn.execute(
                select(t.id, t.source_id, t.role, t.created_at, t.last_used_at, t.expires_at).where(
                    t.revoked_at.is_(None)
                )
            ).all()
        for app in apps:
            sid = app.id
            labels = {"source_id": str(sid)}
            last = max(app.monitor_since or 0, app.last_publication_at or 0)
            if app.max_silence_minutes and now - last >= app.max_silence_minutes * 60000:
                out.append(
                    Alert(
                        f"publisher_silent:{sid}",
                        "warning",
                        f"Aplicação {sid} sem publicações",
                        f"Sem publicação confirmada há {(now - last) // 60000} min. "
                        "Verifique o publicador e o spool.",
                        (now - last) // 60000,
                        app.max_silence_minutes,
                        labels,
                    )
                )
            own = [r for r in tokens if r.source_id == sid]
            active = [r for r in own if r.expires_at is None or r.expires_at > now]
            legacy = sid == 1 and (self.settings.api_tokens or self.settings.ingest_tokens)
            if not legacy and not any(r.role in ("publisher", "ingest") for r in active):
                out.append(
                    Alert(
                        f"no_publisher:{sid}",
                        "warning",
                        f"Aplicação {sid} sem credencial de publicação",
                        "Gere um token de publicação ou ingestão.",
                        labels=labels,
                    )
                )
            for r in own:
                title = f"Aplicação {sid}, token {r.id}"
                if r.expires_at is not None:
                    left = r.expires_at - now
                    if 0 < left <= 7 * day:
                        out.append(
                            Alert(
                                f"token_expiring:{r.id}",
                                "critical" if left <= day else "warning",
                                title + " perto do vencimento",
                                f"Restam {left / 3600000:.1f} h. Valide a troca do token.",
                                labels=labels,
                            )
                        )
                    elif (
                        left <= 0 and r.last_used_at is not None and now - r.last_used_at <= 7 * day
                    ):
                        out.append(
                            Alert(
                                f"token_expired:{r.id}",
                                "critical",
                                title + " vencido com uso recente",
                                "Confira se a integração usa outra credencial.",
                                labels=labels,
                            )
                        )
                if (
                    r in active
                    and r.last_used_at is None
                    and now - r.created_at >= day
                    and any(
                        o.role == r.role
                        and o.id < r.id
                        and o.last_used_at is not None
                        and o.last_used_at >= r.created_at
                        for o in active
                    )
                ):
                    out.append(
                        Alert(
                            f"rotation_pending:{r.id}",
                            "warning",
                            title + " ainda sem uso",
                            "Confira a rotação antes de revogar o token anterior.",
                            labels=labels,
                        )
                    )
        return out

    def spool_alerts(self) -> list[Alert]:
        """Alertas do spool local (não dependem do banco principal)."""
        if self.spool is None:
            return []
        sp = self.spool.stats()
        out: list[Alert] = []
        for key, code, title, warn, critical in [
            (
                "max_file_percent",
                "spool_capacity",
                "Ocupação do maior arquivo do spool (%)",
                70,
                90,
            ),
            ("no_progress_seconds", "spool_stalled", "Spool sem avançar (s)", 120, 300),
            ("unreadable_seconds", "spool_unreadable", "Spool com leitura incompleta (s)", 0, 60),
        ]:
            value = sp.get(key, 0)
            if value >= warn and (warn or sp.get("unreadable_files")):
                high = value >= critical
                out.append(
                    Alert(
                        code,
                        "critical" if high else "warning",
                        title,
                        f"{title} = {value}. Verifique o disco, a consolidação e GET /v1/spool.",
                        value,
                        critical if high else warn,
                    )
                )
        age = sp["oldest_age_seconds"] or 0
        if sp["pending"] and age >= self.settings.alert_spool_age_seconds:
            out.append(
                Alert(
                    "spool_backlog",
                    "critical" if age >= 10 * self.settings.alert_spool_age_seconds else "warning",
                    "Pedidos aguardando consolidação no spool",
                    f"{sp['pending']} pedidos aceitos estão no spool local há até {age:.0f}s: "
                    "o banco principal está indisponível ou lento. Eles serão aplicados "
                    "automaticamente quando o banco voltar.",
                    value=sp["pending"],
                    threshold=self.settings.alert_spool_age_seconds,
                )
            )
        if sp["rejected_last_24h"]:
            out.append(
                Alert(
                    "spool_rejected",
                    "warning",
                    "Pedidos do spool rejeitados na consolidação",
                    f"{sp['rejected_last_24h']} pedidos aceitos pelo spool foram rejeitados ao "
                    "consolidar (ex.: source_version menor que a atual). Veja GET /v1/spool.",
                    value=sp["rejected_last_24h"],
                    threshold=0,
                )
            )
        return out

    def host_alerts(self, now: int) -> list[Alert]:
        """Disco, backup e configuração (D-54, D-55): não dependem do banco principal."""
        s = self.settings
        out: list[Alert] = []
        disk = disk_status(s.data_dir)
        if disk and s.alert_disk_free_percent and disk["free_percent"] < s.alert_disk_free_percent:
            critical = disk["free_percent"] < s.alert_disk_free_percent / 2
            out.append(
                Alert(
                    "disk_low",
                    "critical" if critical else "warning",
                    "Pouco espaço em disco",
                    f"O volume de {disk['path']} tem {disk['free_percent']:.1f}% livre "
                    f"({disk['free_bytes'] / 1024**3:.1f} GiB). Banco, spool e backups ficam aí: "
                    "sem espaço, o banco para de gravar. Libere espaço, reduza BACKUP_KEEP ou a "
                    "retenção, ou aumente o volume.",
                    value=disk["free_percent"],
                    threshold=s.alert_disk_free_percent,
                )
            )
        backup = self.backup.health(now)
        if self.db.corrupted or backup["damaged"]:
            out.append(
                Alert(
                    "database_corrupt",
                    "critical",
                    "Banco corrompido",
                    "O arquivo do SQLite está danificado"
                    + (f" ({self.db.corrupted})" if self.db.corrupted else "")
                    + ". Esperar não resolve: "
                    + self.restore_hint(),
                )
            )
        if backup["failed"]:
            out.append(
                Alert(
                    "backup_failed",
                    "warning",
                    "Backup automático falhou",
                    f"A última tentativa de backup falhou: {backup['failed']}. Uma nova tentativa "
                    f"acontece em até 1 hora; a pasta é {s.backup_path}.",
                )
            )
        if backup["stale_seconds"] is not None:
            out.append(
                Alert(
                    "backup_stale",
                    "critical",
                    "Backup atrasado",
                    f"O último backup bom tem {backup['stale_seconds'] / 3600:.0f} h (intervalo: "
                    f"{s.backup_interval_seconds / 3600:.0f} h). Confira backup_failed e o "
                    "espaço em disco.",
                    value=backup["stale_seconds"],
                    threshold=2 * s.backup_interval_seconds,
                )
            )
        errors = self.maintenance_errors()
        if errors:
            names = [MAINTENANCE_STEPS.get(k, k) for k in errors]
            out.append(
                Alert(
                    "maintenance_failed",
                    "warning",
                    "Manutenção incompleta",
                    f"Falhou na última rodada: {', '.join(names)}. As outras etapas rodaram, e a "
                    "que falhou é tentada de novo a cada rodada. O erro completo está no log; o "
                    f"primeiro: {next(iter(errors.values()))[:200]}",
                    value=len(errors),
                    labels={"steps": ",".join(errors)},
                )
            )
        seen = self.bans.proxy_header_seen if self.bans is not None else None
        warnings = config_warnings(s, seen)
        if warnings:
            out.append(
                Alert(
                    "config_warning",
                    "warning",
                    "Configuração a revisar",
                    " ".join(f"[{w.code}] {w.message}" for w in warnings)
                    + " Para aceitar um aviso: MENSAGEIRO_CONFIG_WARNINGS_IGNORE=<código>.",
                    value=len(warnings),
                    labels={"codes": ",".join(w.code for w in warnings)},
                )
            )
        return out

    def restore_hint(self) -> str:
        copy = latest_backup(self.settings.backup_path)
        if copy is None:
            return (
                "não há backup automático para restaurar. Guarde uma cópia do arquivo antes de "
                "qualquer tentativa de conserto."
            )
        return (
            "pare o serviço e rode `mensageiro restore`, que confere o último backup "
            f"({copy.name}) e mostra o que seria restaurado. O banco atual fica guardado."
        )

    def database_down(self, exc: BaseException) -> list[Alert]:
        """Usado quando nem o banco responde: o alerta crítico e os do spool."""
        alerts = [
            Alert(
                "database_unavailable",
                "critical",
                "Banco principal indisponível",
                f"O banco não respondeu ({type(exc).__name__}). Novos pedidos estão sendo "
                "aceitos pelo spool local após autenticação. "
                "Tokens do painel exigem banco disponível. Entregas aguardam a recuperação."
                + (f" Arquivo corrompido: {self.restore_hint()}" if self.db.corrupted else ""),
            ),
            *self.spool_alerts(),
            *self.host_alerts(self.clock.now_ms()),
        ]
        alerts.sort(key=lambda a: (SEVERITY_ORDER.get(a.severity, 9), a.id))
        return alerts

    def _refused(self, hosts: list[str], excluded: str | None) -> dict[str, int]:
        """Pendentes por destino cuja última resposta foi 401 ou 403, com tentativas repetidas."""
        if not hosts:
            return {}
        conds = [
            webhooks.c.status == PENDING,
            webhooks.c.url_host.in_(hosts),
            webhooks.c.last_status_code.in_((401, 403)),
            webhooks.c.attempts >= self.settings.alert_destination_min_attempts,
            webhooks.c.paused_left_ms.is_(None),
        ]
        if excluded:
            conds.append(not_user(excluded))
        with self.db.read() as conn:
            rows = conn.execute(
                select(webhooks.c.url_host, func.count())
                .where(*conds)
                .group_by(webhooks.c.url_host)
            )
            return {host: int(n) for host, n in rows}

    def paused_alerts(self, now: int) -> list[Alert]:
        """Pausa longa (D-82): aviso para ninguém esquecer o destino parado."""
        limit = now - self.settings.alert_destination_paused_seconds * 1000
        with self.db.read() as conn:
            rows = conn.execute(
                select(destinations).where(
                    destinations.c.paused_at <= limit,
                    or_(destinations.c.paused_until.is_(None), destinations.c.paused_until > now),
                )
            ).all()
        return [
            Alert(
                f"destination_paused:{r.id}",
                "warning",
                f"Destino pausado: {r.pattern}",
                f"Pausado há {(now - r.paused_at) / 3_600_000:.0f} h"
                + (f" ({r.pause_reason})" if r.pause_reason else "")
                + ". Os envios esperam a retomada na aba Destinos.",
                threshold=self.settings.alert_destination_paused_seconds,
                labels={"destination": str(r.id)}
                | ({"source_id": str(r.source_id)} if r.source_id != 1 else {}),
            )
            for r in rows
        ]

    def _count_stuck(self, now: int) -> int:
        limit = now - self.settings.alert_stuck_pending_seconds * 1000
        with self.db.read() as conn:
            return int(
                conn.execute(
                    select(func.count()).where(
                        webhooks.c.status == PENDING,
                        webhooks.c.revision_created_at <= limit,
                        webhooks.c.paused_left_ms.is_(None),
                    )
                ).scalar_one()
            )

    def _count_expired_since(self, since: int, excluded: str | None = None) -> int:
        # status no filtro: usa ix_webhooks_finished (status, finished_at). Só com finished_at,
        # o banco lia a tabela inteira a cada avaliação (painel aberto: a cada 10 s).
        conds = [webhooks.c.status == EXPIRED, webhooks.c.finished_at >= since]
        if excluded:
            conds.append(not_user(excluded))
        with self.db.read() as conn:
            return int(conn.execute(select(func.count()).where(*conds)).scalar() or 0)

    def _count_undecryptable_since(self, since: int) -> int:
        with self.db.read() as conn:
            return int(
                conn.execute(
                    select(func.count()).where(
                        webhooks.c.status == EXPIRED,
                        webhooks.c.finish_reason == UNDECRYPTABLE,
                        webhooks.c.finished_at >= since,
                    )
                ).scalar()
                or 0
            )

    def excluded_user(self) -> str | None:
        s = self.settings
        return s.test_user_id if s.alerts_ignore_test_user and s.test_user_id else None

    def _test_counts(self, user_id: str, now: int) -> dict[str, int]:
        """O que o user_id de teste soma ao resumo geral (para descontar nos alertas)."""
        s = self.settings
        mine = (webhooks.c.source_id == 1) & (webhooks.c.user_id == user_id)
        window_start = now - s.alert_failure_window_seconds * 1000
        with self.db.read() as conn:
            expiring = conn.execute(
                select(func.count()).where(
                    mine,
                    webhooks.c.status == PENDING,
                    webhooks.c.expires_at <= now + s.alert_expiring_within_seconds * 1000,
                )
            ).scalar_one()
            a = (
                conn.execute(
                    select(func.count().label("total"), func.sum(attempts.c.success).label("ok"))
                    .select_from(attempts.join(webhooks, attempts.c.webhook_id == webhooks.c.id))
                    .where(mine, attempts.c.started_at >= window_start)
                )
                .mappings()
                .one()
            )
        total = int(a["total"] or 0)
        return {
            "expiring_soon": int(expiring),
            "attempts": total,
            "failed": total - int(a["ok"] or 0),
        }

    def client_alerts(self, now: int, excluded: str | None) -> list[Alert]:
        """Por cliente: N ou mais entregas do mesmo ``user_id`` falhando há mais de X minutos."""
        s = self.settings
        limit = now - s.alert_client_failing_seconds * 1000
        created: Any = webhooks.c.revision_created_at
        if self.db.is_sqlite:
            # Fora do índice de propósito: quase tudo no banco é mais antigo que o limite, e o
            # SQLite lia a tabela inteira por ele em vez de só as pendentes (D-83).
            created = created + 0
        conds = [
            webhooks.c.status == PENDING,
            webhooks.c.attempts > 0,
            webhooks.c.paused_left_ms.is_(None),  # D-82: pausa não é falha do cliente
            created <= limit,
            webhooks.c.user_id.is_not(None),
        ]
        if excluded:
            conds.append(not_user(excluded))
        with self.db.read() as conn:
            rows = conn.execute(
                select(
                    webhooks.c.source_id,
                    webhooks.c.user_id,
                    func.count().label("n"),
                    func.min(webhooks.c.revision_created_at).label("oldest"),
                    func.max(webhooks.c.last_error).label("error"),
                    func.max(webhooks.c.url_host).label("host"),
                )
                .where(*conds)
                .group_by(webhooks.c.source_id, webhooks.c.user_id)
                .having(func.count() >= s.alert_client_failing_min)
                .order_by(func.count().desc())
                .limit(20)
            ).all()
        minutes = s.alert_client_failing_seconds // 60
        out = []
        for sid, user_id, n, oldest, error, host in rows:
            alert_id = (
                f"client_failing:{user_id}"
                if sid == 1
                else f"source_client_failing:{sid}:{user_id}"
            )
            if len(alert_id) > 255:
                alert_id = "client_digest:" + hashlib.sha256(alert_id.encode()).hexdigest()
            suffix = "" if sid == 1 else f" · aplicação {sid}"
            hours = (now - oldest) / 3_600_000
            out.append(
                Alert(
                    alert_id,
                    "warning",
                    f"Cliente {user_id} com entregas falhando{suffix}",
                    f"Cliente {user_id} com {n} entregas falhando há mais de {minutes} min "
                    f"(a mais antiga há {hours:.1f} h; destino {host}). Último erro: "
                    f"{mask_urls(error or '')[:200] or '—'}. Texto pronto para o cliente: "
                    f"GET /v1/reports/failures?user_id={user_id}"
                    + (f" com X-Mensageiro-Source-Id: {sid}" if sid != 1 else ""),
                    value=int(n),
                    threshold=s.alert_client_failing_min,
                    labels={"user_id": str(user_id)}
                    | ({"source_id": str(sid)} if sid != 1 else {}),
                )
            )
        return out

    def canary_alerts(self, now: int) -> list[Alert]:
        """Canário (TEST_CANARY_INTERVAL): o último test://ok tem de ser entregue a tempo."""
        s = self.settings
        if not (s.test_canary_interval and s.test_destinations):
            return []
        with self.db.read() as conn:
            row = (
                conn.execute(
                    select(
                        webhooks.c.status,
                        webhooks.c.revision_created_at,
                        webhooks.c.finished_at,
                    ).where(webhooks.c.source_id == 1, webhooks.c.key == canary_key(s.test_user_id))
                )
                .mappings()
                .first()
            )
        if row is None:
            return []
        limit = s.test_canary_max_seconds * 1000
        took = (row["finished_at"] or now) - row["revision_created_at"]
        if row["status"] == "delivered" and took <= limit:
            return []
        if row["status"] == PENDING and took <= limit:
            return []
        return [
            Alert(
                "canary",
                "critical",
                "Canário não entregue",
                f"O canário (test://ok, sem rede) não foi entregue em {s.test_canary_max_seconds}s "
                f"(situação: {row['status']}, {took / 1000:.0f}s). O worker está parado, "
                "travado ou muito atrasado.",
                value=round(took / 1000, 1),
                threshold=s.test_canary_max_seconds,
            )
        ]

    def watch_alerts(self) -> list[Alert]:
        """IPs com token inválido em observação (D-58), ainda sem banimento."""
        assert self.bans is not None
        watching = self.bans.watching()
        if not watching:
            return []

        def one(w: dict[str, Any]) -> str:
            limit = f"/{w['ban_at']}" if w["ban_at"] else " (isento)"
            return f"{w['ip']} ({w['failures']}{limit})"

        ips = ", ".join(one(w) for w in watching[:5]) + (" ..." if len(watching) > 5 else "")
        top = watching[0]["failures"]
        return [
            Alert(
                "auth_failures",
                "warning",
                "Tentativas com token inválido",
                f"{len(watching)} IP(s) erraram o token: {ips}. Em observação na aba Bloqueios: "
                "se for a origem com token trocado, corrija o token; se for suspeito, bana à mão. "
                "O banimento automático só vem no limite.",
                value=top,
                threshold=1,
            )
        ]

    def analysis_alerts(self, now: int) -> list[Alert]:
        """Link de análise (D-74) aberto hoje por mais IPs que o esperado."""
        from .analysis import DAY_MS, VIEW_ACTION

        s = self.settings
        if not s.analysis_link:
            return []
        with self.db.read() as conn:
            ips = [
                ip
                for (ip,) in conn.execute(
                    select(audit_log.c.target).where(
                        audit_log.c.action == VIEW_ACTION, audit_log.c.at >= now - now % DAY_MS
                    )
                )
            ]
        if len(ips) <= s.analysis_link_max_ips:
            return []
        shown = ", ".join(str(ip) for ip in ips[:5]) + (" ..." if len(ips) > 5 else "")
        return [
            Alert(
                "analysis_link_misuse",
                "warning",
                "Link de análise aberto por muitos IPs",
                f"O link de análise de hoje foi aberto por {len(ips)} IPs ({shown}), acima de "
                f"{s.analysis_link_max_ips} (ANALYSIS_LINK_MAX_IPS). Se não foi você, troque o "
                "link de hoje no painel (aba Links compartilhados) ou desligue "
                "MENSAGEIRO_ANALYSIS_LINK.",
                value=len(ips),
                threshold=s.analysis_link_max_ips,
            )
        ]

    def ban_alerts(self) -> list[Alert]:
        """IPs banidos por token inválido (D-51): ficam até alguém revisar e remover."""
        if self.bans is None:
            return []
        out = self.watch_alerts()
        items = self.bans.list()
        if not items:
            return out
        ips = ", ".join(b["ip"] for b in items[:5]) + (" ..." if len(items) > 5 else "")
        return [
            *out,
            Alert(
                "ip_banned",
                "warning",
                "IP banido por token inválido",
                f"{len(items)} IP(s) banido(s) por tentativas com token inválido: {ips}. "
                "Revise na aba Bloqueios do painel; se for um cliente legítimo (token trocado), "
                "corrija o token e remova o banimento.",
                value=len(items),
                threshold=1,
            ),
        ]

    def _attach_since(self, alerts: list[Alert]) -> None:
        if not alerts:
            return
        with self.db.read() as conn:
            known = dict(
                conn.execute(
                    select(alert_state.c.id, alert_state.c.since).where(
                        alert_state.c.id.in_([a.id for a in alerts])
                    )
                ).all()
            )
        for a in alerts:
            a.since = known.get(a.id)

    # ------------------------------------------------------------ Notificação
    def database_unreachable(self, exc: BaseException) -> bool:
        """Chamado pela manutenção quando o banco não responde. Notifica depois de
        ``OUTAGE_NOTIFY_SECONDS`` fora (uma piscada não acorda ninguém) e repete a cada
        ``ALERT_REPEAT_SECONDS``. Sem isso, a falha para a qual o serviço existe não chegava
        ao ``ALERT_WEBHOOK_URL``: a notificação dependia de ler e gravar no próprio banco."""
        now = self.clock.now_ms()
        if self._outage_since is None:
            self._outage_since = now
        if not self.settings.alert_webhook_url:
            return False
        if now - self._outage_since < OUTAGE_NOTIFY_SECONDS * 1000:
            return False
        repeat_ms = self.settings.alert_repeat_seconds * 1000
        if self._outage_notified is not None and now - self._outage_notified < repeat_ms:
            return False
        alert = next(a for a in self.database_down(exc) if a.id == "database_unavailable")
        alert.since = self._outage_since
        if self._send("firing", alert):
            self._outage_notified = now
            return True
        return False

    def _outage_over(self, deadline: float | None = None) -> None:
        if self._outage_since is None:
            return
        since, notified = self._outage_since, self._outage_notified
        self._outage_since = self._outage_notified = None
        if notified is not None and self.settings.alert_webhook_url:
            timeout = NOTIFY_TIMEOUT_SECONDS
            if deadline is not None:
                timeout = max(1.0, min(timeout, deadline - time.monotonic()))
            self._send(
                "resolved",
                Alert(
                    "database_unavailable",
                    "critical",
                    "Banco principal indisponível",
                    "O banco voltou a responder.",
                    since=since,
                ),
                timeout=timeout,
            )

    def sync_and_notify(self) -> dict[str, int]:
        """Persiste início/fim dos alertas e notifica transições (chamado pela manutenção).

        Contra tempestade de notificações num alerta que oscila:

        - um alerta que some só é dado como resolvido depois de ``ALERT_RESOLVE_SECONDS`` sem
          aparecer; até lá a linha fica, e se ele voltar é o mesmo incidente (mesmo ``since``,
          sem novo "disparou");
        - a piora notifica na hora só quando passa da gravidade já avisada (aviso → crítico); voltar
          a um nível já avisado espera ``ALERT_REPEAT_SECONDS``, como qualquer repetição;
        - no máximo ``NOTIFY_MAX_PER_ROUND`` envios por rodada, dentro de
          ``NOTIFY_ROUND_SECONDS``; com o webhook de alertas fora do ar, a rodada para no primeiro
          erro de rede. O que não saiu fica para a próxima rodada (nada se perde: o estado no
          banco diz o que ainda não foi avisado).
        """
        s = self.settings
        now = self.clock.now_ms()
        deadline = time.monotonic() + NOTIFY_ROUND_SECONDS
        self._outage_over(deadline)
        current = {a.id: a for a in self.snapshot()}
        repeat_ms = s.alert_repeat_seconds * 1000
        hold_ms = s.alert_resolve_seconds * 1000
        webhook = bool(s.alert_webhook_url)
        urgent: list[Alert] = []  # novo, nunca avisado ou pior que o avisado
        repeats: list[Alert] = []
        to_resolve: list[Any] = []  # resolvidos que ainda precisam do "resolvido"
        with self.db.write() as conn:
            stored = {r["id"]: r for r in conn.execute(select(alert_state)).mappings().all()}
            for alert_id, alert in current.items():
                row = stored.get(alert_id)
                if row is None:
                    conn.execute(
                        insert(alert_state).values(
                            id=alert_id,
                            severity=alert.severity,
                            since=now,
                            last_seen=now,
                            summary=alert.message,
                        )
                    )
                    alert.since = now
                    urgent.append(alert)
                    continue
                alert.since = row["since"]
                conn.execute(
                    update(alert_state)
                    .where(alert_state.c.id == alert_id)
                    .values(last_seen=now, severity=alert.severity, summary=alert.message)
                )
                if row["notified_at"] is None:
                    urgent.append(alert)  # ainda não avisado (falhou ou ficou para depois)
                elif _rank(alert.severity) < _rank(row["notified_severity"] or row["severity"]):
                    urgent.append(alert)  # piorou além do que já foi avisado
                elif now - row["notified_at"] >= repeat_ms:
                    repeats.append(alert)
            drop: list[str] = []
            for alert_id, row in stored.items():
                if alert_id in current or now - row["last_seen"] < hold_ms:
                    continue  # ativo, ou sumiu há pouco e pode voltar
                if (
                    webhook
                    and row["notified_at"] is not None
                    and (now - row["last_seen"] < RESOLVE_GIVE_UP_MS)
                ):
                    to_resolve.append(row)  # apaga depois de avisar o "resolvido"
                else:
                    drop.append(alert_id)  # nunca foi avisado: só some
            if drop:
                _close_incidents(conn, drop, now, now - hold_ms)

        queue: list[tuple[str, Alert]] = [
            ("firing", a) for a in sorted(urgent, key=lambda a: (_rank(a.severity), a.id))
        ]
        queue += [
            ("resolved", Alert(r["id"], r["severity"], r["id"], r["summary"], since=r["since"]))
            for r in to_resolve
        ]
        queue += [("firing", a) for a in sorted(repeats, key=lambda a: (_rank(a.severity), a.id))]
        sent = 0
        notified: dict[str, str] = {}
        resolved_ids: list[str] = []
        if webhook and queue:
            for status, alert in queue[:NOTIFY_MAX_PER_ROUND]:
                remaining = deadline - time.monotonic()
                if remaining < 1:
                    break
                result = self._deliver(status, alert, min(NOTIFY_TIMEOUT_SECONDS, remaining))
                if result == "ok":
                    sent += 1
                    if status == "firing":
                        notified[alert.id] = alert.severity
                    else:
                        resolved_ids.append(alert.id)
                elif result == "error":
                    break  # webhook de alertas fora ou sem resposta: tenta na próxima rodada
            if len(queue) > sent:
                log.info("alertas: %d notificações ficam para a próxima rodada", len(queue) - sent)
            if notified or resolved_ids:
                with self.db.write() as conn:
                    for severity in set(notified.values()):
                        ids = [i for i, sev in notified.items() if sev == severity]
                        conn.execute(
                            update(alert_state)
                            .where(alert_state.c.id.in_(ids))
                            .values(notified_at=now, notified_severity=severity)
                        )
                    if resolved_ids:
                        # Só se continuou sumido (outro processo pode tê-lo visto de novo).
                        _close_incidents(conn, resolved_ids, now, now - hold_ms)
        return {
            "firing": len(current),
            "resolved": len(drop) + len(resolved_ids),
            "notified": sent,
        }

    def _send(self, status: str, alert: Alert, timeout: float = NOTIFY_TIMEOUT_SECONDS) -> bool:
        return self._deliver(status, alert, timeout) == "ok"

    def _deliver(self, status: str, alert: Alert, timeout: float) -> str:
        """``ok``, ``refused`` (o webhook respondeu, mas recusou) ou ``error`` (rede, prazo)."""
        url = self.settings.alert_webhook_url
        assert url
        fmt = self.settings.alert_webhook_format
        label = "RESOLVIDO" if status == "resolved" else alert.severity.upper()
        line = f"[mensageiro][{label}] {alert.title}: {alert.message}"
        try:
            if fmt == "text":
                resp = httpx.post(url, content=line.encode(), timeout=timeout)
            elif fmt == "slack":
                resp = httpx.post(url, json={"text": line}, timeout=timeout)
            else:
                body = {
                    "service": "mensageiro",
                    "version": __version__,
                    "status": status,
                    "alert": alert.as_dict(),
                }
                resp = httpx.post(
                    url,
                    content=json.dumps(body).encode(),
                    headers={"content-type": "application/json"},
                    timeout=timeout,
                )
            if resp.status_code >= 300:
                log.warning("notificação de alerta recusada: HTTP %s", resp.status_code)
                return "refused"
            return "ok"
        except httpx.HTTPError as exc:
            log.warning("falha ao notificar alerta: %s", exc)
            return "error"
