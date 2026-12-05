"""Hash canônico de URL + payload, usado para reconhecer repetições."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any
from urllib.parse import urlsplit, urlunsplit


def normalize_url(url: str) -> str:
    parts = urlsplit(url.strip())
    scheme = parts.scheme.lower()
    netloc = parts.netloc
    host = (parts.hostname or "").lower()
    port = parts.port
    default_port = {"http": 80, "https": 443}.get(scheme)
    userinfo = netloc.rsplit("@", 1)[0] + "@" if parts.username or parts.password else ""
    if ":" in host:  # IPv6
        host = f"[{host}]"
    netloc = userinfo + host + (f":{port}" if port and port != default_port else "")
    return urlunsplit((scheme, netloc, parts.path or "/", parts.query, ""))


def url_host(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def content_hash(url: str, payload: Any) -> str:
    material = canonical_json({"url": url, "payload": payload})
    return hashlib.sha256(material.encode()).hexdigest()


def encode_payload(payload: Any) -> str:
    """Corpo enviado ao destino: JSON compacto, preservando a ordem das chaves do cliente."""
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False)


_URL_QUERY = re.compile(r"(\b[a-z][a-z0-9+.-]*://)([^\s/?#@]*@)?([^\s?#]*)(\?[^\s#]*)?", re.I)


def mask_urls(text: str) -> str:
    """Tira usuário/senha e a query das URLs de um texto (``?token=...`` → ``?***``)."""

    def sub(m: re.Match[str]) -> str:
        return (
            m.group(1)
            + ("***@" if m.group(2) else "")
            + m.group(3)
            + ("?***" if m.group(4) else "")
        )

    return _URL_QUERY.sub(sub, text)


def canary_key(test_user_id: str) -> str:
    """Chave do canário (TEST_CANARY_INTERVAL) sob o user_id de teste."""
    return f"{test_user_id}:canario"
