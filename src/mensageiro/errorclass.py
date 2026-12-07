"""Classe do erro de uma tentativa (D-74): o texto livre vira uma categoria estável.

Mesma regra em Python (detalhe, CSV, link de análise) e em SQL (agrupamento no painel). A ordem
importa: o HTTP vem primeiro; sem HTTP, a primeira regra que casar com o texto em minúsculas.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import case, func

# (classe, só no começo do texto?, trecho em minúsculas)
ERROR_RULES: tuple[tuple[str, bool, str], ...] = (
    ("timeout", True, "timeout"),
    ("bloqueado", False, "(d-57)"),  # SSRF: destino fora da internet pública
    ("dns", False, "dns:"),
    ("dns", False, "name or service not known"),
    ("dns", False, "nodename nor servname"),
    ("dns", False, "name resolution"),
    ("tls", False, "ssl"),
    ("tls", False, "certificate"),
    ("conexao", True, "connecterror"),
    ("conexao", True, "readerror"),
    ("conexao", True, "writeerror"),
    ("conexao", True, "remoteprotocolerror"),
    ("conexao", True, "closeerror"),
    ("conexao", True, "networkerror"),
)

CLASSES = (
    "http_3xx",
    "http_4xx",
    "http_410",
    "http_429",
    "http_5xx",
    "http_outro",
    "timeout",
    "bloqueado",
    "dns",
    "tls",
    "conexao",
    "outro",
)


def status_class(code: int) -> str:
    if code == 429:
        return "http_429"
    if code == 410:
        return "http_410"
    if 300 <= code < 400:
        return "http_3xx"
    if 400 <= code < 500:
        return "http_4xx"
    if code >= 500:
        return "http_5xx"
    return "http_outro"  # ex.: 2xx fora dos códigos de sucesso da política


def error_class(status_code: int | None, error: str | None) -> str | None:
    """``None`` quando não houve erro."""
    if status_code is not None and error:
        return status_class(status_code)
    if not error:
        return None
    text = error.lower()
    for name, prefix, pattern in ERROR_RULES:
        if text.startswith(pattern) if prefix else pattern in text:
            return name
    return "outro"


def error_class_expr(status: Any, error: Any) -> Any:
    """A mesma regra como expressão SQL (SQLite e PostgreSQL)."""
    text = func.lower(error)
    has_status = status.is_not(None)
    whens: list[tuple[Any, Any]] = [
        (error.is_(None), None),
        (has_status & (status == 429), "http_429"),
        (has_status & (status == 410), "http_410"),
        (has_status & (status >= 300) & (status < 400), "http_3xx"),
        (has_status & (status >= 400) & (status < 500), "http_4xx"),
        (has_status & (status >= 500), "http_5xx"),
        (has_status, "http_outro"),
    ]
    for name, prefix, pattern in ERROR_RULES:
        whens.append((text.like(pattern + "%" if prefix else "%" + pattern + "%"), name))
    return case(*whens, else_="outro")
