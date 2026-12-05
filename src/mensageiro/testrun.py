"""Testes em produção (D-45): destinos ``test://`` e uma execução de cenários para o painel.

O worker resolve ``test://`` sem rede, com o mesmo caminho de uma entrega real (reserva, tentativa,
backoff, prazo, registro). Assim dá para ver no painel, num serviço em produção, como aparecem uma
entrega normal, uma instável, um erro persistente, um timeout e um aviso atrasado depois do estado
final, sem depender de um destino externo.

Destinos:

- ``test://ok``: responde 200;
- ``test://status/500``: responde o código do caminho (100 a 599);
- ``test://flaky/2``: 503 nas 2 primeiras tentativas, depois 200;
- ``test://timeout``: estoura o timeout da política (sem esperar de verdade);
- ``test://delay/2000``: espera 2.000 ms **de verdade** e responde 200 (até 60.000 ms; acima do
  timeout da política, vira timeout depois de esperar o timeout). Serve para provar a entrega
  ordenada (D-47) e a substituição de um pendente com um envio em voo.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from .policy import DeliveryOverrides
from .repository import AttemptResult, PutRequest

if TYPE_CHECKING:
    from .repository import Claim

SCHEME = "test"
KINDS = ("ok", "status", "flaky", "timeout", "delay")
MAX_DELAY_MS = 60_000


def is_test_url(url: str) -> bool:
    return urlsplit(url).scheme.lower() == SCHEME


def check_test_url(url: str) -> str | None:
    """Mensagem de erro se o destino de teste não existe; ``None`` se é válido."""
    parts = urlsplit(url)
    kind = (parts.hostname or "").lower()
    if kind not in KINDS:
        return f"destino de teste desconhecido; use test://{{{','.join(KINDS)}}}"
    arg = parts.path.strip("/")
    if kind == "status" and not (arg.isdigit() and 100 <= int(arg) <= 599):
        return "use test://status/<código entre 100 e 599>"
    if kind == "flaky" and arg and not (arg.isdigit() and int(arg) <= 100):
        return "use test://flaky/<falhas, até 100>"
    if kind == "delay" and not (arg.isdigit() and int(arg) <= MAX_DELAY_MS):
        return f"use test://delay/<milissegundos, até {MAX_DELAY_MS}>"
    return None


def delay_seconds(url: str) -> float:
    """Espera real de um ``test://delay/<ms>`` (0 para os outros destinos de teste)."""
    parts = urlsplit(url)
    arg = parts.path.strip("/")
    if (parts.hostname or "").lower() == "delay" and arg.isdigit():
        return min(int(arg), MAX_DELAY_MS) / 1000
    return 0.0


def simulate(claim: Claim, started_at: int) -> AttemptResult:
    """Resultado da tentativa num destino ``test://`` (sem rede)."""
    parts = urlsplit(claim.url)
    kind = (parts.hostname or "").lower()
    arg = parts.path.strip("/")
    attempt = claim.attempts + 1
    t0 = time.perf_counter()
    if kind == "timeout":
        timeout = claim.policy.timeout_seconds
        return AttemptResult(
            started_at=started_at,
            duration_ms=int(timeout * 1000),
            status_code=None,
            success=False,
            error=f"timeout após {timeout:g}s (destino de teste)",
        )
    if kind == "delay":
        waited = delay_seconds(claim.url)
        timeout = claim.policy.timeout_seconds
        if waited > timeout:
            return AttemptResult(
                started_at=started_at,
                duration_ms=int(timeout * 1000),
                status_code=None,
                success=False,
                error=f"timeout após {timeout:g}s (destino de teste)",
            )
        return AttemptResult(
            started_at=started_at,
            duration_ms=max(1, int(waited * 1000)),
            status_code=200,
            success=200 in claim.policy.success_status_codes,
            error=None
            if 200 in claim.policy.success_status_codes
            else "HTTP 200 (destino de teste)",
        )
    if kind == "ok":
        code: int | None = 200
    elif kind == "status" and arg.isdigit():
        code = int(arg)
    elif kind == "flaky":
        code = 503 if attempt <= int(arg or 1) else 200
    else:
        code = None
    duration = max(1, int((time.perf_counter() - t0) * 1000))
    if code is None:
        return AttemptResult(
            started_at=started_at,
            duration_ms=duration,
            status_code=None,
            success=False,
            error=f"destino de teste desconhecido: {claim.url}",
        )
    success = code in claim.policy.success_status_codes
    return AttemptResult(
        started_at=started_at,
        duration_ms=duration,
        status_code=code,
        success=success,
        error=None if success else f"HTTP {code} (destino de teste)",
        response_excerpt=None if success else f"resposta simulada {code}",
    )


# ------------------------------------------------------------------ cenários
SCENARIOS: dict[str, str] = {
    "ok": "entregue na primeira tentativa",
    "instavel": "duas falhas (HTTP 503) e entregue na terceira tentativa, em ~10 s",
    "erro": "HTTP 500 em toda tentativa; expira em ~1 min",
    "timeout": "timeout em toda tentativa; expira em ~1 min",
    "terminal": "entregue com estado final; um aviso atrasado vira ignorado",
}


def run_id(now_ms: int) -> str:
    return time.strftime("%Y%m%dT%H%M%S", time.gmtime(now_ms / 1000))


def scenario_requests(user_id: str, run: str) -> list[PutRequest]:
    """PUTs de uma execução, na ordem em que devem ser aplicados."""
    short_retry = DeliveryOverrides(retry_schedule=[5])
    failing = DeliveryOverrides(retry_schedule=[10], ttl_seconds=60, timeout_seconds=2)
    labels = {"origem": "teste", "execucao": run}

    def req(name: str, url: str, **kw: Any) -> PutRequest:
        payload = {"teste": True, "cenario": name, "execucao": run, **kw.pop("extra", {})}
        return PutRequest(
            key=f"{user_id}:{name}-{run}",
            url=url,
            payload=payload,
            user_id=user_id,
            labels=labels,
            event=kw.pop("event", f"teste.{name}"),
            **kw,
        )

    return [
        req("ok", "test://ok"),
        req("instavel", "test://flaky/2", delivery=short_retry),
        req("erro", "test://status/500", delivery=failing),
        req("timeout", "test://timeout", delivery=failing),
        req(
            "terminal",
            "test://ok",
            event="teste.entregue",
            source_version=2,
            terminal=True,
            extra={"estado": "entregue"},
        ),
        # Aviso atrasado depois do estado final: vira ignorado (painel › Ignorados).
        req(
            "terminal",
            "test://ok",
            event="teste.executando",
            source_version=3,
            extra={"estado": "executando"},
        ),
    ]


def summary(user_id: str, run: str, requests: list[PutRequest]) -> dict[str, Any]:
    return {
        "user_id": user_id,
        "run": run,
        "keys": sorted({r.key for r in requests}),
        "scenarios": SCENARIOS,
    }
