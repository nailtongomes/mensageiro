"""Link de análise diário (D-74).

Dados de produção preparados para diagnóstico: um link público que troca todo dia (UTC), para
copiar do painel e colar numa IA, ou para o ``scripts/backtest.py``. Sem payload, secret,
chave, URL, label, nome de evento nem texto de erro: destinos, clientes e chaves viram apelidos
estáveis (``destino-3f9a1c0e``), e o erro vira uma classe (``errorclass``).

O token é um HMAC da data com uma chave derivada da primeira chave de criptografia: nada novo
para configurar nem guardar. "Trocar o link de hoje" registra uma rotação na auditoria e o
token muda na hora. Cada IP que abre o link entra na auditoria uma vez por dia, e o alerta
``analysis_link_misuse`` acende acima de ``ANALYSIS_LINK_MAX_IPS`` IPs no dia.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
from array import array
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator, Sequence
from datetime import UTC, datetime
from functools import lru_cache
from itertools import repeat
from typing import TYPE_CHECKING, Any, NamedTuple, cast

from sqlalchemy import ColumnElement, Connection, case, func, or_, select, true

from . import __version__
from .errorclass import error_class, error_class_expr
from .policy import resolve
from .repository import CANCELLED, DELIVERED, EXPIRED
from .schema import attempts, audit_log, ignored, revisions, sources, webhooks
from .scope import source_id
from .stats import TtlCache, _percentile

if TYPE_CHECKING:
    from .alerts import Alerts
    from .config import Settings
    from .repository import Repository
    from .spool import Spool
    from .stats import Stats

log = logging.getLogger("mensageiro.analysis")

VIEW_ACTION = "analysis_link_view"
ROTATE_ACTION = "analysis_link_rotate"
ACTOR = "link-analise"
DAY_MS = 86_400_000
HOUR_MS = 3_600_000
MAX_DAYS = 15
PAGE_DEFAULT = 2000
PAGE_MAX = 5000
EVENT_KINDS = ("tentativas", "revisoes", "chaves")
_ALIAS_SIZE = {"destino": 8, "cliente": 8, "chave": 12}


def _pct(
    values: Iterable[Any], *ps: float, digits: int = 1, conv: Callable[[Any], float] = float
) -> dict[str, float | None]:
    ordered = sorted(values)
    out: dict[str, float | None] = {"amostras": len(ordered)}
    for p in ps:
        v = _percentile(ordered, p)
        out[f"p{round(p * 100)}"] = None if v is None else round(conv(v), digits)
    return out


def _numbers() -> array[int]:
    """Lista compacta de inteiros: 8 bytes por amostra (D-84)."""
    return array("q")


def _iso(ms: int | None) -> str | None:
    if ms is None:
        return None
    return (
        datetime.fromtimestamp(ms / 1000, UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
    )


@lru_cache(maxsize=64)
def _day_name(day: int) -> str:
    return _day(day * DAY_MS)


@lru_cache(maxsize=256)
def _hour_name(hour: int) -> str:
    return _hour(hour * HOUR_MS)


def _day(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, UTC).date().isoformat()


def _hour(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, UTC).strftime("%Y-%m-%dT%H:00Z")


def _seconds(ms: int) -> float:
    return ms / 1000


class _Load(NamedTuple):
    per_key: array[int]  # revisões de cada chave
    sizes: array[int]  # caracteres de cada payload
    ignored_by: dict[str, int]


class Analysis:
    def __init__(
        self,
        repo: Repository,
        stats: Stats,
        alerts: Alerts,
        keys: list[str],
        spool: Spool | None = None,
    ) -> None:
        self.repo = repo
        self.db = repo.db
        self.clock = repo.clock
        self.settings: Settings = repo.settings
        self.stats = stats
        self.alerts = alerts
        self.spool = spool
        raw = base64.urlsafe_b64decode(keys[0].strip().encode())
        self._key = hmac.new(raw, b"mensageiro:analysis-link:v1", hashlib.sha256).digest()
        self._cache = TtlCache(self.settings.analysis_cache_seconds)
        self._seen: set[tuple[str, str]] = set()  # (dia, ip) já auditados neste processo
        # Destinos degradados (D-72): só o processo que roda o worker sabe; a API liga isto.
        self.degraded_hosts: Callable[[], list[dict[str, Any]] | None] = lambda: None

    @property
    def enabled(self) -> bool:
        return self.settings.analysis_link

    # ------------------------------------------------------------ token do dia
    def _day_bounds(self, now: int | None = None) -> tuple[str, int, int]:
        now = self.clock.now_ms() if now is None else now
        start = now - now % DAY_MS
        return _day(now), start, start + DAY_MS

    @staticmethod
    def prefix() -> str:
        return "" if source_id.get() == 1 else f"{source_id.get()}_"

    def rotations(self, now: int | None = None) -> int:
        _, start, end = self._day_bounds(now)
        with self.db.read() as conn:
            n = conn.execute(
                select(func.count())
                .select_from(audit_log)
                .where(
                    audit_log.c.action == ROTATE_ACTION,
                    audit_log.c.target == self.prefix() + _day(start),
                    audit_log.c.at >= start,
                    audit_log.c.at < end,
                )
            ).scalar_one()
        return int(n)

    def token(self, now: int | None = None) -> str:
        day, _, _ = self._day_bounds(now)
        msg = f"link:{self.prefix()}{day}:{self.rotations(now)}".encode()
        mac = hmac.new(self._key, msg, hashlib.sha256).digest()
        return "anl_" + self.prefix() + base64.urlsafe_b64encode(mac).decode().rstrip("=")[:32]

    def valid(self, token: str) -> bool:
        if (
            not self.enabled
            or not token.isascii()
            or len(token) != 36 + len(self.prefix())
            or not token.startswith("anl_")
        ):
            return False
        return hmac.compare_digest(token, self.token())

    def rotate(self, actor: str) -> None:
        """Invalida o link de hoje; o novo vale até a meia-noite UTC."""
        day, _, _ = self._day_bounds()
        self.repo.audit(actor, ROTATE_ACTION, self.prefix() + day, 0, None)
        self._cache = TtlCache(self.settings.analysis_cache_seconds)

    # ------------------------------------------------------------ registro de uso
    def record_view(self, ip: str, user_agent: str | None, route: str) -> None:
        """Todo acesso vai para o log; o primeiro de cada IP no dia, também para a auditoria."""
        day, start, _ = self._day_bounds()
        day = self.prefix() + day
        log.info("link de análise: %s %s (%s)", ip, route, (user_agent or "-")[:120])
        if (day, ip) in self._seen:
            return
        if len(self._seen) > 1000 or any(d != day for d, _ in list(self._seen)[:1]):
            self._seen.clear()
        with self.db.read() as conn:
            seen = conn.execute(
                select(audit_log.c.id)
                .where(
                    audit_log.c.action == VIEW_ACTION,
                    audit_log.c.actor == self.prefix() + ACTOR,
                    audit_log.c.target == ip,
                    audit_log.c.at >= start,
                )
                .limit(1)
            ).first()
        if seen is None:
            note = f"{route} · {(user_agent or '-')[:200]}"
            self.repo.audit(self.prefix() + ACTOR, VIEW_ACTION, ip, 1, note)
            log.warning("link de análise aberto hoje por um IP novo: %s (%s)", ip, note)
        self._seen.add((day, ip))

    def accesses_today(self) -> list[dict[str, Any]]:
        _, start, _ = self._day_bounds()
        with self.db.read() as conn:
            rows = conn.execute(
                select(audit_log.c.at, audit_log.c.target, audit_log.c.note)
                .where(
                    audit_log.c.action == VIEW_ACTION,
                    audit_log.c.actor == self.prefix() + ACTOR,
                    audit_log.c.at >= start,
                )
                .order_by(audit_log.c.at)
            ).all()
        return [{"ip": r.target, "first_at": r.at, "detail": r.note} for r in rows]

    def link_info(self, base_url: str) -> dict[str, Any]:
        _, _, end = self._day_bounds()
        info: dict[str, Any] = {
            "enabled": self.enabled,
            "max_ips": self.settings.analysis_link_max_ips,
        }
        if not self.enabled:
            info["how_to_enable"] = "MENSAGEIRO_ANALYSIS_LINK=true"
            return info
        path = f"/analysis/{self.token()}"
        info.update(
            path=path,
            url=base_url.rstrip("/") + path,
            expires_at=end,
            rotations_today=self.rotations(),
            accesses_today=self.accesses_today(),
        )
        return info

    # ------------------------------------------------------------ apelidos
    def alias(self, kind: str, value: str | None) -> str | None:
        if value is None:
            return None
        mac = hmac.new(
            self._key, f"alias:{self.prefix()}{kind}:{value}".encode(), hashlib.sha256
        ).hexdigest()
        return f"{kind}-{mac[: _ALIAS_SIZE[kind]]}"

    def _is_test(self, user_id: str | None) -> bool:
        return (
            source_id.get() == 1 and user_id is not None and user_id == self.settings.test_user_id
        )

    # ------------------------------------------------------------ resumo
    def summary(self, days: int) -> dict[str, Any]:
        self._cache.seconds = self.settings.analysis_cache_seconds
        data: dict[str, Any] = self._cache.get(
            ("resumo", source_id.get(), days), lambda: self.report(days)
        )
        return data

    def report(self, days: int) -> dict[str, Any]:
        """Enriquece a janela atual com evidências e uma comparação de mesma duração."""
        end = self.clock.now_ms() + 1
        current = self._summary(days, end)
        previous = self._summary(days, end - days * DAY_MS, historical=True)
        totals: dict[str, dict[str, Any]] = {}
        for name in ("revisoes", "tentativas", "falhas", "entregues", "expiradas"):
            a = sum(d[name] for d in current["por_dia"])
            b = sum(d[name] for d in previous["por_dia"])
            totals[name] = {
                "atual": a,
                "anterior": b,
                "diferenca": a - b,
                "variacao_percentual": round((a - b) * 100 / b, 1) if b else None,
            }
        rates = {
            period: {
                "numerador": totals["falhas"][period],
                "denominador": totals["tentativas"][period],
                "valor": round(totals["falhas"][period] / totals["tentativas"][period], 4)
                if totals["tentativas"][period]
                else None,
            }
            for period in ("atual", "anterior")
        }
        current["schema_version"] = 1
        current["totais"] = totals
        current_lag = {d["destino"]: d["atraso_ate_entrega_s"] for d in current["destinos"]}
        previous_lag = {d["destino"]: d["atraso_ate_entrega_s"] for d in previous["destinos"]}
        current["comparacao"] = {
            "janela_anterior": previous["janela"],
            "metricas": totals,
            "taxas": rates,
            "latencia_por_destino": [
                {
                    "destino": name,
                    "atual": current_lag.get(name),
                    "anterior": previous_lag.get(name),
                }
                for name in sorted(current_lag.keys() | previous_lag.keys())
            ],
            "cobertura_completa": None,
            "aviso": "Retenção e compactação podem remover histórico de qualquer janela. "
            "Ausência de registros não comprova ausência de tráfego.",
        }
        with self.db.read() as conn:
            first = conn.execute(
                select(func.min(attempts.c.started_at))
                .select_from(attempts.join(webhooks))
                .where(webhooks.c.source_id == source_id.get())
            ).scalar_one()
            first_revision = conn.execute(
                select(func.min(revisions.c.created_at))
                .select_from(revisions.join(webhooks))
                .where(webhooks.c.source_id == source_id.get())
            ).scalar_one()
        current["cobertura"] = {
            "primeira_tentativa_disponivel": _iso(first),
            "primeira_revisao_disponivel": _iso(first_revision),
            "retencao_tentativas_s": self.settings.attempt_retention_seconds,
            "retencao_entregues_s": self.settings.retention_delivered_seconds,
            "retencao_falhas_s": self.settings.retention_failed_seconds,
            "completa": None,
            "aviso": current["comparacao"]["aviso"],
            "destinos_degradados_disponiveis": current["agora"]["destinos_degradados"] is not None,
            "cache_maximo_s": self.settings.analysis_cache_seconds,
        }
        current["achados"] = []
        for d in current["destinos"]:
            d["denominadores"] = {
                "taxa_falha": {
                    "numerador": d["falhas"],
                    "denominador": d["tentativas"],
                    "unidade": "tentativas incluindo substituídas em voo",
                },
                "acerto_na_primeira": {
                    "numerador": d["primeiras_com_sucesso"],
                    "denominador": d["primeiras_tentativas"],
                },
            }
            if d["falhas"]:
                current["achados"].append(
                    {
                        "codigo": "destination_failures",
                        "severidade": "aviso",
                        "destino": d["destino"],
                        "evidencia": {
                            "falhas": d["falhas"],
                            "tentativas": d["tentativas"],
                            "classes": d["classes"],
                            "http": d["http"],
                        },
                        "investigar": "Confira a rota e a autenticação do receptor"
                        if any(k.startswith("http_4") for k in d["classes"])
                        else "Confira disponibilidade, rede e tempo de resposta do receptor",
                    }
                )
        current["metodologia"] = {
            "taxa_falha": "Falhas por tentativa; substituições em voo entram no denominador.",
            "entregues": "Tentativas bem-sucedidas por revisão, incluindo replays.",
            "expiradas": (
                "Estado atual das chaves finalizadas na janela; revisões podem ser substituídas."
            ),
            "latencia": (
                "Do cadastro da revisão à resposta de sucesso, só quando ambos estão disponíveis."
            ),
            "amostras": (
                "Quantidade efetivamente usada no percentil; null indica ausência de observações."
            ),
            "testes": "O user_id de teste é excluído dos agregados e marcado nos eventos.",
        }
        return current

    def compact(self, base: str, days: int) -> str:
        s = self.summary(days)
        lines = [
            "# Resumo de operação do Mensageiro",
            "",
            f"Gerado em {s['gerado_em']}. Janela de {days} dias (UTC).",
            f"Versão {s['versao']}. Formato {s['schema_version']}.",
            "",
        ]
        lines += [f"- {name}: {value['atual']}" for name, value in s["totais"].items()]
        lines += [
            f"- Pendentes agora: {s['agora']['pendentes']['total']}",
            f"- Alertas agora: {len(s['agora']['alertas'])}"
            if s["agora"]["inclui_saude_global"]
            else "- Alertas globais omitidos nesta visão por aplicação.",
            f"- Entregas recuperadas: {s['eficiencia']['entregas_recuperadas']}",
            f"- Tentativas extras: {s['eficiencia']['tentativas_extras']}",
            "",
        ]
        for finding in s["achados"]:
            e = finding["evidencia"]
            lines.append(
                f"- {finding['destino']}: {e['falhas']} falhas em "
                f"{e['tentativas']} tentativas. {finding['investigar']}."
            )
        lines += [
            "",
            s["cobertura"]["aviso"],
            "Contagens de tentativas e revisões têm denominadores diferentes.",
            f"Resumo em cache por até {s['cobertura']['cache_maximo_s']} segundos.",
            f"Dados e metodologia em {base}/resumo.json?dias={days}",
            f"Dicionário em {base}/schema.json",
            "",
        ]
        return "\n".join(lines)

    def config(self) -> dict[str, Any]:
        s = self.settings
        return {
            "retry_schedule": s.retry_schedule,
            "retry_max_interval": s.retry_max_interval,
            "retry_jitter": s.retry_jitter,
            "max_attempts": s.max_attempts,
            "ttl_seconds": s.ttl_seconds,
            "timeout_seconds": s.timeout_seconds,
            "success_status_codes": s.success_status_codes,
            "concurrency": s.concurrency,
            "per_host_concurrency": s.per_host_concurrency,
            "host_degrade_after": s.host_degrade_after,
            "host_backoff_seconds": s.host_backoff_seconds,
            "host_backoff_max_seconds": s.host_backoff_max_seconds,
            "degraded_hosts_share": s.degraded_hosts_share,
            "version_tie": s.version_tie,
            "spool_enabled": s.spool_enabled,
            "max_requests": s.max_requests,
            "max_rss_mib": s.max_rss_mib,
            "retention_delivered_seconds": s.retention_delivered_seconds,
            "retention_failed_seconds": s.retention_failed_seconds,
            "attempt_retention_seconds": s.attempt_retention_seconds,
        }

    @staticmethod
    def _rows(conn: Connection, stmt: Any) -> Iterator[Any]:
        """As linhas em páginas, sem guardar o resultado inteiro (no PostgreSQL, com cursor)."""
        for page in conn.execute(stmt, execution_options={"yield_per": 2_000}).partitions():
            yield from page

    def _mine(self, conn: Connection) -> ColumnElement[bool]:
        """Filtro da aplicação. Com uma só no SQLite, fica fora do índice (``+ 0``): por ele, a
        consulta visitava todos os webhooks, não só os do período (D-83)."""
        column: Any = webhooks.c.source_id
        if self.db.is_sqlite and self.repo.only_source(conn):
            column = column + 0
        return cast("ColumnElement[bool]", column == source_id.get())

    @staticmethod
    def _load(
        conn: Connection, mine: ColumnElement[bool], since: int, now: int, test_user: str | None
    ) -> _Load:
        not_test = or_(webhooks.c.user_id.is_(None), webhooks.c.user_id != test_user)
        per_key = (
            select(func.count().label("n"))
            .select_from(revisions.join(webhooks, webhooks.c.id == revisions.c.webhook_id))
            .where(
                mine,
                revisions.c.created_at >= since,
                revisions.c.created_at < now,
                not_test if test_user else true(),
            )
            .group_by(revisions.c.webhook_id)
            .subquery()
        )
        sizes = (
            select(func.length(webhooks.c.payload).label("n"))
            .where(mine, webhooks.c.updated_at >= since, webhooks.c.payload.is_not(None))
            .subquery()
        )
        out = _Load(_numbers(), _numbers(), {})
        for values, t in ((out.per_key, per_key), (out.sizes, sizes)):
            for n, count in conn.execute(select(t.c.n, func.count()).group_by(t.c.n)):
                values.extend(repeat(n, count))
        for reason, count in conn.execute(
            select(ignored.c.reason, func.count())
            .where(
                ignored.c.source_id == source_id.get(),
                ignored.c.last_seen_at >= since,
                ignored.c.last_seen_at < now,
            )
            .group_by(ignored.c.reason)
        ):
            out.ignored_by[reason] = count
        return out

    def _summary(
        self, days: int, end: int | None = None, *, historical: bool = False
    ) -> dict[str, Any]:
        now = self.clock.now_ms() + 1 if end is None else end
        since = now - days * DAY_MS
        day_rows: dict[str, dict[str, Any]] = defaultdict(
            lambda: {
                "revisoes": 0,
                "replays": 0,
                "tentativas": 0,
                "falhas": 0,
                "substituidas_em_voo": 0,
                "entregues": 0,
                "expiradas": 0,
                "canceladas": 0,
                "_lags": _numbers(),
                "_dur": _numbers(),
                "classes": Counter(),
            }
        )
        hours: dict[str, Counter[str]] = defaultdict(Counter)
        per_minute: Counter[int] = Counter()
        hosts: dict[str, dict[str, Any]] = defaultdict(
            lambda: {
                "tentativas": 0,
                "falhas": 0,
                "entregues": 0,
                "primeira_ok": 0,
                "primeiras": 0,
                "classes": Counter(),
                "http": Counter(),
                "_dur": _numbers(),
                "_lags": _numbers(),
                "_tent_entrega": _numbers(),
                "_run": None,
                "_outages": [],
            }
        )
        clients: dict[str, dict[str, Any]] = defaultdict(
            lambda: {
                "revisoes": 0,
                "entregues": 0,
                "falhas": 0,
                "expiradas": 0,
                "_lags": _numbers(),
            }
        )
        recent_hours = now - 48 * HOUR_MS

        # Um HMAC por destino e por cliente, não por linha.
        client_of = lru_cache(maxsize=50_000)(
            lambda user: self.alias("cliente", user) or "(sem user_id)"
        )
        host_of = lru_cache(maxsize=50_000)(lambda host: self.alias("destino", host) or "?")
        test_user = self.settings.test_user_id if source_id.get() == 1 else None
        superseded = extra = recovered = 0

        # As linhas passam uma a uma e só ficam as contas (D-84). Carregar o período inteiro
        # levava centenas de MB num banco grande, e o serviço se reciclava no meio.
        with self.db.read() as conn:
            mine = self._mine(conn)
            for user, kind, at, outcome in self._rows(
                conn,
                select(
                    webhooks.c.user_id,
                    revisions.c.kind,
                    revisions.c.created_at,
                    revisions.c.outcome,
                )
                .select_from(revisions.join(webhooks, webhooks.c.id == revisions.c.webhook_id))
                .where(
                    mine,
                    revisions.c.created_at >= since,
                    revisions.c.created_at < now,
                ),
            ):
                if user is not None and user == test_user:
                    continue
                d = day_rows[_day_name(at // DAY_MS)]
                d["revisoes"] += 1
                d["replays"] += kind == "replay"
                per_minute[at // 60_000] += 1
                if at >= recent_hours:
                    hours[_hour_name(at // HOUR_MS)]["revisoes"] += 1
                clients[client_of(user)]["revisoes"] += 1
                superseded += outcome == "superseded"

            created_at = (
                select(func.max(revisions.c.created_at))
                .where(
                    revisions.c.webhook_id == attempts.c.webhook_id,
                    revisions.c.revision == attempts.c.revision,
                    revisions.c.created_at >= since,
                    revisions.c.created_at < now,
                )
                .scalar_subquery()
            )
            for a in self._rows(
                conn,
                select(
                    webhooks.c.user_id,
                    attempts.c.url_host,
                    attempts.c.attempt,
                    attempts.c.started_at,
                    attempts.c.duration_ms,
                    attempts.c.status_code,
                    attempts.c.success,
                    attempts.c.outcome,
                    case((attempts.c.success == 0, attempts.c.error)).label("error"),
                    case((attempts.c.success == 1, created_at)).label("created_at"),
                )
                .select_from(attempts.join(webhooks, webhooks.c.id == attempts.c.webhook_id))
                .where(
                    mine,
                    attempts.c.started_at >= since,
                    attempts.c.started_at < now,
                )
                .order_by(attempts.c.started_at),
            ):
                user, host, number, at, took, status, success, outcome, error, rev_at = a
                if user is not None and user == test_user:
                    continue
                if number > 1:
                    extra += 1
                    recovered += outcome == "delivered"
                d = day_rows[_day_name(at // DAY_MS)]
                h = hosts[host_of(host)]
                d["tentativas"] += 1
                h["tentativas"] += 1
                d["_dur"].append(took)
                h["_dur"].append(took)
                if number == 1:
                    h["primeiras"] += 1
                    h["primeira_ok"] += bool(success)
                if status is not None:
                    h["http"][str(status)] += 1
                if at >= recent_hours:
                    hours[_hour_name(at // HOUR_MS)]["tentativas"] += 1
                if outcome == "superseded":
                    d["substituidas_em_voo"] += 1
                    continue
                c = clients[client_of(user)]
                if success:
                    end = at + took
                    d["entregues"] += 1
                    h["entregues"] += 1
                    c["entregues"] += 1
                    h["_tent_entrega"].append(number)
                    if rev_at is not None:
                        for row in (d, h, c):
                            row["_lags"].append(end - rev_at)
                    if h["_run"] is not None:  # fim de um período fora
                        first, count = h["_run"]
                        h["_outages"].append({"falhas": count, "segundos": (end - first) / 1000})
                        h["_run"] = None
                    continue
                klass = error_class(status, error) or "outro"
                d["falhas"] += 1
                h["falhas"] += 1
                c["falhas"] += 1
                d["classes"][klass] += 1
                h["classes"][klass] += 1
                if at >= recent_hours:
                    hours[_hour_name(at // HOUR_MS)]["falhas"] += 1
                first, count = h["_run"] or (at, 0)
                h["_run"] = (first, count + 1)

            day = (webhooks.c.finished_at // DAY_MS).label("day")
            for number, status, user, count in conn.execute(
                select(day, webhooks.c.status, webhooks.c.user_id, func.count())
                .where(
                    mine,
                    webhooks.c.status.in_((DELIVERED, EXPIRED, CANCELLED)),
                    webhooks.c.finished_at >= since,
                    webhooks.c.finished_at < now,
                )
                .group_by(day, webhooks.c.status, webhooks.c.user_id)
            ):
                if user is not None and user == test_user:
                    continue
                d = day_rows[_day_name(int(number))]
                if status == "expired":
                    d["expiradas"] += count
                    clients[client_of(user)]["expiradas"] += count
                elif status == "cancelled":
                    d["canceladas"] += count
            load = None if historical else self._load(conn, mine, since, now, test_user)

        def close_day(row: dict[str, Any]) -> dict[str, Any]:
            lags, dur = row.pop("_lags"), row.pop("_dur")
            row["atraso_ate_entrega_s"] = _pct(lags, 0.5, 0.95, 0.99, conv=_seconds)
            row["duracao_envio_ms"] = _pct(dur, 0.5, 0.95, digits=0, conv=int)
            row["classes"] = dict(row["classes"].most_common())
            return row

        dests = []
        for name, h in hosts.items():
            run = h.pop("_run")
            outages = h.pop("_outages")
            if run is not None:
                outages.append(
                    {"falhas": run[1], "segundos": (now - run[0]) / 1000, "aberto": True}
                )
            dur, lags, tries = h.pop("_dur"), h.pop("_lags"), h.pop("_tent_entrega")
            dests.append(
                {
                    "destino": name,
                    **{k: h[k] for k in ("tentativas", "entregues", "falhas")},
                    "taxa_falha": round(h["falhas"] / h["tentativas"], 4)
                    if h["tentativas"]
                    else None,
                    "primeiras_tentativas": h["primeiras"],
                    "primeiras_com_sucesso": h["primeira_ok"],
                    "acerto_na_primeira": round(h["primeira_ok"] / h["primeiras"], 4)
                    if h["primeiras"]
                    else None,
                    "tentativas_por_entrega": _pct(tries, 0.5, 0.95, digits=0)
                    | {"max": max(tries, default=None)},
                    "atraso_ate_entrega_s": _pct(lags, 0.5, 0.95, conv=_seconds),
                    "duracao_envio_ms": _pct(dur, 0.5, 0.95, digits=0, conv=int),
                    "classes": dict(h["classes"].most_common()),
                    "http": dict(h["http"].most_common(8)),
                    "periodos_fora": {
                        "quantos": len(outages),
                        "maior_s": round(max((o["segundos"] for o in outages), default=0), 1),
                        "aberto_agora": any(o.get("aberto") for o in outages),
                    },
                }
            )
        dests.sort(key=lambda x: (-x["falhas"], -x["tentativas"]))
        cli = [
            {
                "cliente": name,
                **{k: c[k] for k in ("revisoes", "entregues", "falhas", "expiradas")},
                "atraso_ate_entrega_s": _pct(c["_lags"], 0.5, 0.95, conv=_seconds),
            }
            for name, c in clients.items()
        ]
        cli.sort(key=lambda x: (-x["falhas"], -x["revisoes"]))

        if load is None:
            return {
                "janela": {"dias": days, "desde": _iso(since), "ate": _iso(now)},
                "por_dia": [close_day(day_rows[k]) for k in sorted(day_rows)],
                "destinos": dests,
            }
        with self.db.read() as conn:
            single = conn.execute(select(func.count()).select_from(sources)).scalar_one() == 1
        current = self.alerts.summary_snapshot() if single else self.stats.summary(scoped=True)
        pending = current["pending"]
        degraded = self.degraded_hosts() if single else None
        return {
            "versao": __version__,
            "backend": self.db.dialect,
            "gerado_em": _iso(now),
            "janela": {"dias": days, "desde": _iso(since), "ate": _iso(now)},
            "configuracao": self.config(),
            "agora": {
                "pendentes": {
                    k: pending[k]
                    for k in (
                        "total",
                        "due",
                        "in_flight",
                        "retrying",
                        "expiring_soon",
                        "oldest_age_seconds",
                        "oldest_due_lag_seconds",
                        "max_attempts",
                    )
                },
                "alertas": [self._alert(a) for a in self.alerts.snapshot()] if single else [],
                "inclui_saude_global": single,
                "workers": [
                    {
                        "modo": w["mode"],
                        "versao": w.get("version"),
                        "vivo": w["alive"],
                        "em_transito": w["in_flight"],
                        "heartbeat_s": w.get("heartbeat_age_seconds"),
                    }
                    for w in (current["workers"] if single else [])
                ],
                "destinos_degradados": None
                if degraded is None
                else [
                    {
                        "destino": self.alias("destino", d["host"]),
                        "falhas_seguidas": d["failures"],
                        "desde": _iso(d["since"]),
                        "proximo_teste": _iso(d["next_test_at"]),
                    }
                    for d in degraded
                ],
                "spool": None
                if not single or self.spool is None
                else {
                    k: v
                    for k, v in self.spool.stats().items()
                    if k in ("pending", "oldest_age_seconds", "rejected_last_24h", "size_bytes")
                },
                "banco_bytes": self.stats.db_size_bytes() if single else None,
            },
            "eficiencia": {"entregas_recuperadas": recovered, "tentativas_extras": extra},
            "por_dia": [close_day(day_rows[k]) | {"dia": k} for k in sorted(day_rows)],
            "por_hora_ultimas_48h": [
                {"hora": k, **{n: hours[k][n] for n in ("revisoes", "tentativas", "falhas")}}
                for k in sorted(hours)
            ],
            "carga": {
                "revisoes_por_minuto": _pct(per_minute.values(), 0.5, 0.95, digits=0)
                | {"max": max(per_minute.values(), default=0)},
                "revisoes_por_chave": _pct(load.per_key, 0.5, 0.95, digits=0)
                | {"max": max(load.per_key, default=0)},
                "revisoes_substituidas": superseded,
                "payload_caracteres": _pct(load.sizes, 0.5, 0.95, digits=0)
                | {"max": max(load.sizes, default=None)},
            },
            "destinos": dests,
            "clientes": cli,
            "ignorados_por_motivo": {k: int(v) for k, v in load.ignored_by.items()},
        }

    def _alert(self, a: Any) -> dict[str, Any]:
        """Alertas por destino ou cliente levam o host ou o user_id no id e no título."""
        kind, _, subject = a.id.partition(":")
        out: dict[str, Any] = {"id": kind, "severidade": a.severity, "desde": _iso(a.since)}
        if not subject:
            out["titulo"] = a.title
        elif kind.startswith("client"):
            out["cliente"] = self.alias("cliente", subject)
        elif kind.startswith("destination"):
            out["destino"] = self.alias("destino", subject)
        # outro alerta com alvo: fica só o tipo (o alvo poderia identificar alguém)
        return out

    # ------------------------------------------------------------ eventos
    def events(
        self,
        kind: str,
        days: int,
        cursor: int,
        limit: int,
        *,
        end: int | None = None,
        destination: str | None = None,
        client: str | None = None,
        key: str | None = None,
        klass: str | None = None,
    ) -> dict[str, Any]:
        """Uma página de eventos anonimizados, do mais antigo para o mais novo (por id)."""
        now = self.clock.now_ms() + 1 if end is None else end
        since = now - days * DAY_MS
        rows: Sequence[Any]
        with self.db.read() as conn:
            filters = [webhooks.c.source_id == source_id.get()]
            for name, column, alias in (
                (
                    "destino",
                    attempts.c.url_host if kind == "tentativas" else webhooks.c.url_host,
                    destination,
                ),
                ("cliente", webhooks.c.user_id, client),
                ("chave", webhooks.c.key, key),
            ):
                if alias is not None:
                    candidates = select(column).where(webhooks.c.source_id == source_id.get())
                    if column is attempts.c.url_host:
                        candidates = candidates.select_from(attempts.join(webhooks))
                    matches = [
                        value
                        for (value,) in conn.execute(candidates.distinct())
                        if self.alias(name, value) == alias
                    ]
                    filters.append(column.in_(matches))
            if klass is not None:
                filters.append(error_class_expr(attempts.c.status_code, attempts.c.error) == klass)
            if kind == "tentativas":
                rows = conn.execute(
                    select(
                        attempts.c.id,
                        attempts.c.revision,
                        attempts.c.attempt,
                        attempts.c.url_host,
                        attempts.c.started_at,
                        attempts.c.duration_ms,
                        attempts.c.status_code,
                        attempts.c.success,
                        attempts.c.outcome,
                        attempts.c.error,
                        webhooks.c.key,
                        webhooks.c.user_id,
                    )
                    .select_from(attempts.join(webhooks, webhooks.c.id == attempts.c.webhook_id))
                    .where(
                        attempts.c.started_at >= since,
                        attempts.c.started_at < now,
                        attempts.c.id > cursor,
                        *filters,
                    )
                    .order_by(attempts.c.id)
                    .limit(limit)
                ).all()
                items = [
                    {
                        "id": r.id,
                        "chave": self.alias("chave", r.key),
                        "rev": r.revision,
                        "n": r.attempt,
                        "destino": self.alias("destino", r.url_host),
                        "cliente": self.alias("cliente", r.user_id),
                        "inicio": r.started_at,
                        "ms": r.duration_ms,
                        "http": r.status_code,
                        "ok": bool(r.success),
                        "resultado": r.outcome,
                        "classe": None if r.success else error_class(r.status_code, r.error),
                        "teste": self._is_test(r.user_id),
                    }
                    for r in rows
                ]
            elif kind == "revisoes":
                rows = conn.execute(
                    select(
                        revisions.c.id,
                        revisions.c.revision,
                        revisions.c.kind,
                        revisions.c.created_at,
                        revisions.c.outcome,
                        revisions.c.terminal,
                        webhooks.c.key,
                        webhooks.c.user_id,
                        webhooks.c.url_host,
                    )
                    .select_from(revisions.join(webhooks, webhooks.c.id == revisions.c.webhook_id))
                    .where(
                        revisions.c.created_at >= since,
                        revisions.c.created_at < now,
                        revisions.c.id > cursor,
                        *filters,
                    )
                    .order_by(revisions.c.id)
                    .limit(limit)
                ).all()
                items = [
                    {
                        "id": r.id,
                        "chave": self.alias("chave", r.key),
                        "rev": r.revision,
                        "tipo": r.kind,
                        "criada": r.created_at,
                        "resultado": r.outcome,
                        "terminal": bool(r.terminal),
                        "destino": self.alias("destino", r.url_host),
                        "cliente": self.alias("cliente", r.user_id),
                        "teste": self._is_test(r.user_id),
                    }
                    for r in rows
                ]
            else:
                rows = conn.execute(
                    select(
                        webhooks.c.id,
                        webhooks.c.key,
                        webhooks.c.user_id,
                        webhooks.c.url_host,
                        webhooks.c.status,
                        webhooks.c.revision,
                        webhooks.c.attempts,
                        webhooks.c.created_at,
                        webhooks.c.revision_created_at,
                        webhooks.c.finished_at,
                        webhooks.c.finish_reason,
                        webhooks.c.expires_at,
                        webhooks.c.terminal,
                        webhooks.c.policy,
                        func.length(webhooks.c.payload).label("size"),
                    )
                    .where(
                        webhooks.c.updated_at >= since,
                        webhooks.c.updated_at < now,
                        webhooks.c.id > cursor,
                        *filters,
                    )
                    .order_by(webhooks.c.id)
                    .limit(limit)
                ).all()
                items = [
                    {
                        "id": r.id,
                        "chave": self.alias("chave", r.key),
                        "destino": self.alias("destino", r.url_host),
                        "cliente": self.alias("cliente", r.user_id),
                        "status": r.status,
                        "motivo_fim": r.finish_reason,
                        "rev": r.revision,
                        "tentativas": r.attempts,
                        "criada": r.created_at,
                        "revisao_criada": r.revision_created_at,
                        "fim": r.finished_at,
                        "expira": r.expires_at,
                        "terminal": bool(r.terminal),
                        "politica": resolve(r.policy, self.settings).as_dict()
                        if r.policy
                        else None,
                        "payload_caracteres": r.size,
                        "teste": self._is_test(r.user_id),
                    }
                    for r in rows
                ]
        return {
            "schema_version": 1,
            "corte": now,
            "tipo": kind,
            # Os eventos são lidos na hora; o resumo pode ter até ANALYSIS_CACHE_SECONDS.
            "gerado_em": _iso(now),
            "desde": _iso(since),
            "itens": items,
            "proximo_cursor": items[-1]["id"] if len(items) == limit else None,
        }

    # ------------------------------------------------------------ documento para a IA
    def _cache_minutes(self) -> int:
        return max(1, round(self.settings.analysis_cache_seconds / 60))

    def document(self, base: str, days: int) -> str:
        s = self.summary(days)
        _, _, end = self._day_bounds()
        now = s["agora"]
        total = {
            k: sum(d[k] for d in s["por_dia"])
            for k in ("revisoes", "tentativas", "falhas", "entregues", "expiradas")
        }
        lines = [
            "# mensageiro: dados de produção para diagnóstico",
            "",
            f"Versão {s['versao']} ({s['backend']}), gerado em {s['gerado_em']}, janela de "
            f"{days} dia(s) desde {s['janela']['desde']}. Este link vale até {_iso(end)} e "
            "cada acesso fica registrado.",
            "",
            "O mensageiro recebe webhooks por `PUT /v1/webhooks/{chave}` e os entrega com "
            "retentativa, assinatura e prazo. Uma chave tem revisões (cada conteúdo novo); cada "
            "revisão tem tentativas de envio até dar certo, expirar ou ser substituída.",
            "",
            "## Privacidade",
            "",
            "Sem payload, secret, chave real, URL, label, nome de evento ou texto de erro. "
            "Destinos, clientes e chaves aparecem como apelidos estáveis (`destino-…`, "
            "`cliente-…`, `chave-…`); o operador sabe quem é quem. O `user_id` de teste fica fora "
            "dos agregados e marcado com `teste: true` nos eventos.",
            "",
            "## Dados",
            "",
            f"- Diagnóstico de 15 min em {base}/diagnostico.md e {base}/diagnostico.json",
            f"- Resumo completo (JSON): {base}/resumo.json?dias={days}",
            f"- Visão humana: {base}/painel?dias={days}",
            f"- Resumo compacto: {base}/compacto.md?dias={days}",
            f"- Dicionário de campos: {base}/schema.json",
            f"- Tentativas de envio: {base}/eventos.json?tipo=tentativas&dias={days}",
            f"- Revisões: {base}/eventos.json?tipo=revisoes&dias={days}",
            f"- Estado de cada chave: {base}/eventos.json?tipo=chaves&dias={days}",
            "",
            f"`dias` vai de 1 a {MAX_DAYS}. Os eventos vêm em páginas de até {PAGE_MAX} "
            "(`limite`); quando `proximo` não é nulo, abra esse endereço para a página seguinte. "
            "Instantes em milissegundos desde 1970 (UTC).",
            "",
            f"O resumo fica em cache por até {self._cache_minutes()} min e os eventos são lidos "
            "na hora: as contagens podem diferir um pouco. Cada resposta traz `gerado_em`; "
            "compare por ele.",
            "",
            "Campos das tentativas: `chave`, `rev`, `n` (número da tentativa), `destino`, "
            "`cliente`, `inicio`, `ms` (duração), `http`, `ok`, `resultado` (`delivered`, "
            "`failed`, `superseded`: substituída por revisão nova durante o envio) e `classe` "
            "(`http_4xx`, `http_5xx`, `http_429`, `http_410`, `http_3xx`, `timeout`, `conexao`, "
            "`dns`, `tls`, `bloqueado`, `outro`).",
            "",
            "## Agora",
            "",
            f"- Pendentes: {now['pendentes']['total']} (em retentativa "
            f"{now['pendentes']['retrying']}, vencidas {now['pendentes']['due']}, expiram em "
            f"breve {now['pendentes']['expiring_soon']}).",
            "- Alertas: "
            + (
                ", ".join(
                    " ".join(x for x in (a["id"], a.get("destino") or a.get("cliente")) if x)
                    + f" ({a['severidade']})"
                    for a in now["alertas"]
                )
                or (
                    "nenhum" if now["inclui_saude_global"] else "omitidos nesta visão por aplicação"
                )
            )
            + ".",
            "- Destinos degradados: "
            + (
                "não informado nesta visão"
                if now["destinos_degradados"] is None
                else (", ".join(d["destino"] for d in now["destinos_degradados"]) or "nenhum")
            )
            + ".",
            "",
            "## Na janela",
            "",
            f"- {total['revisoes']} revisões, {total['tentativas']} tentativas, "
            f"{total['falhas']} falhas, {total['entregues']} entregas, {total['expiradas']} "
            "expiradas.",
        ]
        worst = [d for d in s["destinos"] if d["falhas"]][:5]
        if worst:
            lines.append(
                "- Destinos com mais falhas: "
                + "; ".join(
                    f"{d['destino']} {d['falhas']}/{d['tentativas']} "
                    f"({', '.join(list(d['classes'])[:2])})"
                    for d in worst
                )
                + "."
            )
        lines += [
            "",
            "## Perguntas sugeridas",
            "",
            "1. O serviço está saudável? Há alertas, pendências antigas ou destinos degradados?",
            "2. Quais destinos e clientes concentram falhas, e de que classe? É problema do "
            "destino (4xx, 5xx, DNS, TLS) ou do serviço (timeout, atraso geral)?",
            "3. O atraso até a entrega (p95, p99) piorou de um dia para o outro? Coincide com "
            "mudança de versão ou de volume?",
            "4. A política de retentativa (`configuracao`) faz sentido para o que se vê? Quantas "
            "tentativas as entregas precisam, e quantas falhas se repetem sem chance de dar certo "
            "(ex.: 4xx persistente)? O `scripts/backtest.py` do repositório simula políticas "
            "alternativas com estes eventos.",
            "5. O volume (`carga`, `por_hora_ultimas_48h`) cabe com folga? Qual o pico por minuto?",
            "",
        ]
        return "\n".join(lines)
