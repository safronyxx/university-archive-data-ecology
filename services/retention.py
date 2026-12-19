"""Category retention policies, automatic archival, and confirmed deletion."""

from __future__ import annotations

import os
import uuid
from pathlib import Path
from typing import Iterable

import sqlcipher3.dbapi2 as sqlite3

import config
from services.database import get_db
from services.metrics import calculate_metrics
from services.utils import utc_now


def get_retention_policies() -> list[sqlite3.Row]:
    with get_db() as db:
        return db.execute(
            "SELECT category,retention_days FROM retention_policies ORDER BY category"
        ).fetchall()


def ensure_retention_policy(category: str) -> int:
    category = category.strip()
    if not category:
        raise ValueError("Категория не может быть пустой.")
    with get_db() as db:
        policy = db.execute(
            "SELECT retention_days FROM retention_policies WHERE category = ?",
            (category,),
        ).fetchone()
        if policy:
            return int(policy["retention_days"])
        retention_days = config.DEFAULT_RETENTION_DAYS
        db.execute(
            """INSERT INTO retention_policies(category,retention_days,updated_at)
               VALUES (?,?,?)""",
            (category, retention_days, utc_now().isoformat()),
        )
    return retention_days


def save_retention_policies(policies: Iterable[tuple[str, int]], updated_by: int) -> int:
    now = utc_now().isoformat()
    saved = 0
    with get_db() as db:
        for category, retention_days in policies:
            db.execute(
                """INSERT INTO retention_policies(category,retention_days,updated_at,updated_by)
                   VALUES (?,?,?,?)
                   ON CONFLICT(category) DO UPDATE SET
                       retention_days=excluded.retention_days,
                       updated_at=excluded.updated_at,
                       updated_by=excluded.updated_by""",
                (category, retention_days, now, updated_by),
            )
            db.execute(
                "UPDATE records SET retention_days = ? WHERE category = ?",
                (retention_days, category),
            )
            saved += 1
    return saved


def get_expired_records(status: str) -> list[sqlite3.Row]:
    if status not in {"active", "archived"}:
        raise ValueError("Для retention допустим только статус active или archived.")
    with get_db() as db:
        records = db.execute(
            "SELECT * FROM records WHERE status = ? ORDER BY name",
            (status,),
        ).fetchall()
    expired_ids = calculate_metrics(records)["expired_ids"]
    return [record for record in records if record["id"] in expired_ids]


def archive_expired_records(actor_id: int | None = None) -> int:
    now = utc_now().isoformat()
    with get_db() as db:
        records = db.execute(
            "SELECT * FROM records WHERE status = 'active' ORDER BY id"
        ).fetchall()
        expired_ids = calculate_metrics(records)["expired_ids"]
        archived_count = 0
        for record in records:
            if record["id"] not in expired_ids:
                continue
            cursor = db.execute(
                "UPDATE records SET status = 'archived' WHERE id = ? AND status = 'active'",
                (record["id"],),
            )
            if cursor.rowcount != 1:
                continue
            db.execute(
                """UPDATE archive_requests
                   SET status = 'executed', executor_id = NULL, executed_at = ?
                   WHERE record_id = ? AND status IN ('pending', 'confirmed')""",
                (now, record["id"]),
            )
            db.execute(
                """INSERT INTO audit_log(user_id,action,entity,entity_id,details,created_at)
                   VALUES (?,?,?,?,?,?)""",
                (
                    actor_id,
                    "retention_auto_archive" if actor_id is None else "retention_archive",
                    "record",
                    record["id"],
                    (
                        f"Автоматически архивирован объект {record['name']} "
                        f"по сроку хранения категории «{record['category']}»"
                        if actor_id is None
                        else f"Администратор запустил архивацию объекта {record['name']} по retention"
                    ),
                    now,
                ),
            )
            archived_count += 1
    return archived_count


def delete_expired_archived_records(record_ids: list[int], user_id: int) -> int:
    selected_ids = set(record_ids)
    if not selected_ids:
        raise ValueError("Выберите хотя бы одну запись для удаления.")

    from services.inventory import get_file_path

    staged_files: list[tuple[Path, Path]] = []
    try:
        with get_db() as db:
            archived_records = db.execute(
                "SELECT * FROM records WHERE status = 'archived' ORDER BY id"
            ).fetchall()
            expired_ids = calculate_metrics(archived_records)["expired_ids"]
            eligible_by_id = {
                record["id"]: record
                for record in archived_records
                if record["id"] in expired_ids
            }
            if selected_ids - eligible_by_id.keys():
                raise ValueError("Удалять можно только архивные записи с истекшим сроком хранения.")

            now = utc_now().isoformat()
            for record_id in sorted(selected_ids):
                record = eligible_by_id[record_id]
                if record["source_path"]:
                    source_path = get_file_path(record["source_path"])
                    if source_path.is_file():
                        trash_directory = config.DATA_FILES_DIR / ".retention-trash"
                        trash_directory.mkdir(parents=True, exist_ok=True)
                        staged_path = trash_directory / f"{uuid.uuid4().hex}.pending"
                        os.replace(source_path, staged_path)
                        staged_files.append((staged_path, source_path))

                db.execute("DELETE FROM archive_requests WHERE record_id = ?", (record_id,))
                db.execute(
                    "DELETE FROM records WHERE id = ? AND status = 'archived'",
                    (record_id,),
                )
                db.execute(
                    """INSERT INTO audit_log(user_id,action,entity,entity_id,details,created_at)
                       VALUES (?,?,?,?,?,?)""",
                    (
                        user_id,
                        "retention_delete",
                        "record",
                        record_id,
                        f"Физически удалён архивный объект {record['name']} по подтверждению администратора",
                        now,
                    ),
                )
    except (OSError, sqlite3.Error, ValueError):
        for staged_path, source_path in reversed(staged_files):
            if staged_path.exists() and not source_path.exists():
                os.replace(staged_path, source_path)
        raise

    for staged_path, _ in staged_files:
        staged_path.unlink(missing_ok=True)
    return len(selected_ids)
