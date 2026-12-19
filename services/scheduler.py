"""Daily background scheduling for retention processing."""

from __future__ import annotations

from apscheduler.schedulers.background import BackgroundScheduler

from services.retention import archive_expired_records


_scheduler: BackgroundScheduler | None = None


def start_retention_scheduler() -> None:
    global _scheduler
    if _scheduler and _scheduler.running:
        return

    _scheduler = BackgroundScheduler(timezone="UTC", daemon=True)
    _scheduler.add_job(
        archive_expired_records,
        trigger="cron",
        hour=0,
        minute=5,
        id="daily_retention",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=3600,
    )
    _scheduler.start()
