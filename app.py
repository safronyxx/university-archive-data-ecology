"""Flask entry point for the educational data ecology application."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import os
import secrets
import tempfile
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import sqlcipher3.dbapi2 as sqlite3
from flask import (
    Flask,
    abort,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)
from werkzeug.exceptions import RequestEntityTooLarge
from pymongo.errors import PyMongoError
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

import config
from config import (
    BACKUP_DIR,
    BASE_DIR,
    COPY_KIND_LABELS,
    DATA_FILES_DIR,
    DATABASE,
    DEFAULT_STORAGE_RATES,
    DEMO_PASSWORDS,
    MONGODB_DATABASE,
    MONGODB_URI,
    PASSWORD_HASH_METHOD,
    USER_ROLE_LABELS,
    USER_ROLES,
)
from services.access import log_action, login_required, roles_required
from services.archive import (
    current_records,
    get_metric_history,
    get_metric_snapshot_collection,
    get_storage_rates,
    save_daily_metric_snapshot,
    visible_records,
)
from services.backups import (
    BACKUP_FORMAT_VERSION, BackupError, backup_files as _backup_files,
    backup_manifest_path, check_sqlite_integrity, database_page_size,
    read_backup_manifest, reconstruct_backup as _reconstruct_backup,
    snapshot_database as _snapshot_database, write_full_backup as _write_full_backup,
    write_incremental_backup as _write_incremental_backup,
)
from services.database import (
    encrypt_plaintext_database,
    get_db,
    init_db,
    migrate_demo_password_hashes,
    seed_records,
)
from services.inventory import get_file_path, synchronize_data_files
from services.metrics import (
    average_age,
    calculate_metrics,
    find_duplicate_ids,
    group_size,
    record_candidate_labels,
    recommendations,
)
from services.retention import (
    archive_expired_records,
    delete_expired_archived_records,
    ensure_retention_policy,
    get_expired_records,
    get_retention_policies,
    save_retention_policies,
)
from services.utils import parse_iso_date, utc_now

app = Flask(__name__)
app.config.update(
    SECRET_KEY=os.environ.get("ECOLOGY_SECRET") or secrets.token_hex(32),
    DATABASE=str(config.DATABASE),
    MAX_CONTENT_LENGTH=25 * 1024 * 1024,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
)
@app.context_processor
def inject_user() -> dict[str, Any]:
    return {"current_user": session}


@app.route("/login", methods=["GET", "POST"])
def login() -> Any:
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        with get_db() as db:
            user = db.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
        if user and check_password_hash(user["password_hash"], password):
            session.clear()
            session.update(user_id=user["id"], username=user["username"], role=user["role"], full_name=user["full_name"])
            log_action("login", "user", user["id"], "Успешная авторизация")
            return redirect(url_for("dashboard"))
        flash("Неверное имя пользователя или пароль.", "danger")
    return render_template("login.html")


@app.get("/logout")
def logout() -> Any:
    session.clear()
    return redirect(url_for("login"))


@app.get("/favicon.ico")
def favicon() -> tuple[str, int]:
    return "", 204


@app.post("/records/upload")
@login_required
@roles_required("owner", "admin")
def upload_record() -> Any:
    is_admin = session.get("role") == "admin"
    uploaded_file = request.files.get("file")
    category = request.form.get("category", "").strip()
    copy_kind = request.form.get("copy_kind", "primary") if is_admin else "primary"
    original_size_value = request.form.get("original_size_bytes", "").strip() if is_admin else ""
    quality_score_value = request.form.get("quality_score", "1") if is_admin else "1"
    if uploaded_file is None or not uploaded_file.filename:
        flash("Выберите файл для загрузки.", "danger")
        return redirect(url_for("records"))
    if not category or len(category) > 120:
        flash("Укажите категорию длиной не более 120 символов.", "danger")
        return redirect(url_for("records"))
    try:
        original_size = int(original_size_value) if original_size_value else None
        quality_score = float(quality_score_value)
    except ValueError:
        flash("Проверьте класс объекта, исходный размер и оценку качества.", "danger")
        return redirect(url_for("records"))
    if (
        copy_kind not in COPY_KIND_LABELS
        or (original_size is not None and original_size < 0)
        or not math.isfinite(quality_score)
        or not 0 <= quality_score <= 1
    ):
        flash("Проверьте класс объекта, исходный размер и оценку качества.", "danger")
        return redirect(url_for("records"))

    original_name = Path(uploaded_file.filename.replace("\\", "/")).name.strip()
    if not original_name or len(original_name) > 255:
        flash("Имя файла должно содержать от 1 до 255 символов.", "danger")
        return redirect(url_for("records"))

    safe_name = secure_filename(original_name) or "upload"
    stored_name = f"{uuid.uuid4().hex}_{safe_name}"
    relative_path = Path("owner_uploads") / str(session["user_id"]) / stored_name
    destination = get_file_path(relative_path.as_posix(), DATA_FILES_DIR)
    destination.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    size_bytes = 0
    try:
        with destination.open("xb") as target:
            while chunk := uploaded_file.stream.read(1024 * 1024):
                size_bytes += len(chunk)
                digest.update(chunk)
                target.write(chunk)
        if original_size is not None and original_size < size_bytes:
            destination.unlink(missing_ok=True)
            flash("Исходный размер не может быть меньше размера загруженного файла.", "danger")
            return redirect(url_for("records"))
        now = utc_now().isoformat()
        retention_days = ensure_retention_policy(category)
        with get_db() as db:
            cursor = db.execute(
                """INSERT INTO records(
                       name,category,data_type,owner,size_bytes,created_at,modified_at,
                       last_accessed_at,retention_days,checksum,quality_score,description,
                       created_by,copy_kind,original_size_bytes,source_path
                   ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    original_name,
                    category,
                    Path(original_name).suffix.lstrip(".").upper() or "FILE",
                    session.get("full_name", ""),
                    size_bytes,
                    now,
                    now,
                    now,
                    retention_days,
                    digest.hexdigest(),
                    quality_score,
                    request.form.get("description", "").strip()[:1000],
                    session["user_id"],
                    copy_kind,
                    original_size,
                    relative_path.as_posix(),
                ),
            )
    except (OSError, sqlite3.Error):
        destination.unlink(missing_ok=True)
        app.logger.exception("Не удалось сохранить загруженный файл")
        flash("Файл не удалось сохранить. Проверьте доступ к каталогу и повторите попытку.", "danger")
        return redirect(url_for("records"))

    log_action(
        "upload",
        "record",
        cursor.lastrowid,
        f"{'Администратор' if is_admin else 'Владелец'} загрузил файл {original_name} ({size_bytes} байт)",
    )
    flash("Файл загружен, метаданные добавлены в каталог.", "success")
    return redirect(url_for("records"))


