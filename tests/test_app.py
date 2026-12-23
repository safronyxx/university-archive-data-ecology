"""Минимальные автоматические проверки функциональности курсового проекта."""

import csv
import io
import os
import shutil
import tempfile
from pathlib import Path

import pytest

os.environ["ECOLOGY_DB_KEY"] = "0" * 64

import config
_TEST_DATABASE_DIR = tempfile.TemporaryDirectory()
config.DATABASE = Path(_TEST_DATABASE_DIR.name) / "ecology.db"

import app as app_module
import services.archive as archive_service
from app import app, calculate_metrics, current_records
from pymongo.errors import ServerSelectionTimeoutError
from services.inventory import synchronize_data_files
from services.metrics import calculate_quality_metrics
from services.retention import archive_expired_records, delete_expired_archived_records


class FakeMongoCursor:
    def __init__(self, documents):
        self.documents = documents

    def sort(self, field, direction):
        self.documents.sort(key=lambda document: document[field], reverse=direction < 0)
        return self

    def limit(self, count):
        self.documents = self.documents[:count]
        return self

    def __iter__(self):
        return iter(self.documents)


class FakeMongoCollection:
    def __init__(self):
        self.documents = {}

    def find_one(self, query):
        return self.documents.get(query["_id"])

    def replace_one(self, query, document, upsert=False):
        self.documents[query["_id"]] = dict(document)

    def delete_many(self, query):
        retained = set(query["_id"]["$nin"])
        self.documents = {
            key: document
            for key, document in self.documents.items()
            if key in retained
        }

    def find(self, query, projection):
        documents = [
            {key: value for key, value in document.items() if projection.get(key, 0)}
            for document in self.documents.values()
            if "snapshot_date" in document
        ]
        return FakeMongoCursor(documents)


def test_anonymous_user_is_redirected():
    client = app.test_client()
    response = client.get("/")
    assert response.status_code == 302
    assert "/login" in response.location


def test_database_is_encrypted_and_rejects_an_incorrect_key(tmp_path, monkeypatch):
    database_path = tmp_path / "encrypted.db"
    monkeypatch.setattr(config, "DATABASE", database_path)
    app_module.init_db()

    assert database_path.read_bytes()[:16] != b"SQLite format 3\x00"
    with app_module.sqlite3.connect(database_path) as connection:
        wrong_key = "f" * 64
        connection.execute(f"""PRAGMA key = "x'{wrong_key}'" """)
        with pytest.raises(app_module.sqlite3.DatabaseError):
            connection.execute("SELECT count(*) FROM sqlite_master").fetchone()


def login(client, username="admin", password="admin123"):
    return client.post("/login", data={"username": username, "password": password}, follow_redirects=True)


def test_admin_can_open_dashboard_and_metrics_api(tmp_path, monkeypatch):
    client = isolated_client(tmp_path, monkeypatch)
    response = login(client)
    dashboard = response.get_data(as_text=True)
    assert response.status_code == 200
    assert "Состояние данных вуза" in dashboard
    assert 'id="typeChart"' in dashboard
    assert 'id="categoryChart"' in dashboard
    assert 'id="ownerChart"' in dashboard
    assert "Весь архив" in dashboard
    metrics = client.get("/api/metrics")
    assert metrics.status_code == 200
    assert 0 <= metrics.json["ecology_index"] <= 1


