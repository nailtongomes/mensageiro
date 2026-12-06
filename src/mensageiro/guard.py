"""Bloqueio de destinos em rede interna (D-57).

A URL de entrega vem do cliente. Sem este bloqueio, ``http://postgres:5432`` ou
``http://169.254.169.254`` recebem um POST assinado de dentro da rede do servidor (SSRF).

- No ``PUT`` (``host_problem``): recusa nome sem domínio (``postgres``, ``n8n``), ``localhost``,
  sufixos internos e IP literal que não seja público, inclusive nas grafias antigas que o
  sistema aceita (``2130706433``, ``0x7f.1``, ``127.1``).
- No envio (``GuardedTransport``): o worker resolve o nome, confere **todos** os IPs e conecta
  no IP conferido. O TLS continua validando o nome original. Isso fecha o DNS rebinding (o nome
  resolver para um IP público no ``PUT`` e para um interno na hora do envio).

Com proxy de saída (``HTTPS_PROXY``) quem resolve o nome é o proxy; vale só o bloqueio no ``PUT``.

A resolução roda num executor próprio, e consultas simultâneas ao mesmo nome compartilham uma só
chamada. Um destino com DNS lento (servidor de nomes fora) ocupa uma thread, e não o executor
padrão do laço inteiro, que antes também atendia as gravações do worker no banco.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpcore
import httpx

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address

BLOCKED_NAMES = frozenset({"localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback"})
BLOCKED_SUFFIXES = (".localhost", ".local", ".internal", ".home.arpa")
_NAT64 = ipaddress.ip_network("64:ff9b::/96")


def is_public(addr: IPAddress) -> bool:
    """IP roteável na internet (nem privado, loopback, link-local, reservado, CGNAT...)."""
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            return is_public(addr.ipv4_mapped)
        if addr in _NAT64:
            return is_public(ipaddress.IPv4Address(int(addr) & 0xFFFFFFFF))
    return addr.is_global and not addr.is_multicast


def literal_ip(host: str) -> IPAddress | None:
    """O IP que ``host`` representa, se for um IP (inclusive ``127.1``, ``0x7f.1``, decimal)."""
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        pass
    if host and all(c in "0123456789abcdefx." for c in host) and any(c.isdigit() for c in host):
        try:
            return ipaddress.IPv4Address(socket.inet_aton(host))
        except OSError:
            return None
    return None


def host_problem(host: str) -> str | None:
    """Motivo para recusar o host no ``PUT``, ou ``None``."""
    name = host.lower().rstrip(".")
    ip = literal_ip(name)
    if ip is not None:
        return None if is_public(ip) else f"IP {ip} não é público"
    if name in BLOCKED_NAMES or name.endswith(BLOCKED_SUFFIXES):
        return "nome de rede local"
    if "." not in name:
        return "nome sem domínio (rede interna)"
    return None


class BlockedDestination(httpcore.ConnectError):
    pass


class GuardedBackend(httpcore.AsyncNetworkBackend):
    """Resolve, confere e conecta no IP conferido (o TLS usa o nome original)."""

    def __init__(
        self, inner: httpcore.AsyncNetworkBackend | None = None, resolver_threads: int = 8
    ) -> None:
        self.inner = inner or httpcore.AnyIOBackend()
        self._resolver = ThreadPoolExecutor(
            max_workers=max(1, resolver_threads), thread_name_prefix="mensageiro-dns"
        )
        self._lookups: dict[tuple[str, int], asyncio.Future[Any]] = {}

    async def resolve(self, host: str, port: int) -> list[str]:
        key = (host, port)
        future = self._lookups.get(key)
        if future is None:
            # Uma consulta por nome, por mais envios que esperem por ele.
            loop = asyncio.get_running_loop()
            future = loop.run_in_executor(self._resolver, _getaddrinfo, host, port)
            self._lookups[key] = future

            def _done(f: asyncio.Future[Any]) -> None:
                if self._lookups.get(key) is f:
                    del self._lookups[key]
                if not f.cancelled():
                    f.exception()  # marca como lida mesmo se todos os envios desistiram

            future.add_done_callback(_done)
        # shield: o timeout de um envio não cancela a consulta que outros esperam.
        infos = await asyncio.shield(future)
        return list(dict.fromkeys(str(info[4][0]) for info in infos))

    def close(self) -> None:
        self._resolver.shutdown(wait=False, cancel_futures=True)

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,  # noqa: ASYNC109 - assinatura do httpcore
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore.AsyncNetworkStream:
        ip = literal_ip(host)
        if ip is not None:
            addresses = [str(ip)]
        else:
            try:
                addresses = await self.resolve(host, port)
            except OSError as exc:
                raise httpcore.ConnectError(f"DNS: {exc}") from exc
        for address in addresses:
            if not is_public(ipaddress.ip_address(address.split("%")[0])):
                raise BlockedDestination(
                    f"destino bloqueado: {host} resolve para {address}, que não é público (D-57)"
                )
        last: Exception | None = None
        for address in addresses:
            try:
                return await self.inner.connect_tcp(
                    address, port, timeout, local_address, socket_options
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                last = exc
        assert last is not None
        raise last

    async def connect_unix_socket(self, *args: Any, **kwargs: Any) -> httpcore.AsyncNetworkStream:
        raise BlockedDestination("socket unix não é destino (D-57)")

    async def sleep(self, seconds: float) -> None:
        await self.inner.sleep(seconds)


class GuardedTransport(httpx.AsyncHTTPTransport):
    """Transporte do worker com o ``GuardedBackend`` (sem proxy: conexão direta)."""

    def __init__(self, limits: httpx.Limits, backend: httpcore.AsyncNetworkBackend | None = None):
        super().__init__(limits=limits)
        # Nomes diferentes resolvem em paralelo até o número de conexões; o mesmo nome, uma vez.
        self._backend = GuardedBackend(backend, resolver_threads=limits.max_connections or 32)
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=httpx.create_ssl_context(),
            max_connections=limits.max_connections,
            max_keepalive_connections=limits.max_keepalive_connections,
            keepalive_expiry=limits.keepalive_expiry,
            network_backend=self._backend,
        )

    async def aclose(self) -> None:
        try:
            await super().aclose()
        finally:
            self._backend.close()


def _getaddrinfo(host: str, port: int) -> list[Any]:
    return socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
