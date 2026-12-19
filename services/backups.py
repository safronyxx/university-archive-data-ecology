"""SQLite full/incremental backup creation and restoration helpers."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import zipfile
from pathlib import Path
from typing import Any

import sqlcipher3.dbapi2 as sqlite3

from services.database import connect_encrypted_database
from services.utils import utc_now


BACKUP_FORMAT_VERSION = 1


class BackupError(Exception):
    """Raised when a backup or its incremental chain cannot be trusted."""


def backup_files(backup_dir: Path) -> list[Path]:
    return sorted(
        [*backup_dir.glob("ecology_*.db"), *backup_dir.glob("ecology_*_incremental.zip")],
        key=lambda path: path.name,
    )


def backup_manifest_path(backup_path: Path) -> Path:
    return backup_path.with_suffix(backup_path.suffix + ".json")


def database_page_size(database_bytes: bytes) -> int:
    if len(database_bytes) < 100:
        raise BackupError("Файл не является корректной базой данных.")

    if database_bytes[:16] == b"SQLite format 3\x00":
        page_size = int.from_bytes(database_bytes[16:18], "big")
        if page_size == 1:
            page_size = 65536
        if page_size < 512 or page_size > 65536 or page_size & (page_size - 1):
            raise BackupError("В заголовке SQLite указана некорректная страница.")
        return page_size

    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as database_file:
        temporary_path = Path(database_file.name)
        database_file.write(database_bytes)
    try:
        connection = connect_encrypted_database(temporary_path)
        try:
            return int(connection.execute("PRAGMA page_size").fetchone()[0])
        finally:
            connection.close()
    except (OSError, RuntimeError, sqlite3.Error) as error:
        raise BackupError("Файл не является доступной базой SQLCipher.") from error
    finally:
        temporary_path.unlink(missing_ok=True)


def snapshot_database(database_path: Path, backup_dir: Path) -> bytes:
    backup_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        prefix=".snapshot-",
        suffix=".db",
        dir=backup_dir,
        delete=False,
    ) as snapshot_file:
        snapshot_path = Path(snapshot_file.name)

    try:
        source = connect_encrypted_database(database_path)
        try:
            destination = connect_encrypted_database(snapshot_path)
            try:
                source.backup(destination)
            finally:
                destination.close()
        finally:
            source.close()
        return snapshot_path.read_bytes()
    finally:
        snapshot_path.unlink(missing_ok=True)


def next_backup_path(kind: str, suffix: str, backup_dir: Path) -> Path:
    timestamp = utc_now().strftime("%Y%m%d_%H%M%S")
    for sequence in range(1000):
        path = backup_dir / f"ecology_{timestamp}_{sequence:03d}_{kind}.{suffix}"
        if not path.exists() and not backup_manifest_path(path).exists():
            return path
    raise BackupError("Не удалось сформировать уникальное имя резервной копии.")


def write_backup_manifest(backup_path: Path, manifest: dict[str, Any]) -> None:
    manifest_path = backup_manifest_path(backup_path)
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        prefix=f".{manifest_path.name}.",
        suffix=".tmp",
        dir=backup_path.parent,
        delete=False,
    ) as manifest_file:
        temporary_path = Path(manifest_file.name)
        json.dump(manifest, manifest_file, ensure_ascii=False, sort_keys=True)
        manifest_file.flush()
        os.fsync(manifest_file.fileno())
    try:
        os.replace(temporary_path, manifest_path)
    finally:
        temporary_path.unlink(missing_ok=True)


def write_full_backup(database_bytes: bytes, backup_dir: Path) -> tuple[Path, str]:
    page_size = database_page_size(database_bytes)
    target = next_backup_path("full", "db", backup_dir)
    target_hash = hashlib.sha256(database_bytes).hexdigest()
    temporary_path = target.with_name(f".{target.name}.tmp")
    try:
        with temporary_path.open("xb") as backup_file:
            backup_file.write(database_bytes)
            backup_file.flush()
            os.fsync(backup_file.fileno())
        os.replace(temporary_path, target)
        write_backup_manifest(
            target,
            {
                "format_version": BACKUP_FORMAT_VERSION,
                "kind": "full",
                "created_at": utc_now().isoformat(),
                "size_bytes": len(database_bytes),
                "page_size": page_size,
                "sha256": target_hash,
            },
        )
    except OSError:
        target.unlink(missing_ok=True)
        temporary_path.unlink(missing_ok=True)
        raise
    return target, target_hash


def write_incremental_backup(
    database_bytes: bytes,
    parent_bytes: bytes,
    parent_path: Path,
    backup_dir: Path,
) -> tuple[Path, str, int]:
    page_size = database_page_size(database_bytes)
    if database_page_size(parent_bytes) != page_size:
        raise BackupError("Размер страницы SQLite изменился; требуется полная копия.")

    changed_pages: list[int] = []
    page_data = bytearray()
    page_count = (len(database_bytes) + page_size - 1) // page_size
    for page_index in range(page_count):
        offset = page_index * page_size
        current_page = database_bytes[offset:offset + page_size].ljust(page_size, b"\x00")
        parent_page = parent_bytes[offset:offset + page_size].ljust(page_size, b"\x00")
        if current_page != parent_page:
            changed_pages.append(page_index)
            page_data.extend(current_page)

    target = next_backup_path("incremental", "zip", backup_dir)
    target_hash = hashlib.sha256(database_bytes).hexdigest()
    manifest = {
        "format_version": BACKUP_FORMAT_VERSION,
        "kind": "incremental",
        "created_at": utc_now().isoformat(),
        "parent": parent_path.name,
        "parent_sha256": hashlib.sha256(parent_bytes).hexdigest(),
        "size_bytes": len(database_bytes),
        "page_size": page_size,
        "changed_pages": changed_pages,
        "sha256": target_hash,
    }
    temporary_path = target.with_name(f".{target.name}.tmp")
    try:
        with zipfile.ZipFile(temporary_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("manifest.json", json.dumps(manifest, sort_keys=True))
            archive.writestr("pages.bin", page_data)
        os.replace(temporary_path, target)
    except OSError:
        temporary_path.unlink(missing_ok=True)
        raise
    return target, target_hash, len(changed_pages)


def read_backup_manifest(backup_path: Path) -> dict[str, Any] | None:
    if backup_path.suffix == ".zip":
        try:
            with zipfile.ZipFile(backup_path) as archive:
                manifest_data = archive.read("manifest.json")
            manifest = json.loads(manifest_data)
        except (OSError, KeyError, zipfile.BadZipFile, json.JSONDecodeError, UnicodeDecodeError) as error:
            raise BackupError(f"Не удалось прочитать манифест копии {backup_path.name}.") from error
    else:
        manifest_path = backup_manifest_path(backup_path)
        if not manifest_path.exists():
            if backup_path.stem.endswith("_full"):
                raise BackupError(f"У полной копии {backup_path.name} отсутствует манифест.")
            return None
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError) as error:
            raise BackupError(f"Не удалось прочитать манифест копии {backup_path.name}.") from error

    if not isinstance(manifest, dict) or manifest.get("format_version") != BACKUP_FORMAT_VERSION:
        raise BackupError(f"У копии {backup_path.name} неподдерживаемый формат.")
    return manifest


def validate_backup_hash(database_bytes: bytes, manifest: dict[str, Any], backup_name: str) -> None:
    if manifest.get("size_bytes") != len(database_bytes):
        raise BackupError(f"Размер копии {backup_name} не совпадает с манифестом.")
    expected_hash = manifest.get("sha256")
    actual_hash = hashlib.sha256(database_bytes).hexdigest()
    if not isinstance(expected_hash, str) or actual_hash != expected_hash:
        raise BackupError(f"Контрольная сумма копии {backup_name} не совпадает.")


def reconstruct_backup(backup_path: Path, backup_dir: Path) -> bytes:
    incremental_chain: list[tuple[Path, dict[str, Any]]] = []
    visited: set[str] = set()
    current_path = backup_path

    while True:
        if current_path.name in visited:
            raise BackupError("В цепочке резервных копий обнаружен цикл.")
        visited.add(current_path.name)
        if current_path.parent.resolve() != backup_dir.resolve() or not current_path.is_file():
            raise BackupError(f"В цепочке отсутствует копия {current_path.name}.")

        manifest = read_backup_manifest(current_path)
        if manifest is None:
            if current_path.suffix != ".db":
                raise BackupError(f"Неизвестный формат копии {current_path.name}.")
            database_bytes = current_path.read_bytes()
            database_page_size(database_bytes)
            break

        kind = manifest.get("kind")
        if kind == "full":
            if current_path.suffix != ".db":
                raise BackupError("Полная копия имеет неверное расширение.")
            database_bytes = current_path.read_bytes()
            validate_backup_hash(database_bytes, manifest, current_path.name)
            if database_page_size(database_bytes) != manifest.get("page_size"):
                raise BackupError(f"Размер страницы копии {current_path.name} поврежден.")
            break
        if kind != "incremental" or current_path.suffix != ".zip":
            raise BackupError(f"Некорректный тип копии {current_path.name}.")

        incremental_chain.append((current_path, manifest))
        parent_name = manifest.get("parent")
        if not isinstance(parent_name, str) or Path(parent_name).name != parent_name:
            raise BackupError(f"Некорректная ссылка на родительскую копию в {current_path.name}.")
        current_path = backup_dir / parent_name

    for incremental_path, manifest in reversed(incremental_chain):
        if hashlib.sha256(database_bytes).hexdigest() != manifest.get("parent_sha256"):
            raise BackupError(f"Контрольная сумма родительской копии для {incremental_path.name} не совпадает.")
        page_size = manifest.get("page_size")
        target_size = manifest.get("size_bytes")
        changed_pages = manifest.get("changed_pages")
        if (
            not isinstance(page_size, int)
            or not isinstance(target_size, int)
            or target_size < 100
            or not isinstance(changed_pages, list)
            or any(not isinstance(page, int) or page < 0 for page in changed_pages)
            or len(set(changed_pages)) != len(changed_pages)
            or database_page_size(database_bytes) != page_size
        ):
            raise BackupError(f"Метаданные инкрементальной копии {incremental_path.name} некорректны.")
        if any(page * page_size >= target_size for page in changed_pages):
            raise BackupError(f"В инкрементальной копии {incremental_path.name} указан лишний блок.")

        try:
            with zipfile.ZipFile(incremental_path) as archive:
                page_data = archive.read("pages.bin")
        except (OSError, KeyError, zipfile.BadZipFile) as error:
            raise BackupError(f"Не удалось прочитать блоки копии {incremental_path.name}.") from error
        if len(page_data) != page_size * len(changed_pages):
            raise BackupError(f"Размер инкрементальных данных в {incremental_path.name} некорректен.")

        restored = bytearray(database_bytes[:target_size].ljust(target_size, b"\x00"))
        for position, page_index in enumerate(changed_pages):
            start = page_index * page_size
            end = min(start + page_size, target_size)
            data_start = position * page_size
            restored[start:end] = page_data[data_start:data_start + end - start]
        database_bytes = bytes(restored)
        validate_backup_hash(database_bytes, manifest, incremental_path.name)

    return database_bytes


def check_sqlite_integrity(database_path: Path) -> str:
    with database_path.open("rb") as database_file:
        is_plaintext = database_file.read(16) == b"SQLite format 3\x00"
    connection = (
        sqlite3.connect(database_path)
        if is_plaintext
        else connect_encrypted_database(database_path)
    )
    try:
        return str(connection.execute("PRAGMA integrity_check").fetchone()[0])
    finally:
        connection.close()