def test_sqlite_metric_history_is_materialized_in_mongodb(tmp_path, monkeypatch):
    collection = FakeMongoCollection()
    collection.documents["stale-snapshot"] = {
        "_id": "stale-snapshot",
        "snapshot_date": "2025-01-01",
        "total_size": 100,
        "ecology_index": 0.9,
        "toxicity": 0.1,
    }
    monkeypatch.setattr(archive_service, "get_metric_snapshot_collection", lambda: collection)
    monkeypatch.setattr(config, "DATABASE", tmp_path / "ecology.db")
    app_module.init_db()
    with app_module.get_db() as db:
        db.execute(
            """INSERT INTO metric_snapshots(
                   snapshot_date,captured_at,total_records,total_size,toxicity,ecology_index,
                   duplicate_share,backup_share,derived_share,dark_share,expired_share,
                   quality_defect_share,by_type_json,by_category_json,by_owner_json
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                "2026-01-01", "2026-01-01T00:00:00+00:00", 3, 4096, 0.2, 0.8,
                0.1, 0.05, 0.02, 0.3, 0.1, 0.04, '{"PDF":4096}', '{"Research":4096}',
                '{"Department A":4096}',
            ),
        )

    history = app_module.get_metric_history()

    assert history == [
        {
            "snapshot_date": "2026-01-01",
            "total_size": 4096,
            "ecology_index": 0.8,
            "toxicity": 0.2,
        }
    ]
    migrated_document = collection.documents["2026-01-01"]
    assert migrated_document["total_size"] == 4096
    assert "stale-snapshot" not in collection.documents


def test_dashboard_reports_unavailable_mongodb(tmp_path, monkeypatch):
    isolated_client(tmp_path, monkeypatch)

    def unavailable_collection():
        raise ServerSelectionTimeoutError("MongoDB unavailable")

    monkeypatch.setattr(archive_service, "get_metric_snapshot_collection", unavailable_collection)
    client = app.test_client()
    login(client)

    response = client.get("/")

    assert response.status_code == 503
    assert "Проверьте, что MongoDB запущена" in response.get_data(as_text=True)


def test_metrics_find_demo_duplicate(tmp_path, monkeypatch):
    isolated_client(tmp_path, monkeypatch)
    metrics = calculate_metrics(current_records())
    assert metrics["duplicate_ids"]
    assert metrics["redundancy"]["duplicate_share"] > 0


def test_dashboard_and_csv_report_name_each_review_candidate(tmp_path, monkeypatch):
    client = isolated_client(tmp_path, monkeypatch)
    login(client)

    dashboard = client.get("/").get_data(as_text=True)
    assert "Объекты-кандидаты" in dashboard
    assert "Результаты сессии 2025 копия" in dashboard
    assert "Дубликат SHA-256" in dashboard
    assert "Диссертации кафедры ИТ" in dashboard
    assert "Тёмные данные" in dashboard
    assert "Старый каталог абитуриентов" in dashboard
    assert "Просрочен срок хранения" in dashboard

    response = client.get("/export.csv")
    rows = list(csv.DictReader(io.StringIO(response.data.decode("utf-8-sig"))))
    exported = {row["Название"]: row for row in rows}

    assert exported["Результаты сессии 2025 копия"]["Кандидат на разбор"] == "Да"
    assert "Дубликат SHA-256" in exported["Результаты сессии 2025 копия"]["Причины / признаки"]
    assert "Тёмные данные" in exported["Диссертации кафедры ИТ"]["Причины / признаки"]
    assert "Просрочен срок хранения" in exported["Старый каталог абитуриентов"]["Причины / признаки"]
    assert exported["Публичный справочник"]["Кандидат на разбор"] == "Да"
    assert "Оценка качества ниже максимальной" in exported["Публичный справочник"]["Причины / признаки"]


def test_dashboard_candidate_file_name_opens_preview(tmp_path, monkeypatch):
    source_dir = tmp_path / "data_files"
    source_dir.mkdir()
    monkeypatch.setattr(config, "DATA_FILES_DIR", source_dir)
    monkeypatch.setattr(app_module, "DATA_FILES_DIR", source_dir)
    client = isolated_client(tmp_path, monkeypatch)
    (source_dir / "candidate_a.txt").write_text("Shared candidate content", encoding="utf-8")
    (source_dir / "candidate_b.txt").write_text("Shared candidate content", encoding="utf-8")
    synchronize_data_files(source_dir)
    login(client)

    with app_module.get_db() as db:
        candidate = db.execute(
            "SELECT id FROM records WHERE source_path='candidate_b.txt'"
        ).fetchone()
    dashboard = client.get("/").get_data(as_text=True)

    assert f'href="/records/{candidate["id"]}/view">candidate_b.txt</a>' in dashboard
    preview = client.get(f"/records/{candidate['id']}/view")
    assert preview.status_code == 200
    assert preview.data == b"Shared candidate content"


def test_clean_demo_dataset_ecology_index(tmp_path, monkeypatch):
    isolated_client(tmp_path, monkeypatch)
    metrics = calculate_metrics(current_records())
    assert round(metrics["ecology_index"] * 100, 1) == 86.0


def test_record_copy_class_and_compression_metadata_affect_metrics(tmp_path, monkeypatch):
    client = isolated_client(tmp_path, monkeypatch)
    login(client)
    client.post(
        "/records",
        data={
            "name": "Основной набор",
            "category": "Аналитика",
            "data_type": "CSV",
            "owner": "Кафедра тестирования",
            "size_bytes": "1000",
            "checksum": "a" * 64,
        },
    )
    response = client.post(
        "/records",
        data={
            "name": "Резервная копия набора",
            "category": "Аналитика",
            "data_type": "CSV",
            "owner": "Кафедра тестирования",
            "size_bytes": "500",
            "checksum": "a" * 64,
            "copy_kind": "backup",
            "original_size_bytes": "1000",
        },
    )
    assert response.status_code == 302
    with app_module.get_db() as db:
        rows = db.execute(
            "SELECT * FROM records WHERE name IN (?, ?) ORDER BY name",
            ("Основной набор", "Резервная копия набора"),
        ).fetchall()
    metrics = calculate_metrics(rows)

    assert metrics["redundancy"]["duplicate_size"] == 500
    assert metrics["redundancy"]["backup_size"] == 500
    assert metrics["redundancy"]["redundant_size"] == 500
    assert metrics["redundancy"]["compression_ratio"] == 0.5
    assert metrics["volume"]["by_category"] == {"Аналитика": 1500}

    invalid = client.post(
        "/records",
        data={
            "name": "Некорректный исходный размер",
            "category": "Аналитика",
            "data_type": "CSV",
            "owner": "Кафедра тестирования",
            "size_bytes": "1000",
            "original_size_bytes": "999",
        },
        follow_redirects=True,
    )
    assert "Проверьте обязательные поля" in invalid.get_data(as_text=True)
    with app_module.get_db() as db:
        assert db.execute(
            "SELECT COUNT(*) FROM records WHERE name = ?",
            ("Некорректный исходный размер",),
        ).fetchone()[0] == 0


def test_admin_storage_rates_and_daily_metric_snapshot(tmp_path, monkeypatch):
    client = isolated_client(tmp_path, monkeypatch)
    login(client)
    response = client.post(
        "/settings",
        data={"price_per_gib": "2.5", "energy_kwh_per_gib": "0.75"},
        follow_redirects=True,
    )
    assert "Тарифы сохранены" in response.get_data(as_text=True)
    invalid = client.post(
        "/settings",
        data={"price_per_gib": "-1", "energy_kwh_per_gib": "0.75"},
        follow_redirects=True,
    )
    assert "Тарифы должны быть конечными неотрицательными числами" in invalid.get_data(as_text=True)

    client.get("/")
    history_before_update = app_module.get_metric_history()
    assert len(history_before_update) == 1
    with app_module.get_db() as db:
        rates = dict(
            db.execute("SELECT key, value FROM settings WHERE key IN (?, ?)",
                       ("price_per_gib", "energy_kwh_per_gib")).fetchall()
        )
        snapshot_before = history_before_update[0]
        db.execute("UPDATE records SET size_bytes = size_bytes + 1 WHERE id = 1")
    client.get("/")
    history_after_update = app_module.get_metric_history()
    snapshot_after = history_after_update[0]

    assert rates == {"price_per_gib": "2.5", "energy_kwh_per_gib": "0.75"}
    assert len(history_after_update) == 1
    assert snapshot_after["total_size"] == snapshot_before["total_size"] + 1

    client.get("/logout")
    login(client, "auditor", "auditor123")
    assert client.get("/settings").status_code == 302


def test_auditor_cannot_change_catalog():
    client = app.test_client()
    login(client, "auditor", "auditor123")
    response = client.post("/records", data={"name": "Запрещённая запись"}, follow_redirects=True)
    assert "Аудитор может только просматривать каталог" in response.get_data(as_text=True)


def test_not_found_page_is_informative():
    client = app.test_client()
    login(client)
    response = client.get("/missing-page")
    assert response.status_code == 404
    assert "Страница не найдена" in response.get_data(as_text=True)


def isolated_client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATABASE", tmp_path / "ecology.db")
    monkeypatch.setattr(archive_service, "get_metric_snapshot_collection", lambda: FakeMongoCollection())
    app_module.init_db()
    with app_module.get_db() as db:
        app_module.seed_records(db)
    return app.test_client()


def test_old_active_records_are_archived_during_file_catalog_migration(tmp_path, monkeypatch):
    database_path = tmp_path / "legacy.db"
    monkeypatch.setattr(config, "DATABASE", database_path)
    with app_module.sqlite3.connect(database_path) as db:
        db.execute(
            """CREATE TABLE records(
                   id INTEGER PRIMARY KEY,name TEXT NOT NULL,category TEXT NOT NULL,
                   data_type TEXT NOT NULL,owner TEXT NOT NULL,size_bytes INTEGER NOT NULL,
                   created_at TEXT NOT NULL,modified_at TEXT NOT NULL,last_accessed_at TEXT,
                   retention_days INTEGER NOT NULL,checksum TEXT NOT NULL,
                   quality_score REAL NOT NULL,description TEXT,status TEXT NOT NULL,
                   created_by INTEGER
               )"""
        )
        db.execute(
            """INSERT INTO records(
                   name,category,data_type,owner,size_bytes,created_at,modified_at,
                   last_accessed_at,retention_days,checksum,quality_score,description,status
               ) VALUES ('Legacy object','Legacy','TXT','Unit',10,'2025-01-01',
                         '2025-01-01',NULL,365,'legacy-checksum',1.0,'','active')"""
        )

    app_module.init_db()

    assert database_path.read_bytes()[:16] != b"SQLite format 3\x00"
    with app_module.get_db() as db:
        record = db.execute(
            "SELECT status,source_path FROM records WHERE name='Legacy object'"
        ).fetchone()
        audit = db.execute(
            """SELECT action FROM audit_log
               WHERE entity='record' AND entity_id=1"""
        ).fetchone()
    assert record["status"] == "archived"
    assert record["source_path"] is None
    assert audit["action"] == "legacy_records_archived"


def test_admin_can_create_user_assign_role_and_reset_password(tmp_path, monkeypatch):
    client = isolated_client(tmp_path, monkeypatch)
    login(client)

    response = client.post(
        "/users",
        data={
            "username": "newowner",
            "full_name": "Новый владелец",
            "password": "initial123",
            "role": "owner",
        },
        follow_redirects=True,
    )
    assert "Учетная запись создана" in response.get_data(as_text=True)

    with app_module.get_db() as db:
        user_id = db.execute("SELECT id FROM users WHERE username = 'newowner'").fetchone()["id"]
        log_entry = db.execute(
            "SELECT action FROM audit_log WHERE entity_id = ? ORDER BY id DESC LIMIT 1",
            (user_id,),
        ).fetchone()
    assert log_entry["action"] == "create_user"

    client.get("/logout")
    login(client, "newowner", "initial123")
    response = client.post(
        "/records",
        data={
            "name": "Новая запись владельца",
            "category": "Учеба",
            "data_type": "PDF",
            "owner": "Новый владелец",
            "size_bytes": "100",
        },
        follow_redirects=True,
    )
    assert "Метаданные добавлены" in response.get_data(as_text=True)
    assert client.get("/users").status_code == 302

    client.get("/logout")
    login(client)
    response = client.post(
        f"/users/{user_id}/edit",
        data={
            "full_name": "Новый владелец",
            "role": "auditor",
            "password": "changed123",
        },
        follow_redirects=True,
    )
    assert "Учетная запись обновлена" in response.get_data(as_text=True)

    client.get("/logout")
    response = login(client, "newowner", "initial123")
    assert "Неверное имя пользователя или пароль" in response.get_data(as_text=True)
    login(client, "newowner", "changed123")
    assert client.get("/users").status_code == 302


def test_only_admin_can_manage_users_and_cannot_demote_self(tmp_path, monkeypatch):
    client = isolated_client(tmp_path, monkeypatch)
    login(client, "steward", "steward123")
    assert client.get("/users").status_code == 302

    client.get("/logout")
    login(client)
    response = client.post(
        "/users/1/edit",
        data={"full_name": "Администратор хранилища", "role": "steward"},
        follow_redirects=True,
    )
    assert "Нельзя изменить собственную роль" in response.get_data(as_text=True)
    with app_module.get_db() as db:
        role = db.execute("SELECT role FROM users WHERE id = 1").fetchone()["role"]
    assert role == "admin"


def test_role_permissions_match_retention_and_admin_capabilities(tmp_path, monkeypatch):
    client = isolated_client(tmp_path, monkeypatch)
    login(client, "steward", "steward123")

    retention_page = client.get("/retention")
    assert retention_page.status_code == 200
    assert "Срок хранения по категориям" in retention_page.get_data(as_text=True)
    assert client.get("/settings").status_code == 302
    assert client.get("/users").status_code == 302
    assert client.get("/audit").status_code == 302

    response = client.post(
        "/retention/policies",
        data={"category": ["Справочники"], "retention_days": ["90"]},
        follow_redirects=True,
    )
    assert "Сроки применены к существующим записям" in response.get_data(as_text=True)
    with app_module.get_db() as db:
        policy = db.execute(
            "SELECT retention_days FROM retention_policies WHERE category='Справочники'"
        ).fetchone()
    assert policy["retention_days"] == 90

    with app_module.get_db() as db:
        expired_active_id = db.execute(
            "SELECT id FROM records WHERE name='Старый каталог абитуриентов'"
        ).fetchone()["id"]
    response = client.post(
        "/retention",
        data={"confirmed": "yes"},
        follow_redirects=True,
    )
    assert "Только администратор может выполнять архивацию" in response.get_data(as_text=True)
    with app_module.get_db() as db:
        status = db.execute(
            "SELECT status FROM records WHERE id=?",
            (expired_active_id,),
        ).fetchone()["status"]
    assert status == "active"

    client.get("/logout")
    login(client)
    assert client.get("/settings").status_code == 200
    assert client.get("/users").status_code == 200

    client.get("/logout")
    login(client, "auditor", "auditor123")
    assert client.get("/audit").status_code == 200
    assert client.get("/export.csv").status_code == 200
    assert client.get("/settings").status_code == 302
    assert client.get("/users").status_code == 302
    assert client.post("/scan").status_code == 302
    assert client.post("/retention/policies").status_code == 302

    client.get("/logout")
    login(client)
    client.post(
        "/users",
        data={
            "username": "roleowner",
            "full_name": "Владелец данных",
            "password": "ownerpass123",
            "role": "owner",
        },
    )
    client.get("/logout")
    login(client, "roleowner", "ownerpass123")
    assert client.get("/archive-requests").status_code == 200
    assert client.get("/export.csv").status_code == 200
    assert client.get("/settings").status_code == 302
    assert client.get("/users").status_code == 302
    assert client.post("/scan").status_code == 302
    assert client.post("/retention/policies").status_code == 302
    assert client.post("/retention/delete").status_code == 302


def test_owner_cannot_see_other_shared_files_when_filtering_nonactive_status(tmp_path, monkeypatch):
    source_dir = tmp_path / "data_files"
    source_dir.mkdir()
    (source_dir / "active.txt").write_text("active file", encoding="utf-8")
    (source_dir / "archived.txt").write_text("archived file", encoding="utf-8")
    monkeypatch.setattr(config, "DATA_FILES_DIR", source_dir)
    monkeypatch.setattr(app_module, "DATA_FILES_DIR", source_dir)
    admin = isolated_client(tmp_path, monkeypatch)
    login(admin)
    synchronize_data_files(source_dir)
    with app_module.get_db() as db:
        db.execute(
            "UPDATE records SET status='archived' WHERE source_path='archived.txt'"
        )
    admin.post(
        "/users",
        data={
            "username": "catalogowner",
            "full_name": "Владелец каталога",
            "password": "ownerpass123",
            "role": "owner",
        },
    )
    admin.get("/logout")
    login(admin, "catalogowner", "ownerpass123")

    active_page = admin.get("/records").get_data(as_text=True)
    assert "active.txt" in active_page
    assert "archived.txt" not in active_page
    archived_page = admin.get("/records?status=archived").get_data(as_text=True)
    assert "archived.txt" not in archived_page

    with app_module.get_db() as db:
        archived_id = db.execute(
            "SELECT id FROM records WHERE source_path='archived.txt'"
        ).fetchone()["id"]
    edit_page = admin.get(
        f"/records/{archived_id}/edit",
        follow_redirects=True,
    ).get_data(as_text=True)
    assert "Объект не найден" in edit_page


def test_user_creation_rejects_short_password_and_duplicate_username(tmp_path, monkeypatch):
    client = isolated_client(tmp_path, monkeypatch)
    login(client)

    response = client.post(
        "/users",
        data={"username": "newstaff", "full_name": "Сотрудник", "password": "short", "role": "steward"},
        follow_redirects=True,
    )
    assert "Пароль должен содержать от 8 до 128 символов" in response.get_data(as_text=True)

    payload = {
        "username": "newstaff",
        "full_name": "Сотрудник",
        "password": "validpass123",
        "role": "steward",
    }
    client.post("/users", data=payload)
    response = client.post("/users", data=payload, follow_redirects=True)
    assert "Пользователь с таким именем уже существует" in response.get_data(as_text=True)


def test_catalog_search_filters_by_type_size_and_access_dates(tmp_path, monkeypatch):
    client = isolated_client(tmp_path, monkeypatch)
    login(client)
    client.post(
        "/records",
        data={
            "name": "Искомый текстовый объект",
            "category": "Тест",
            "data_type": "TXT",
            "owner": "Тестовая кафедра",
            "size_bytes": "500",
        },
    )
    today = app_module.utc_now().date().isoformat()

    response = client.get(
        "/records",
        query_string={
            "data_type": "TXT",
            "min_size": "400",
            "max_size": "600",
            "accessed_from": today,
            "accessed_to": today,
            "sort": "size_bytes",
        },
    )
    page = response.get_data(as_text=True)
    assert response.status_code == 200
    assert "Искомый текстовый объект" in page
    assert "Результаты сессии 2025" not in page

    invalid = client.get("/records", query_string={"min_size": "-1"})
    assert "Размер должен быть целым неотрицательным числом" in invalid.get_data(as_text=True)


def test_owner_only_sees_and_measures_records_they_created(tmp_path, monkeypatch):
    client = isolated_client(tmp_path, monkeypatch)
    login(client)
    client.post(
        "/users",
        data={
            "username": "ownerone",
            "full_name": "Владелец данных",
            "password": "ownerpass123",
            "role": "owner",
        },
    )
    client.post(
        "/records",
        data={
            "name": "Запись администратора",
            "category": "Общее",
            "data_type": "TXT",
            "owner": "Общий отдел",
            "size_bytes": "300",
        },
    )
    snapshot_count_before_owner_visit = len(app_module.get_metric_history())

    client.get("/logout")
    login(client, "ownerone", "ownerpass123")
    client.post(
        "/records",
        data={
            "name": "Личная запись владельца",
            "category": "Личное",
            "data_type": "CSV",
            "owner": "Владелец данных",
            "size_bytes": "200",
        },
    )
    page = client.get("/records").get_data(as_text=True)
    assert "Личная запись владельца" in page
    assert "Запись администратора" not in page
    assert client.get("/api/metrics").json["total"] == 1
    assert client.get("/").status_code == 200
    assert len(app_module.get_metric_history()) == snapshot_count_before_owner_visit
    report = client.get("/export.csv").get_data(as_text=True)
    assert "Личная запись владельца" in report
    assert "Запись администратора" not in report


def test_owner_upload_is_private_and_creates_managed_file(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "DATA_FILES_DIR", tmp_path / "data_files")
    client = isolated_client(tmp_path, monkeypatch)
    login(client)
    for username in ("uploader1", "uploader2"):
        client.post(
            "/users",
            data={
                "username": username,
                "full_name": username,
                "password": "ownerpass123",
                "role": "owner",
            },
        )

    client.get("/logout")
    login(client, "uploader1", "ownerpass123")
    response = client.post(
        "/records/upload",
        data={
            "category": "Учебные материалы",
            "description": "Личный набор",
            "copy_kind": "derived",
            "quality_score": "0",
            "file": (io.BytesIO(b"owner file contents"), "../dataset.csv"),
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert "Файл загружен" in response.get_data(as_text=True)
    with app_module.get_db() as db:
        uploaded = db.execute(
            """SELECT id,name,created_by,source_path,checksum,size_bytes,copy_kind,
                      quality_score,original_size_bytes
               FROM records WHERE name='dataset.csv'"""
        ).fetchone()
    assert uploaded["created_by"] is not None
    assert uploaded["source_path"].startswith("owner_uploads/")
    stored_path = app_module.get_file_path(uploaded["source_path"], app_module.DATA_FILES_DIR)
    assert stored_path.read_bytes() == b"owner file contents"
    assert uploaded["size_bytes"] == len(b"owner file contents")
    assert uploaded["checksum"] == app_module.hashlib.sha256(b"owner file contents").hexdigest()
    assert uploaded["copy_kind"] == "primary"
    assert uploaded["quality_score"] == 1
    assert uploaded["original_size_bytes"] is None
    own_preview = client.get(f"/records/{uploaded['id']}/view")
    assert own_preview.status_code == 200
    assert own_preview.mimetype == "text/csv"

    client.get("/logout")
    login(client, "uploader2", "ownerpass123")
    page = client.get("/records?status=all").get_data(as_text=True)
    assert "dataset.csv" not in page
    assert "dataset.csv" not in client.get("/export.csv").get_data(as_text=True)
    assert client.get(f"/records/{uploaded['id']}/view").status_code == 404


def test_admin_can_preview_supported_files_and_download_unsupported_types(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "DATA_FILES_DIR", tmp_path / "data_files")
    client = isolated_client(tmp_path, monkeypatch)
    login(client)

    client.post(
        "/records/upload",
        data={
            "category": "Документы",
            "file": (io.BytesIO(b"%PDF-1.4 sample"), "report.pdf"),
        },
        content_type="multipart/form-data",
    )
    client.post(
        "/records/upload",
        data={
            "category": "Документы",
            "file": (io.BytesIO(b"<html>not served inline</html>"), "page.html"),
        },
        content_type="multipart/form-data",
    )
    client.post(
        "/records",
        data={
            "name": "Метаданные без файла",
            "category": "Документы",
            "data_type": "PDF",
            "owner": "Архив",
            "size_bytes": "10",
        },
    )
    with app_module.get_db() as db:
        pdf_id = db.execute(
            "SELECT id FROM records WHERE name='report.pdf'"
        ).fetchone()["id"]
        html_id = db.execute(
            "SELECT id FROM records WHERE name='page.html'"
        ).fetchone()["id"]
        metadata_id = db.execute(
            "SELECT id FROM records WHERE name='Метаданные без файла'"
        ).fetchone()["id"]

    preview = client.get(f"/records/{pdf_id}/view")
    assert preview.status_code == 200
    assert preview.mimetype == "application/pdf"
    assert preview.headers["Content-Disposition"].startswith("inline;")
    assert preview.headers["X-Content-Type-Options"] == "nosniff"

    unsupported = client.get(f"/records/{html_id}/view")
    assert unsupported.status_code == 200
    assert "Предварительный просмотр для этого формата не поддерживается" in unsupported.get_data(as_text=True)
    download = client.get(f"/records/{html_id}/download")
    assert download.status_code == 200
    assert download.headers["Content-Disposition"].startswith("attachment;")
    assert download.data == b"<html>not served inline</html>"
    assert client.get(f"/records/{metadata_id}/view").status_code == 404

    with app_module.get_db() as db:
        db.execute("UPDATE records SET status='archived' WHERE id=?", (pdf_id,))
    assert client.get(f"/records/{pdf_id}/view").status_code == 404


def test_uploaded_file_size_is_readonly_and_ignored_when_editing(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "DATA_FILES_DIR", tmp_path / "data_files")
    client = isolated_client(tmp_path, monkeypatch)
    login(client)
    client.post(
        "/records/upload",
        data={
            "category": "Документы",
            "file": (io.BytesIO(b"the actual file contents"), "size-locked.txt"),
        },
        content_type="multipart/form-data",
    )
    with app_module.get_db() as db:
        record = db.execute(
            "SELECT id,size_bytes FROM records WHERE name='size-locked.txt'"
        ).fetchone()
    expected_size = len(b"the actual file contents")

    edit_page = client.get(f"/records/{record['id']}/edit").get_data(as_text=True)
    assert f'value="{expected_size}" readonly' in edit_page
    response = client.post(
        f"/records/{record['id']}/edit",
        data={
            "name": "size-locked.txt",
            "category": "Документы",
            "data_type": "TXT",
            "owner": "Архив",
            "size_bytes": "999999",
            "copy_kind": "primary",
            "original_size_bytes": "",
            "description": "Размер изменён в отправленном запросе",
        },
    )
    assert response.status_code == 302
    with app_module.get_db() as db:
        saved = db.execute(
            "SELECT size_bytes FROM records WHERE id=?",
            (record["id"],),
        ).fetchone()
    assert saved["size_bytes"] == expected_size


def test_admin_can_upload_file_and_set_its_classification(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "DATA_FILES_DIR", tmp_path / "data_files")
    client = isolated_client(tmp_path, monkeypatch)
    login(client)

    page = client.get("/records").get_data(as_text=True)
    assert "Загрузить файл в архив" in page
    assert 'name="copy_kind"' in page
    assert "Размер загружаемого файла система определит автоматически." in page
    assert "размер того же файла до сжатия, а не размер загружаемой копии" in page
    response = client.post(
        "/records/upload",
        data={
            "category": "Демонстрационные данные",
            "description": "Тестовая загрузка администратора",
            "copy_kind": "derived",
            "original_size_bytes": "30",
            "quality_score": "0.7",
            "file": (io.BytesIO(b"admin upload content"), "admin-sample.csv"),
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert "Файл загружен" in response.get_data(as_text=True)
    with app_module.get_db() as db:
        uploaded = db.execute(
            """SELECT id,created_by,source_path,size_bytes,copy_kind,
                      original_size_bytes,quality_score
               FROM records WHERE name='admin-sample.csv'"""
        ).fetchone()
    assert uploaded["created_by"] is not None
    assert uploaded["source_path"].startswith("owner_uploads/")
    assert uploaded["copy_kind"] == "derived"
    assert uploaded["original_size_bytes"] == 30
    assert uploaded["quality_score"] == 0.7
    assert app_module.get_file_path(
        uploaded["source_path"], app_module.DATA_FILES_DIR
    ).read_bytes() == b"admin upload content"

    client.get("/logout")
    login(client, "steward", "steward123")
    denied = client.post(
        "/records/upload",
        data={
            "category": "Не разрешено",
            "file": (io.BytesIO(b"steward upload"), "steward-sample.csv"),
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert "нет прав" in denied.get_data(as_text=True)
    with app_module.get_db() as db:
        assert db.execute(
            "SELECT COUNT(*) FROM records WHERE name='steward-sample.csv'"
        ).fetchone()[0] == 0


def test_admin_upload_version_names_survive_catalog_sync(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "DATA_FILES_DIR", tmp_path / "data_files")
    client = isolated_client(tmp_path, monkeypatch)
    login(client)

    for name, content in (
        ("ml (1).docx", b"first model contents"),
        ("ml (2).docx", b"second model contents"),
    ):
        response = client.post(
            "/records/upload",
            data={
                "category": "Модели",
                "file": (io.BytesIO(content), name),
            },
            content_type="multipart/form-data",
        )
        assert response.status_code == 302

    with app_module.get_db() as db:
        uploaded = db.execute(
            """SELECT id,name,source_path FROM records
               WHERE name IN ('ml (1).docx','ml (2).docx') ORDER BY name"""
        ).fetchall()
    assert [row["name"] for row in uploaded] == ["ml (1).docx", "ml (2).docx"]
    older_version_id = uploaded[0]["id"]
    assert older_version_id in calculate_metrics(current_records())["version_ids"]

    scan_response = client.post("/scan", follow_redirects=True)
    assert "Каталог обновлён" in scan_response.get_data(as_text=True)

    with app_module.get_db() as db:
        after_sync = db.execute(
            """SELECT id,name FROM records
               WHERE source_path IN (?,?) ORDER BY name""",
            (uploaded[0]["source_path"], uploaded[1]["source_path"]),
        ).fetchall()
    assert [row["name"] for row in after_sync] == ["ml (1).docx", "ml (2).docx"]
    assert older_version_id in calculate_metrics(current_records())["version_ids"]


def test_owner_upload_rejects_files_over_configured_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "DATA_FILES_DIR", tmp_path / "data_files")
    client = isolated_client(tmp_path, monkeypatch)
    login(client)
    client.post(
        "/users",
        data={
            "username": "smallupload",
            "full_name": "Владелец",
            "password": "ownerpass123",
            "role": "owner",
        },
    )
    client.get("/logout")
    login(client, "smallupload", "ownerpass123")
    monkeypatch.setitem(app.config, "MAX_CONTENT_LENGTH", 4)
    response = client.post(
        "/records/upload",
        data={"category": "Тест", "file": (io.BytesIO(b"12345"), "large.txt")},
        content_type="multipart/form-data",
    )
    assert response.status_code == 413
    assert "Файл слишком большой" in response.get_data(as_text=True)


def test_owner_delete_request_requires_steward_review_and_admin_execution(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "DATA_FILES_DIR", tmp_path / "data_files")
    client = isolated_client(tmp_path, monkeypatch)
    login(client)
    client.post(
        "/users",
        data={
            "username": "deleteowner",
            "full_name": "Владелец удаления",
            "password": "ownerpass123",
            "role": "owner",
        },
    )
    client.get("/logout")
    login(client, "deleteowner", "ownerpass123")
    client.post(
        "/records/upload",
        data={
            "category": "К удалению",
            "file": (io.BytesIO(b"delete after approval"), "to-delete.txt"),
        },
        content_type="multipart/form-data",
    )
    with app_module.get_db() as db:
        record = db.execute(
            "SELECT id,source_path FROM records WHERE name='to-delete.txt'"
        ).fetchone()
    file_path = app_module.get_file_path(record["source_path"], app_module.DATA_FILES_DIR)
    assert file_path.is_file()
    client.post(f"/records/{record['id']}/delete-request")
    with app_module.get_db() as db:
        delete_request = db.execute(
            "SELECT id,request_type,status FROM archive_requests WHERE record_id=?",
            (record["id"],),
        ).fetchone()
    assert delete_request["request_type"] == "delete"
    assert delete_request["status"] == "pending"

    client.get("/logout")
    login(client, "steward", "steward123")
    client.post(f"/archive-requests/{delete_request['id']}/confirm")
    client.post(f"/archive-requests/{delete_request['id']}/execute")
    assert file_path.is_file()

    client.get("/logout")
    login(client)
    client.post(f"/archive-requests/{delete_request['id']}/execute")
    assert not file_path.exists()
    with app_module.get_db() as db:
        status = db.execute(
            "SELECT status FROM records WHERE id=?",
            (record["id"],),
        ).fetchone()["status"]
        request_status = db.execute(
            "SELECT status FROM archive_requests WHERE id=?",
            (delete_request["id"],),
        ).fetchone()["status"]
        audit_action = db.execute(
            "SELECT action FROM audit_log WHERE entity_id=? AND action='delete_request_execute'",
            (record["id"],),
        ).fetchone()["action"]
    assert status == "deleted"
    assert request_status == "executed"
    assert audit_action == "delete_request_execute"


def test_steward_can_confirm_exact_duplicate_and_review_is_audited(tmp_path, monkeypatch):
    client = isolated_client(tmp_path, monkeypatch)
    login(client, "steward", "steward123")
    with app_module.get_db() as db:
        duplicate = db.execute(
            """SELECT id FROM records
               WHERE checksum=(SELECT checksum FROM records WHERE name='Результаты сессии 2025')
               ORDER BY id DESC LIMIT 1"""
        ).fetchone()
    page = client.get("/duplicates").get_data(as_text=True)
    assert "Подтвердить дубликат" in page
    response = client.post(
        f"/duplicates/{duplicate['id']}/confirm",
        follow_redirects=True,
    )
    assert "Дубликат подтверждён" in response.get_data(as_text=True)
    with app_module.get_db() as db:
        reviewed = db.execute(
            """SELECT duplicate_reviewed_checksum,duplicate_reviewed_by,duplicate_of_id
               FROM records WHERE id=?""",
            (duplicate["id"],),
        ).fetchone()
        audit = db.execute(
            "SELECT action FROM audit_log WHERE entity_id=? AND action='duplicate_confirm'",
            (duplicate["id"],),
        ).fetchone()
    assert reviewed["duplicate_reviewed_checksum"]
    assert reviewed["duplicate_reviewed_by"]
    assert reviewed["duplicate_of_id"]
    assert audit["action"] == "duplicate_confirm"
    assert "Подтверждён дата-стюардом" in client.get("/").get_data(as_text=True)


def test_version_detection_uses_named_suffixes_and_distinct_checksums(tmp_path, monkeypatch):
    client = isolated_client(tmp_path, monkeypatch)
    login(client)
    now = app_module.utc_now()
    for name, checksum, modified_at in (
        ("report_v1.csv", "1" * 64, (now - app_module.timedelta(days=2)).isoformat()),
        ("report (2).csv", "2" * 64, (now - app_module.timedelta(days=1)).isoformat()),
    ):
        client.post(
            "/records",
            data={
                "name": name,
                "category": "Отчёты",
                "data_type": "CSV",
                "owner": "Отдел",
                "size_bytes": "10",
                "checksum": checksum,
                "modified_at": modified_at,
            },
        )
    with app_module.get_db() as db:
        old_version = db.execute(
            "SELECT id FROM records WHERE name='report_v1.csv'"
        ).fetchone()["id"]
    metrics = client.get("/api/metrics").get_json()
    assert old_version in metrics["version_ids"]
    assert old_version not in metrics["derived_candidate_ids"]
    assert "Возможная предыдущая версия" in client.get("/").get_data(as_text=True)


def test_quality_checks_report_missing_unverified_contradictory_and_anomalous_values():
    connection = app_module.sqlite3.connect(":memory:")
    connection.row_factory = app_module.sqlite3.Row
    connection.execute(
        """CREATE TABLE records(
               id INTEGER,name TEXT,category TEXT,data_type TEXT,owner TEXT,checksum TEXT,
               created_at TEXT,modified_at TEXT,last_accessed_at TEXT,size_bytes INTEGER,
               retention_days INTEGER,quality_score REAL,original_size_bytes INTEGER,
               copy_kind TEXT
           )"""
    )
    connection.executemany(
        """INSERT INTO records VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        [
            (1, "bad-size", "C", "TXT", "U", "x", "bad-date", "2026-01-01", None,
             10, 365, 1, 5, "primary"),
            (2, "", "", "TXT", "U", "a" * 64, "2026-01-01", "2026-01-01", None,
             -1, 0, 2, None, "unknown"),
        ],
    )
    try:
        rows = connection.execute("SELECT * FROM records").fetchall()
        quality = calculate_quality_metrics(rows)
    finally:
        connection.close()

    assert quality["missing_required_share"] == 0.5
    assert quality["unverified_share"] == 0.5
    assert quality["contradictory_share"] == 0.5
    assert quality["anomaly_share"] == 0.5
    assert "Противоречие: исходный размер меньше текущего" in quality["issues_by_id"][1]


