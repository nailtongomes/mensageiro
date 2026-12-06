"""Backup do SQLite: ``mensageiro backup <arquivo>``, o automático (D-54) e a cópia antes de
uma migration. Cópia online conferida (``integrity_check``), com o lembrete da chave."""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .clock import Clock
    from .config import Settings

log = logging.getLogger(__name__)

AUTO_PREFIX = "mensageiro-"
PRE_MIGRATION_PREFIX = "pre-migracao-"
PRE_MIGRATION_KEEP = 3
STATUS_FILE = "ultimo-backup.json"
# Depois de uma falha, tenta de novo em no máximo 1 hora (não espera o intervalo inteiro).
RETRY_AFTER_FAILURE_MS = 3_600_000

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
    try:
        src = sqlite3.connect(f"file:{source}?mode=ro", uri=True, timeout=30)
        try:
            out = sqlite3.connect(tmp)
            try:
                # Num passo só (pages=-1): em WAL a leitura não trava quem escreve, e em vários
                # passos qualquer escrita de outra conexão recomeçaria a cópia do zero.
                src.backup(out, pages=-1)
                check = [r[0] for r in out.execute("PRAGMA integrity_check").fetchall()]
                webhooks = out.execute("SELECT count(*) FROM webhooks").fetchone()[0]
                revision = out.execute("SELECT version_num FROM alembic_version").fetchone()
            finally:
                out.close()
        finally:
            src.close()
        if check != ["ok"]:
            raise RuntimeError("integrity_check falhou na cópia: " + "; ".join(check[:5]))
        tmp.replace(dest)
    except BaseException:
        # Qualquer falha (disco cheio, banco travado...): a cópia pela metade, do tamanho do
        # banco, não fica ocupando o disco justamente quando ele está acabando.
        tmp.unlink(missing_ok=True)
        raise
    return {
        "file": str(dest),
        "bytes": dest.stat().st_size,
        "seconds": round(time.monotonic() - started, 3),
        "integrity_check": "ok",
        "webhooks": webhooks,
        "schema_revision": revision[0] if revision else None,
        "reminder": KEY_REMINDER,
    }


def stamp(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, UTC).strftime("%Y%m%d-%H%M%S")


def rotate(folder: Path, prefix: str, keep: int) -> list[str]:
    """Apaga as cópias mais antigas com o prefixo, deixando as ``keep`` mais recentes."""
    files = sorted(folder.glob(f"{prefix}*.db"), key=lambda f: f.name, reverse=True)
    removed = []
    # Sobras de um processo que morreu no meio da cópia (com folga para uma cópia em andamento).
    for partial in folder.glob(f"{prefix}*.db.parcial"):
        if time.time() - partial.stat().st_mtime > 3600:
            partial.unlink(missing_ok=True)
            removed.append(partial.name)
    for old in files[keep:]:
        old.unlink(missing_ok=True)
        removed.append(old.name)
    return removed


def backup_before_migration(
    source: Path, folder: Path, current: str, head: str, now_ms: int
) -> dict[str, Any]:
    """Cópia antes de migrar um banco existente: as migrations só avançam (D-53), e esta cópia é
    o caminho de volta. Se falhar, a migration não roda (a exceção sobe)."""
    dest = folder / f"{PRE_MIGRATION_PREFIX}{current}-para-{head}-{stamp(now_ms)}.db"
    result = backup_sqlite(source, dest, overwrite=True)
    rotate(folder, PRE_MIGRATION_PREFIX, PRE_MIGRATION_KEEP)
    log.warning(
        "migration %s -> %s: cópia do banco antes de migrar em %s", current, head, result["file"]
    )
    return result


class AutoBackup:
    """Backup periódico do SQLite (D-54), chamado pela manutenção.

    O estado fica num arquivo ao lado das cópias (``ultimo-backup.json``), e não no banco: vale
    entre processos e reinícios, e continua legível com o banco travado ou corrompido.
    """

    def __init__(self, source: Path | None, settings: Settings, clock: Clock) -> None:
        self.source = source
        self.settings = settings
        self.clock = clock
        self.folder = settings.backup_path
        self.interval_ms = settings.backup_interval_seconds * 1000

    @property
    def enabled(self) -> bool:
        return self.source is not None and self.interval_ms > 0

    def status(self) -> dict[str, Any] | None:
        try:
            data = json.loads((self.folder / STATUS_FILE).read_text())
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def _write_status(self, data: dict[str, Any]) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        tmp = self.folder / (STATUS_FILE + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1))
        tmp.replace(self.folder / STATUS_FILE)

    def due(self, now: int) -> bool:
        if not self.enabled:
            return False
        st = self.status()
        if not st or not st.get("last_attempt_at"):
            return True
        if st.get("last_error"):
            wait = min(self.interval_ms, RETRY_AFTER_FAILURE_MS)
            return now - int(st["last_attempt_at"]) >= wait
        return now - int(st.get("last_ok_at") or 0) >= self.interval_ms

    def run_if_due(self) -> dict[str, Any] | None:
        now = self.clock.now_ms()
        return self.run(now) if self.due(now) else None

    def run(self, now: int | None = None) -> dict[str, Any]:
        assert self.source is not None
        now = self.clock.now_ms() if now is None else now
        st = self.status() or {}
        dest = self.folder / f"{AUTO_PREFIX}{stamp(now)}.db"
        try:
            result = backup_sqlite(self.source, dest, overwrite=True)
        except Exception as exc:  # registrado; vira o alerta backup_failed
            log.error("backup automático falhou: %s", exc)
            st.update(last_attempt_at=now, last_error=f"{type(exc).__name__}: {exc}"[:500])
            self._write_status(st)
            return {"ok": False, "error": st["last_error"]}
        removed = rotate(self.folder, AUTO_PREFIX, self.settings.backup_keep)
        st.update(
            last_attempt_at=now,
            last_ok_at=now,
            last_error=None,
            file=result["file"],
            bytes=result["bytes"],
            seconds=result["seconds"],
        )
        self._write_status(st)
        log.info("backup automático em %s (%d bytes)", result["file"], result["bytes"])
        return {"ok": True, "file": result["file"], "removed": removed}

    def health(self, now: int) -> dict[str, Any]:
        """Para os alertas: ``failed`` (a última tentativa falhou) e ``stale`` (sem cópia boa há
        mais de 2 intervalos)."""
        st = self.status()
        out: dict[str, Any] = {
            "enabled": self.enabled,
            "failed": None,
            "stale_seconds": None,
            "last_ok_at": None,
        }
        if not self.enabled or st is None:
            return out
        out["failed"] = st.get("last_error")
        last_ok = st.get("last_ok_at")
        out["last_ok_at"] = last_ok
        if last_ok and now - int(last_ok) > 2 * self.interval_ms:
            out["stale_seconds"] = round((now - int(last_ok)) / 1000)
        return out
