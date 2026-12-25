"""Необработанная новая заявка с прошлой смены сама переходит менеджеру сегодняшней смены.

«Необработанная» — статус «новая», заявку не взяли и действие не отметили. В заявке остаётся пометка
«перенесена с предыдущей смены» и прежний менеджер; в историю пишется событие handover.
Переход — утром, с 10:00, а не в 22:00: заявка, пришедшая под конец дня, остаётся у своего менеджера до утра
(24.12.2026: №608 пришла в 21:58 и в 22:00 исчезла у Лианы).
Вызывается при открытии списка заявок и раз в минуту из потока напоминаний.
"""
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from .assign import _leads_today, shift_day, shifts_now
from .flags import WORK_FROM, WORK_TO
from .models import Lead, LeadEvent, User


def handover(s: Session, at: datetime) -> list[Lead]:
    if not (WORK_FROM <= at.hour < WORK_TO):
        return []                                          # вечером и ночью заявка остаётся у прежнего менеджера
    on = shifts_now(s, at)
    if not on:
        return []                                          # смены нет — оставляем как есть
    today, ids = shift_day(at), {x.manager_id for x in on}
    moved = []
    q = select(Lead).where(Lead.status == "новая", Lead.taken_at.is_(None), Lead.last_action_at.is_(None))
    for lead in s.scalars(q):
        if shift_day(lead.created_at) >= today or lead.manager_id in ids:
            continue
        if lead.moved_at and shift_day(lead.moved_at) >= today:
            continue
        new_id = min(ids, key=lambda i: (_leads_today(s, i, at), i))   # несколько на смене — тому, у кого меньше заявок
        old = s.get(User, lead.manager_id) if lead.manager_id else None
        new = s.get(User, new_id)
        lead.moved_from_id, lead.moved_at, lead.manager_id = lead.manager_id, at, new_id
        s.add(LeadEvent(lead_id=lead.id, field="handover", old=old.name if old else "", new=new.name if new else "", at=at))
        moved.append(lead)
    s.flush()
    return moved
