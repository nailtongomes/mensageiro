"""Backup do SQLite: ``mensageiro backup <arquivo>``, o automático (D-54) e a cópia antes de
uma migration. Cópia online conferida (``integrity_check``), com o lembrete da chave."""

from __future__ import annotations

import fcntl
import json
import logging
import os
import shutil
import sqlite3
import time
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .db import corruption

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


class DamagedDatabase(RuntimeError):
    """A cópia não passou no ``integrity_check``: o banco de origem está corrompido."""


def integrity(conn: sqlite3.Connection) -> str | None:
    """O que o ``integrity_check`` encontrou, ou ``None`` se está tudo certo."""
    check = [str(r[0]) for r in conn.execute("PRAGMA integrity_check").fetchall()]
    return None if check == ["ok"] else "; ".join(check[:5])


# Folga que uma cópia precisa deixar no volume (D-87): o banco e o spool continuam gravando.
SPARE_BYTES = 16 * 1024**2


class NoRoom(OSError):
    """A cópia não cabe no volume. Nada foi gravado."""


def _copy_bytes(source: Path) -> int:
    """Tamanho da cópia do banco, com o que ainda está só no ``-wal``."""
    if not source.exists():
        raise FileNotFoundError(f"banco não encontrado: {source}")
    conn = sqlite3.connect(f"file:{source}?mode=ro", uri=True, timeout=30)
    try:
        pages = int(conn.execute("PRAGMA page_count").fetchone()[0])
        return pages * int(conn.execute("PRAGMA page_size").fetchone()[0])
    finally:
        conn.close()


def _missing(folder: Path, needed: int) -> int:
    """Quantos bytes faltam em ``folder`` para uma cópia de ``needed`` bytes, com a folga."""
    return needed + max(SPARE_BYTES, needed // 10) - shutil.disk_usage(folder).free


def _drop_partials(folder: Path, prefix: str) -> list[str]:
    """Sobras de um processo que morreu no meio da cópia (com folga para uma em andamento)."""
    removed = []
    for partial in folder.glob(f"{prefix}*.db.parcial"):
        if time.time() - partial.stat().st_mtime > 3600:
            partial.unlink(missing_ok=True)
            removed.append(partial.name)
    return removed


def make_room(source: Path, folder: Path) -> list[str]:
    """Abre espaço para a próxima cópia: apaga as automáticas mais antigas, uma a uma, só enquanto
    faltar. A mais recente fica sempre: é a única garantia até a nova terminar (D-87)."""
    folder.mkdir(parents=True, exist_ok=True)
    needed = _copy_bytes(source)
    removed = _drop_partials(folder, AUTO_PREFIX)
    files = sorted(folder.glob(f"{AUTO_PREFIX}*.db"), key=lambda f: f.name)[:-1]
    if _missing(folder, needed) - sum(f.stat().st_size for f in files) > 0:
        return removed  # nem apagando todas caberia: ficam, e a cópia diz que falta espaço
    dropped = []
    for old in files:
        if _missing(folder, needed) <= 0:
            break
        old.unlink(missing_ok=True)
        dropped.append(old.name)
    if dropped:
        log.warning(
            "pouco espaço em %s: %d cópia(s) antiga(s) apagada(s) para caber a nova. Aumente o "
            "volume ou reduza MENSAGEIRO_BACKUP_KEEP",
            folder,
            len(dropped),
        )
    return removed + dropped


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
    needed = _copy_bytes(source)
    if _missing(dest.parent, needed) > 0:
        # Antes, a cópia ocupava o resto do disco e só então falhava, e nesse meio-tempo o serviço
        # não tinha onde gravar.
        free = shutil.disk_usage(dest.parent).free
        raise NoRoom(
            f"espaço insuficiente em {dest.parent}: a cópia tem {needed // 1024**2} MiB, e há "
            f"{free // 1024**2} MiB livres"
        )
    started = time.monotonic()
    try:
        src = sqlite3.connect(f"file:{source}?mode=ro", uri=True, timeout=30)
        try:
            out = sqlite3.connect(tmp)
            try:
                # Num passo só (pages=-1): em WAL a leitura não trava quem escreve, e em vários
                # passos qualquer escrita de outra conexão recomeçaria a cópia do zero.
                src.backup(out, pages=-1)
                problem = integrity(out)
                if problem:
                    raise DamagedDatabase(f"integrity_check falhou na cópia: {problem}")
                webhooks = out.execute("SELECT count(*) FROM webhooks").fetchone()[0]
                revision = out.execute("SELECT version_num FROM alembic_version").fetchone()
            finally:
                out.close()
        finally:
            src.close()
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
    removed = _drop_partials(folder, prefix)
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
    make_room(source, folder)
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
        removed: list[str] = []
        try:
            removed = make_room(self.source, self.folder)
            result = backup_sqlite(self.source, dest, overwrite=True)
        except Exception as exc:  # registrado; vira o alerta backup_failed
            log.error("backup automático falhou: %s", exc)
            st.update(last_attempt_at=now, last_error=f"{type(exc).__name__}: {exc}"[:500])
            if isinstance(exc, DamagedDatabase) or corruption(exc):
                st.setdefault("damaged_at", now)
            self._write_status(st)
            return {"ok": False, "error": st["last_error"]}
        removed += rotate(self.folder, AUTO_PREFIX, self.settings.backup_keep)
        st.pop("damaged_at", None)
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
            "damaged": False,
        }
        if not self.enabled or st is None:
            return out
        out["failed"] = st.get("last_error")
        out["damaged"] = bool(st.get("damaged_at"))
        last_ok = st.get("last_ok_at")
        out["last_ok_at"] = last_ok
        if last_ok and now - int(last_ok) > 2 * self.interval_ms:
            out["stale_seconds"] = round((now - int(last_ok)) / 1000)
        return out


