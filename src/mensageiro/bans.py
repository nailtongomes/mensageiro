"""Observação e banimento de IP por token inválido (D-51, D-58).

Quem publica (FlaskHub) tem um token fixo: tentativa com token errado é engano ou ataque.

- Desde a primeira tentativa errada o IP fica **em observação**: alerta ``auth_failures`` e
  lista na aba Bloqueios, com tentativas, rota e user agent. Dá tempo de corrigir um token
  trocado na origem ou de banir à mão (``POST /v1/bans/{ip}``).
- Com ``AUTH_BAN_MAX_FAILURES`` (50) tentativas erradas em ``AUTH_BAN_WINDOW_SECONDS`` (24 h) o IP
  é banido **até alguém remover** (painel, ``DELETE /v1/bans/{ip}`` ou ``mensageiro unban``). Um
  IP banido recebe ``403`` em tudo, menos ``/health`` e ``/ready``.
- A contagem e a observação ficam em memória, por processo (baratas; somem num reinício, o
  banimento não).
- O banimento fica no banco (``ip_bans``) e numa cópia em memória, relida a cada
  ``AUTH_BAN_REFRESH_SECONDS`` (outros processos, remoção pela CLI).
- Loopback e redes privadas nunca são banidos por padrão (``AUTH_BAN_ALLOWLIST``): atrás de um
  proxy interno sem cabeçalho de IP real, o IP visto seria o do proxy, e banir esse IP
  derrubaria todos os clientes de uma vez. Eles ficam em observação, sem banimento.
- ``CLIENT_IP_HEADER`` só vale quando a conexão vem de um proxy interno: de IP público, vale o
  IP da conexão (o cabeçalho poderia ser forjado).
"""

from __future__ import annotations

import ipaddress
import logging
import threading
from collections import deque
from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, insert, select

from .guard import is_public
from .schema import ip_bans
from .upkeep import proxy_header_in

if TYPE_CHECKING:
    from .config import Settings
    from .repository import Repository

log = logging.getLogger(__name__)

# Sem ação: só saúde (n8n e monitores continuam vendo o serviço de um IP banido).
OPEN_PATHS = frozenset({"/health", "/ready"})


def normalize_ip(text: str) -> str:
    """Grafia única do IP: ``2001:DB8::1`` e ``2001:db8::1`` são o mesmo, e ``::ffff:10.0.0.1``
    é o IPv4 ``10.0.0.1``. Sem isso o banimento manual não pegava. Texto que não é IP volta
    como veio."""
    try:
        addr = ipaddress.ip_address(text.strip())
    except ValueError:
        return text
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return str(addr.ipv4_mapped)
    return str(addr)


def _peer_is_proxy(peer: str | None) -> bool:
    """A conexão vem de um proxy interno (loopback, rede privada ou socket unix)?"""
    if peer is None:
        return True
    try:
        return not is_public(ipaddress.ip_address(peer))
    except ValueError:
        return False


