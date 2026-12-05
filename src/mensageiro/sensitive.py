"""Campos protegidos do payload (D-36).

O PUT pode marcar caminhos do payload (``"verify_code"``, ``"data.cpf"``) como sensíveis. O
banco guarda o payload com esses valores trocados por ``MASK`` e os valores reais cifrados à
parte (mesma chave dos secrets). Leituras (detalhe, listas, CSV, painel, ignorados, relatório)
mostram só a máscara; a entrega e a exportação remontam o payload original.
"""

from __future__ import annotations

import copy
import json
from typing import Any

MASK = "***"


def _walk(payload: dict[str, Any], path: str) -> tuple[dict[str, Any], str] | None:
    """Objeto que contém o último nome do caminho, ou None se o caminho não existe."""
    *parents, last = path.split(".")
    node: Any = payload
    for name in parents:
        if not isinstance(node, dict) or name not in node:
            return None
        node = node[name]
    if not isinstance(node, dict) or last not in node:
        return None
    return node, last


def split(
    payload: dict[str, Any], paths: list[str] | None
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """(payload mascarado, valores reais por caminho). Caminhos ausentes no payload são ignorados.

    Sem nada a proteger, devolve o próprio payload (sem cópia) e ``None``.
    """
    if not paths:
        return payload, None
    masked = copy.deepcopy(payload)
    values: dict[str, Any] = {}
    for path in paths:
        found = _walk(masked, path)
        if found is None:
            continue
        node, name = found
        values[path] = node[name]
        node[name] = MASK
    if not values:
        return payload, None
    return masked, values


def merge(masked: dict[str, Any], values: dict[str, Any] | None) -> dict[str, Any]:
    """Payload original a partir do mascarado e dos valores reais."""
    if not values:
        return masked
    out = copy.deepcopy(masked)
    for path, value in values.items():
        found = _walk(out, path)
        if found is not None:
            node, name = found
            node[name] = value
    return out


def dumps_values(values: dict[str, Any]) -> str:
    return json.dumps(values, separators=(",", ":"), ensure_ascii=False)
