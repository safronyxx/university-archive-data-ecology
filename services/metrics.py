"""Metric calculations and recommendations for archive records."""

from __future__ import annotations

import math
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import sqlcipher3.dbapi2 as sqlite3

from services.file_quality import inspect_csv_quality
from services.utils import parse_iso_date, utc_now

_SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$", re.IGNORECASE)
_VERSION_SUFFIX_PATTERN = re.compile(
    r"(?:[\s._-]*(?:v|ver|version)[\s._-]*\d+|[\s._-]*\(\d+\))$",
    re.IGNORECASE,
)
_DERIVED_NAME_MARKERS = {
    "derived",
    "generated",
    "preview",
    "thumbnail",
    "thumb",
    "cache",
    "cached",
    "temp",
    "tmp",
    "intermediate",
}
_DERIVED_NAME_PREFIXES_RU = (
    "производн",
    "сгенер",
    "превью",
    "эскиз",
    "кэш",
    "кеш",
    "временн",
    "промежут",
)
_DERIVED_TEMP_SUFFIXES = {".tmp", ".temp", ".cache"}


def calculate_metrics(records: list[sqlite3.Row], inactive_days: int = 180) -> dict[str, Any]:
    """Calculate metric groups and the weighted ecology index."""
    now = utc_now()
    total = len(records)
    total_size = sum(int(row["size_bytes"]) for row in records)
    duplicate_ids = find_duplicate_ids(records)
    version_ids = find_version_ids(records)
    derived_candidate_reasons = find_derived_candidate_reasons(records)
    records_by_id = {row["id"]: row for row in records}
    confirmed_duplicate_ids = {
        row["id"]
        for row in records
        if row["id"] in duplicate_ids
        and row["duplicate_reviewed_checksum"] == row["checksum"]
        and row["duplicate_of_id"] in records_by_id
        and records_by_id[row["duplicate_of_id"]]["checksum"] == row["checksum"]
    }
    backup_ids = {row["id"] for row in records if row["copy_kind"] == "backup"}
    derived_ids = {row["id"] for row in records if row["copy_kind"] == "derived"}
    redundant_ids = duplicate_ids | backup_ids | derived_ids
    dark_ids = {
        row["id"] for row in records
        if row["last_accessed_at"] and (now - parse_iso_date(row["last_accessed_at"], now)).days >= inactive_days
    }
    expired_ids = {
        row["id"] for row in records
        if now - parse_iso_date(row["modified_at"], now) >= timedelta(
            days=int(row["retention_days"])
        )
    }
    duplicate_share = len(duplicate_ids) / total if total else 0
    dark_share = len(dark_ids) / total if total else 0
    expired_share = len(expired_ids) / total if total else 0
    duplicate_size = sum(int(row["size_bytes"]) for row in records if row["id"] in duplicate_ids)
    backup_size = sum(int(row["size_bytes"]) for row in records if row["id"] in backup_ids)
    derived_size = sum(int(row["size_bytes"]) for row in records if row["id"] in derived_ids)
    redundant_size = sum(int(row["size_bytes"]) for row in records if row["id"] in redundant_ids)
    dark_size = sum(int(row["size_bytes"]) for row in records if row["id"] in dark_ids)
    expired_size = sum(int(row["size_bytes"]) for row in records if row["id"] in expired_ids)
    stale_ids = dark_ids | expired_ids
    stale_size = sum(int(row["size_bytes"]) for row in records if row["id"] in stale_ids)
    compressed_records = [
        row for row in records
        if row["original_size_bytes"] is not None and int(row["original_size_bytes"]) > 0
    ]
    compressed_size = sum(int(row["size_bytes"]) for row in compressed_records)
    original_size = sum(int(row["original_size_bytes"]) for row in compressed_records)
    compression_ratio = compressed_size / original_size if original_size else None
    quality = calculate_quality_metrics(records)
    volume_score = min(total_size / (1024**3), 1)
    redundant_share = redundant_size / total_size if total_size else 0
    backup_share = backup_size / total_size if total_size else 0
    derived_share = derived_size / total_size if total_size else 0
    redundancy_score = min(redundant_share, 1)
    actuality_score = min(dark_share * 0.7 + expired_share * 0.3, 1)
    toxicity = round(
        0.30 * volume_score
        + 0.30 * redundancy_score
        + 0.25 * actuality_score
        + 0.15 * quality["quality_defect_share"],
        4,
    )
    ages = [(now - parse_iso_date(row["modified_at"], now)).days for row in records]
    return {
        "total": total,
        "total_size": total_size,
        "duplicate_ids": duplicate_ids,
        "confirmed_duplicate_ids": confirmed_duplicate_ids,
        "version_ids": version_ids,
        "backup_ids": backup_ids,
        "derived_ids": derived_ids,
        "derived_candidate_ids": set(derived_candidate_reasons),
        "derived_candidate_reasons": derived_candidate_reasons,
        "redundant_ids": redundant_ids,
        "dark_ids": dark_ids,
        "expired_ids": expired_ids,
        "volume": {
            "total_size": total_size,
            "by_type": group_size(records, "data_type"),
            "by_category": group_size(records, "category"),
            "by_owner": group_size(records, "owner"),
        },
        "redundancy": {
            "duplicate_share": duplicate_share,
            "duplicate_volume_share": duplicate_size / total_size if total_size else 0,
            "duplicate_size": duplicate_size,
            "backup_share": backup_share,
            "backup_size": backup_size,
            "derived_share": derived_share,
            "derived_size": derived_size,
            "redundant_share": redundant_share,
            "redundant_size": redundant_size,
            "compression_ratio": compression_ratio,
            "compression_saving_share": 1 - compression_ratio if compression_ratio is not None else None,
        },
        "actuality": {
            "dark_share": dark_share,
            "dark_size": dark_size,
            "expired_share": expired_share,
            "expired_size": expired_size,
            "stale_size": stale_size,
            "average_age_days": average_age(records, now),
            "max_age_days": max(ages) if ages else 0,
            "weighted_share": actuality_score,
        },
        "quality": quality,
        "toxicity": toxicity,
        "ecology_index": round(1 - toxicity, 4),
    }


