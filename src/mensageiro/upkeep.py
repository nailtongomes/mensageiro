"""Baixa manutenção (D-55): espaço em disco e avisos de configuração.

Os dois viram alertas (``disk_low`` e ``config_warning``) e aparecem no painel, em
``GET /v1/alerts`` e no webhook de alertas, para o problema aparecer antes de virar incidente.
"""

from __future__ import annotations

import difflib
import os
import shutil
from collections.abc import Iterable
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .config import Settings

# Cabeçalhos de IP real que proxies de borda conhecidos mandam. Se chegam de um IP de rede
# privada e MENSAGEIRO_CLIENT_IP_HEADER está vazio, o banimento só vê o IP do proxy.
PROXY_IP_HEADERS = (b"cf-connecting-ip", b"true-client-ip", b"x-real-ip", b"fly-client-ip")

# Tokens de exemplo (deploy/.env.example) ou curtos demais para ficarem expostos na internet.
MIN_TOKEN_LENGTH = 24
PLACEHOLDER_HINTS = ("troque", "change-me", "changeme", "exemplo", "example")


@dataclass(frozen=True)
class ConfigWarning:
    code: str
    message: str


def disk_status(path: Path) -> dict[str, Any] | None:
    """Espaço do volume onde fica ``path`` (o primeiro diretório existente subindo a árvore)."""
    probe = Path(path).resolve()
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        usage = shutil.disk_usage(probe)
    except OSError:
        return None
    free_pct = usage.free / usage.total * 100 if usage.total else 100.0
    return {
        "path": str(probe),
        "total_bytes": usage.total,
        "free_bytes": usage.free,
        "free_percent": round(free_pct, 1),
    }


def _weak(token: str) -> bool:
    lower = token.lower()
    return len(token) < MIN_TOKEN_LENGTH or any(h in lower for h in PLACEHOLDER_HINTS)


PREFIX = "MENSAGEIRO_"
# Não são da configuração do serviço: clientes, testes e o supervisor (recycle).
OTHER_VARIABLES = (
    "TOKEN",
    "INGEST_TOKEN",
    "SUPERVISOR_TOKEN",
    "URL",
    "LISTEN_FD",
    "WATCH_FD",
    "RESTART_REASON",
)


@lru_cache(maxsize=8)
def _misspelled(names: tuple[str, ...]) -> tuple[tuple[str, str], ...]:
    from .config import Settings

    known = [*(PREFIX + n.upper() for n in Settings.model_fields)]
    ignored = {PREFIX + n for n in OTHER_VARIABLES}
    out = []
    for name in names:
        if name.upper() in known or name in ignored:
            continue
        close = difflib.get_close_matches(name.upper(), known, n=1, cutoff=0.9)
        if close:
            out.append((name, close[0]))
    return tuple(out)


def misspelled_variables(names: Iterable[str]) -> tuple[tuple[str, str], ...]:
    """Variáveis ``MENSAGEIRO_*`` que não existem, mas parecem com uma que existe: hoje o valor é
    ignorado em silêncio. Sem parecidas, não avisa: pode ser de outro programa do ``.env``."""
    return _misspelled(tuple(sorted(n for n in names if n.upper().startswith(PREFIX))))


def config_warnings(
    settings: Settings, proxy_header_seen: str | None = None
) -> list[ConfigWarning]:
    """Configurações que funcionam, mas quebram algo em silêncio. Códigos em
    ``MENSAGEIRO_CONFIG_WARNINGS_IGNORE`` ficam de fora."""
    s = settings
    if s.demo:
        return []
    out: list[ConfigWarning] = []
    tokens = [*s.api_tokens, *s.api_readonly_tokens, *s.ingest_tokens]
    if any(_weak(t) for t in tokens):
        out.append(
            ConfigWarning(
                "weak_token",
                f"Há token da API ou de ingestão com menos de {MIN_TOKEN_LENGTH} caracteres ou "
                "com cara de exemplo. Gere outro com `mensageiro gen-token`.",
            )
        )
    typos = misspelled_variables(os.environ)
    if typos:
        out.append(
            ConfigWarning(
                "unknown_variable",
                "Variável com nome errado, ignorada: "
                + "; ".join(f"{name} (quis dizer {right}?)" for name, right in typos)
                + ".",
            )
        )
    if not s.encryption_keys:
        out.append(
            ConfigWarning(
                "encryption_key_in_volume",
                "MENSAGEIRO_ENCRYPTION_KEYS está vazio: a chave fica só em "
                f"{s.data_dir}/encryption.key, no mesmo volume do banco e dos backups. Se o "
                "volume se perder, os secrets do backup não abrem. Copie a chave para a "
                "variável (e guarde fora do servidor).",
            )
        )
    if not s.public_url:
        out.append(
            ConfigWarning(
                "public_url",
                "MENSAGEIRO_PUBLIC_URL está vazio: os links compartilhados usam o endereço da "
                "requisição, que atrás de proxy pode ser interno ou http.",
            )
        )
    if proxy_header_seen and not s.client_ip_header and s.auth_ban_max_failures:
        out.append(
            ConfigWarning(
                "client_ip_header",
                f"As requisições chegam de uma rede privada com o cabeçalho {proxy_header_seen}, "
                "mas MENSAGEIRO_CLIENT_IP_HEADER está vazio: o IP visto é o do proxy, que "
                "nunca é banido, e o banimento por token inválido não protege nada. Defina "
                f"MENSAGEIRO_CLIENT_IP_HEADER={proxy_header_seen}.",
            )
        )
    if not s.block_private_destinations and not s.allowed_hosts:
        out.append(
            ConfigWarning(
                "private_destinations",
                "MENSAGEIRO_BLOCK_PRIVATE_DESTINATIONS=false e MENSAGEIRO_ALLOWED_HOSTS vazio: "
                "qualquer cliente pode cadastrar uma URL da rede interna (banco, n8n, "
                "metadados da nuvem) e o worker faz POST assinado nela (D-57).",
            )
        )
    if s.is_sqlite and s.backup_interval_seconds == 0:
        out.append(
            ConfigWarning(
                "backup_disabled",
                "Backup automático desligado (MENSAGEIRO_BACKUP_INTERVAL_SECONDS=0). Se outro "
                "processo faz o backup do SQLite, ignore este aviso.",
            )
        )
    ignore = {c.strip() for c in s.config_warnings_ignore}
    return [w for w in out if w.code not in ignore]


def proxy_header_in(headers: Any) -> str | None:
    """Nome (como chega) do primeiro cabeçalho de IP real de proxy presente na requisição."""
    for name, _value in headers or ():
        if name in PROXY_IP_HEADERS:
            return bytes(name).decode("latin-1")
    return None
