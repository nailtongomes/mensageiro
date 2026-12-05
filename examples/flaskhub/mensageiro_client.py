"""Cliente do FlaskHub para o mensageiro (issue #10). Sem dependência de Flask: só ``httpx``.

O FlaskHub chama ``publish(order)`` **depois do commit** de cada mudança de ``task_status``. A
chamada nunca levanta exceção e nunca espera mais que o timeout curto: o que não puder ser
confirmado agora vai para o outbox (no FlaskHub, ``TempData(category='mensageiro-outbox')`` com
``unique_key = 'mensageiro:{user_id}:{order_id}'``), e o job ``drain_outbox`` repete depois.

Decisões aplicadas (docs/integracao-flask.md):

- chave ``{user_id}:{order_id}``; ``source_version = status_version``;
- ``terminal`` só em ``entregue`` e ``cancelado`` (``falhou`` volta com "restaurar");
- payload legado + ``data.status_version``, função pura do estado persistido;
- ``verify_code`` e CPF como campos protegidos (D-36): cifrados e mascarados no mensageiro;
- sucesso no cliente final com 200, 201, 202 ou 204;
- transições em massa pela rota de lote (D-37), um item por pedido.

Este arquivo é testado contra a API real em ``tests/test_flaskhub_client.py``.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

import httpx

log = logging.getLogger(__name__)

TERMINAL = {"entregue", "cancelado"}
MESSAGES = {
    "pendente": "Petição na fila de protocolo.",
    "executando": "Petição em execução.",
    "suporte": "Petição em análise pelo suporte.",
    "pausado": "Petição pausada.",
    "falhou": "Não foi possível protocolar a petição.",
    "entregue": "Petição entregue com sucesso.",
    "cancelado": "Petição cancelada.",
}
SENSITIVE_PATHS = ["verify_code", "data.signer_adv_cpf"]
SUCCESS_CODES = [200, 201, 202, 204]


# ---------------------------------------------------------------- montagem do PUT
def message_for(order: dict[str, Any]) -> str:
    """``message`` sai do estado persistido (não de quem chamou): a mesma versão gera sempre o
    mesmo texto, então o fallback e uma reconciliação repetem o PUT sem 409."""
    base = MESSAGES.get(order["task_status"], f"Petição {order['task_status']}.")
    detail = order.get("last_result_msg")
    if order["task_status"] in ("falhou", "suporte") and detail:
        return f"{base} {detail}"
    return base


def build_put(order: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    """(chave, corpo) do PUT, ou None se o pedido não tem ``webhook_url``.

    ``order`` traz os campos persistidos da ``Order``: ``id``, ``user_id``, ``task_status``,
    ``status_version``, ``integration_id``, ``court_acronym``, ``cnj_number``,
    ``signer_adv_cpf``, ``img_confirm_url``, ``img_error_url``, ``last_result_msg`` e
    ``client_prefs``. Nada que mude sem subir ``status_version`` (ex.: ``updated_at``).
    """
    prefs = order.get("client_prefs") or {}
    url = (prefs.get("webhook_url") or "").strip()
    if not url:
        return None
    status = order["task_status"]
    version = int(order["status_version"])
    img_url = order.get("img_confirm_url") if status == "entregue" else order.get("img_error_url")
    key = f"{order['user_id']}:{order['id']}"
    body = {
        "url": url,
        "user_id": str(order["user_id"]),
        "source_version": version,
        "terminal": status in TERMINAL,
        "event": f"order.{status}",
        "labels": {"court": order.get("court_acronym") or "-"},
        "delivery": {"success_status_codes": SUCCESS_CODES},
        "sensitive_paths": SENSITIVE_PATHS,
        "payload": {
            "status": "success",
            "message": message_for(order),
            "verify_code": prefs.get("webhook_verify_code") or "",
            "data": {
                "id": order["id"],
                "integration_id": order.get("integration_id"),
                "task_status": status,
                "court_acronym": order.get("court_acronym"),
                "cnj_number": order.get("cnj_number"),
                "signer_adv_cpf": order.get("signer_adv_cpf"),
                "img_url": img_url or "",
                "status_version": version,
            },
        },
    }
    return key, body


# ---------------------------------------------------------------- decisão por resposta
class Action(StrEnum):
    DONE = "done"  # o mensageiro tem esta versão ou uma mais nova: apague do outbox
    OUTBOX = "outbox"  # falha temporária: guarde (ou mantenha) no outbox e tente depois
    ALERT = "alert"  # erro do FlaskHub (corpo/URL inválidos, versão igual com outro conteúdo)


@dataclass
class Decision:
    key: str
    action: Action
    status_code: int | None = None
    detail: str = ""
    retry_after: float | None = None


def classify(key: str, version: int, status: int | None, data: Any, detail: str = "") -> Decision:
    """Tabela da seção 3 da issue: o que fazer com cada resposta do mensageiro."""
    if status in (200, 201, 202):
        # 200 com "ignored": a chave já está fechada (terminal); guardado no painel › Ignorados.
        return Decision(key, Action.DONE, status)
    if status == 409:
        current = data.get("current_source_version") if isinstance(data, dict) else None
        if current is not None and current > version:
            return Decision(key, Action.DONE, status, f"mensageiro já tem a versão {current}")
        # Mesma versão com outro conteúdo: o pedido mudou sem subir status_version (bug).
        return Decision(key, Action.ALERT, status, f"409 na versão {version}: {data}")
    if status in (400, 422):
        return Decision(key, Action.ALERT, status, f"recusado: {data}")
    # Sem resposta, 401, 403, 413, 429, 5xx: temporário do ponto de vista do FlaskHub.
    return Decision(key, Action.OUTBOX, status, detail or f"HTTP {status}")


# ---------------------------------------------------------------- circuit breaker
@dataclass
class CircuitBreaker:
    """Por processo: depois de ``threshold`` falhas seguidas, pula o PUT imediato por
    ``cooldown`` segundos (vai direto ao outbox). Um mensageiro fora do ar não custa um
    timeout por requisição em cada webworker."""

    threshold: int = 5
    cooldown: float = 60.0
    clock: Callable[[], float] = time.monotonic
    failures: int = 0
    open_until: float = 0.0

    def allow(self) -> bool:
        return self.clock() >= self.open_until

    def success(self) -> None:
        self.failures = 0
        self.open_until = 0.0

    def failure(self) -> None:
        self.failures += 1
        if self.failures >= self.threshold:
            self.open_until = self.clock() + self.cooldown


# ---------------------------------------------------------------- cliente
SaveOutbox = Callable[[str, dict[str, Any], str], None]  # (chave, corpo, último erro)
Alert = Callable[[Decision], None]


@dataclass
class MensageiroClient:
    http: httpx.Client  # base_url do mensageiro e Authorization: Bearer <token de escrita>
    save_outbox: SaveOutbox
    alert: Alert = field(default=lambda d: log.error("mensageiro: %s %s", d.key, d.detail))
    breaker: CircuitBreaker = field(default_factory=CircuitBreaker)
    # Conexão 1 s e total 3 s: nenhuma rota de pedido espera mais que isso. None: o do ``http``.
    timeout: httpx.Timeout | None = field(default_factory=lambda: httpx.Timeout(3.0, connect=1.0))
    batch_timeout: httpx.Timeout | None = field(
        default_factory=lambda: httpx.Timeout(15.0, connect=1.0)
    )

    def publish(self, order: dict[str, Any]) -> Decision | None:
        """Depois do commit. Nunca levanta exceção. None: pedido sem ``webhook_url``."""
        built = build_put(order)
        if built is None:
            return None
        key, body = built
        try:
            decision = self.send(key, body)
        except Exception as exc:  # nunca derruba a rota de pedido
            decision = Decision(key, Action.OUTBOX, None, f"{type(exc).__name__}: {exc}")
        self._apply(decision, body)
        return decision

    def publish_many(self, orders: Iterable[dict[str, Any]]) -> list[Decision]:
        """Pausar/retomar por tribunal, cancelar e restaurar em massa: uma chamada de lote."""
        items = [b for b in (build_put(o) for o in orders) if b is not None]
        if not items:
            return []
        try:
            decisions = self.send_batch(items)
        except Exception as exc:
            decisions = [
                Decision(key, Action.OUTBOX, None, f"{type(exc).__name__}: {exc}")
                for key, _ in items
            ]
        for decision, (_, body) in zip(decisions, items, strict=True):
            self._apply(decision, body)
        return decisions

    def send(self, key: str, body: dict[str, Any]) -> Decision:
        """Um PUT; respeita o circuit breaker. Usado pelo PUT imediato e pelo job do outbox."""
        version = int(body["source_version"])
        if not self.breaker.allow():
            return Decision(key, Action.OUTBOX, None, "circuit breaker aberto")
        try:
            resp = self.http.put(f"/v1/webhooks/{key}", json=body, timeout=_t(self.timeout))
        except httpx.HTTPError as exc:
            self.breaker.failure()
            return Decision(key, Action.OUTBOX, None, f"{type(exc).__name__}: {exc}")
        decision = classify(key, version, resp.status_code, _json(resp))
        if decision.action is Action.OUTBOX:
            self.breaker.failure()
            decision.retry_after = _retry_after(resp)
        else:
            self.breaker.success()
        return decision

    def send_batch(self, items: list[tuple[str, dict[str, Any]]]) -> list[Decision]:
        if not self.breaker.allow():
            return [Decision(k, Action.OUTBOX, None, "circuit breaker aberto") for k, _ in items]
        try:
            resp = self.http.post(
                "/v1/webhooks:batch",
                json={"items": [{"key": k, **b} for k, b in items]},
                timeout=_t(self.batch_timeout),
            )
        except httpx.HTTPError as exc:
            self.breaker.failure()
            return [
                Decision(k, Action.OUTBOX, None, f"{type(exc).__name__}: {exc}") for k, _ in items
            ]
        if resp.status_code != 200:
            self.breaker.failure()
            return [
                Decision(k, Action.OUTBOX, resp.status_code, f"lote: HTTP {resp.status_code}")
                for k, _ in items
            ]
        self.breaker.success()
        results = resp.json()["results"]
        return [
            classify(k, int(b["source_version"]), r["status_code"], r)
            for (k, b), r in zip(items, results, strict=True)
        ]

    def _apply(self, decision: Decision, body: dict[str, Any]) -> None:
        if decision.action is Action.OUTBOX:
            self.save_outbox(decision.key, body, decision.detail)
        elif decision.action is Action.ALERT:
            self.alert(decision)


@dataclass
class OutboxEntry:
    key: str
    body: dict[str, Any]
    attempts: int = 0
    last_error: str = ""


def drain_outbox(
    client: MensageiroClient,
    entries: Iterable[OutboxEntry],
    delete: Callable[[str], None],
    update: Callable[[OutboxEntry], None],
) -> dict[str, int]:
    """Job do FlaskHub: repete o PUT guardado, com o mesmo corpo.

    Apaga com 2xx ou 409 de versão maior; mantém (com tentativas e erro) nas falhas
    temporárias; alerta e apaga os erros do FlaskHub (repetir não resolve). Para no primeiro
    503/circuito aberto: o mensageiro pediu espera (``Retry-After``).
    """
    counts = {"done": 0, "kept": 0, "alert": 0}
    for entry in entries:
        decision = client.send(entry.key, entry.body)
        if decision.action is Action.DONE:
            delete(entry.key)
            counts["done"] += 1
        elif decision.action is Action.ALERT:
            client.alert(decision)
            delete(entry.key)
            counts["alert"] += 1
        else:
            entry.attempts += 1
            entry.last_error = decision.detail
            update(entry)
            counts["kept"] += 1
            if decision.retry_after is not None or not client.breaker.allow():
                break
    return counts


def _t(timeout: httpx.Timeout | None) -> Any:
    return httpx.USE_CLIENT_DEFAULT if timeout is None else timeout


def _json(resp: httpx.Response) -> Any:
    try:
        return resp.json()
    except ValueError:
        return {"text": resp.text[:200]}


def _retry_after(resp: httpx.Response) -> float | None:
    value = resp.headers.get("retry-after")
    try:
        return float(value) if value is not None else None
    except ValueError:
        return None