def client_ip(scope: Any, header: bytes | None) -> str:
    """IP do cliente: o cabeçalho do proxy de borda, se configurado **e** se a conexão vem de
    um proxy interno (D-58); senão o IP da conexão. Assim quem chega direto ao serviço, de IP
    público, não forja o cabeçalho para se esconder nem para banir outro IP."""
    client = scope.get("client")
    peer = str(client[0])[:64] if client else None
    if header and _peer_is_proxy(peer):
        for name, value in scope.get("headers") or ():
            if name == header:
                text = bytes(value).decode("latin-1").split(",")[0].strip()
                if text:
                    return normalize_ip(text[:64])
    return normalize_ip(peer) if peer else "?"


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
        # Observação (D-58): o que se sabe de cada IP com token errado na janela.
        self._seen: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()
        # Cabeçalho de IP real de um proxy visto vindo de rede privada sem CLIENT_IP_HEADER
        # configurado (aviso client_ip_header, D-55). Só procura até achar uma vez.
        self.proxy_header_seen: str | None = None

    @property
    def enabled(self) -> bool:
        """Banimento automático ligado. A observação (D-58) vale sempre."""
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
            addr = ipaddress.ip_address(normalize_ip(ip))
        except ValueError:
            return False
        return any(addr in net for net in self._allow)

    def is_banned(self, ip: str) -> bool:
        return ip in self._banned

    # ------------------------------------------------------------ contagem e observação
    def count_failure(
        self, ip: str, route: str | None = None, user_agent: str | None = None
    ) -> int | None:
        """Registra uma tentativa errada (o IP entra em observação, D-58). Devolve o total se o
        IP deve ser banido agora (AUTH_BAN_MAX_FAILURES na janela; nunca IP isento)."""
        if ip in self._banned:
            return None
        now = self.repo.clock.now_ms()
        with self._lock:
            if len(self._failures) > 10_000:  # varredura barata contra crescimento sem fim
                self._expire(now)
            hits = self._failures.setdefault(ip, deque())
            hits.append(now)
            while hits and hits[0] <= now - self.window_ms:
                hits.popleft()
            seen = self._seen.setdefault(ip, {})
            seen.update(
                first_at=hits[0],
                last_at=now,
                last_route=route,
                user_agent=(user_agent or "")[:255] or None,
            )
            if not self.enabled or self.exempt(ip) or len(hits) < self.max_failures:
                return None
            total = len(hits)
            self._failures.pop(ip, None)
            self._seen.pop(ip, None)
            self._banned.add(ip)  # vale na hora, mesmo se o banco estiver fora
        return total

    def _expire(self, now: int) -> None:
        limit = now - self.window_ms
        self._failures = {k: v for k, v in self._failures.items() if v and v[-1] > limit}
        self._seen = {k: v for k, v in self._seen.items() if k in self._failures}

    def watching(self) -> list[dict[str, Any]]:
        """IPs com token errado na janela, ainda não banidos (mais tentativas primeiro)."""
        now = self.repo.clock.now_ms()
        limit = now - self.window_ms
        out: list[dict[str, Any]] = []
        with self._lock:
            for ip, hits in self._failures.items():
                count = sum(1 for t in hits if t > limit)
                if not count or ip in self._banned:
                    continue
                seen = self._seen.get(ip, {})
                exempt = self.exempt(ip)
                out.append(
                    {
                        "ip": ip,
                        "failures": count,
                        "ban_at": None if exempt or not self.enabled else self.max_failures,
                        "exempt": exempt,
                        "first_at": seen.get("first_at"),
                        "last_at": seen.get("last_at"),
                        "last_route": seen.get("last_route"),
                        "user_agent": seen.get("user_agent"),
                    }
                )
        out.sort(key=lambda x: (-int(x["failures"]), -int(x["last_at"] or 0)))
        return out

    def forget(self, ip: str) -> bool:
        """Tira o IP da observação (ex.: token da origem corrigido)."""
        ip = normalize_ip(ip)
        with self._lock:
            self._seen.pop(ip, None)
            return self._failures.pop(ip, None) is not None

    def persist(
        self,
        ip: str,
        failures: int,
        route: str,
        user_agent: str | None,
        actor: str = "sistema",
        reason: str | None = None,
    ) -> None:
        """Grava o banimento e a auditoria (thread de I/O)."""
        reason = reason or f"{failures} tentativas com token inválido"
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
                        "reason": reason[:255],
                    },
                )
                self.repo._audit(conn, actor, "ip_banned", ip, failures, route[:255], now)
        except Exception:
            if actor != "sistema":
                raise
            log.exception("não foi possível gravar o banimento de %s (vale só neste processo)", ip)

    def ban(self, ip: str, actor: str) -> None:
        """Banimento manual (D-58), a partir da observação ou de um IP qualquer."""
        ip = normalize_ip(ip)
        try:
            ipaddress.ip_address(ip)
        except ValueError as exc:
            raise ValueError(f"IP inválido: {ip!r}") from exc
        if self.exempt(ip):
            raise ValueError(f"{ip} está em AUTH_BAN_ALLOWLIST e não pode ser banido")
        with self._lock:
            seen = self._seen.pop(ip, {})
            hits = self._failures.pop(ip, deque())
        self.persist(
            ip,
            len(hits),
            seen.get("last_route") or "-",
            seen.get("user_agent"),
            actor=actor,
            reason=f"banido manualmente ({len(hits)} tentativas com token inválido)",
        )
        self._banned.add(ip)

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
        raw, ip = ip, normalize_ip(ip)
        with self.repo.db.write() as conn:
            now = self.repo.clock.now_ms()
            # A grafia como veio também: banimentos gravados antes da normalização.
            gone = conn.execute(delete(ip_bans).where(ip_bans.c.ip.in_({ip, raw}))).rowcount
            if gone:
                self.repo._audit(conn, actor, "ip_unbanned", ip, 1, None, now)
        with self._lock:
            self._banned.discard(ip)
            self._banned.discard(raw)
            watched = self._failures.pop(ip, None) is not None
            self._seen.pop(ip, None)
        return bool(gone) or watched
