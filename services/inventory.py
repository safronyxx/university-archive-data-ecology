"""Synchronize file metadata from the managed data directory into SQLite."""

from __future__ import annotations

import hashlib
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import config
from services.database import get_db
from services.retention import ensure_retention_policy
from services.utils import utc_now


def _file_checksum(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def synchronize_data_files(
    directory: Path | None = None,
    actor_id: int | None = None,
) -> dict[str, int]:
    """Import new files, refresh changed metadata, and mark removed files missing."""
    data_directory = (directory or config.DATA_FILES_DIR).resolve()
    data_directory.mkdir(parents=True, exist_ok=True)
    default_category = "Импортированный источник"
    upload_category = "Загрузка владельца"
    retention_days = {
        default_category: ensure_retention_policy(default_category),
        upload_category: ensure_retention_policy(upload_category),
    }
    with get_db() as db:
        upload_owners = {
            str(row["id"]): (row["id"], row["full_name"])
            for row in db.execute("SELECT id,full_name FROM users").fetchall()
        }

    discovered: list[dict[str, Any]] = []
    def raise_walk_error(error: OSError) -> None:
        raise error

    for current_directory, child_directories, filenames in os.walk(
        data_directory,
        onerror=raise_walk_error,
        followlinks=False,
    ):
        current_path = Path(current_directory)
        child_directories[:] = [
            name for name in child_directories
            if name != ".retention-trash" and not (current_path / name).is_symlink()
        ]
        for filename in filenames:
            if filename == ".DS_Store":
                continue
            path = current_path / filename
            if path.is_symlink() or not path.is_file():
                continue
            stat = path.stat()
            relative = path.relative_to(data_directory)
            parent = relative.parent.as_posix()
            parts = relative.parts
            upload_owner = (
                upload_owners.get(parts[1])
                if len(parts) > 2 and parts[0] == "owner_uploads"
                else None
            )
            category = upload_category if upload_owner else default_category
            discovered.append(
                {
                    "source_path": relative.as_posix(),
                    "name": path.name,
                    "data_type": path.suffix.lstrip(".").upper() or "FILE",
                    "owner": upload_owner[1] if upload_owner else (
                        parent if parent != "." else "Файловый архив"
                    ),
                    "category": category,
                    "created_by": upload_owner[0] if upload_owner else None,
                    "size_bytes": stat.st_size,
                    "created_at": datetime.fromtimestamp(
                        getattr(stat, "st_birthtime", stat.st_ctime), timezone.utc
                    ).isoformat(),
                    "modified_at": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(),
                    "last_accessed_at": datetime.fromtimestamp(stat.st_atime, timezone.utc).isoformat(),
                    "checksum": _file_checksum(path),
                }
            )
    discovered.sort(key=lambda file: file["source_path"])

    counts = {"added": 0, "updated": 0, "marked_missing": 0, "restored": 0}
    found_paths = {file["source_path"] for file in discovered}
    with get_db() as db:
        existing_rows = db.execute(
            """SELECT id,source_path,status,status_before_missing
               FROM records WHERE source_path IS NOT NULL"""
        ).fetchall()
        existing = {row["source_path"]: row for row in existing_rows}

        for file in discovered:
            row = existing.get(file["source_path"])
            if row is None:
                db.execute(
                    """INSERT INTO records(
                           name,category,data_type,owner,size_bytes,created_at,modified_at,
                           last_accessed_at,retention_days,checksum,quality_score,description,
                           created_by,copy_kind,source_path
                       ) VALUES (?,?,?,?,?,?,?,?,?,?,1.0,'',?,'primary',?)""",
                    (
                        file["name"],
                        file["category"],
                        file["data_type"],
                        file["owner"],
                        file["size_bytes"],
                        file["created_at"],
                        file["modified_at"],
                        file["last_accessed_at"],
                        retention_days[file["category"]],
                        file["checksum"],
                        file["created_by"],
                        file["source_path"],
                    ),
                )
                counts["added"] += 1
                continue

            next_status = row["status"]
            status_before_missing = row["status_before_missing"]
            if next_status == "missing":
                next_status = status_before_missing or "active"
                status_before_missing = None
                counts["restored"] += 1

            previous = db.execute(
                """SELECT name,data_type,owner,size_bytes,created_at,modified_at,
                          last_accessed_at,checksum,status,status_before_missing
                   FROM records WHERE id = ?""",
                (row["id"],),
            ).fetchone()
            display_name = (
                previous["name"]
                if file["source_path"].startswith("owner_uploads/")
                else file["name"]
            )
            values = (
                display_name,
                file["data_type"],
                file["size_bytes"],
                file["created_at"],
                file["modified_at"],
                file["last_accessed_at"],
                file["checksum"],
                next_status,
                status_before_missing,
            )
            previous_values = tuple(previous[key] for key in (
                "name", "data_type", "size_bytes", "created_at", "modified_at",
                "last_accessed_at", "checksum", "status", "status_before_missing",
            ))
            if values != previous_values:
                db.execute(
                    """UPDATE records
                       SET name=?,data_type=?,size_bytes=?,created_at=?,modified_at=?,
                           last_accessed_at=?,checksum=?,status=?,status_before_missing=?,
                           duplicate_reviewed_checksum=
                               CASE WHEN checksum != ? THEN NULL ELSE duplicate_reviewed_checksum END,
                           duplicate_reviewed_by=
                               CASE WHEN checksum != ? THEN NULL ELSE duplicate_reviewed_by END,
                           duplicate_reviewed_at=
                               CASE WHEN checksum != ? THEN NULL ELSE duplicate_reviewed_at END,
                           duplicate_of_id=
                               CASE WHEN checksum != ? THEN NULL ELSE duplicate_of_id END
                       WHERE id=?""",
                    (*values, file["checksum"], file["checksum"], file["checksum"],
                     file["checksum"], row["id"]),
                )
                counts["updated"] += 1

        for row in existing_rows:
            if row["source_path"] in found_paths or row["status"] == "missing":
                continue
            db.execute(
                """UPDATE records
                   SET status_before_missing=status,status='missing'
                   WHERE id=? AND status IN ('active','archived')""",
                (row["id"],),
            )
            if db.execute("SELECT changes()").fetchone()[0]:
                counts["marked_missing"] += 1

        if any(counts.values()):
            db.execute(
                """INSERT INTO audit_log(user_id,action,entity,entity_id,details,created_at)
                   VALUES (?,?,?,?,?,?)""",
                (
                    actor_id,
                    "data_files_sync",
                    "directory",
                    None,
                    (
                        f"Синхронизация data_files: добавлено {counts['added']}, "
                        f"обновлено {counts['updated']}, отмечено отсутствующими "
                        f"{counts['marked_missing']}, восстановлено {counts['restored']}"
                    ),
                    utc_now().isoformat(),
                ),
            )

    return counts


def get_file_path(source_path: str, directory: Path | None = None) -> Path:
    """Resolve a database path and reject anything outside the managed directory."""
    root = (directory or config.DATA_FILES_DIR).resolve()
    relative = Path(source_path)
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError("Некорректный путь к файлу в data_files.")
    candidate = root / relative
    for parent in (candidate, *candidate.parents):
        if parent == root.parent:
            break
        if parent != root and parent.is_symlink():
            raise ValueError("Нельзя выполнять операцию с символической ссылкой в data_files.")
    resolved = candidate.resolve()
    try:
        resolved.relative_to(root)
    except ValueError as error:
        raise ValueError("Путь к файлу выходит за пределы data_files.") from error
    return resolved
