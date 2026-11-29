"""Распределение заявки на активного банкетного менеджера.

Правило из таблицы «Брони»: все заявки суток уходят менеджеру смены.
Сутки смены дня D: с 22:00 дня D-1 до 21:59 дня D.
"""
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .config import get_settings
from .models import MERGE_STATUSES, Lead, Shift, User


@dataclass
class Assignment:
    manager_id: int | None
    late: bool
    reason: str  # repeat / shift / next_shift / none / manual
    repeat_lead_id: int | None = None


def find_repeat(s: Session, phone_norm: str, at: datetime, exclude_id: int | None = None) -> Lead | None:
    if not phone_norm:
        return None
    q = select(Lead).where(Lead.phone_norm == phone_norm, Lead.status != "удалена").order_by(Lead.created_at.desc())
    if exclude_id:
        q = q.where(Lead.id != exclude_id)
    return s.scalars(q.limit(1)).first()


def shift_day(at: datetime) -> date:
    """День смены, к которому относится момент: с 22:00 уже следующий день."""
    return (at + timedelta(days=1)).date() if at.hour >= get_settings().shift_change_hour else at.date()


def shift_window(day: date) -> tuple[datetime, datetime]:
    """Сутки смены дня day: с 22:00 предыдущего дня до 22:00 этого дня."""
    end = datetime.combine(day, time(get_settings().shift_change_hour))
    return end - timedelta(days=1), end


def shifts_now(s: Session, at: datetime) -> list[Shift]:
    q = (
        select(Shift)
        .join(User, User.id == Shift.manager_id)
        .where(Shift.day == shift_day(at), User.active.is_(True))
        .order_by(Shift.id)
    )
    return list(s.scalars(q))


def next_shift(s: Session, at: datetime) -> Shift | None:
    q = (
        select(Shift)
        .join(User, User.id == Shift.manager_id)
        .where(User.active.is_(True), Shift.day > shift_day(at))
        .order_by(Shift.day, Shift.id)
    )
    return s.scalars(q.limit(1)).first()


def _leads_today(s: Session, manager_id: int, at: datetime) -> int:
    start, end = shift_window(shift_day(at))
    return s.scalar(
        select(func.count(Lead.id)).where(Lead.manager_id == manager_id, Lead.created_at >= start, Lead.created_at < end)
    ) or 0


def pick_manager(s: Session, at: datetime, phone_norm: str = "") -> Assignment:
    cfg = get_settings()
    prev = find_repeat(s, phone_norm, at)
    # к прежнему менеджеру — только если с клиентом ещё работали; после закрытой заявки — менеджеру смены
    if prev and prev.manager_id and prev.status in MERGE_STATUSES and prev.created_at >= at - timedelta(days=cfg.repeat_client_days):
        mgr = s.get(User, prev.manager_id)
        if mgr and mgr.active:
            return Assignment(mgr.id, False, "repeat", prev.id)

    on_shift = shifts_now(s, at)
    if on_shift:
        # двое на смене: заявку получает тот, у кого за эти сутки меньше заявок
        best = min(on_shift, key=lambda sh: (_leads_today(s, sh.manager_id, at), sh.id))
        return Assignment(best.manager_id, False, "shift", prev.id if prev else None)

    nxt = next_shift(s, at)
    if nxt:
        return Assignment(nxt.manager_id, True, "next_shift", prev.id if prev else None)
    return Assignment(None, False, "none", prev.id if prev else None)


def next_day_no(s: Session, manager_id: int | None, at: datetime) -> int:
    start = datetime.combine(at.date(), datetime.min.time())
    q = select(func.count(Lead.id)).where(Lead.created_at >= start, Lead.created_at < start + timedelta(days=1))
    q = q.where(Lead.manager_id == manager_id) if manager_id else q.where(Lead.manager_id.is_(None))
    return (s.scalar(q) or 0) + 1