def test_owner_archive_request_requires_steward_confirmation_and_admin_execution(tmp_path, monkeypatch):
    client = isolated_client(tmp_path, monkeypatch)
    login(client)
    client.post(
        "/users",
        data={
            "username": "ownerflow",
            "full_name": "Владелец потока",
            "password": "ownerpass123",
            "role": "owner",
        },
    )

    client.get("/logout")
    login(client, "ownerflow", "ownerpass123")
    client.post(
        "/records",
        data={
            "name": "Объект для архивации",
            "category": "Тест",
            "data_type": "TXT",
            "owner": "Владелец потока",
            "size_bytes": "250",
        },
    )
    with app_module.get_db() as db:
        record = db.execute(
            "SELECT id, status FROM records WHERE name = 'Объект для архивации'"
        ).fetchone()
    request_response = client.post(
        f"/records/{record['id']}/archive-request",
        follow_redirects=True,
    )
    assert "Запрос отправлен дата-стюарду" in request_response.get_data(as_text=True)
    assert record["status"] == "active"

    with app_module.get_db() as db:
        archive_request_id = db.execute(
            "SELECT id FROM archive_requests WHERE record_id = ?",
            (record["id"],),
        ).fetchone()["id"]

    client.get("/logout")
    login(client, "steward", "steward123")
    client.post(f"/archive-requests/{archive_request_id}/execute")
    with app_module.get_db() as db:
        status = db.execute(
            "SELECT status FROM records WHERE id = ?",
            (record["id"],),
        ).fetchone()["status"]
    assert status == "active"

    client.post(f"/archive-requests/{archive_request_id}/confirm")
    client.get("/logout")
    login(client)
    response = client.post(
        f"/archive-requests/{archive_request_id}/execute",
        follow_redirects=True,
    )
    assert "Подтвержденный запрос выполнен" in response.get_data(as_text=True)
    with app_module.get_db() as db:
        record_status = db.execute(
            "SELECT status FROM records WHERE id = ?",
            (record["id"],),
        ).fetchone()["status"]
        request_status = db.execute(
            "SELECT status FROM archive_requests WHERE id = ?",
            (archive_request_id,),
        ).fetchone()["status"]
    assert record_status == "archived"
    assert request_status == "executed"


