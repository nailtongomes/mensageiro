"""Cliente do FlaskHub para o mensageiro (issues #10 e #13). Sem dependência de Flask: só ``httpx``.

O FlaskHub chama ``publish(order)`` **depois do commit** de cada mudança de ``task_status``. A
chamada nunca levanta exceção e nunca espera mais que o timeout curto: o que não puder ser
confirmado agora vai para o outbox (no FlaskHub, ``TempData(category='mensageiro-outbox')`` com
``unique_key = 'mensageiro:{user_id}:{order_id}'``), e o job ``drain_outbox`` repete depois.

Decisões aplicadas (docs/integracao-flask.md):

- chave ``{user_id}:{order_id}``;
- versão = data de atualização do pedido (``updated_at``), enviada como data RFC 3339 com fuso
  (D-46); o mensageiro converte, compara e decide qual aviso é o mais novo. Pedidos sem
  ``updated_at`` usam ``status_version`` (modelo antigo, inteiro);
- empate (mesma data, conteúdo diferente) resolvido pelo mensageiro: ``on_version_tie:
  "replace"``, vence o último a chegar (D-46). O FlaskHub não guarda versões nem envios anteriores;
- entrega ordenada por chave (D-47, padrão no mensageiro): o cliente final nunca recebe dois
  estados do mesmo pedido ao mesmo tempo;
- ``terminal`` só em ``entregue`` e ``cancelado`` (``falhou`` volta com "restaurar"). Pedido
  encerrado não reabre: um pedido novo é uma chave nova;
- ``entregue`` leva o pedido serializado (``Order.serialize``) em ``data.order``, protegido
  inteiro como subárvore sensível; se o mensageiro recusar pelo tamanho (413, ou 400 de payload
  acima do limite), o mesmo aviso sai sem o serializado;
- ``verify_code`` e CPF como campos protegidos (D-36): cifrados e mascarados no mensageiro;
- sucesso no cliente final com 200, 201, 202 ou 204;
- transições em massa pela rota de lote (D-37), um item por pedido;
- link do painel do cliente (D-44): ``share_link(user_id)`` uma vez, guardado no FlaskHub.

Este arquivo é testado contra a API real em ``tests/test_flaskhub_client.py``.
"""

from __future__ import annotations

import copy
import html
import logging
import math
import time
from email.utils import parsedate_to_datetime
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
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
# O pedido serializado inteiro (tokens, CPFs dos clientes, resultados): subárvore protegida.
ORDER_PATH = "data.order"
SUCCESS_CODES = [200, 201, 202, 204]
# ``updated_at`` do FlaskHub é hora local sem fuso (brazil_date).
ORIGIN_TZ = timezone(timedelta(hours=-3))
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


