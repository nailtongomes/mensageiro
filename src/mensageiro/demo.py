"""Servidor de demonstração com dados fictícios (``mensageiro demo``).

Sobe o mesmo ``serve`` de produção, num banco SQLite descartável (``<DATA_DIR>/demo``), e popula
pela API pública situações reais do fluxo de pedidos. Os destinos são ``test://`` (D-45): nada
sai para a rede. Uma thread segue criando pedidos novos, para o painel ter movimento.

    docker build -t mensageiro:dev .
    docker run --rm -p 8080:8080 mensageiro:dev demo
    # painel: http://localhost:8080/dashboard  (token: demo)

Não use em produção: o token é fixo e o IP do cliente vem de um cabeçalho que qualquer um forja
(só para mostrar a aba Bloqueios).
"""

from __future__ import annotations

import logging
import os
import shutil
import sys
import threading
import time
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx

log = logging.getLogger(__name__)

BRT = timezone(timedelta(hours=-3))
DEMO_IP_HEADER = "x-demo-client-ip"
CLIENTS = {
    "101": "Escritório Andrade",
    "102": "Silva & Costa",
    "103": "Moura Advocacia",
    "104": "Lima Associados",
    "105": "Cliente desativado",
}


class Seeder:
    def __init__(self, base: str, token: str) -> None:
        self.http = httpx.Client(
            base_url=base, headers={"authorization": f"Bearer {token}"}, timeout=30
        )
        self.base = base
        self.t = datetime.now(BRT).replace(microsecond=0) - timedelta(hours=2)
        self.order_id = 7000

    def ts(self, minutes: float = 0) -> str:
        return (self.t + timedelta(minutes=minutes)).isoformat()

    def put(
        self,
        user: str,
        order: int,
        status: str,
        minutes: float,
        url: str = "test://ok",
        terminal: bool = False,
        **extra: Any,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "url": url,
            "user_id": user,
            "event": f"order.{status}",
            "source_version": self.ts(minutes),
            "terminal": terminal,
            "labels": {"court": "TJRN-1G-PJE", "cliente": CLIENTS[user]},
            "sensitive_paths": ["verify_code", "data.signer_adv_cpf"],
            "payload": {
                "status": "success",
                "message": f"Petição {status}.",
                "verify_code": "vc-demo",
                "data": {
                    "id": order,
                    "task_status": status,
                    "court_acronym": "TJRN-1G-PJE",
                    "cnj_number": f"0801{order:03d}-93.2022.8.20.5133",
                    "signer_adv_cpf": "000.000.000-00",
                    "updated_at": self.ts(minutes),
                },
            },
            **extra,
        }
        r = self.http.put(f"/v1/webhooks/{user}:{order}", json=body)
        if r.status_code >= 400 and r.status_code != 409:
            log.warning("demo: PUT %s:%s -> %s %s", user, order, r.status_code, r.text[:200])
        return dict(r.json()) if r.content else {}

    def wait_ready(self) -> None:
        for _ in range(120):
            try:
                if self.http.get("/health").status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            time.sleep(0.5)
        raise RuntimeError("o servidor da demo não respondeu em /health")

    def seed(self) -> dict[str, Any]:
        failing = {"retry_schedule": [20, 60, 300], "ttl_seconds": 3600}
        # 101: fluxo completo; só o estado mais novo de cada pedido é enviado (entregue, final).
        for n in range(1, 7):
            self.put("101", 7000 + n, "pendente", n)
            self.put("101", 7000 + n, "executando", n + 3)
            self.put("101", 7000 + n, "entregue", n + 9, terminal=True)
        # 102: endpoint do cliente fora do ar: em retentativa (alerta por cliente após 30 min).
        for n in range(1, 7):
            self.put("102", 7100 + n, "executando", n, url="test://status/502", delivery=failing)
        # 103: instável, entregue na terceira tentativa; e um aviso atrasado depois do final.
        for n in range(1, 4):
            self.put(
                "103",
                7200 + n,
                "entregue",
                n + 5,
                url="test://flaky/2",
                terminal=True,
                delivery={"retry_schedule": [5]},
            )
        # 104: destino lento (envio em voo visível) e um que expira na primeira falha.
        for n in range(1, 3):
            self.put("104", 7300 + n, "executando", n, url="test://delay/4000")
        self.put("104", 7310, "pendente", 1, url="test://status/500", delivery={"max_attempts": 1})
        # 105: cliente desativou a integração: pendentes abortados em lote.
        for n in range(1, 4):
            self.put("105", 7400 + n, "pausado", n, url="test://status/503", delivery=failing)

        time.sleep(3)  # primeiras entregas e falhas
        ignored = [
            self.put("103", 7200 + n, "executando", n + 5).get("ignored_id") for n in range(1, 4)
        ]
        self.http.post(f"/v1/ignored/{ignored[1]}/dismiss", json={"note": "demo: reenvio antigo"})
        self.http.post("/v1/bulk/abort?user_id=105", json={"note": "demo: integração desativada"})
        self.http.post("/v1/test-run")
        # Painel compartilhado do cliente 101, um IP em observação (token errado três vezes) e
        # um banido à mão (D-58).
        share = self.http.post("/v1/shares/101").json()
        for _ in range(3):
            self.http.put(
                "/v1/webhooks/x:1",
                json={},
                headers={"authorization": "Bearer chave-errada", DEMO_IP_HEADER: "203.0.113.7"},
            )
        self.http.post("/v1/bans/198.51.100.23")
        return {"share": share.get("url") or f"{self.base}{share.get('path', '')}"}

    def live(self, stop: threading.Event) -> None:
        """Pedidos novos a cada poucos segundos: pendente, executando (em voo) e entregue."""
        minutes = 200.0
        while not stop.wait(4):
            self.order_id += 1
            n = self.order_id
            user = ("101", "103", "104")[n % 3]
            try:
                self.put(user, n, "pendente", minutes)
                stop.wait(2)
                self.put(user, n, "executando", minutes + 1, url="test://delay/1500")
                stop.wait(3)
                done = "entregue" if n % 5 else "falhou"
                self.put(user, n, done, minutes + 2, terminal=done == "entregue")
            except httpx.HTTPError:
                pass
            minutes += 3


