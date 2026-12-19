"""Archive queries, inventory, rates, and metric history storage."""

from __future__ import annotations

import json
from typing import Any

import sqlcipher3.dbapi2 as sqlite3
from flask import session
from pymongo import MongoClient
from pymongo.collection import Collection

import config
from services.database import get_db
from services.utils import utc_now

_mongo_client: MongoClient | None = None


def get_storage_rates() -> dict[str, float]:
    with get_db() as db:
        rows = db.execute(
            "SELECT key, value FROM settings WHERE key IN (?, ?)",
            tuple(config.DEFAULT_STORAGE_RATES),
        ).fetchall()
    rates = dict(config.DEFAULT_STORAGE_RATES)
    rates.update({row["key"]: float(row["value"]) for row in rows})
    return rates


def get_metric_snapshot_collection() -> Collection[dict[str, Any]]:
    global _mongo_client
    if _mongo_client is None:
        _mongo_client = MongoClient(config.MONGODB_URI, serverSelectionTimeoutMS=3000)
    return _mongo_client[config.MONGODB_DATABASE]["metric_snapshots"]


def save_daily_metric_snapshot(metrics: dict[str, Any]) -> None:
    now = utc_now()
    with get_db() as db:
        db.execute(
            """INSERT INTO metric_snapshots(
                   snapshot_date,captured_at,total_records,total_size,toxicity,ecology_index,
                   duplicate_share,backup_share,derived_share,dark_share,expired_share,
                   quality_defect_share,by_type_json,by_category_json,by_owner_json
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(snapshot_date) DO UPDATE SET
                   captured_at=excluded.captured_at,
                   total_records=excluded.total_records,
                   total_size=excluded.total_size,
                   toxicity=excluded.toxicity,
                   ecology_index=excluded.ecology_index,
                   duplicate_share=excluded.duplicate_share,
                   backup_share=excluded.backup_share,
                   derived_share=excluded.derived_share,
                   dark_share=excluded.dark_share,
                   expired_share=excluded.expired_share,
                   quality_defect_share=excluded.quality_defect_share,
                   by_type_json=excluded.by_type_json,
                   by_category_json=excluded.by_category_json,
                   by_owner_json=excluded.by_owner_json""",
            (
                now.date().isoformat(),
                now.isoformat(),
                metrics["total"],
                metrics["total_size"],
                metrics["toxicity"],
                metrics["ecology_index"],
                metrics["redundancy"]["duplicate_share"],
                metrics["redundancy"]["backup_share"],
                metrics["redundancy"]["derived_share"],
                metrics["actuality"]["dark_share"],
                metrics["actuality"]["expired_share"],
                metrics["quality"]["quality_defect_share"],
                json.dumps(metrics["volume"]["by_type"], ensure_ascii=False, sort_keys=True),
                json.dumps(metrics["volume"]["by_category"], ensure_ascii=False, sort_keys=True),
                json.dumps(metrics["volume"]["by_owner"], ensure_ascii=False, sort_keys=True),
            ),
        )


def get_metric_history(limit: int = 30) -> list[dict[str, Any]]:
    with get_db() as db:
        rows = db.execute(
            """SELECT snapshot_date,total_size,ecology_index,toxicity
               FROM metric_snapshots ORDER BY snapshot_date DESC LIMIT ?""",
            (limit,),
        ).fetchall()

    snapshots = [dict(row) for row in rows]
    collection = get_metric_snapshot_collection()
    retained_dates = []
    for snapshot in snapshots:
        snapshot["_id"] = snapshot["snapshot_date"]
        retained_dates.append(snapshot["_id"])
        collection.replace_one({"_id": snapshot["_id"]}, snapshot, upsert=True)
    collection.delete_many({"_id": {"$nin": retained_dates}})
    documents = collection.find(
        {"snapshot_date": {"$exists": True}},
        {"_id": 0, "snapshot_date": 1, "total_size": 1, "ecology_index": 1, "toxicity": 1},
    ).sort("snapshot_date", -1).limit(limit)
    return list(reversed(list(documents)))


def current_records() -> list[sqlite3.Row]:
    with get_db() as db:
        return db.execute("SELECT * FROM records WHERE status = 'active' ORDER BY name").fetchall()


def visible_records() -> list[sqlite3.Row]:
    """Returns all active records to staff and only the creator's records to owners."""
    if session.get("role") != "owner":
        return current_records()
    with get_db() as db:
        return db.execute(
            """SELECT * FROM records
               WHERE status = 'active'
                 AND (created_by = ? OR (source_path IS NOT NULL AND created_by IS NULL))
               ORDER BY name""",
            (session["user_id"],),
        ).fetchall()


