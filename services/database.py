"""SQLite connection, schema initialization, and seed data."""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
from datetime import timedelta
from pathlib import Path

import sqlcipher3.dbapi2 as sqlite3
from werkzeug.security import generate_password_hash

import config
from services.utils import utc_now


def _database_key() -> str:
    key = config.DATABASE_KEY
    if not re.fullmatch(r"[0-9a-fA-F]{64}", key):
        raise RuntimeError(
            "Для шифрования базы задайте ECOLOGY_DB_KEY как 64 шестнадцатеричных символа."
        )
    return key


def _apply_database_key(connection: sqlite3.Connection, key: str) -> None:
    connection.execute(f"""PRAGMA key = "x'{key}'" """)
    connection.execute("PRAGMA cipher_memory_security = ON")


def connect_encrypted_database(path: Path) -> sqlite3.Connection:
    """Открывает SQLCipher-базу и проверяет ключ чтением ее схемы."""
    key = _database_key()
    connection = sqlite3.connect(path)
    try:
        _apply_database_key(connection, key)
        connection.execute("SELECT count(*) FROM sqlite_master").fetchone()
    except sqlite3.DatabaseError as error:
        connection.close()
        raise RuntimeError(
            "Не удалось открыть базу SQLCipher: проверьте ECOLOGY_DB_KEY и целостность файла."
        ) from error
    return connection


def encrypt_plaintext_database(path: Path) -> None:
    """Атомарно шифрует существующую обычную SQLite-базу."""
    if not path.is_file() or path.stat().st_size == 0:
        return
    with path.open("rb") as database_file:
        if database_file.read(16) != b"SQLite format 3\x00":
            return

    key = _database_key()
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        prefix=".encrypted-",
        suffix=".db",
        dir=path.parent,
        delete=False,
    ) as temporary_file:
        temporary_path = Path(temporary_file.name)

    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(temporary_path)
        _apply_database_key(connection, key)
        connection.execute("ATTACH DATABASE ? AS plaintext KEY ''", (str(path),))
        connection.execute("SELECT count(*) FROM plaintext.sqlite_master").fetchone()
        connection.execute("SELECT sqlcipher_export('main', 'plaintext')").fetchone()
        connection.execute("DETACH DATABASE plaintext")
        connection.commit()
        connection.close()
        connection = None

        validation = connect_encrypted_database(temporary_path)
        try:
            integrity = validation.execute("PRAGMA integrity_check").fetchone()[0]
            if integrity != "ok":
                raise RuntimeError(f"Проверка целостности после шифрования вернула: {integrity}")
        finally:
            validation.close()
        os.replace(temporary_path, path)
    finally:
        if connection is not None:
            connection.close()
        temporary_path.unlink(missing_ok=True)