@app.get("/")
@login_required
def dashboard() -> Any:
    records = visible_records()
    metrics = calculate_metrics(records)
    review_candidates = [
        {"record": record, "labels": labels}
        for record in records
        if (labels := record_candidate_labels(record, metrics))
    ]
    with get_db() as db:
        user_count = db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    rates = get_storage_rates()
    if session.get("role") != "owner":
        save_daily_metric_snapshot(metrics)
        history = get_metric_history()
    else:
        history = []
    price = rates["price_per_gib"]
    energy = rates["energy_kwh_per_gib"]
    gib = metrics["total_size"] / 1024**3
    redundant_gib = metrics["redundancy"]["redundant_size"] / 1024**3
    stale_gib = metrics["actuality"]["stale_size"] / 1024**3
    return render_template(
        "dashboard.html",
        metrics=metrics,
        review_candidates=review_candidates,
        user_count=user_count,
        recommendations=recommendations(metrics, price, energy),
        price=price,
        energy=energy,
        storage_cost=round(gib * price, 2),
        storage_energy=round(gib * energy, 2),
        redundant_cost=round(redundant_gib * price, 2),
        redundant_energy=round(redundant_gib * energy, 2),
        stale_cost=round(stale_gib * price, 2),
        stale_energy=round(stale_gib * energy, 2),
        history=history,
    )