def group_size(records: list[sqlite3.Row], field: str) -> dict[str, int]:
    result: dict[str, int] = {}
    for row in records:
        result[row[field]] = result.get(row[field], 0) + int(row["size_bytes"])
    return result


def average_age(records: list[sqlite3.Row], now: datetime) -> float:
    ages = [(now - parse_iso_date(row["modified_at"], now)).days for row in records]
    return round(sum(ages) / len(ages), 1) if ages else 0


def find_duplicate_ids(records: list[sqlite3.Row]) -> set[int]:
    groups: dict[str, list[int]] = {}
    for row in records:
        checksum = row["checksum"]
        if isinstance(checksum, str) and _SHA256_PATTERN.fullmatch(checksum):
            groups.setdefault(checksum.lower(), []).append(row["id"])
    return {
        record_id
        for ids in groups.values()
        if len(ids) > 1
        for record_id in sorted(ids)[1:]
    }


def find_version_ids(records: list[sqlite3.Row]) -> set[int]:
    """Find older filename-pattern versions; these remain review candidates only."""
    groups: dict[tuple[str, str, str, str], list[tuple[sqlite3.Row, bool]]] = {}
    for row in records:
        stem = Path(str(row["name"])).stem
        normalized_stem = _VERSION_SUFFIX_PATTERN.sub("", stem).strip().casefold()
        has_version_marker = normalized_stem != stem.strip().casefold()
        if not normalized_stem:
            continue
        key = (
            str(row["owner"]).strip().casefold(),
            str(row["category"]).strip().casefold(),
            str(row["data_type"]).strip().casefold(),
            normalized_stem,
        )
        groups.setdefault(key, []).append((row, has_version_marker))

    version_ids: set[int] = set()
    for group in groups.values():
        if len(group) < 2 or not any(has_marker for _, has_marker in group):
            continue
        if len({str(row["checksum"]).lower() for row, _ in group}) < 2:
            continue
        latest = max(group, key=lambda item: (_date_timestamp(item[0]["modified_at"]), item[0]["id"]))[0]
        version_ids.update(row["id"] for row, _ in group if row["id"] != latest["id"])
    return version_ids


