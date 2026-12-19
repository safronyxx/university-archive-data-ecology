"""Authentication decorators and audit logging."""

from __future__ import annotations

from functools import wraps
from typing import Any, Callable

from flask import flash, redirect, session, url_for

from services.database import get_db
from services.utils import utc_now


def log_action(action: str, entity: str, entity_id: int | None, details: str) -> None:
    """Записывает изменение или просмотр в неизменяемый журнал аудита."""
    with get_db() as db:
        db.execute(
            "INSERT INTO audit_log(user_id,action,entity,entity_id,details,created_at) VALUES (?,?,?,?,?,?)",
            (session.get("user_id"), action, entity, entity_id, details, utc_now().isoformat()),
        )


def login_required(view: Callable[..., Any]) -> Callable[..., Any]:
    """Закрывает страницу для неавторизованных пользователей."""
    @wraps(view)
    def wrapped(*args: Any, **kwargs: Any) -> Any:
        if "user_id" not in session:
            flash("Для работы с системой необходимо войти в учётную запись.", "warning")
            return redirect(url_for("login"))
        with get_db() as db:
            user = db.execute(
                "SELECT id, username, full_name, role FROM users WHERE id = ?",
                (session["user_id"],),
            ).fetchone()
        if not user:
            session.clear()
            flash("Учетная запись больше недоступна. Войдите снова.", "warning")
            return redirect(url_for("login"))
        session.update(
            user_id=user["id"],
            username=user["username"],
            full_name=user["full_name"],
            role=user["role"],
        )
        return view(*args, **kwargs)
    return wrapped


def roles_required(*roles: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Ограничивает маршрут набором ролей."""
    def decorator(view: Callable[..., Any]) -> Callable[..., Any]:
        @wraps(view)
        def wrapped(*args: Any, **kwargs: Any) -> Any:
            if session.get("role") not in roles:
                flash("У вашей роли нет прав на выполнение этой операции.", "danger")
                return redirect(url_for("dashboard"))
            return view(*args, **kwargs)
        return wrapped
    return decorator