@app.route("/records", methods=["GET", "POST"])
@login_required
def records() -> Any:
    if request.method == "POST":
        if session.get("role") not in {"admin", "steward", "owner"}:
            flash("Аудитор может только просматривать каталог.", "danger")
            return redirect(url_for("records"))
        try:
            name = request.form["name"].strip()
            category = request.form["category"].strip()
            size = int(request.form["size_bytes"])
            copy_kind = request.form.get("copy_kind", "primary")
            original_size_value = request.form.get("original_size_bytes", "").strip()
            original_size = int(original_size_value) if original_size_value else None
            if (
                not name
                or not category
                or len(category) > 120
                or size < 0
                or copy_kind not in COPY_KIND_LABELS
                or (original_size is not None and original_size < size)
            ):
                raise ValueError
            retention_days = ensure_retention_policy(category)
            modified = parse_iso_date(request.form.get("modified_at"), utc_now())
            checksum = request.form.get("checksum", "").strip() or hashlib.sha256(name.encode()).hexdigest()
            with get_db() as db:
                cursor = db.execute(
                    """INSERT INTO records(name,category,data_type,owner,size_bytes,created_at,modified_at,
                       last_accessed_at,retention_days,checksum,quality_score,description,created_by,
                       copy_kind,original_size_bytes)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (name, category, request.form["data_type"], request.form["owner"], size,
                     utc_now().isoformat(), modified.isoformat(), utc_now().isoformat(), retention_days,
                     checksum, float(request.form.get("quality_score", 1)), request.form.get("description", ""),
                     session["user_id"], copy_kind, original_size),
                )
            log_action("create", "record", cursor.lastrowid, f"Добавлены метаданные объекта {name}")
            flash("Метаданные добавлены. Для анализа содержимого поместите файл в data_files и обновите каталог.", "success")
        except (KeyError, ValueError):
            flash("Проверьте обязательные поля и числовые значения формы.", "danger")
        return redirect(url_for("records"))

    status_filter = request.args.get("status", "active")
    if status_filter not in {"active", "missing", "archived", "deleted", "all"}:
        status_filter = "active"
    query = request.args.get("q", "").strip()
    data_type = request.args.get("data_type", "").strip()
    min_size_value = request.args.get("min_size", "").strip()
    max_size_value = request.args.get("max_size", "").strip()
    accessed_from = request.args.get("accessed_from", "").strip()
    accessed_to = request.args.get("accessed_to", "").strip()
    sort = request.args.get("sort", "name")
    allowed_sort = {"name", "size_bytes", "modified_at", "last_accessed_at", "category"}
    sort = sort if sort in allowed_sort else "name"

    filters = ["1=1"]
    parameters: list[Any] = []
    if status_filter != "all":
        filters.append("status = ?")
        parameters.append(status_filter)
    if session.get("role") == "owner":
        filters.append(
            "(created_by = ? OR "
            "(source_path IS NOT NULL AND created_by IS NULL AND status = 'active'))"
        )
        parameters.append(session["user_id"])
    if query:
        filters.append("(name LIKE ? OR category LIKE ? OR owner LIKE ? OR data_type LIKE ?)")
        search_value = f"%{query}%"
        parameters.extend([search_value] * 4)
    if data_type:
        filters.append("data_type = ?")
        parameters.append(data_type)

    min_size: int | None = None
    max_size: int | None = None
    filters_valid = True
    try:
        min_size = int(min_size_value) if min_size_value else None
        max_size = int(max_size_value) if max_size_value else None
        if (min_size is not None and min_size < 0) or (max_size is not None and max_size < 0):
            raise ValueError
    except ValueError:
        flash("Размер должен быть целым неотрицательным числом.", "danger")
        filters_valid = False
    if min_size is not None and max_size is not None and min_size > max_size:
        flash("Минимальный размер не может быть больше максимального.", "danger")
        filters_valid = False
    if min_size is not None:
        filters.append("size_bytes >= ?")
        parameters.append(min_size)
    if max_size is not None:
        filters.append("size_bytes <= ?")
        parameters.append(max_size)

    for field, value, operator in (
        ("last_accessed_at", accessed_from, ">="),
        ("last_accessed_at", accessed_to, "<"),
    ):
        if not value:
            continue
        try:
            selected_date = date.fromisoformat(value)
        except ValueError:
            flash("Дата последнего обращения должна быть в формате ГГГГ-ММ-ДД.", "danger")
            filters_valid = False
            continue
        if operator == "<":
            selected_date += timedelta(days=1)
        boundary = datetime.combine(selected_date, datetime.min.time(), timezone.utc).isoformat()
        filters.append(f"{field} {operator} ?")
        parameters.append(boundary)

    with get_db() as db:
        rows = (
            db.execute(
                f"SELECT * FROM records WHERE {' AND '.join(filters)} ORDER BY {sort}",
                parameters,
            ).fetchall()
            if filters_valid
            else []
        )
        request_rows = db.execute(
            """SELECT record_id,request_type,status FROM archive_requests
               WHERE status IN ('pending', 'confirmed')"""
        ).fetchall()
    archive_request_status = {
        row["record_id"]: {"request_type": row["request_type"], "status": row["status"]}
        for row in request_rows
    }
    return render_template(
        "records.html",
        records=rows,
        query=query,
        data_type=data_type,
        min_size=min_size_value,
        max_size=max_size_value,
        accessed_from=accessed_from,
        accessed_to=accessed_to,
        sort=sort,
        status_filter=status_filter,
        archive_request_status=archive_request_status,
        copy_kind_labels=COPY_KIND_LABELS,
    )


def get_previewable_record(record_id: int) -> tuple[sqlite3.Row, Path]:
    filters = ["id = ?", "status = 'active'", "source_path IS NOT NULL"]
    parameters: tuple[Any, ...] = (record_id,)
    if session.get("role") == "owner":
        filters.append("(created_by = ? OR created_by IS NULL)")
        parameters = (record_id, session["user_id"])
    with get_db() as db:
        record = db.execute(
            f"SELECT * FROM records WHERE {' AND '.join(filters)}",
            parameters,
        ).fetchone()
    if not record:
        abort(404)
    try:
        file_path = get_file_path(record["source_path"], DATA_FILES_DIR)
    except ValueError:
        abort(404)
    if not file_path.is_file():
        abort(404)
    return record, file_path


@app.get("/records/<int:record_id>/view")
@login_required
def view_record(record_id: int) -> Any:
    record, file_path = get_previewable_record(record_id)
    preview_types = {
        ".pdf": "application/pdf",
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".gif": "image/gif",
        ".webp": "image/webp",
        ".txt": "text/plain",
        ".csv": "text/csv",
        ".md": "text/plain",
        ".log": "text/plain",
        ".json": "application/json",
    }
    mimetype = preview_types.get(file_path.suffix.lower())
    if mimetype is None:
        return render_template(
            "file_preview.html",
            record=record,
            download_url=url_for("download_record", record_id=record_id),
        )

    response = send_file(
        file_path,
        mimetype=mimetype,
        as_attachment=False,
        download_name=record["name"],
        conditional=True,
    )
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
    return response


@app.get("/records/<int:record_id>/download")
@login_required
def download_record(record_id: int) -> Any:
    record, file_path = get_previewable_record(record_id)
    response = send_file(
        file_path,
        as_attachment=True,
        download_name=record["name"],
        conditional=True,
    )
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@app.get("/duplicates")
@login_required
@roles_required("admin", "steward")
def duplicates() -> Any:
    records = current_records()
    metrics = calculate_metrics(records)
    records_by_checksum: dict[str, list[Any]] = {}
    for record in records:
        if isinstance(record["checksum"], str):
            records_by_checksum.setdefault(record["checksum"].lower(), []).append(record)

    review_rows = []
    for record in records:
        if record["id"] not in metrics["duplicate_ids"]:
            continue
        matching = records_by_checksum[record["checksum"].lower()]
        canonical = min(matching, key=lambda item: item["id"])
        review_rows.append(
            {
                "record": record,
                "canonical": canonical,
                "confirmed": record["id"] in metrics["confirmed_duplicate_ids"],
            }
        )
    return render_template("duplicates.html", review_rows=review_rows)


@app.post("/duplicates/<int:record_id>/confirm")
@login_required
@roles_required("admin", "steward")
def confirm_duplicate(record_id: int) -> Any:
    records = current_records()
    metrics = calculate_metrics(records)
    record = next((row for row in records if row["id"] == record_id), None)
    if not record or record_id not in metrics["duplicate_ids"]:
        flash("Объект больше не является кандидатом с совпадающей SHA-256.", "warning")
        return redirect(url_for("duplicates"))

    canonical = min(
        (
            row for row in records
            if row["checksum"].lower() == record["checksum"].lower()
        ),
        key=lambda row: row["id"],
    )
    with get_db() as db:
        db.execute(
            """UPDATE records
               SET duplicate_reviewed_checksum=?,duplicate_reviewed_by=?,
                   duplicate_reviewed_at=?,duplicate_of_id=?
               WHERE id=? AND checksum=? AND status='active'""",
            (
                record["checksum"],
                session["user_id"],
                utc_now().isoformat(),
                canonical["id"],
                record_id,
                record["checksum"],
            ),
        )
    log_action(
        "duplicate_confirm",
        "record",
        record_id,
        f"Дата-стюард подтвердил дубликат SHA-256 объекта {record['name']} "
        f"(основная запись #{canonical['id']})",
    )
    flash("Дубликат подтверждён и записан в аудит; автоматического удаления не выполнялось.", "success")
    return redirect(url_for("duplicates"))


@app.route("/records/<int:record_id>/delete", methods=["GET", "POST"])
@login_required
@roles_required("admin")
def delete_record(record_id: int) -> Any:
    if request.method == "GET":
        with get_db() as db:
            row = db.execute(
                "SELECT id, name FROM records WHERE id = ? AND status = 'active'",
                (record_id,),
            ).fetchone()
            open_request = db.execute(
                """SELECT id FROM archive_requests
                   WHERE record_id = ? AND status IN ('pending', 'confirmed')""",
                (record_id,),
            ).fetchone()
        if not row:
            flash("Объект не найден.", "danger")
            return redirect(url_for("records"))
        if open_request:
            flash("Для объекта уже есть запрос. Обработайте его в разделе запросов.", "warning")
            return redirect(url_for("archive_requests"))
        return render_template("confirm_archive.html", record=row)
    if request.form.get("confirmed") != "yes":
        flash("Архивация отменена: требуется явное подтверждение.", "warning")
        return redirect(url_for("records"))

    archived_name = None
    with get_db() as db:
        row = db.execute(
            "SELECT * FROM records WHERE id = ? AND status = 'active'",
            (record_id,),
        ).fetchone()
        open_request = db.execute(
            """SELECT id FROM archive_requests
               WHERE record_id = ? AND status IN ('pending', 'confirmed')""",
            (record_id,),
        ).fetchone()
        if not row:
            flash("Объект не найден.", "danger")
        elif open_request:
            flash("Для объекта уже есть запрос. Обработайте его в разделе запросов.", "warning")
        else:
            db.execute("UPDATE records SET status = 'archived' WHERE id = ?", (record_id,))
            archived_name = row["name"]
            flash("Объект переведён в архив и исключён из активного каталога.", "success")
    if archived_name:
        log_action("archive", "record", record_id, f"Архивирован объект {archived_name}")
    return redirect(url_for("records"))


@app.route("/records/<int:record_id>/edit", methods=["GET", "POST"])
@login_required
@roles_required("admin", "steward", "owner")
def edit_record(record_id: int) -> Any:
    ownership_filter = " AND created_by = ?" if session.get("role") == "owner" else ""
    query_parameters: tuple[Any, ...] = (
        (record_id, session["user_id"]) if ownership_filter else (record_id,)
    )
    with get_db() as db:
        record = db.execute(
            f"SELECT * FROM records WHERE id = ? AND status = 'active'{ownership_filter}",
            query_parameters,
        ).fetchone()
    if not record:
        flash("Объект не найден.", "danger")
        return redirect(url_for("records"))
    if request.method == "POST":
        try:
            name = request.form["name"].strip()
            category = request.form["category"].strip()
            size = (
                record["size_bytes"]
                if record["source_path"]
                else int(request.form["size_bytes"])
            )
            copy_kind = request.form.get("copy_kind", record["copy_kind"])
            original_size_value = request.form.get("original_size_bytes", "").strip()
            original_size = int(original_size_value) if original_size_value else None
            if (
                not name
                or not category
                or len(category) > 120
                or size < 0
                or copy_kind not in COPY_KIND_LABELS
                or (original_size is not None and original_size < size)
            ):
                raise ValueError
            retention_days = ensure_retention_policy(category)
            with get_db() as db:
                db.execute(
                    """UPDATE records SET name=?, category=?, data_type=?, owner=?, size_bytes=?,
                       retention_days=?, description=?, copy_kind=?, original_size_bytes=? WHERE id=?""",
                    (name, category, request.form["data_type"].strip(),
                     request.form["owner"].strip(), size, retention_days,
                     request.form.get("description", "").strip(), copy_kind, original_size, record_id),
                )
            log_action("update", "record", record_id, f"Изменён объект {name}")
            flash("Изменения сохранены.", "success")
            return redirect(url_for("records"))
        except (KeyError, ValueError):
            flash("Проверьте обязательные поля и числовые значения формы.", "danger")
    return render_template(
        "records.html",
        records=[],
        query="",
        sort="name",
        edit_record=record,
        copy_kind_labels=COPY_KIND_LABELS,
    )


@app.get("/api/metrics")
@login_required
def metrics_api() -> Any:
    metrics = calculate_metrics(visible_records())
    # Множества удобны для расчётов, но JSON поддерживает только списки.
    metrics["duplicate_ids"] = sorted(metrics["duplicate_ids"])
    metrics["confirmed_duplicate_ids"] = sorted(metrics["confirmed_duplicate_ids"])
    metrics["version_ids"] = sorted(metrics["version_ids"])
    metrics["dark_ids"] = sorted(metrics["dark_ids"])
    metrics["expired_ids"] = sorted(metrics["expired_ids"])
    metrics["backup_ids"] = sorted(metrics["backup_ids"])
    metrics["derived_ids"] = sorted(metrics["derived_ids"])
    metrics["derived_candidate_ids"] = sorted(metrics["derived_candidate_ids"])
    metrics["redundant_ids"] = sorted(metrics["redundant_ids"])
    metrics["quality"]["content_issue_ids"] = sorted(
        metrics["quality"]["content_issue_ids"]
    )
    return jsonify(metrics)


@app.get("/author")
@login_required
def author() -> Any:
    return render_template("author.html")


@app.post("/records/<int:record_id>/archive-request")
@login_required
@roles_required("owner")
def request_archive_record(record_id: int) -> Any:
    return _create_owner_request(record_id, "archive")


@app.post("/records/<int:record_id>/delete-request")
@login_required
@roles_required("owner")
def request_delete_record(record_id: int) -> Any:
    return _create_owner_request(record_id, "delete")


def _create_owner_request(record_id: int, request_type: str) -> Any:
    action_label = "архивацию" if request_type == "archive" else "физическое удаление"
    try:
        with get_db() as db:
            record = db.execute(
                """SELECT id, name FROM records
                   WHERE id = ? AND created_by = ? AND status = 'active'""",
                (record_id, session["user_id"]),
            ).fetchone()
            if not record:
                flash("Объект не найден среди ваших активных записей.", "danger")
                return redirect(url_for("records"))
            pending = db.execute(
                """SELECT id FROM archive_requests
                   WHERE record_id = ? AND status IN ('pending', 'confirmed')""",
                (record_id,),
            ).fetchone()
            if pending:
                flash("Для этого объекта уже есть незавершенный запрос.", "warning")
                return redirect(url_for("archive_requests"))
            cursor = db.execute(
                """INSERT INTO archive_requests(
                       record_id,requester_id,request_type,status,created_at
                   ) VALUES (?,?,?,?,?)""",
                (
                    record_id,
                    session["user_id"],
                    request_type,
                    "pending",
                    utc_now().isoformat(),
                ),
            )
    except sqlite3.IntegrityError:
        flash("Запрос уже создан. Обновите список запросов.", "warning")
        return redirect(url_for("archive_requests"))
    log_action(
        f"{request_type}_request",
        "archive_request",
        cursor.lastrowid,
        f"Запрошено {action_label} объекта {record['name']} (#{record_id})",
    )
    if request_type == "archive":
        flash("Запрос отправлен дата-стюарду. Запись останется активной до решения.", "success")
    else:
        flash(
            "Запрос на удаление отправлен дата-стюарду. Файл будет удалён только после подтверждения.",
            "success",
        )
    return redirect(url_for("archive_requests"))


@app.get("/archive-requests")
@login_required
@roles_required("admin", "steward", "owner")
def archive_requests() -> Any:
    query = """SELECT archive_requests.*, records.name AS record_name,
                      records.owner AS record_owner, records.size_bytes,
                      requester.username AS requester_username,
                      reviewer.username AS reviewer_username,
                      executor.username AS executor_username
               FROM archive_requests
               JOIN records ON records.id = archive_requests.record_id
               JOIN users AS requester ON requester.id = archive_requests.requester_id
               LEFT JOIN users AS reviewer ON reviewer.id = archive_requests.reviewer_id
               LEFT JOIN users AS executor ON executor.id = archive_requests.executor_id"""
    parameters: tuple[Any, ...] = ()
    if session.get("role") == "owner":
        query += " WHERE archive_requests.requester_id = ?"
        parameters = (session["user_id"],)
    query += " ORDER BY archive_requests.created_at DESC, archive_requests.id DESC"
    with get_db() as db:
        requests_rows = db.execute(query, parameters).fetchall()
    return render_template("archive_requests.html", requests=requests_rows)


@app.post("/archive-requests/<int:request_id>/confirm")
@login_required
@roles_required("admin", "steward")
def confirm_archive_request(request_id: int) -> Any:
    with get_db() as db:
        archive_request = db.execute(
            """SELECT archive_requests.*, records.name AS record_name
               FROM archive_requests JOIN records ON records.id = archive_requests.record_id
               WHERE archive_requests.id = ?""",
            (request_id,),
        ).fetchone()
        if not archive_request:
            flash("Запрос не найден.", "danger")
            return redirect(url_for("archive_requests"))
        if archive_request["status"] != "pending":
            flash("Подтвердить можно только ожидающий запрос.", "warning")
            return redirect(url_for("archive_requests"))
        db.execute(
            """UPDATE archive_requests SET status = 'confirmed', reviewer_id = ?, reviewed_at = ?
               WHERE id = ? AND status = 'pending'""",
            (session["user_id"], utc_now().isoformat(), request_id),
        )
    log_action(
        "archive_request_confirm",
        "archive_request",
        request_id,
        f"Подтвержден запрос на "
        f"{'удаление' if archive_request['request_type'] == 'delete' else 'архивацию'} "
        f"объекта {archive_request['record_name']}",
    )
    flash("Запрос подтвержден. Администратор может выполнить действие.", "success")
    return redirect(url_for("archive_requests"))


@app.post("/archive-requests/<int:request_id>/reject")
@login_required
@roles_required("admin", "steward")
def reject_archive_request(request_id: int) -> Any:
    with get_db() as db:
        archive_request = db.execute(
            """SELECT archive_requests.*, records.name AS record_name
               FROM archive_requests JOIN records ON records.id = archive_requests.record_id
               WHERE archive_requests.id = ?""",
            (request_id,),
        ).fetchone()
        if not archive_request:
            flash("Запрос не найден.", "danger")
            return redirect(url_for("archive_requests"))
        if archive_request["status"] not in {"pending", "confirmed"}:
            flash("Этот запрос уже закрыт.", "warning")
            return redirect(url_for("archive_requests"))
        db.execute(
            """UPDATE archive_requests SET status = 'rejected', reviewer_id = ?, reviewed_at = ?
               WHERE id = ? AND status IN ('pending', 'confirmed')""",
            (session["user_id"], utc_now().isoformat(), request_id),
        )
    log_action(
        "archive_request_reject",
        "archive_request",
        request_id,
        f"Отклонен запрос на "
        f"{'удаление' if archive_request['request_type'] == 'delete' else 'архивацию'} "
        f"объекта {archive_request['record_name']}",
    )
    flash("Запрос отклонен; объект остался активным.", "success")
    return redirect(url_for("archive_requests"))


@app.post("/archive-requests/<int:request_id>/execute")
@login_required
@roles_required("admin")
def execute_archive_request(request_id: int) -> Any:
    staged_path: Path | None = None
    original_path: Path | None = None
    try:
        with get_db() as db:
            archive_request = db.execute(
                """SELECT archive_requests.*,records.name AS record_name,
                          records.status AS record_status,records.source_path
                   FROM archive_requests JOIN records ON records.id=archive_requests.record_id
                   WHERE archive_requests.id=?""",
                (request_id,),
            ).fetchone()
            if not archive_request:
                flash("Запрос не найден.", "danger")
                return redirect(url_for("archive_requests"))
            if archive_request["status"] != "confirmed":
                flash("Выполнить можно только подтвержденный запрос.", "warning")
                return redirect(url_for("archive_requests"))
            if archive_request["record_status"] != "active":
                flash("Запись уже не активна; запрос нельзя выполнить.", "warning")
                return redirect(url_for("archive_requests"))

            request_type = archive_request["request_type"]
            if request_type == "delete" and archive_request["source_path"]:
                original_path = get_file_path(archive_request["source_path"], DATA_FILES_DIR)
                if original_path.is_file():
                    trash_directory = DATA_FILES_DIR / ".retention-trash"
                    trash_directory.mkdir(parents=True, exist_ok=True)
                    staged_path = trash_directory / f"{uuid.uuid4().hex}.pending"
                    os.replace(original_path, staged_path)

            now = utc_now().isoformat()
            next_status = "deleted" if request_type == "delete" else "archived"
            db.execute(
                "UPDATE records SET status=? WHERE id=? AND status='active'",
                (next_status, archive_request["record_id"]),
            )
            db.execute(
                """UPDATE archive_requests
                   SET status='executed',executor_id=?,executed_at=? WHERE id=?""",
                (session["user_id"], now, request_id),
            )
    except (OSError, ValueError, sqlite3.Error) as error:
        if staged_path and original_path and staged_path.exists() and not original_path.exists():
            try:
                os.replace(staged_path, original_path)
            except OSError:
                app.logger.exception("Не удалось восстановить файл после неудачного запроса")
        app.logger.exception("Не удалось выполнить запрос владельца")
        flash(f"Запрос не выполнен: {error}", "danger")
        return redirect(url_for("archive_requests"))

    action_name = "delete_request_execute" if request_type == "delete" else "archive_request_execute"
    if staged_path:
        try:
            staged_path.unlink()
        except OSError:
            app.logger.exception("Файл перемещён в карантин, но не удалён окончательно")
            flash(
                "Запись помечена удалённой, но файл остался в закрытой корзине. "
                "Потребуется проверка администратора.",
                "danger",
            )
    log_action(
        action_name,
        "record",
        archive_request["record_id"],
        f"Выполнен подтвержденный запрос #{request_id} "
        f"({request_type}) для объекта {archive_request['record_name']}",
    )
    if request_type == "delete":
        flash(
            "Запрос на удаление выполнен; связанный файл удалён при наличии, "
            "а запись каталога сохранена для аудита.",
            "success",
        )
    else:
        flash("Подтвержденный запрос выполнен: объект переведен в архив.", "success")
    return redirect(url_for("archive_requests"))


@app.route("/users", methods=["GET", "POST"])
@login_required
@roles_required("admin")
def users() -> Any:
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        full_name = request.form.get("full_name", "").strip()
        password = request.form.get("password", "")
        role = request.form.get("role", "")
        valid_username = (
            3 <= len(username) <= 32
            and all(char.isascii() and (char.isalnum() or char in "._-") for char in username)
        )
        if not valid_username or not full_name or len(full_name) > 120:
            flash("Укажите имя пользователя (3–32 символа: латиница, цифры, точка, дефис или подчёркивание) и ФИО до 120 символов.", "danger")
        elif len(password) < 8 or len(password) > 128:
            flash("Пароль должен содержать от 8 до 128 символов.", "danger")
        elif role not in USER_ROLES:
            flash("Выберите допустимую роль.", "danger")
        else:
            try:
                with get_db() as db:
                    cursor = db.execute(
                        """INSERT INTO users(username,password_hash,full_name,role,created_at)
                           VALUES (?,?,?,?,?)""",
                        (username, generate_password_hash(password, method=PASSWORD_HASH_METHOD),
                         full_name, role, utc_now().isoformat()),
                    )
            except sqlite3.IntegrityError:
                flash("Пользователь с таким именем уже существует.", "danger")
            else:
                log_action("create_user", "user", cursor.lastrowid, f"Создан пользователь {username} с ролью {role}")
                flash("Учетная запись создана. Передайте сотруднику имя пользователя и пароль безопасным способом.", "success")
                return redirect(url_for("users"))

    with get_db() as db:
        user_rows = db.execute("SELECT id, username, full_name, role, created_at FROM users ORDER BY username").fetchall()
    return render_template("users.html", users=user_rows, role_labels=USER_ROLE_LABELS)


@app.route("/users/<int:user_id>/edit", methods=["GET", "POST"])
@login_required
@roles_required("admin")
def edit_user(user_id: int) -> Any:
    with get_db() as db:
        user = db.execute(
            "SELECT id, username, full_name, role, created_at FROM users WHERE id = ?",
            (user_id,),
        ).fetchone()
    if not user:
        flash("Учетная запись не найдена.", "danger")
        return redirect(url_for("users"))

    if request.method == "POST":
        full_name = request.form.get("full_name", "").strip()
        role = request.form.get("role", "")
        password = request.form.get("password", "")
        if not full_name or len(full_name) > 120:
            flash("Укажите ФИО длиной не более 120 символов.", "danger")
        elif role not in USER_ROLES:
            flash("Выберите допустимую роль.", "danger")
        elif password and not 8 <= len(password) <= 128:
            flash("Новый пароль должен содержать от 8 до 128 символов.", "danger")
        elif user["id"] == session.get("user_id") and role != user["role"]:
            flash("Нельзя изменить собственную роль. Попросите другого администратора.", "danger")
        else:
            with get_db() as db:
                if user["role"] == "admin" and role != "admin":
                    admin_count = db.execute(
                        "SELECT COUNT(*) FROM users WHERE role = 'admin'"
                    ).fetchone()[0]
                    if admin_count <= 1:
                        flash("Нельзя понизить роль последнего администратора.", "danger")
                        return redirect(url_for("edit_user", user_id=user_id))
                if password:
                    db.execute(
                        "UPDATE users SET full_name = ?, role = ?, password_hash = ? WHERE id = ?",
                        (full_name, role, generate_password_hash(password, method=PASSWORD_HASH_METHOD), user_id),
                    )
                else:
                    db.execute(
                        "UPDATE users SET full_name = ?, role = ? WHERE id = ?",
                        (full_name, role, user_id),
                    )
            log_action(
                "update_user",
                "user",
                user_id,
                f"Изменена учетная запись {user['username']}: роль {user['role']} → {role}"
                + ("; пароль сброшен администратором" if password else ""),
            )
            if user["id"] == session.get("user_id"):
                session["full_name"] = full_name
            flash("Учетная запись обновлена.", "success")
            return redirect(url_for("users"))

    with get_db() as db:
        user_rows = db.execute("SELECT id, username, full_name, role, created_at FROM users ORDER BY username").fetchall()
    return render_template(
        "users.html",
        users=user_rows,
        role_labels=USER_ROLE_LABELS,
        edit_user=user,
    )


@app.route("/settings", methods=["GET", "POST"])
@login_required
@roles_required("admin")
def settings() -> Any:
    rates = get_storage_rates()
    if request.method == "POST":
        try:
            price = float(request.form.get("price_per_gib", ""))
            energy = float(request.form.get("energy_kwh_per_gib", ""))
            if not math.isfinite(price) or not math.isfinite(energy) or price < 0 or energy < 0:
                raise ValueError
        except ValueError:
            flash("Тарифы должны быть конечными неотрицательными числами.", "danger")
        else:
            with get_db() as db:
                db.executemany(
                    """INSERT INTO settings(key,value) VALUES (?,?)
                       ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
                    [
                        ("price_per_gib", str(price)),
                        ("energy_kwh_per_gib", str(energy)),
                    ],
                )
            log_action(
                "update_storage_rates",
                "settings",
                None,
                f"Обновлены тарифы хранения: {price} у.е./ГиБ, {energy} кВт·ч/ГиБ",
            )
            flash("Тарифы сохранены и будут использованы в расчетах.", "success")
            return redirect(url_for("settings"))
        rates = get_storage_rates()
    return render_template("settings.html", rates=rates)


