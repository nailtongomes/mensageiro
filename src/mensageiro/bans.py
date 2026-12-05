"""Banimento de IP por token inválido (D-51).

Quem publica (FlaskHub) tem um token fixo: tentativa com token errado é engano grave ou ataque.
Com ``AUTH_BAN_MAX_FAILURES`` tentativas erradas em ``AUTH_BAN_WINDOW_SECONDS``, o IP é banido
**até alguém remover** (painel, ``DELETE /v1/bans/{ip}`` ou ``mensageiro unban``). Um IP banido
recebe ``403`` em tudo, menos ``/health`` e ``/ready``.

- A contagem fica em memória, por processo (barata; some num reinício, o banimento não).
- O banimento fica no banco (``ip_bans``) e numa cópia em memória, relida a cada
  ``AUTH_BAN_REFRESH_SECONDS`` (outros processos, remoção pela CLI).
- Loopback e redes privadas nunca são banidos por padrão (``AUTH_BAN_ALLOWLIST``): atrás de um
  proxy interno sem cabeçalho de IP real, o IP visto seria o do proxy, e banir esse IP
  derrubaria todos os clientes de uma vez.
"""

from __future__ import annotations

import ipaddress
import logging
import threading
from collections import deque
from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, insert, select

from .schema import ip_bans
from .upkeep import proxy_header_in

if TYPE_CHECKING:
    from .config import Settings
    from .repository import Repository

log = logging.getLogger(__name__)

# Sem ação: só saúde (n8n e monitores continuam vendo o serviço de um IP banido).
OPEN_PATHS = frozenset({"/health", "/ready"})


def client_ip(scope: Any, header: bytes | None) -> str:
    """IP do cliente: o cabeçalho do proxy de borda, se configurado, ou o da conexão."""
    if header:
        for name, value in scope.get("headers") or ():
            if name == header:
                text = bytes(value).decode("latin-1").split(",")[0].strip()
                if text:
                    return text[:64]
    client = scope.get("client")
    return str(client[0])[:64] if client else "?"


class Bans:
    def __init__(self, repo: Repository, settings: Settings) -> None:
        self.repo = repo
        self.settings = settings
        self.max_failures = settings.auth_ban_max_failures
        self.window_ms = settings.auth_ban_window_seconds * 1000
        self.header = (
            settings.client_ip_header.lower().encode() if settings.client_ip_header else None
        )
        self._allow = [ipaddress.ip_network(n, strict=False) for n in settings.auth_ban_allowlist]
        self._banned: set[str] = set()
        self._failures: dict[str, deque[int]] = {}
        self._lock = threading.Lock()
        # Cabeçalho de IP real de um proxy visto vindo de rede privada sem CLIENT_IP_HEADER
        # configurado (aviso client_ip_header, D-55). Só procura até achar uma vez.
        self.proxy_header_seen: str | None = None

    @property
    def enabled(self) -> bool:
        return self.max_failures > 0

    def ip_of(self, scope: Any) -> str:
        ip = client_ip(scope, self.header)
        if self.header is None and self.proxy_header_seen is None and self.exempt(ip):
            seen = proxy_header_in(scope.get("headers"))
            if seen:
                self.proxy_header_seen = seen
                log.warning(
                    "requisição de rede privada com o cabeçalho %s e "
                    "MENSAGEIRO_CLIENT_IP_HEADER vazio: o banimento só vê o IP do proxy",
                    seen,
                )
        return ip

    def exempt(self, ip: str) -> bool:
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            return False
        return any(addr in net for net in self._allow)

    def is_banned(self, ip: str) -> bool:
        return ip in self._banned

    # ------------------------------------------------------------ contagem
    def count_failure(self, ip: str) -> int | None:
        """Registra uma tentativa errada. Devolve o total se o IP deve ser banido agora."""
        if not self.enabled or self.exempt(ip) or ip in self._banned:
            return None
        now = self.repo.clock.now_ms()
        with self._lock:
            if len(self._failures) > 10_000:  # varredura barata contra crescimento sem fim
                self._failures = {
                    k: v for k, v in self._failures.items() if v and v[-1] > now - self.window_ms
                }
            hits = self._failures.setdefault(ip, deque())
            hits.append(now)
            while hits and hits[0] <= now - self.window_ms:
                hits.popleft()
            if len(hits) < self.max_failures:
                return None
            total = len(hits)
            self._failures.pop(ip, None)
            self._banned.add(ip)  # vale na hora, mesmo se o banco estiver fora
        return total

    def persist(self, ip: str, failures: int, route: str, user_agent: str | None) -> None:
        """Grava o banimento e a auditoria (thread de I/O)."""
        reason = f"{failures} tentativas com token inválido"
        log.warning("IP %s banido: %s (última rota %s)", ip, reason, route)
        try:
            with self.repo.db.write() as conn:
                now = self.repo.clock.now_ms()
                conn.execute(delete(ip_bans).where(ip_bans.c.ip == ip))
                conn.execute(
                    insert(ip_bans),
                    {
                        "ip": ip,
                        "banned_at": now,
                        "failures": failures,
                        "last_route": route[:255],
                        "user_agent": (user_agent or "")[:255] or None,
                        "reason": reason,
                    },
                )
                self.repo._audit(conn, "sistema", "ip_banned", ip, failures, route, now)
        except Exception:
            log.exception("não foi possível gravar o banimento de %s (vale só neste processo)", ip)

    # ------------------------------------------------------------ leitura e remoção
    def refresh(self) -> None:
        with self.repo.db.read() as conn:
            banned = {r[0] for r in conn.execute(select(ip_bans.c.ip)).all()}
        self._banned = banned

    def list(self) -> list[dict[str, Any]]:
        with self.repo.db.read() as conn:
            rows = conn.execute(select(ip_bans).order_by(ip_bans.c.banned_at.desc())).mappings()
            return [dict(r) for r in rows]

    def unban(self, ip: str, actor: str) -> bool:
        with self.repo.db.write() as conn:
            now = self.repo.clock.now_ms()
            gone = conn.execute(delete(ip_bans).where(ip_bans.c.ip == ip)).rowcount
            if gone:
                self.repo._audit(conn, actor, "ip_unbanned", ip, 1, None, now)
        with self._lock:
            self._banned.discard(ip)
            self._failures.pop(ip, None)
        return bool(gone)