def run_demo(token: str = "demo", keep: bool = False) -> None:  # noqa: S107 - demo
    from .cli import _run_http, _setup_logging
    from .config import Settings

    base_dir = Path(os.environ.get("MENSAGEIRO_DATA_DIR", "./data")) / "demo"
    if base_dir.exists() and not keep:
        shutil.rmtree(base_dir)
    base_dir.mkdir(parents=True, exist_ok=True)
    defaults = {
        "MENSAGEIRO_DEMO": "true",
        "MENSAGEIRO_DATA_DIR": str(base_dir),
        "MENSAGEIRO_DATABASE_URL": f"sqlite:///{base_dir / 'demo.db'}",
        "MENSAGEIRO_API_TOKENS": token,
        "MENSAGEIRO_TEST_DESTINATIONS": "true",
        "MENSAGEIRO_TEST_CANARY_INTERVAL": "300",
        "MENSAGEIRO_CLIENT_IP_HEADER": DEMO_IP_HEADER,
        "MENSAGEIRO_INGEST_TOKENS": "demo-ingest-token-0001",
        "MENSAGEIRO_VERSION_TIE": "replace",
        "MENSAGEIRO_SUCCESS_STATUS_CODES": "200,201,202,204",
        "MENSAGEIRO_PUBLIC_URL": f"http://localhost:{os.environ.get('MENSAGEIRO_PORT', '8080')}",
        # Sem reciclagem (D-71): o supervisor substitui o processo (exec) e levaria junto a
        # thread que popula e alimenta a demo.
        "MENSAGEIRO_MAX_REQUESTS": "0",
        "MENSAGEIRO_MAX_RSS_MIB": "0",
    }
    forced = (
        "MENSAGEIRO_DATA_DIR",
        "MENSAGEIRO_DATABASE_URL",
        "MENSAGEIRO_DEMO",
        "MENSAGEIRO_MAX_REQUESTS",
        "MENSAGEIRO_MAX_RSS_MIB",
    )
    for name, value in defaults.items():
        if name in forced:
            os.environ[name] = value  # nunca o banco de produção
        else:
            os.environ.setdefault(name, value)
    settings = Settings()
    _setup_logging(settings.log_level)
    base = f"http://127.0.0.1:{settings.port}"
    stop = threading.Event()

    def seed() -> None:
        seeder = Seeder(base, settings.api_tokens[0])
        try:
            seeder.wait_ready()
            out = seeder.seed()
        except Exception:
            log.exception("demo: falha ao popular os dados")
            return
        started = datetime.now(UTC).strftime("%H:%M:%S UTC")
        print(
            "\n"
            "  ┌─ mensageiro DEMO (dados fictícios, destinos test://, sem rede) ─────────\n"
            f"  │ Painel:        http://localhost:{settings.port}/dashboard\n"
            f"  │ Token:         {settings.api_tokens[0]}\n"
            f"  │ Link do cliente 101 (painel compartilhado): {out['share']}\n"
            f"  │ API (OpenAPI): http://localhost:{settings.port}/docs\n"
            f"  │ Populado às {started}; pedidos novos chegam a cada ~10 s.\n"
            "  └────────────────────────────────────────────────────────────────────────\n",
            file=sys.stderr,
            flush=True,
        )
        seeder.live(stop)

    threading.Thread(target=seed, name="demo-seed", daemon=True).start()
    try:
        _run_http(settings, run_worker=True)
    finally:
        stop.set()