@app.post("/retention/policies")
@login_required
@roles_required("admin", "steward")
def update_retention_policies() -> Any:
    categories = request.form.getlist("category")
    retention_days_values = request.form.getlist("retention_days")
    if len(categories) != len(retention_days_values):
        flash("Не удалось сопоставить категории и сроки хранения.", "danger")
        return redirect(url_for("apply_retention"))

    policies: dict[str, int] = {}
    try:
        for category, days_value in zip(categories, retention_days_values):
            category = category.strip()
            retention_days = int(days_value)
            if not category or len(category) > 120 or not 1 <= retention_days <= 36500:
                raise ValueError
            if category in policies:
                raise ValueError
            policies[category] = retention_days

        new_category = request.form.get("new_category", "").strip()
        new_days_value = request.form.get("new_retention_days", "").strip()
        if new_category or new_days_value:
            new_days = int(new_days_value)
            if not new_category or len(new_category) > 120 or not 1 <= new_days <= 36500:
                raise ValueError
            if new_category in policies:
                raise ValueError
            policies[new_category] = new_days
        if not policies:
            raise ValueError
    except ValueError:
        flash("Укажите уникальные категории и срок от 1 до 36500 дней.", "danger")
        return redirect(url_for("apply_retention"))

    saved = save_retention_policies(policies.items(), session["user_id"])
    log_action(
        "update_retention_policies",
        "retention_policies",
        None,
        f"Обновлено правил хранения: {saved}",
    )
    flash(f"Сохранено правил хранения: {saved}. Сроки применены к существующим записям.", "success")
    return redirect(url_for("apply_retention"))