def find_derived_candidate_reasons(records: list[sqlite3.Row]) -> dict[int, str]:
    """Find possible generated artifacts by explicit filename markers only."""
    candidate_reasons = {}
    for row in records:
        if row["copy_kind"] == "derived":
            continue
        filename = Path(str(row["name"]))
        tokens = re.findall(r"[^\W_]+", filename.stem.casefold(), flags=re.UNICODE)
        marker = next(
            (token for token in tokens if token in _DERIVED_NAME_MARKERS),
            None,
        )
        if marker is None:
            marker = next(
                (
                    token for token in tokens
                    if any(token.startswith(prefix) for prefix in _DERIVED_NAME_PREFIXES_RU)
                ),
                None,
            )
        if marker is None and filename.suffix.casefold() in _DERIVED_TEMP_SUFFIXES:
            marker = filename.suffix
        if marker is not None:
            candidate_reasons[row["id"]] = (
                f"Возможный производный объект: маркер «{marker}» в имени файла"
            )
    return candidate_reasons


def _date_timestamp(value: str | None) -> float:
    if not value:
        return float("-inf")
    try:
        return datetime.fromisoformat(value).timestamp()
    except (TypeError, ValueError, OverflowError):
        return float("-inf")


def calculate_quality_metrics(records: list[sqlite3.Row]) -> dict[str, Any]:
    total = len(records)
    missing_ids: set[int] = set()
    unverified_ids: set[int] = set()
    contradictory_ids: set[int] = set()
    anomaly_ids: set[int] = set()
    content_issue_ids: set[int] = set()
    content_issues_by_id: dict[int, list[str]] = {}
    issues_by_id: dict[int, list[str]] = {}
    manual_defects: list[float] = []

    for row in records:
        record_id = row["id"]
        issues: list[str] = []
        missing_fields = [
            field for field in ("name", "category", "data_type", "owner")
            if not str(row[field] or "").strip()
        ]
        if missing_fields:
            missing_ids.add(record_id)
            issues.append("Не заполнены обязательные метаданные: " + ", ".join(missing_fields))

        if not isinstance(row["checksum"], str) or not _SHA256_PATTERN.fullmatch(row["checksum"]):
            unverified_ids.add(record_id)
            issues.append("Контрольная сумма не соответствует формату SHA-256")

        invalid_dates = []
        for field in ("created_at", "modified_at", "last_accessed_at"):
            value = row[field]
            if value is None and field == "last_accessed_at":
                continue
            try:
                if not value:
                    raise ValueError
                datetime.fromisoformat(str(value))
            except (TypeError, ValueError):
                invalid_dates.append(field)
        if invalid_dates:
            unverified_ids.add(record_id)
            issues.append("Некорректный формат дат: " + ", ".join(invalid_dates))

        try:
            size_bytes = int(row["size_bytes"])
            retention_days = int(row["retention_days"])
            quality_score = float(row["quality_score"])
            original_size = (
                int(row["original_size_bytes"])
                if row["original_size_bytes"] is not None
                else None
            )
        except (TypeError, ValueError, OverflowError):
            size_bytes = -1
            retention_days = 0
            quality_score = float("nan")
            original_size = None

        numeric_anomalies = []
        if size_bytes < 0:
            numeric_anomalies.append("размер меньше нуля")
        if retention_days <= 0:
            numeric_anomalies.append("срок хранения не положительный")
        if not math.isfinite(quality_score) or not 0 <= quality_score <= 1:
            numeric_anomalies.append("оценка качества вне диапазона 0–1")
        if row["copy_kind"] not in {"primary", "backup", "derived"}:
            numeric_anomalies.append("неизвестный класс объекта")
        if original_size is not None and original_size < 0:
            numeric_anomalies.append("исходный размер меньше нуля")
        if numeric_anomalies:
            anomaly_ids.add(record_id)
            issues.append("Аномальные значения: " + ", ".join(numeric_anomalies))

        if original_size is not None and original_size < size_bytes:
            contradictory_ids.add(record_id)
            issues.append("Противоречие: исходный размер меньше текущего")
        if math.isfinite(quality_score):
            manual_defects.append(1 - min(max(quality_score, 0), 1))
        else:
            manual_defects.append(1.0)
        if quality_score < 1:
            issues.append("Оценка качества ниже максимальной")
        csv_issues = inspect_csv_quality(
            row["source_path"] if "source_path" in row.keys() else None
        )
        if csv_issues:
            content_issue_ids.add(record_id)
            content_issues_by_id[record_id] = csv_issues
            issues.extend(csv_issues)
        if issues:
            issues_by_id[record_id] = issues

    failed_ids = (
        missing_ids
        | unverified_ids
        | contradictory_ids
        | anomaly_ids
        | content_issue_ids
    )
    rule_defect_share = len(failed_ids) / total if total else 0
    manual_defect_share = sum(manual_defects) / total if total else 0
    return {
        "missing_required_share": len(missing_ids) / total if total else 0,
        "unverified_share": len(unverified_ids) / total if total else 0,
        "contradictory_share": len(contradictory_ids) / total if total else 0,
        "anomaly_share": len(anomaly_ids) / total if total else 0,
        "content_issue_ids": content_issue_ids,
        "content_issues_by_id": content_issues_by_id,
        "content_defect_share": len(content_issue_ids) / total if total else 0,
        "manual_defect_share": manual_defect_share,
        "quality_defect_share": min(rule_defect_share + manual_defect_share, 1),
        "issues_by_id": issues_by_id,
    }