def test_direct_archive_and_retention_require_confirmation(tmp_path, monkeypatch):
    client = isolated_client(tmp_path, monkeypatch)
    login(client)
    with app_module.get_db() as db:
        record_id = db.execute(
            "SELECT id FROM records WHERE name = 'Публичный справочник'"
        ).fetchone()["id"]

    confirmation_page = client.get(f"/records/{record_id}/delete")
    assert "Подтвердить архивацию" in confirmation_page.get_data(as_text=True)
    client.post(f"/records/{record_id}/delete")
    with app_module.get_db() as db:
        status = db.execute("SELECT status FROM records WHERE id = ?", (record_id,)).fetchone()["status"]
    assert status == "active"

    client.post(f"/records/{record_id}/delete", data={"confirmed": "yes"})
    with app_module.get_db() as db:
        status = db.execute("SELECT status FROM records WHERE id = ?", (record_id,)).fetchone()["status"]
    assert status == "archived"

    retention_page = client.get("/retention")
    retention_html = retention_page.get_data(as_text=True)
    assert "Применить retention" in retention_html
    assert 'href="/records?status=archived"' in retention_html
    archived_page = client.get("/records?status=archived").get_data(as_text=True)
    assert "Публичный справочник" in archived_page
    client.post("/retention")
    assert "требуется явное подтверждение" in client.get("/records", follow_redirects=True).get_data(as_text=True)