# ---------------------------------------------------------------- versão
def rfc3339(value: datetime) -> str:
    """``updated_at`` → data RFC 3339 com fuso e microssegundos (D-46)."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=ORIGIN_TZ)
    return value.isoformat(timespec="microseconds")


def source_version_of(order: dict[str, Any]) -> str | int:
    updated = order.get("updated_at")
    if updated is not None:
        return rfc3339(updated) if isinstance(updated, datetime) else str(updated)
    return int(order["status_version"])


def version_number(version: str | int) -> int:
    """Versão como o mensageiro compara: inteiro, ou data em epoch µs."""
    if isinstance(version, int):
        return version
    parsed = datetime.fromisoformat(version.replace("Z", "+00:00"))
    return (parsed - _EPOCH) // timedelta(microseconds=1)


# ---------------------------------------------------------------- montagem do PUT
def message_for(order: dict[str, Any]) -> str:
    """``message`` sai do estado persistido (não de quem chamou): a mesma versão gera sempre o
    mesmo texto, então o fallback e uma reconciliação repetem o PUT sem 409."""
    base = MESSAGES.get(order["task_status"], f"Petição {order['task_status']}.")
    detail = order.get("last_result_msg")
    if order["task_status"] in ("falhou", "suporte") and detail:
        return f"{base} {detail}"
    return base


def build_put(order: dict[str, Any], lean: bool = False) -> tuple[str, dict[str, Any]] | None:
    """(chave, corpo) do PUT, ou None se o pedido não tem ``webhook_url``.

    ``order`` traz os campos persistidos da ``Order``: ``id``, ``user_id``, ``task_status``,
    ``updated_at`` (ou ``status_version``), ``integration_id``, ``court_acronym``,
    ``cnj_number``, ``signer_adv_cpf``, ``img_confirm_url``, ``img_error_url``,
    ``last_result_msg``, ``client_prefs`` e, no ``entregue``, ``serialized``
    (``Order.serialize()``). Com a versão por data, qualquer mudança no pedido muda a versão; o
    payload só precisa sair do estado persistido nessa data. ``lean``: sem o serializado.
    """
    prefs = order.get("client_prefs") or {}
    url = (prefs.get("webhook_url") or "").strip()
    if not url:
        return None
    status = order["task_status"]
    version = source_version_of(order)
    img_url = order.get("img_confirm_url") if status == "entregue" else order.get("img_error_url")
    key = f"{order['user_id']}:{order['id']}"
    body = {
        "url": url,
        "user_id": str(order["user_id"]),
        "source_version": version,
        # Mesma data com outro conteúdo (dois estados no mesmo segundo): vence o último.
        "on_version_tie": "replace",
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
            },
        },
    }
    data = body["payload"]["data"]
    if isinstance(version, int):
        data["status_version"] = version
    else:
        data["updated_at"] = version
    if status == "entregue" and order.get("serialized") is not None and not lean:
        data["order"] = order["serialized"]
        body["sensitive_paths"] = [*SENSITIVE_PATHS, ORDER_PATH]
    return key, body


def lean_body(body: dict[str, Any]) -> dict[str, Any] | None:
    """O mesmo aviso sem o pedido serializado (payload grande demais), ou None se já é enxuto."""
    if "order" not in body["payload"].get("data", {}):
        return None
    lean = copy.deepcopy(body)
    del lean["payload"]["data"]["order"]
    lean["sensitive_paths"] = [p for p in lean.get("sensitive_paths", []) if p != ORDER_PATH]
    return lean


# ---------------------------------------------------------------- decisão por resposta
class Action(StrEnum):
    DONE = "done"  # o mensageiro tem esta versão ou uma mais nova: apague do outbox
    OUTBOX = "outbox"  # falha temporária: guarde (ou mantenha) no outbox e tente depois
    ALERT = "alert"  # erro do FlaskHub (corpo/URL inválidos, payload grande demais)


@dataclass
class Decision:
    key: str
    action: Action
    status_code: int | None = None
    detail: str = ""
    retry_after: float | None = None
    # Recusado pelo tamanho (413, ou 400 de payload acima do limite): repetir não adianta;
    # o cliente reenvia sem o pedido serializado.
    too_large: bool = False


def classify(
    key: str, version: str | int, status: int | None, data: Any, detail: str = ""
) -> Decision:
    """O que fazer com cada resposta do mensageiro."""
    if status in (200, 201, 202):
        # 200 com "ignored": a chave já está fechada (terminal); guardado no painel › Ignorados.
        return Decision(key, Action.DONE, status)
    if status == 409:
        current = data.get("current_source_version") if isinstance(data, dict) else None
        if current is not None and current > version_number(version):
            return Decision(key, Action.DONE, status, f"mensageiro já tem a versão {current}")
        # Mesma versão e o serviço não resolveu o empate (mensageiro antigo ou VERSION_TIE
        # estrito): não descarta o aviso; fica no outbox e é repetido.
        return Decision(key, Action.OUTBOX, status, f"409 na versão {version}: {data}")
    message = str(data.get("message", "")) if isinstance(data, dict) else ""
    if status == 413 or (status == 400 and "payload maior" in message):
        return Decision(key, Action.ALERT, status, f"payload grande demais: {data}", too_large=True)
    if status in (400, 422):
        return Decision(key, Action.ALERT, status, f"recusado: {data}")
    # Sem resposta, 401, 403, 429, 5xx: temporário do ponto de vista do FlaskHub.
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
    # base_url do mensageiro e Authorization: Bearer. publish/publish_many aceitam
    # publisher da aplicação ou token global de MENSAGEIRO_API_TOKENS (aplicação 1).
    # share_link exige token global administrativo em um cliente separado.
    http: httpx.Client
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
            decision, body = self.send_or_lean(key, body)
        except Exception as exc:  # nunca derruba a rota de pedido
            decision = Decision(key, Action.OUTBOX, None, f"{type(exc).__name__}: {exc}")
        self._apply(decision, body)
        return decision

    def send_or_lean(self, key: str, body: dict[str, Any]) -> tuple[Decision, dict[str, Any]]:
        """PUT; se recusado pelo tamanho, repete sem o pedido serializado."""
        decision = self.send(key, body)
        if decision.too_large:
            lean = lean_body(body)
            if lean is not None:
                log.warning("mensageiro: %s grande demais, enviando sem o serializado", key)
                return self.send(key, lean), lean
        return decision, body

    def share_link(self, user_id: str | int) -> str:
        """Gera o link só leitura do painel deste cliente (D-44) e devolve a URL completa.

        Gerar de novo **substitui** o link anterior: chame uma vez e guarde a URL no FlaskHub
        (ex.: ``client_prefs["mensageiro_share_url"]``). Exige token global administrativo
        de ``MENSAGEIRO_API_TOKENS``; um token de aplicação ``publisher`` recebe 403.
        Use outra instância com credencial administrativa. Para outra aplicação,
        configure nela ``X-Mensageiro-Source-Id`` com o ID desejado."""
        resp = self.http.post(f"/v1/shares/{user_id}", timeout=_t(self.timeout))
        resp.raise_for_status()
        return str(resp.json()["url"])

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
        out = []
        for decision, (key, body) in zip(decisions, items, strict=True):
            if decision.too_large and lean_body(body) is not None:
                decision, body = self.send_or_lean(key, body)
            self._apply(decision, body)
            out.append(decision)
        return out

    def send(self, key: str, body: dict[str, Any]) -> Decision:
        """Um PUT; respeita o circuit breaker. Usado pelo PUT imediato e pelo job do outbox."""
        version = body["source_version"]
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
                Decision(k, Action.OUTBOX, resp.status_code, f"lote: HTTP {resp.status_code}",
                         retry_after=_retry_after(resp))
                for k, _ in items
            ]
        self.breaker.success()
        results = resp.json()["results"]
        return [
            classify(k, b["source_version"], r["status_code"], r)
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
    temporárias; alerta e apaga os erros do FlaskHub (repetir não resolve). Grande demais:
    repete sem o pedido serializado. Para no primeiro 503/circuito aberto: o mensageiro pediu
    espera (``Retry-After``).
    """
    counts = {"done": 0, "kept": 0, "alert": 0}
    for entry in entries:
        decision, entry.body = client.send_or_lean(entry.key, entry.body)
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


def iframe_html(share_url: str, height: int = 720) -> str:
    """Trecho para o painel do FlaskHub mostrar as entregas do cliente (link de ``share_link``)."""
    src = html.escape(share_url, quote=True)
    return (
        f'<iframe src="{src}?tema=claro" style="width:100%;height:{int(height)}px;border:0" '
        'loading="lazy" referrerpolicy="no-referrer" title="Entregas de webhooks"></iframe>'
    )


def _t(timeout: httpx.Timeout | None) -> Any:
    return httpx.USE_CLIENT_DEFAULT if timeout is None else timeout


def _json(resp: httpx.Response) -> Any:
    try:
        return resp.json()
    except ValueError:
        return {"text": resp.text[:200]}


def _retry_after(resp: httpx.Response) -> float | None:
    value = resp.headers.get("retry-after")
    if value is None:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            when = parsedate_to_datetime(value)
            if when.tzinfo is None:
                return None
            seconds = max(0.0, when.timestamp() - time.time())
        except (ValueError, TypeError, OverflowError):
            return None
    return seconds if math.isfinite(seconds) and seconds >= 0 else None
