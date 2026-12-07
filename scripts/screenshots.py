#!/usr/bin/env python3
"""Gera prints do painel com dados de demonstração (usado pelo workflow do GitHub Pages).

Sobe o receptor de demonstração e um ``mensageiro serve`` com SQLite temporário, popula com
``scripts/demo_seed.py`` e chama ``scripts/screenshots.mjs`` (Playwright) para os prints.

Uso: uv run python scripts/screenshots.py <pasta_saida>
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOKEN = "demo-token"
READONLY_TOKEN = "demo-leitura"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def wait(url: str) -> None:
    for _ in range(100):
        try:
            urllib.request.urlopen(url, timeout=1)
            return
        except OSError:
            time.sleep(0.2)
    raise SystemExit(f"{url} não respondeu")


def main() -> None:
    out = Path(sys.argv[1] if len(sys.argv) > 1 else "screenshots").resolve()
    out.mkdir(parents=True, exist_ok=True)
    api_port, rx_port = free_port(), free_port()
    data = Path(tempfile.mkdtemp())
    env = {
        **os.environ,
        "MENSAGEIRO_API_TOKENS": TOKEN,
        "MENSAGEIRO_API_READONLY_TOKENS": READONLY_TOKEN,
        "MENSAGEIRO_DATA_DIR": str(data),
        "MENSAGEIRO_DATABASE_URL": f"sqlite:///{data}/demo.db",
        "MENSAGEIRO_PORT": str(api_port),
        "MENSAGEIRO_HOST": "127.0.0.1",
        "MENSAGEIRO_LOG_LEVEL": "warning",
        # Só para os prints: o IP de um "atacante" vem deste cabeçalho (aba Bloqueios, D-51).
        "MENSAGEIRO_CLIENT_IP_HEADER": "x-demo-client-ip",
        # Tokens curtos e sem PUBLIC_URL de propósito: o aviso de configuração não vai nos prints.
        "MENSAGEIRO_CONFIG_WARNINGS_IGNORE": "weak_token,public_url,encryption_key_in_volume,"
        "private_destinations",
        "MENSAGEIRO_BLOCK_PRIVATE_DESTINATIONS": "false",  # receptor local (D-57)
        "MENSAGEIRO_ANALYSIS_LINK": "true",  # link de análise (D-74), conferido pelo .mjs
    }
    procs = [
        subprocess.Popen(
            [sys.executable, str(ROOT / "examples/demo_receiver.py")],
            env={**os.environ, "PORT": str(rx_port)},
            stdout=subprocess.DEVNULL,
        ),
        subprocess.Popen([sys.executable, "-m", "mensageiro", "serve"], env=env),
    ]
    try:
        api = f"http://127.0.0.1:{api_port}"
        wait(api + "/health")
        subprocess.run(
            [
                sys.executable,
                str(ROOT / "scripts/demo_seed.py"),
                "--api",
                api,
                "--token",
                TOKEN,
                "--receiver",
                f"http://127.0.0.1:{rx_port}",
            ],
            check=True,
        )
        time.sleep(5)  # deixa o replay liberado e o destino lento terminarem
        subprocess.run(
            ["node", str(ROOT / "scripts/screenshots.mjs"), api, TOKEN, str(out), READONLY_TOKEN],
            check=True,
        )
    finally:
        for p in procs:
            p.terminate()
        for p in procs:
            p.wait(timeout=30)


if __name__ == "__main__":
    main()