def test_category_retention_policy_updates_records_and_archives_expired_records(tmp_path, monkeypatch):
    client = isolated_client(tmp_path, monkeypatch)
    login(client)

    response = client.post(
        "/retention/policies",
        data={
            "category": ["Справочники", "Приёмная комиссия"],
            "retention_days": ["1", "5000"],
        },
        follow_redirects=True,
    )
    assert "Сроки применены к существующим записям" in response.get_data(as_text=True)
    with app_module.get_db() as db:
        record = db.execute(
            "SELECT id,retention_days,status FROM records WHERE name = 'Публичный справочник'"
        ).fetchone()
    assert record["retention_days"] == 1
    assert record["status"] == "active"

    assert archive_expired_records() == 1
    assert archive_expired_records() == 0
    with app_module.get_db() as db:
        status = db.execute(
            "SELECT status FROM records WHERE id = ?",
            (record["id"],),
        ).fetchone()["status"]
        audit_action = db.execute(
            """SELECT action FROM audit_log
               WHERE entity_id = ? AND action = 'retention_auto_archive'""",
            (record["id"],),
        ).fetchone()["action"]
    assert status == "archived"
    assert audit_action == "retention_auto_archive"


def test_retention_expires_after_elapsed_full_day_not_truncated_days(tmp_path, monkeypatch):
    client = isolated_client(tmp_path, monkeypatch)
    login(client)
    now = app_module.utc_now()
    with app_module.get_db() as db:
        db.execute("UPDATE records SET retention_days=36500")
        record_id = db.execute(
            "SELECT id FROM records WHERE name='Публичный справочник'"
        ).fetchone()["id"]
        db.execute(
            """UPDATE records SET retention_days=1,modified_at=?
               WHERE id=?""",
            ((now - app_module.timedelta(hours=23, minutes=59)).isoformat(), record_id),
        )

    assert record_id not in calculate_metrics(current_records())["expired_ids"]

    with app_module.get_db() as db:
        db.execute(
            "UPDATE records SET modified_at=? WHERE id=?",
            ((now - app_module.timedelta(days=1, seconds=1)).isoformat(), record_id),
        )
    assert record_id in calculate_metrics(current_records())["expired_ids"]