def get_db() -> sqlite3.Connection:
    """Открывает зашифрованную SQLCipher-базу с режимом строк-словарей."""
    config.DATABASE.parent.mkdir(parents=True, exist_ok=True)
    encrypt_plaintext_database(config.DATABASE)
    connection = connect_encrypted_database(config.DATABASE)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def init_db() -> None:
    """Создаёт схему БД и демонстрационные данные при первом запуске."""
    with get_db() as db:
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                full_name TEXT NOT NULL,
                role TEXT NOT NULL CHECK(role IN ('admin', 'steward', 'auditor', 'owner')),
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS records (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                category TEXT NOT NULL,
                data_type TEXT NOT NULL,
                owner TEXT NOT NULL,
                size_bytes INTEGER NOT NULL CHECK(size_bytes >= 0),
                created_at TEXT NOT NULL,
                modified_at TEXT NOT NULL,
                last_accessed_at TEXT,
                retention_days INTEGER NOT NULL DEFAULT 365 CHECK(retention_days > 0),
                checksum TEXT NOT NULL,
                quality_score REAL NOT NULL DEFAULT 1 CHECK(quality_score >= 0 AND quality_score <= 1),
                description TEXT DEFAULT '',
                status TEXT NOT NULL DEFAULT 'active',
                created_by INTEGER REFERENCES users(id),
                copy_kind TEXT NOT NULL DEFAULT 'primary'
                    CHECK(copy_kind IN ('primary', 'backup', 'derived')),
                original_size_bytes INTEGER
                    CHECK(original_size_bytes IS NULL OR original_size_bytes >= size_bytes),
                source_path TEXT,
                status_before_missing TEXT,
                duplicate_reviewed_checksum TEXT,
                duplicate_reviewed_by INTEGER REFERENCES users(id),
                duplicate_reviewed_at TEXT,
                duplicate_of_id INTEGER
            );
            CREATE TABLE IF NOT EXISTS audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER REFERENCES users(id),
                action TEXT NOT NULL,
                entity TEXT NOT NULL,
                entity_id INTEGER,
                details TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS archive_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                record_id INTEGER NOT NULL REFERENCES records(id),
                requester_id INTEGER NOT NULL REFERENCES users(id),
                reviewer_id INTEGER REFERENCES users(id),
                executor_id INTEGER REFERENCES users(id),
                request_type TEXT NOT NULL DEFAULT 'archive'
                    CHECK(request_type IN ('archive', 'delete')),
                status TEXT NOT NULL CHECK(status IN ('pending', 'confirmed', 'rejected', 'executed')),
                created_at TEXT NOT NULL,
                reviewed_at TEXT,
                executed_at TEXT
            );
            CREATE UNIQUE INDEX IF NOT EXISTS one_open_archive_request_per_record
                ON archive_requests(record_id) WHERE status IN ('pending', 'confirmed');
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS retention_policies (
                category TEXT PRIMARY KEY NOT NULL,
                retention_days INTEGER NOT NULL CHECK(retention_days > 0),
                updated_at TEXT NOT NULL,
                updated_by INTEGER REFERENCES users(id)
            );
            CREATE TABLE IF NOT EXISTS metric_snapshots (
                snapshot_date TEXT PRIMARY KEY,
                captured_at TEXT NOT NULL,
                total_records INTEGER NOT NULL,
                total_size INTEGER NOT NULL,
                toxicity REAL NOT NULL,
                ecology_index REAL NOT NULL,
                duplicate_share REAL NOT NULL,
                backup_share REAL NOT NULL,
                derived_share REAL NOT NULL,
                dark_share REAL NOT NULL,
                expired_share REAL NOT NULL,
                quality_defect_share REAL NOT NULL,
                by_type_json TEXT NOT NULL,
                by_category_json TEXT NOT NULL,
                by_owner_json TEXT NOT NULL
            );
            """
        )
        record_columns = {row["name"] for row in db.execute("PRAGMA table_info(records)")}
        if "copy_kind" not in record_columns:
            db.execute(
                """ALTER TABLE records ADD COLUMN copy_kind TEXT NOT NULL DEFAULT 'primary'
                   CHECK(copy_kind IN ('primary', 'backup', 'derived'))"""
            )
        if "original_size_bytes" not in record_columns:
            db.execute("ALTER TABLE records ADD COLUMN original_size_bytes INTEGER")
        if "status_before_missing" not in record_columns:
            db.execute("ALTER TABLE records ADD COLUMN status_before_missing TEXT")
        if "source_path" not in record_columns:
            db.execute("ALTER TABLE records ADD COLUMN source_path TEXT")
            legacy_records = db.execute(
                "SELECT id,name FROM records WHERE status = 'active'"
            ).fetchall()
            db.execute(
                """UPDATE records
                   SET status = 'archived'
                   WHERE status = 'active'"""
            )
            now = utc_now().isoformat()
            db.executemany(
                """INSERT INTO audit_log(user_id,action,entity,entity_id,details,created_at)
                   VALUES (NULL,'legacy_records_archived','record',?,?,?)""",
                [
                    (
                        row["id"],
                        f"Объект {row['name']} архивирован при переходе на каталог data_files",
                        now,
                    )
                    for row in legacy_records
                ],
            )
        for column, definition in (
            ("duplicate_reviewed_checksum", "TEXT"),
            ("duplicate_reviewed_by", "INTEGER REFERENCES users(id)"),
            ("duplicate_reviewed_at", "TEXT"),
            ("duplicate_of_id", "INTEGER"),
        ):
            if column not in record_columns:
                db.execute(f"ALTER TABLE records ADD COLUMN {column} {definition}")
        archive_request_columns = {
            row["name"] for row in db.execute("PRAGMA table_info(archive_requests)")
        }
        if "request_type" not in archive_request_columns:
            db.execute(
                """ALTER TABLE archive_requests ADD COLUMN request_type TEXT NOT NULL
                   DEFAULT 'archive' CHECK(request_type IN ('archive', 'delete'))"""
            )
        db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS records_source_path_unique "
            "ON records(source_path) WHERE source_path IS NOT NULL"
        )
        db.executemany(
            "INSERT OR IGNORE INTO settings(key, value) VALUES (?, ?)",
            [(key, str(value)) for key, value in config.DEFAULT_STORAGE_RATES.items()],
        )
        if db.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0:
            users = [
                ("admin", generate_password_hash(config.DEMO_PASSWORDS["admin"], method=config.PASSWORD_HASH_METHOD), "Администратор хранилища", "admin"),
                ("steward", generate_password_hash(config.DEMO_PASSWORDS["steward"], method=config.PASSWORD_HASH_METHOD), "Дата-стюард", "steward"),
                ("auditor", generate_password_hash(config.DEMO_PASSWORDS["auditor"], method=config.PASSWORD_HASH_METHOD), "Аудитор", "auditor"),
            ]
            db.executemany(
                "INSERT INTO users(username,password_hash,full_name,role,created_at) VALUES (?,?,?,?,?)",
                [(username, password_hash, full_name, role, utc_now().isoformat()) for username, password_hash, full_name, role in users],
            )
        migrate_demo_password_hashes(db)
        db.execute(
            """INSERT OR IGNORE INTO retention_policies(category,retention_days,updated_at)
               SELECT category,MIN(retention_days),? FROM records GROUP BY category""",
            (utc_now().isoformat(),),
        )


def migrate_demo_password_hashes(db: sqlite3.Connection) -> None:
    """Переводит старые demo scrypt-хеши на алгоритм, доступный этому Python."""
    if hasattr(hashlib, "scrypt"):
        return
    for username, password in config.DEMO_PASSWORDS.items():
        row = db.execute("SELECT password_hash FROM users WHERE username = ?", (username,)).fetchone()
        if row and row["password_hash"].startswith("scrypt:"):
            db.execute(
                "UPDATE users SET password_hash = ? WHERE username = ?",
                (generate_password_hash(password, method=config.PASSWORD_HASH_METHOD), username),
            )


def seed_records(db: sqlite3.Connection) -> None:
    """Добавляет небольшой воспроизводимый набор для демонстрации системы."""
    now = utc_now()
    rows = [
        ("Результаты сессии 2025", "Образование", "CSV", "Учебный офис", 2_400_000, 420, 5, "active"),
        ("Результаты сессии 2025 копия", "Образование", "CSV", "Учебный офис", 2_400_000, 420, 5, "active"),
        ("Диссертации кафедры ИТ", "Научные работы", "PDF", "Кафедра ИТ", 78_000_000, 900, 260, "active"),
        ("Старый каталог абитуриентов", "Приёмная комиссия", "XLSX", "Приёмная комиссия", 15_000_000, 3650, 1200, "active"),
        ("Публичный справочник", "Справочники", "JSON", "ИТ-служба", 680_000, 365, 2, "active"),
    ]
    for name, category, data_type, owner, size, age_days, inactive_days, status in rows:
        modified = now - timedelta(days=age_days)
        accessed = now - timedelta(days=inactive_days)
        source_name = "Результаты сессии 2025" if "копия" in name else name
        checksum = hashlib.sha256(source_name.encode("utf-8")).hexdigest()
        db.execute(
            """INSERT INTO records(name,category,data_type,owner,size_bytes,created_at,modified_at,
               last_accessed_at,retention_days,checksum,quality_score,description,status)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (name, category, data_type, owner, size, modified.isoformat(), modified.isoformat(), accessed.isoformat(),
             1095, checksum, 0.92 if "копия" not in name else 0.65, "Демонстрационная запись", status),
        )


