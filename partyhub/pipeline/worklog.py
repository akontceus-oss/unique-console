"""Отчёт о работе по проекту (Андрей 25.12.2026): еженедельный отчёт агентства для директора.

Неделя — с понедельника по воскресенье. В отчёте недели: резюме, выполненные работы по направлениям, работы в процессе
и план на следующую неделю (записи «запланировано» с датой следующей недели).
"""
from __future__ import annotations

from datetime import date, timedelta

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from ..models import WorkItem, WorkWeek
from .normalize import now_local

AREAS = ["Стратегия и планирование", "Аналитика и отчётность", "Сайт и SEO", "Карты и отзывы", "Реклама",
         "Контент и соцсети", "Интеграции и техника"]
STATUSES = {"done": "Выполнено", "progress": "В работе", "plan": "Запланировано"}
FIELDS = ("done_on", "area", "title", "details", "result", "link", "status", "author")


def week_start(d: date) -> date:
    return d - timedelta(days=d.weekday())


def _clean(raw: dict) -> dict:
    out = {}
    try:
        out["done_on"] = date.fromisoformat(str(raw.get("done_on") or raw.get("date") or "")[:10])
    except ValueError:
        raise ValueError("Дата — в виде 2026-12-25") from None
    title = str(raw.get("title") or "").strip()
    if not title:
        raise ValueError("Нужно название работы")
    status = str(raw.get("status") or "done").strip()
    if status not in STATUSES:
        status = {v: k for k, v in STATUSES.items()}.get(status)
        if not status:
            raise ValueError("Статус: done, progress или plan")
    link = str(raw.get("link") or "").strip()
    if link and not link.startswith(("https://", "http://")):
        raise ValueError("Ссылка — с https://")
    out.update(title=title[:300], status=status, link=link[:500], area=str(raw.get("area") or "").strip()[:60],
               details=str(raw.get("details") or "").strip()[:4000], result=str(raw.get("result") or "").strip()[:4000],
               author=str(raw.get("author") or "").strip()[:60])
    return out


def save_items(session: Session, items: list[dict]) -> list[int]:
    """Создаёт записи или правит существующие (по id). Возвращает id."""
    ids, now = [], now_local()
    for raw in items:
        data = _clean(raw)
        item = session.get(WorkItem, int(raw["id"])) if raw.get("id") else None
        if raw.get("id") and item is None:
            raise KeyError(raw["id"])
        if item is None:
            item = WorkItem(created_at=now, **data)
            session.add(item)
        else:
            for k, v in data.items():
                setattr(item, k, v)
        item.updated_at = now
        session.flush()
        ids.append(item.id)
    return ids


def delete_item(session: Session, item_id: int) -> bool:
    return bool(session.execute(delete(WorkItem).where(WorkItem.id == item_id)).rowcount)


def save_week(session: Session, week: date, summary: str) -> None:
    ws = week_start(week)
    row = session.scalar(select(WorkWeek).where(WorkWeek.week_start == ws))
    if row is None:
        row = WorkWeek(week_start=ws)
        session.add(row)
    row.summary = (summary or "").strip()[:4000]
    row.updated_at = now_local()


def report(session: Session) -> dict:
    """Все недели, новые сверху. Неделя попадает в отчёт, если в ней есть записи или резюме."""
    items = list(session.scalars(select(WorkItem).order_by(WorkItem.done_on, WorkItem.id)))
    notes = {w.week_start: w.summary for w in session.scalars(select(WorkWeek))}
    weeks: dict[date, dict] = {}

    def wk(d: date) -> dict:
        return weeks.setdefault(d, {"week_start": d.isoformat(), "week_end": (d + timedelta(days=6)).isoformat(),
                                    "summary": notes.get(d, ""), "done": [], "progress": [], "plan_next": []})

    for it in items:
        row = {"id": it.id, **{k: getattr(it, k) for k in FIELDS}, "done_on": it.done_on.isoformat(),
               "status_name": STATUSES.get(it.status, it.status)}
        ws = week_start(it.done_on)
        if it.status == "plan":
            wk(ws - timedelta(days=7))["plan_next"].append(row)  # план на неделю — в отчёте предыдущей недели
        else:
            wk(ws)[it.status].append(row)
    for ws in notes:
        wk(ws)
    today = week_start(now_local().date())
    out = []
    for ws in sorted(weeks, reverse=True):
        w = weeks[ws]
        if ws > today and not w["done"] and not w["progress"]:
            continue  # будущие недели — только как план в текущей
        w["counts"] = {"done": len(w["done"]), "progress": len(w["progress"]), "plan": len(w["plan_next"])}
        out.append(w)
    return {"weeks": out, "areas": AREAS, "statuses": STATUSES}
