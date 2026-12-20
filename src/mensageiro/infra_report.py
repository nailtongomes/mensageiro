"""Projeções agregadas para supervisão global."""

from collections import Counter
from pathlib import Path
from typing import Any, Literal

from sqlalchemy import func, select

from .schema import incidents, source_tokens, supervisors
from .services import Services
from .upkeep import disk_status

Section = Literal["service", "storage", "alerts", "credentials", "events"]


def infrastructure(services: Services, section: Section) -> dict[str, Any]:
    now = services.repo.clock.now_ms()
    result: dict[str, Any] = {"schema_version": 1, "queried_at": now}
    if section == "service":
        summary = services.alerts.summary_snapshot()
        workers = summary["workers"]
        result.update(
            generated_at=summary["now"],
            backend=summary["backend"],
            db_size_bytes=summary["db_size_bytes"],
            workers_alive=sum(bool(w["alive"]) for w in workers),
            workers_total=len(workers),
            pending={
                k: summary["pending"][k]
                for k in ("total", "due", "in_flight", "oldest_due_lag_seconds")
            },
        )
    elif section == "alerts":
        counts = Counter((a.id.partition(":")[0], a.severity) for a in services.alerts.snapshot())
        result.update(
            items=[
                {"code": code, "severity": severity, "count": n}
                for (code, severity), n in sorted(counts.items())
            ]
        )
    elif section == "events":
        t = incidents.c
        with services.db.read() as conn:
            rows = (
                conn.execute(
                    select(t.code, t.severity, t.since, t.last_seen, t.resolved_at)
                    .where(t.resolved_at >= now - 30 * 86400000)
                    .order_by(t.resolved_at.desc(), t.id.desc())
                    .limit(101)
                )
                .mappings()
                .all()
            )
        result.update(
            resolved=[dict(r) for r in rows[:100]], truncated=len(rows) > 100, retention_days=30
        )
    elif section == "storage":
        backup = services.alerts.backup.health(now)
        disk = disk_status(services.settings.data_dir)
        spool = services.spool.stats() if services.spool else None
        path = services.db.sqlite_path()
        wal = None
        if path:
            try:
                wal = Path(str(path) + "-wal").stat().st_size
            except FileNotFoundError:
                wal = 0
            except OSError:
                pass
        result.update(
            wal_bytes=wal,
            disk={k: disk[k] for k in ("free_bytes", "free_percent", "total_bytes")}
            if disk
            else None,
            spool={
                k: spool[k]
                for k in (
                    "pending",
                    "size_bytes",
                    "unreadable_files",
                    "no_progress_seconds",
                    "max_file_percent",
                    "oldest_age_seconds",
                    "rejected_last_24h",
                )
            }
            if spool
            else None,
            backup={
                "enabled": backup["enabled"],
                "failed": bool(backup["failed"]),
                "last_ok_at": backup["last_ok_at"],
                "stale_seconds": backup["stale_seconds"],
            },
        )
    else:
        with services.db.read() as conn:
            for key, table in (("source_tokens", source_tokens), ("supervisors", supervisors)):
                expiry = table.c.expires_at
                result[key] = dict(
                    conn.execute(
                        select(
                            func.count().label("unrevoked"),
                            func.count().filter(expiry.is_(None)).label("no_expiry"),
                            func.count().filter(expiry <= now).label("expired"),
                            func.count()
                            .filter(expiry > now, expiry <= now + 7 * 86400000)
                            .label("expiring_7d"),
                        ).where(table.c.revoked_at.is_(None))
                    )
                    .mappings()
                    .one()
                )
    return result