@app.post("/scan")
@login_required
@roles_required("admin", "steward")
def scan_source() -> Any:
    try:
        result = synchronize_data_files(DATA_FILES_DIR, session["user_id"])
        flash(
            "Каталог обновлён: "
            f"добавлено {result['added']}, обновлено {result['updated']}, "
            f"отсутствует {result['marked_missing']}, восстановлено {result['restored']}.",
            "success",
        )
    except OSError:
        flash("Не удалось прочитать data_files. Проверьте доступ к папке и файлам.", "danger")
    return redirect(url_for("records"))


@app.route("/retention", methods=["GET", "POST"])
@login_required
@roles_required("admin", "steward")
def apply_retention() -> Any:
    if request.method == "GET":
        expired_records = get_expired_records("active")
        deletion_candidates = get_expired_records("archived")
        return render_template(
            "confirm_retention.html",
            expired_count=len(expired_records),
            expired_records=expired_records,
            deletion_candidates=deletion_candidates,
            retention_policies=get_retention_policies(),
        )
    if session.get("role") != "admin":
        flash("Только администратор может выполнять архивацию по retention.", "danger")
        return redirect(url_for("records"))
    if request.form.get("confirmed") != "yes":
        flash("Применение retention отменено: требуется явное подтверждение.", "warning")
        return redirect(url_for("records"))

    archived_count = archive_expired_records(session["user_id"])
    flash(f"Правило хранения применено: архивировано объектов — {archived_count}.", "success")
    return redirect(url_for("records"))


