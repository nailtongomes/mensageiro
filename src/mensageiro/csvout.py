"""Saída CSV das listagens (``format=csv``): para planilhas e prestação de contas."""

from __future__ import annotations

import csv
import io
import json
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

# Planilhas executam células que começam com estes caracteres (injeção de fórmula).
_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")


def _cell(name: str, value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int) and (name == "at" or name.endswith("_at")):
        # Instantes em ms viram ISO 8601 UTC: legível na planilha e sem ambiguidade de fuso.
        return datetime.fromtimestamp(value / 1000, UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    if isinstance(value, (dict, list)):
        value = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    text = str(value)
    if isinstance(value, str) and text.startswith(_FORMULA_START):
        text = "'" + text
    return text


def to_csv(rows: Iterable[dict[str, Any]], columns: list[str] | None = None, sep: str = ",") -> str:
    """CSV com cabeçalho e BOM UTF-8 (o Excel reconhece acentos). Colunas: as informadas ou as
    chaves das linhas, na ordem em que aparecem."""
    rows = list(rows)
    if columns is None:
        columns = []
        for row in rows:
            columns.extend(k for k in row if k not in columns)
    out = io.StringIO()
    out.write("﻿")
    writer = csv.writer(out, delimiter=sep, lineterminator="\r\n")
    writer.writerow(columns)
    for row in rows:
        writer.writerow([_cell(c, row.get(c)) for c in columns])
    return out.getvalue()
