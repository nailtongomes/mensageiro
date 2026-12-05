"""Hash canônico de URL + payload, usado para reconhecer repetições."""

from __future__ import annotations

import hashlib
import json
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
