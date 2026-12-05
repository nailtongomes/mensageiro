"""``mensageiro backup <arquivo>``: cópia online do SQLite, conferida, com o lembrete da chave."""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Any

KEY_REMINDER = (
    "Guarde também MENSAGEIRO_ENCRYPTION_KEYS, em outro lugar: sem a chave, os secrets e os "
    "campos protegidos (sensitive_paths) do backup não podem ser lidos."
)


def backup_sqlite(source: Path, dest: Path, overwrite: bool = False) -> dict[str, Any]:
    """Copia o banco em uso (API de backup do SQLite: consistente mesmo com escritas em
    andamento) e roda ``PRAGMA integrity_check`` na cópia."""
    if not source.exists():
        raise FileNotFoundError(f"banco não encontrado: {source}")
    if dest.exists() and not overwrite:
        raise FileExistsError(f"{dest} já existe (use --force para sobrescrever)")
    if dest.resolve() == source.resolve():
        raise ValueError("o destino não pode ser o próprio banco")
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".parcial")
    tmp.unlink(missing_ok=True)
    started = time.monotonic()
    src = sqlite3.connect(f"file:{source}?mode=ro", uri=True, timeout=30)
    try:
        out = sqlite3.connect(tmp)
        try:
            src.backup(out, pages=4096)
            check = [r[0] for r in out.execute("PRAGMA integrity_check").fetchall()]
            webhooks = out.execute("SELECT count(*) FROM webhooks").fetchone()[0]
            revision = out.execute("SELECT version_num FROM alembic_version").fetchone()
        finally:
            out.close()
    finally:
        src.close()
    if check != ["ok"]:
        tmp.unlink(missing_ok=True)
        raise RuntimeError("integrity_check falhou na cópia: " + "; ".join(check[:5]))
    tmp.replace(dest)
    return {
        "file": str(dest),
        "bytes": dest.stat().st_size,
        "seconds": round(time.monotonic() - started, 3),
        "integrity_check": "ok",
        "webhooks": webhooks,
        "schema_revision": revision[0] if revision else None,
        "reminder": KEY_REMINDER,
    }