def latest_backup(folder: Path) -> Path | None:
    """A cópia automática mais recente (o nome traz a data; toda cópia já foi conferida)."""
    files = sorted(folder.glob(f"{AUTO_PREFIX}*.db"), key=lambda f: f.name)
    return files[-1] if files else None


def inspect_copy(path: Path) -> dict[str, Any]:
    """Confere uma cópia e resume o conteúdo. Levanta ``ValueError`` se não serve."""
    try:
        # Com um -wal ao lado (um ``.antes-<data>`` de outra restauração), ele faz parte do banco.
        alone = "" if Path(f"{path}-wal").exists() else "&immutable=1"
        conn = sqlite3.connect(f"file:{path}?mode=ro{alone}", uri=True)
        try:
            problem = integrity(conn)
            if problem:
                raise ValueError(f"{path} está corrompido: {problem}")
            revision = conn.execute("SELECT version_num FROM alembic_version").fetchone()
            total, pending, last = conn.execute(
                "SELECT count(*), coalesce(sum(status = 'pending'), 0), max(updated_at) "
                "FROM webhooks"
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise ValueError(f"{path} não é uma cópia válida do mensageiro: {exc}") from exc
    return {
        "file": str(path),
        "bytes": path.stat().st_size,
        "webhooks": total,
        "pending": pending,
        "last_change": datetime.fromtimestamp(last / 1000, UTC).strftime("%Y-%m-%d %H:%M UTC")
        if last
        else None,
        "schema_revision": revision[0] if revision else None,
    }


def restore_sqlite(
    target: Path, copy: Path, folder: Path, known: set[str], apply: bool
) -> dict[str, Any]:
    """Troca o banco pela cópia, com o serviço parado (D-86). O banco atual não é apagado: fica
    ao lado, com ``.antes-<data>`` no nome. Sem ``apply``, só confere e diz o que faria."""
    if copy.resolve() == target.resolve():
        raise ValueError("a cópia não pode ser o próprio banco")
    if not copy.is_file():
        raise ValueError(f"cópia não encontrada: {copy}")
    info = inspect_copy(copy)
    if info["schema_revision"] not in known:
        raise ValueError(
            f"{copy} é do esquema {info['schema_revision']}, que esta versão não conhece: use a "
            "versão do mensageiro que fez a cópia, ou uma mais nova"
        )
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(f"{target}.lock", "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("o serviço está usando o banco: pare-o antes de restaurar") from None
        free = shutil.disk_usage(target.parent).free
        if free < info["bytes"] * 1.1:
            raise ValueError(
                f"espaço insuficiente em {target.parent}: a cópia tem {info['bytes']} bytes, e há "
                f"{free} livres"
            )
        if not apply:
            return {"restored": False, **info}
        partial = target.with_name(target.name + ".restaurando")
        try:
            shutil.copyfile(copy, partial)
            if Path(f"{copy}-wal").exists():
                shutil.copyfile(f"{copy}-wal", f"{partial}-wal")
                merge = sqlite3.connect(partial)
                try:
                    merge.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                finally:
                    merge.close()
            inspect_copy(partial)  # a cópia da cópia também precisa abrir
            with open(partial, "rb+") as f:
                os.fsync(f.fileno())
        except BaseException:
            for extra in ("", "-wal", "-shm"):
                Path(f"{partial}{extra}").unlink(missing_ok=True)
            raise
        suffix = f".antes-{stamp(int(time.time() * 1000))}"
        kept = None
        # O -wal vai junto com o banco: sem ele, faltariam as últimas gravações.
        for extra in ("-wal", "-shm", ""):
            old = Path(f"{target}{extra}")
            if old.exists():
                old.rename(f"{target}{suffix}{extra}")
                kept = f"{target}{suffix}"
        partial.replace(target)
        directory = os.open(target.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        with suppress(OSError, ValueError):  # o aviso de corrupção era do banco trocado
            status = json.loads((folder / STATUS_FILE).read_text())
            status.update(last_error=None)
            status.pop("damaged_at", None)
            (folder / STATUS_FILE).write_text(json.dumps(status, ensure_ascii=False, indent=1))
    return {"restored": True, **info, "previous": kept}