@app.post("/retention/delete")
@login_required
@roles_required("admin")
def delete_retention_candidates() -> Any:
    if request.form.get("confirmed") != "yes":
        flash("Удаление отменено: требуется отдельное подтверждение.", "warning")
        return redirect(url_for("apply_retention"))
    try:
        record_ids = [int(value) for value in request.form.getlist("record_ids")]
    except ValueError as error:
        flash("Список объектов для удаления содержит некорректный идентификатор.", "danger")
        return redirect(url_for("apply_retention"))
    try:
        deleted_count = delete_expired_archived_records(record_ids, session["user_id"])
    except ValueError as error:
        flash(str(error), "danger")
        return redirect(url_for("apply_retention"))
    except OSError as error:
        flash(f"Не удалось полностью удалить файл из data_files: {error}", "danger")
        return redirect(url_for("apply_retention"))
    flash(f"Физически удалено архивных объектов: {deleted_count}.", "success")
    return redirect(url_for("apply_retention"))


@app.get("/audit")
@login_required
@roles_required("admin", "auditor")
def audit() -> Any:
    with get_db() as db:
        logs = db.execute("""SELECT audit_log.*, users.username FROM audit_log LEFT JOIN users ON users.id = audit_log.user_id
                            ORDER BY audit_log.created_at DESC LIMIT 200""").fetchall()
    return render_template("audit.html", logs=logs)


