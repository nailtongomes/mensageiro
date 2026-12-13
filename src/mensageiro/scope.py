"""Escopo por requisição. O escritor e o spool recebem a origem explicitamente."""

from contextvars import ContextVar

source_id: ContextVar[int] = ContextVar("source_id", default=1)
