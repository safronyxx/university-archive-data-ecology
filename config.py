"""Application paths and default settings."""

import os
from pathlib import Path


BASE_DIR = Path(__file__).resolve().parent
DATABASE = BASE_DIR / "data" / "ecology.db"
BACKUP_DIR = BASE_DIR / "data" / "backups"
DATA_FILES_DIR = BASE_DIR / "data_files"
MONGODB_URI = os.environ.get("MONGODB_URI", "mongodb://127.0.0.1:27017")
MONGODB_DATABASE = os.environ.get("MONGODB_DATABASE", "ecology_archive")
DATABASE_KEY = os.environ.get("ECOLOGY_DB_KEY", "")
DEMO_PASSWORDS = {
    "admin": "admin123",
    "steward": "steward123",
    "auditor": "auditor123",
}
PASSWORD_HASH_METHOD = "pbkdf2:sha256"
USER_ROLES = {"admin", "steward", "auditor", "owner"}
USER_ROLE_LABELS = {
    "admin": "Администратор",
    "steward": "Дата-стюард",
    "auditor": "Аудитор",
    "owner": "Владелец данных",
}
COPY_KIND_LABELS = {
    "primary": "Основной объект",
    "backup": "Резервная копия",
    "derived": "Производный / потенциально тривиальный объект",
}
DEFAULT_STORAGE_RATES = {"price_per_gib": 12.0, "energy_kwh_per_gib": 0.8}
DEFAULT_RETENTION_DAYS = 365
