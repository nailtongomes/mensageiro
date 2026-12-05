"""``source_version``: inteiro ou data RFC 3339 (D-46).

A data vira epoch em microssegundos, para a origem não ter de converter do seu jeito: o FlaskHub
manda o ``updated_at`` do pedido e o serviço decide qual aviso é o mais novo. Fuso é obrigatório
(sem fuso, o mesmo texto vale instantes diferentes conforme o servidor).
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

_RFC3339 = re.compile(
    r"^\d{4}-\d{2}-\d{2}[Tt ]\d{2}:\d{2}:\d{2}(\.\d{1,6})?([Zz]|[+-]\d{2}:\d{2})$"
)
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MICRO = timedelta(microseconds=1)


def datetime_to_version(text: str) -> int:
    """``2026-12-05T10:00:00.123456-03:00`` → epoch em µs. ``ValueError`` se inválida."""
    if not _RFC3339.match(text):
        raise ValueError(
            "source_version: use um inteiro ou uma data RFC 3339 com fuso "
            "(ex.: 2026-12-05T10:00:00.123456-03:00), até microssegundos"
        )
    parsed = datetime.fromisoformat(text.upper().replace("Z", "+00:00"))
    return (parsed - _EPOCH) // _MICRO


def parse_source_version(value: object) -> object:
    """Validador do campo: data vira inteiro; o resto segue para a validação de inteiro."""
    if isinstance(value, str) and not value.strip().isdigit():
        return datetime_to_version(value.strip())
    return value