def test_scanned_records_use_their_category_retention_policy(tmp_path, monkeypatch):
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    (source_dir / "imported.txt").write_text("archive source", encoding="utf-8")
    monkeypatch.setattr(app_module, "DATA_FILES_DIR", source_dir)
    client = isolated_client(tmp_path, monkeypatch)
    login(client)

    client.post(
        "/retention/policies",
        data={"category": ["Импортированный источник"], "retention_days": ["42"]},
    )
    response = client.post("/scan", follow_redirects=True)

    assert "добавлено 1" in response.get_data(as_text=True)
    with app_module.get_db() as db:
        record = db.execute(
            """SELECT category,retention_days,source_path FROM records
               WHERE name = 'imported.txt'"""
        ).fetchone()
    assert record["category"] == "Импортированный источник"
    assert record["retention_days"] == 42
    assert record["source_path"] == "imported.txt"


def test_data_files_sync_tracks_changes_and_missing_files(tmp_path, monkeypatch):
    source_dir = tmp_path / "data_files"
    source_dir.mkdir()
    file_path = source_dir / "dataset.csv"
    file_path.write_bytes(b"first dataset")
    monkeypatch.setattr(app_module, "DATA_FILES_DIR", source_dir)
    isolated_client(tmp_path, monkeypatch)

    first_sync = synchronize_data_files(source_dir)
    assert first_sync["added"] == 1
    with app_module.get_db() as db:
        record = db.execute(
            """SELECT id,status,size_bytes,checksum,source_path
               FROM records WHERE source_path = 'dataset.csv'"""
        ).fetchone()
    record_id = record["id"]
    assert record["status"] == "active"
    assert record["size_bytes"] == len(b"first dataset")
    assert record["checksum"] == app_module.hashlib.sha256(b"first dataset").hexdigest()

    file_path.write_bytes(b"updated dataset contents")
    synchronize_data_files(source_dir)
    with app_module.get_db() as db:
        updated = db.execute(
            "SELECT id,size_bytes,checksum FROM records WHERE source_path = 'dataset.csv'"
        ).fetchone()
    assert updated["id"] == record_id
    assert updated["size_bytes"] == len(b"updated dataset contents")

    file_path.unlink()
    missing_sync = synchronize_data_files(source_dir)
    assert missing_sync["marked_missing"] == 1
    with app_module.get_db() as db:
        missing = db.execute(
            "SELECT status,status_before_missing FROM records WHERE id = ?",
            (record_id,),
        ).fetchone()
    assert missing["status"] == "missing"
    assert missing["status_before_missing"] == "active"
    assert record_id not in {record["id"] for record in current_records()}

    file_path.write_bytes(b"updated dataset contents")
    restore_sync = synchronize_data_files(source_dir)
    assert restore_sync["restored"] == 1
    with app_module.get_db() as db:
        restored = db.execute(
            "SELECT id,status FROM records WHERE source_path = 'dataset.csv'"
        ).fetchone()
    assert restored["id"] == record_id
    assert restored["status"] == "active"