def record_candidate_labels(record: sqlite3.Row, metrics: dict[str, Any]) -> list[str]:
    """Return human-readable review reasons for one record."""
    record_id = record["id"]
    labels = []
    if record_id in metrics["duplicate_ids"]:
        labels.append("Дубликат SHA-256")
        if record_id in metrics["confirmed_duplicate_ids"]:
            labels.append("Подтверждён дата-стюардом")
    if record_id in metrics["version_ids"]:
        labels.append("Возможная предыдущая версия")
    if record_id in metrics["backup_ids"]:
        labels.append("Резервная копия")
    if record_id in metrics["derived_ids"]:
        labels.append("Производный / потенциально тривиальный объект")
    elif record_id in metrics["derived_candidate_reasons"]:
        labels.append(metrics["derived_candidate_reasons"][record_id])
    if record_id in metrics["dark_ids"]:
        labels.append("Тёмные данные")
    if record_id in metrics["expired_ids"]:
        labels.append("Просрочен срок хранения")
    quality = metrics["quality"]
    csv_issues = set(quality["content_issues_by_id"].get(record_id, []))
    labels.extend(
        issue
        for issue in quality["issues_by_id"].get(record_id, [])
        if issue not in csv_issues
    )
    if (
        record_id in quality["content_issue_ids"]
        and "Оценка качества ниже максимальной" not in labels
    ):
        labels.append("Оценка качества ниже максимальной")
    return labels


def recommendations(
    metrics: dict[str, Any],
    price_per_gb: float,
    energy_per_gb: float,
) -> list[dict[str, Any]]:
    """Create review recommendations with estimated storage savings."""
    duplicate_size = metrics["redundancy"]["duplicate_size"]
    dark_size = metrics["actuality"]["dark_size"]
    expired_size = metrics["actuality"]["expired_size"]
    backup_size = metrics["redundancy"]["backup_size"]
    derived_size = metrics["redundancy"]["derived_size"]
    actions = []
    if duplicate_size:
        actions.append({"title": "Проверить подтвержденные дубликаты", "reason": "Совпадают контрольные суммы.", "bytes": duplicate_size})
    if backup_size:
        actions.append({"title": "Проверить резервные копии", "reason": "Уточните актуальность и необходимый срок хранения.", "bytes": backup_size})
    if derived_size:
        actions.append({"title": "Проверить производные объекты", "reason": "Уточните, можно ли восстановить их из первичных данных.", "bytes": derived_size})
    if dark_size:
        actions.append({"title": "Проверить темные данные", "reason": "Нет обращений за заданный период.", "bytes": dark_size})
    if expired_size:
        actions.append({"title": "Проверить срок хранения", "reason": "Объекты превысили retention-период.", "bytes": expired_size})
    for action in actions:
        gib = action["bytes"] / 1024**3
        action["gb"] = round(gib, 3)
        action["saving"] = round(gib * price_per_gb, 2)
        action["energy"] = round(gib * energy_per_gb, 2)
    return actions
