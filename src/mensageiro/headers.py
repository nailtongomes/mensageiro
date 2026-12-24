"""Cabeçalhos de uma entrega (worker e exportação usam os mesmos)."""

from __future__ import annotations

from urllib.parse import quote

from .crypto import signature_header

_SAFE = "".join(chr(c) for c in range(0x21, 0x7F) if chr(c) != "%") + " "


def delivery_headers(
    *,
    secrets: list[str],
    message_id: str,
    timestamp: int,
    body: bytes,
    key: str,
    revision: int,
    attempt: int | None,
    source_version: int | None,
    replay_of_revision: int | None,
    event: str | None,
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    headers = {
        "content-type": "application/json",
        "webhook-id": message_id,
        "webhook-timestamp": str(timestamp),
        "webhook-signature": signature_header(secrets, message_id, timestamp, body),
        "x-mensageiro-key": key,
        "x-mensageiro-revision": str(revision),
    }
    if attempt is not None:
        headers["x-mensageiro-attempt"] = str(attempt)
    if source_version is not None:
        headers["x-mensageiro-source-version"] = str(source_version)
    if replay_of_revision is not None:
        headers["x-mensageiro-replay-of-revision"] = str(replay_of_revision)
    if event:
        # Cabeçalho HTTP só leva ASCII. O PUT já recusa (D-60); pedidos antigos com acento saem
        # com o evento em percent-encoding em vez de falhar em todas as tentativas.
        headers["x-mensageiro-event"] = event if event.isascii() else quote(event, safe=_SAFE)
    if extra:
        # Cadastrados para o destino (D-82). Nome repetido: vale o que o operador cadastrou, uma
        # vez só (nomes de cabeçalho não diferenciam maiúsculas).
        names = {name.lower() for name in extra}
        headers = {k: v for k, v in headers.items() if k not in names} | extra
    return headers