def test_inventory_ignores_ds_store_and_marks_previous_entry_missing(tmp_path, monkeypatch):
    source_dir = tmp_path / "data_files"
    source_dir.mkdir()
    system_file = source_dir / ".DS_Store"
    system_file.write_bytes(b"macOS Finder metadata")
    monkeypatch.setattr(config, "DATA_FILES_DIR", source_dir)
    monkeypatch.setattr(app_module, "DATA_FILES_DIR", source_dir)
    isolated_client(tmp_path, monkeypatch)

    now = app_module.utc_now().isoformat()
    with app_module.get_db() as db:
        db.execute(
            """INSERT INTO records(
                   name,category,data_type,owner,size_bytes,created_at,modified_at,
                   last_accessed_at,retention_days,checksum,quality_score,description,
                   status,source_path
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                ".DS_Store", "Импортированный источник", "FILE", "Файловый архив",
                system_file.stat().st_size, now, now, now, 365,
                app_module.hashlib.sha256(system_file.read_bytes()).hexdigest(),
                1.0, "", "active", ".DS_Store",
            ),
        )

    result = synchronize_data_files(source_dir)

    assert result["added"] == 0
    assert result["marked_missing"] == 1
    assert system_file.is_file()
    with app_module.get_db() as db:
        record = db.execute(
            "SELECT status FROM records WHERE source_path='.DS_Store'"
        ).fetchone()
    assert record["status"] == "missing"


def test_synthetic_demo_files_produce_duplicate_version_and_stale_candidates(tmp_path, monkeypatch):
    source_dir = tmp_path / "data_files"
    demo_dir = source_dir / "demo_archive"
    demo_dir.mkdir(parents=True)
    sample_dir = app_module.BASE_DIR / "data_files" / "demo_archive"
    for sample in sample_dir.iterdir():
        shutil.copy2(sample, demo_dir / sample.name)
    now = app_module.utc_now().timestamp()
    for name in (
        "archive_summary.csv",
        "legacy_inventory.csv",
        "expired_retention_example.txt",
    ):
        os.utime(
            demo_dir / name,
            (now - 200 * 86400, now - 400 * 86400),
        )
    monkeypatch.setattr(config, "DATA_FILES_DIR", source_dir)
    monkeypatch.setattr(app_module, "DATA_FILES_DIR", source_dir)
    client = isolated_client(tmp_path, monkeypatch)

    synchronize_data_files(source_dir)
    records = current_records()
    metrics = calculate_metrics(records)
    by_name = {row["name"]: row for row in records}

    assert by_name["duplicate_inventory_b.csv"]["id"] in metrics["duplicate_ids"]
    assert by_name["archive_summary.csv"]["id"] in metrics["version_ids"]
    assert by_name["legacy_inventory.csv"]["id"] in metrics["dark_ids"]
    assert by_name["legacy_inventory.csv"]["id"] in metrics["expired_ids"]
    derived_candidate_ids = {
        by_name[name]["id"]
        for name in ("derived_department_summary.csv", "derived_preview_export.csv")
    }
    assert derived_candidate_ids <= metrics["derived_candidate_ids"]
    assert derived_candidate_ids.isdisjoint(metrics["derived_ids"])
    assert by_name["archive_summary.csv"]["id"] not in metrics["derived_candidate_ids"]
    quality_demo_id = by_name["quality_issues_demo.csv"]["id"]
    assert quality_demo_id in metrics["quality"]["content_issue_ids"]

    login(client)
    dashboard = client.get("/").get_data(as_text=True)
    assert "Возможный производный объект: маркер «derived» в имени файла" in dashboard
    assert "Оценка качества ниже максимальной" in dashboard
    api_metrics = client.get("/api/metrics").get_json()
    assert derived_candidate_ids <= set(api_metrics["derived_candidate_ids"])
    assert quality_demo_id in api_metrics["quality"]["content_issue_ids"]
    assert any(
        "Пустые значения в CSV-столбцах" in issue
        for issue in api_metrics["quality"]["content_issues_by_id"][str(quality_demo_id)]
    )

    report = client.get("/export.csv").get_data(as_text=True)
    assert "quality_issues_demo.csv" in report
    assert "Оценка качества ниже максимальной" in report


def test_csv_content_quality_check_detects_missing_cells_and_ragged_rows(tmp_path, monkeypatch):
    source_dir = tmp_path / "data_files"
    source_dir.mkdir()
    demo_sample = app_module.BASE_DIR / "data_files" / "demo_archive" / "quality_issues_demo.csv"
    sample = source_dir / demo_sample.name
    shutil.copy2(demo_sample, sample)
    clean_sample = source_dir / "clean.csv"
    clean_sample.write_text(
        "record_id,department,credits\nDEMO-101,Science,20\nDEMO-102,Arts,18\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(config, "DATA_FILES_DIR", source_dir)
    monkeypatch.setattr(app_module, "DATA_FILES_DIR", source_dir)
    client = isolated_client(tmp_path, monkeypatch)
    login(client)

    synchronize_data_files(source_dir)
    with app_module.get_db() as db:
        record = db.execute(
            """SELECT id,quality_score FROM records
               WHERE source_path='quality_issues_demo.csv'"""
        ).fetchone()
        clean_record = db.execute(
            "SELECT id FROM records WHERE source_path='clean.csv'"
        ).fetchone()

    metrics = calculate_metrics(current_records())
    issues = metrics["quality"]["issues_by_id"][record["id"]]
    assert record["quality_score"] == 1
    assert any("department" in issue and "строки 3" in issue for issue in issues)
    assert any("строках CSV: 4 (2 вместо 3)" in issue for issue in issues)
    assert record["id"] in metrics["quality"]["content_issue_ids"]
    assert clean_record["id"] not in metrics["quality"]["content_issue_ids"]
    assert metrics["quality"]["content_defect_share"] > 0
    assert "CSV с ошибками содержимого" in client.get("/").get_data(as_text=True)


def test_demo_archive_files_are_listed_in_catalog_for_admin_and_owner(tmp_path, monkeypatch):
    source_dir = tmp_path / "data_files"
    demo_dir = source_dir / "demo_archive"
    demo_dir.mkdir(parents=True)
    sample_dir = app_module.BASE_DIR / "data_files" / "demo_archive"
    for sample in sample_dir.iterdir():
        shutil.copy2(sample, demo_dir / sample.name)
    monkeypatch.setattr(config, "DATA_FILES_DIR", source_dir)
    monkeypatch.setattr(app_module, "DATA_FILES_DIR", source_dir)
    client = isolated_client(tmp_path, monkeypatch)

    synchronize_data_files(source_dir)
    login(client)
    admin_page = client.get("/records").get_data(as_text=True)
    expected_names = (
        "duplicate_inventory_a.csv",
        "duplicate_inventory_b.csv",
        "archive_summary.csv",
        "archive_summary_v2.csv",
        "legacy_inventory.csv",
        "quality_issues_demo.csv",
        "derived_department_summary.csv",
        "derived_preview_export.csv",
        "expired_retention_example.txt",
    )
    for name in expected_names:
        assert name in admin_page

    client.post(
        "/users",
        data={
            "username": "demo-viewer",
            "full_name": "Владелец демонстрационных данных",
            "password": "ownerpass123",
            "role": "owner",
        },
    )
    client.get("/logout")
    login(client, "demo-viewer", "ownerpass123")
    owner_page = client.get("/records").get_data(as_text=True)
    for name in expected_names:
        assert name in owner_page


def test_confirmed_retention_deletes_the_archived_source_file(tmp_path, monkeypatch):
    source_dir = tmp_path / "data_files"
    source_dir.mkdir()
    file_path = source_dir / "expired.txt"
    file_path.write_text("expired source", encoding="utf-8")
    monkeypatch.setattr(config, "DATA_FILES_DIR", source_dir)
    monkeypatch.setattr(app_module, "DATA_FILES_DIR", source_dir)
    isolated_client(tmp_path, monkeypatch)
    synchronize_data_files(source_dir)

    with app_module.get_db() as db:
        record = db.execute(
            "SELECT id FROM records WHERE source_path = 'expired.txt'"
        ).fetchone()
        admin_id = db.execute(
            "SELECT id FROM users WHERE username = 'admin'"
        ).fetchone()["id"]
        db.execute(
            """UPDATE records
               SET status='archived',retention_days=1,modified_at=?
               WHERE id=?""",
            ((app_module.utc_now() - app_module.timedelta(days=2)).isoformat(), record["id"]),
        )

    assert delete_expired_archived_records([record["id"]], admin_id) == 1
    assert not file_path.exists()
    with app_module.get_db() as db:
        assert db.execute(
            "SELECT id FROM records WHERE id = ?",
            (record["id"],),
        ).fetchone() is None


def test_expired_archived_records_require_admin_confirmation_before_deletion(tmp_path, monkeypatch):
    client = isolated_client(tmp_path, monkeypatch)
    login(client)
    with app_module.get_db() as db:
        record_id = db.execute(
            "SELECT id FROM records WHERE name = 'Старый каталог абитуриентов'"
        ).fetchone()["id"]

    client.post(
        "/retention/delete",
        data={"record_ids": str(record_id), "confirmed": "yes"},
    )
    with app_module.get_db() as db:
        status = db.execute(
            "SELECT status FROM records WHERE id = ?",
            (record_id,),
        ).fetchone()["status"]
    assert status == "active"

    assert archive_expired_records() == 1
    retention_page = client.get("/retention")
    assert "Старый каталог абитуриентов" in retention_page.get_data(as_text=True)

    steward_client = app.test_client()
    login(steward_client, "steward", "steward123")
    steward_client.post(
        "/retention/delete",
        data={"record_ids": str(record_id), "confirmed": "yes"},
    )
    client.post("/retention/delete", data={"record_ids": str(record_id)})
    with app_module.get_db() as db:
        status = db.execute(
            "SELECT status FROM records WHERE id = ?",
            (record_id,),
        ).fetchone()["status"]
    assert status == "archived"

    response = client.post(
        "/retention/delete",
        data={"record_ids": str(record_id), "confirmed": "yes"},
        follow_redirects=True,
    )
    assert "Физически удалено архивных объектов: 1" in response.get_data(as_text=True)
    with app_module.get_db() as db:
        record = db.execute("SELECT id FROM records WHERE id = ?", (record_id,)).fetchone()
        audit = db.execute(
            "SELECT action FROM audit_log WHERE entity_id = ? AND action = 'retention_delete'",
            (record_id,),
        ).fetchone()
    assert record is None
    assert audit["action"] == "retention_delete"


def test_role_change_takes_effect_in_existing_session(tmp_path, monkeypatch):
    admin_client = isolated_client(tmp_path, monkeypatch)
    login(admin_client)
    admin_client.post(
        "/users",
        data={
            "username": "sessionuser",
            "full_name": "Проверка сессии",
            "password": "sessionpass123",
            "role": "owner",
        },
    )
    with app_module.get_db() as db:
        user_id = db.execute(
            "SELECT id FROM users WHERE username = 'sessionuser'"
        ).fetchone()["id"]

    owner_client = app.test_client()
    login(owner_client, "sessionuser", "sessionpass123")
    response = admin_client.post(
        f"/users/{user_id}/edit",
        data={"full_name": "Проверка сессии", "role": "auditor"},
        follow_redirects=True,
    )
    assert "Учетная запись обновлена" in response.get_data(as_text=True)

    response = owner_client.post(
        "/records",
        data={
            "name": "Не должно добавиться",
            "category": "Тест",
            "data_type": "TXT",
            "owner": "Проверка сессии",
            "size_bytes": "10",
        },
        follow_redirects=True,
    )
    assert "Аудитор может только просматривать каталог" in response.get_data(as_text=True)
    with app_module.get_db() as db:
        record = db.execute(
            "SELECT id FROM records WHERE name = 'Не должно добавиться'"
        ).fetchone()
    assert record is None


def test_steward_can_review_but_cannot_execute_archive(tmp_path, monkeypatch):
    client = isolated_client(tmp_path, monkeypatch)
    login(client, "steward", "steward123")
    with app_module.get_db() as db:
        record_id = db.execute(
            "SELECT id FROM records WHERE name = 'Публичный справочник'"
        ).fetchone()["id"]

    assert client.get("/retention").status_code == 200
    direct_archive = client.get(f"/records/{record_id}/delete")
    assert direct_archive.status_code == 302
    response = client.post(
        "/retention",
        data={"confirmed": "yes"},
        follow_redirects=True,
    )
    assert "Только администратор может выполнять архивацию" in response.get_data(as_text=True)
    with app_module.get_db() as db:
        status = db.execute(
            "SELECT status FROM records WHERE id = ?",
            (record_id,),
        ).fetchone()["status"]
    assert status == "active"


def test_backup_creates_full_then_incremental_and_restores_latest_chain(tmp_path, monkeypatch):
    client = isolated_client(tmp_path, monkeypatch)
    backup_dir = tmp_path / "backups"
    monkeypatch.setattr(config, "BACKUP_DIR", backup_dir)
    login(client)

    full_response = client.post("/backup", follow_redirects=True)
    assert "полная резервная копия" in full_response.get_data(as_text=True)
    backups = app_module.backup_files()
    assert len(backups) == 1
    full_backup = backups[0]
    assert full_backup.suffix == ".db"
    assert full_backup.read_bytes()[:16] != b"SQLite format 3\x00"
    assert app_module.read_backup_manifest(full_backup)["kind"] == "full"
    assert app_module.backup_manifest_path(full_backup).exists()

    with app_module.get_db() as db:
        db.execute(
            "UPDATE records SET description = ? WHERE id = 1",
            ("Состояние на момент инкрементной копии",),
        )
    incremental_response = client.post("/backup", follow_redirects=True)
    assert "инкрементальная резервная копия" in incremental_response.get_data(as_text=True)
    backups = app_module.backup_files()
    assert len(backups) == 2
    incremental_backup = backups[-1]
    manifest = app_module.read_backup_manifest(incremental_backup)
    assert manifest["kind"] == "incremental"
    assert manifest["parent"] == full_backup.name
    assert manifest["changed_pages"]

    with app_module.get_db() as db:
        db.execute(
            "UPDATE records SET description = ? WHERE id = 1",
            ("Состояние на момент второго инкремента",),
        )
    second_incremental_response = client.post("/backup", follow_redirects=True)
    assert "инкрементальная резервная копия" in second_incremental_response.get_data(as_text=True)
    backups = app_module.backup_files()
    assert len(backups) == 3
    assert app_module.read_backup_manifest(backups[-1])["parent"] == incremental_backup.name

    with app_module.get_db() as db:
        db.execute(
            "UPDATE records SET description = ? WHERE id = 1",
            ("Изменение после резервной копии",),
        )
    restored = client.post("/restore", follow_redirects=True)
    assert "SHA-256 и integrity_check подтверждены" in restored.get_data(as_text=True)
    with app_module.get_db() as db:
        description = db.execute(
            "SELECT description FROM records WHERE id = 1"
        ).fetchone()["description"]
    assert description == "Состояние на момент второго инкремента"


def test_restore_rejects_full_backup_with_invalid_checksum_without_replacing_database(tmp_path, monkeypatch):
    client = isolated_client(tmp_path, monkeypatch)
    backup_dir = tmp_path / "backups"
    monkeypatch.setattr(config, "BACKUP_DIR", backup_dir)
    login(client)
    client.post("/backup")

    full_backup = app_module.backup_files()[0]
    tampered_bytes = bytearray(full_backup.read_bytes())
    tampered_bytes[len(tampered_bytes) // 2] ^= 1
    full_backup.write_bytes(tampered_bytes)
    with app_module.get_db() as db:
        db.execute(
            "UPDATE records SET description = ? WHERE id = 1",
            ("Рабочие данные до попытки восстановления",),
        )

    response = client.post("/restore", follow_redirects=True)
    assert "Контрольная сумма копии" in response.get_data(as_text=True)
    with app_module.get_db() as db:
        description = db.execute(
            "SELECT description FROM records WHERE id = 1"
        ).fetchone()["description"]
    assert description == "Рабочие данные до попытки восстановления"


def test_restore_supports_legacy_full_database_backup(tmp_path, monkeypatch):
    client = isolated_client(tmp_path, monkeypatch)
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    monkeypatch.setattr(config, "BACKUP_DIR", backup_dir)
    legacy_backup = backup_dir / "ecology_20250101_000000.db"
    legacy_backup.write_bytes(config.DATABASE.read_bytes())
    login(client)
    with app_module.get_db() as db:
        db.execute("UPDATE records SET description = ? WHERE id = 1", ("Новое состояние",))

    response = client.post("/restore", follow_redirects=True)
    assert "проверка SHA-256 недоступна" in response.get_data(as_text=True)
    with app_module.get_db() as db:
        description = db.execute(
            "SELECT description FROM records WHERE id = 1"
        ).fetchone()["description"]
    assert description == "Демонстрационная запись"