@app.get("/export.csv")
@login_required
@roles_required("admin", "auditor", "steward", "owner")
def export_csv() -> Any:
    output = io.StringIO()
    writer = csv.writer(output)
    records = visible_records()
    metrics = calculate_metrics(records)
    writer.writerow([
        "Название",
        "Категория",
        "Тип",
        "Владелец / подразделение",
        "Размер (байт)",
        "Дата изменения",
        "Последнее обращение",
        "SHA-256",
        "Кандидат на разбор",
        "Причины / признаки",
    ])
    for row in records:
        labels = record_candidate_labels(row, metrics)
        writer.writerow([
            row["name"],
            row["category"],
            row["data_type"],
            row["owner"],
            row["size_bytes"],
            row["modified_at"],
            row["last_accessed_at"] or "",
            row["checksum"],
            "Да" if labels else "Нет",
            "; ".join(labels),
        ])
    return send_file(io.BytesIO(output.getvalue().encode("utf-8-sig")), as_attachment=True, download_name="ecology_report.csv", mimetype="text/csv")


def backup_files() -> list[Path]:
    return _backup_files(config.BACKUP_DIR)


def snapshot_database() -> bytes:
    return _snapshot_database(config.DATABASE, config.BACKUP_DIR)


def write_full_backup(database_bytes: bytes) -> tuple[Path, str]:
    return _write_full_backup(database_bytes, config.BACKUP_DIR)


def write_incremental_backup(
    database_bytes: bytes,
    parent_bytes: bytes,
    parent_path: Path,
) -> tuple[Path, str, int]:
    return _write_incremental_backup(database_bytes, parent_bytes, parent_path, config.BACKUP_DIR)


def reconstruct_backup(backup_path: Path) -> bytes:
    return _reconstruct_backup(backup_path, config.BACKUP_DIR)


@app.post("/backup")
@login_required
@roles_required("admin")
def backup() -> Any:
    target: Path | None = None
    try:
        config.BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        database_bytes = snapshot_database()
        available_backups = backup_files()
        if available_backups:
            parent_path = available_backups[-1]
            parent_bytes = reconstruct_backup(parent_path)
            if database_page_size(database_bytes) == database_page_size(parent_bytes):
                target, target_hash, changed_pages = write_incremental_backup(
                    database_bytes,
                    parent_bytes,
                    parent_path,
                )
                backup_kind = "incremental"
            else:
                target, target_hash = write_full_backup(database_bytes)
                changed_pages = 0
                backup_kind = "full"
        else:
            target, target_hash = write_full_backup(database_bytes)
            changed_pages = 0
            backup_kind = "full"
        if target is None:
            raise BackupError("Не удалось определить созданную резервную копию.")
        if reconstruct_backup(target) != database_bytes:
            raise BackupError("Проверка резервной копии после создания не прошла.")
    except (BackupError, OSError, RuntimeError, sqlite3.Error) as error:
        if target:
            target.unlink(missing_ok=True)
            backup_manifest_path(target).unlink(missing_ok=True)
        app.logger.exception("Не удалось создать резервную копию")
        flash(f"Не удалось создать резервную копию: {error}", "danger")
        return redirect(url_for("dashboard"))

    log_action(
        "backup",
        "database",
        None,
        f"Создана {backup_kind} копия {target.name}; SHA-256={target_hash}; изменено страниц: {changed_pages}",
    )
    flash(
        f"Создана {'полная' if backup_kind == 'full' else 'инкрементальная'} резервная копия; "
        f"контрольная сумма подтверждена SHA-256 (изменено страниц: {changed_pages}).",
        "success",
    )
    return redirect(url_for("dashboard"))


@app.post("/restore")
@login_required
@roles_required("admin")
def restore() -> Any:
    backups = backup_files()
    if not backups:
        flash("Нет доступной резервной копии для восстановления.", "warning")
        return redirect(url_for("dashboard"))
    backup_file = backups[-1]
    temporary_path: Path | None = None
    try:
        sha256_available = read_backup_manifest(backup_file) is not None
        database_bytes = reconstruct_backup(backup_file)
        with tempfile.NamedTemporaryFile(
            prefix=".restore-",
            suffix=".db",
            dir=config.DATABASE.parent,
            delete=False,
        ) as restored_file:
            temporary_path = Path(restored_file.name)
            restored_file.write(database_bytes)
            restored_file.flush()
            os.fsync(restored_file.fileno())
        encrypt_plaintext_database(temporary_path)
        integrity = check_sqlite_integrity(temporary_path)
        if integrity != "ok":
            raise BackupError(f"SQLite integrity_check вернул: {integrity}")
        os.replace(temporary_path, config.DATABASE)
    except (BackupError, OSError, RuntimeError, sqlite3.Error) as error:
        if temporary_path:
            temporary_path.unlink(missing_ok=True)
        app.logger.exception("Не удалось восстановить резервную копию")
        flash(f"Восстановление остановлено: {error}", "danger")
        return redirect(url_for("dashboard"))
    log_action(
        "restore",
        "database",
        None,
        f"Восстановлена копия {backup_file.name}; "
        f"SHA-256 проверен: {sha256_available}; integrity_check={integrity}",
    )
    if sha256_available:
        flash("Резервная копия восстановлена: SHA-256 и integrity_check подтверждены.", "success")
    else:
        flash(
            "Старая резервная копия восстановлена; проверка SHA-256 недоступна, "
            "но integrity_check подтверждена.",
            "warning",
        )
    return redirect(url_for("dashboard"))


@app.errorhandler(404)
def not_found(error: Exception) -> tuple[str, int]:
    return render_template("error.html", title="Страница не найдена", message="Запрошенный адрес отсутствует в системе."), 404


@app.errorhandler(RequestEntityTooLarge)
def request_too_large(error: RequestEntityTooLarge) -> tuple[str, int]:
    return render_template(
        "error.html",
        title="Файл слишком большой",
        message="Максимальный размер файла для загрузки — 25 МБ.",
    ), 413


@app.errorhandler(PyMongoError)
def mongo_unavailable(error: PyMongoError) -> tuple[str, int]:
    app.logger.error("MongoDB недоступна при загрузке истории метрик: %s", error)
    return render_template(
        "error.html",
        title="Хранилище метрик недоступно",
        message="Не удалось подключиться к MongoDB. Проверьте, что MongoDB запущена и MONGODB_URI указан верно.",
    ), 503


@app.errorhandler(500)
def internal_error(error: Exception) -> tuple[str, int]:
    app.logger.exception("Внутренняя ошибка приложения", exc_info=error)
    return render_template("error.html", title="Ошибка обработки", message="Операция не выполнена. Проверьте введённые данные и повторите попытку."), 500


init_db()
if os.environ.get("FLASK_DEBUG") != "1" or os.environ.get("WERKZEUG_RUN_MAIN") == "true":
    synchronize_data_files(DATA_FILES_DIR)

if __name__ == "__main__":
    debug = os.environ.get("FLASK_DEBUG") == "1"
    if not debug or os.environ.get("WERKZEUG_RUN_MAIN") == "true":
        from services.scheduler import start_retention_scheduler

        start_retention_scheduler()
    app.run(debug=debug)