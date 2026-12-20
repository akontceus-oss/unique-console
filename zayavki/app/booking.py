"""Брони комнат: журнал и правила (ТЗ: claude/tz-zhurnal-zapisi.md в проекте).

- Праздник 3 часа (кнопкой «+3 ч» — 6, 9… до закрытия), после него уборка 15 минут.
- Одна бронь может занять 2–3 комнаты (booking_room «Монако + Сингапур»), все с одного времени.
- В одной комнате следующий праздник не раньше чем через час после конца предыдущего.
- Старты в разных комнатах отличаются минимум на 30 минут.
- Центр открыт с 10:00 до 22:00.
- Выходные: у каждой комнаты «цепочка» с шагом 4 часа — 10:00/14:00/18:00, 10:30/14:30/18:30
  или 11:00/15:00/19:00. Первая бронь дня в комнате закрепляет цепочку, у разных комнат цепочки разные.
- Будни: время свободное, предупреждений о пустых окнах нет. Подсказки сетки в журнале — серым.
"""
import json
import re
from dataclasses import dataclass
from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session

from datetime import datetime, timedelta

from .clock import now
from .models import BOOKED_STATUS, CLOSED_STATUSES, HOLD_HOURS, ROOMS, Lead

PARTY = 180      # длительность праздника, мин
CLEANING = 15    # уборка после праздника
ROOM_GAP = 60    # от конца праздника до следующего в той же комнате
MIN_GAP = 30     # меньше часа, но не меньше 30 минут — можно, по согласованию с Татьяной
STAGGER = 30     # минимальная разница стартов в разных комнатах
OPEN, CLOSE = 10 * 60, 22 * 60
CHAIN_STEP = PARTY + ROOM_GAP           # 4 часа
CHAIN_OFFSETS = (0, 30, 60)             # цепочки выходного: старт в 10:00, 10:30, 11:00
WEEKEND = (5, 6)
# календарь тарифов: дни, у которых тариф не по дню недели ({день: "weekend" | "weekday"}); читается из базы
TARIFFS: dict[date, str] = {}


def is_weekend(day: date) -> bool:
    """Тариф выходного дня: суббота, воскресенье или день, отмеченный в календаре тарифов (праздник)."""
    kind = TARIFFS.get(day)
    return kind == "weekend" if kind else day.weekday() in WEEKEND


def load_tariffs(s) -> None:
    from .models import TariffDay
    rows = {t.day: t.kind for t in s.scalars(select(TariffDay))}
    TARIFFS.clear()
    TARIFFS.update(rows)


def parse_hm(v: str) -> int | None:
    """«14:30», «14.30», «14-30» → минуты от полуночи; иначе None."""
    m = re.match(r"^\s*(\d{1,2})[:.\-](\d{2})", v or "")
    if not m or int(m[1]) > 23 or int(m[2]) > 59:
        return None
    return int(m[1]) * 60 + int(m[2])


def hm(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


ROOM_SEP = " + "


def rooms_of(value: str | None) -> list[str]:
    """«Сингапур + Монако» → ["Монако", "Сингапур"] (в порядке ROOMS, неизвестное отбрасываем)."""
    picked = {x.strip() for x in (value or "").split("+")}
    return [r for r in ROOMS if r in picked]


def room_hours(lead: Lead) -> dict[str, int]:
    """Длительность брони по комнатам, ч: {"Монако": 6, "Сингапур": 3}. По умолчанию — booking_hours (или 3)."""
    base = lead.booking_hours or 3
    try:
        own = json.loads(lead.booking_room_hours or "{}")
    except ValueError:
        own = {}
    return {r: int(own.get(r) or base) for r in rooms_of(lead.booking_room)}


def room_packages(lead: Lead) -> dict[str, str]:
    """Пакет каждой комнаты брони: {"Монако": "Стандарт"} (только для комнат, которые сейчас в брони)."""
    try:
        own = json.loads(lead.booking_room_packages or "{}")
    except ValueError:
        own = {}
    return {r: own[r] for r in rooms_of(lead.booking_room) if own.get(r)}


def is_paid(lead: Lead) -> bool:
    return bool(lead.prepaid_amount) or lead.status == BOOKED_STATUS or bool(lead.free)   # бесплатная — время держим без срока


def hold(lead: Lead, at: datetime | None = None) -> dict | None:
    """Бронь без предоплаты: до какого времени держим и вышел ли срок. Оплачена или брони нет — None."""
    if is_paid(lead) or lead.status in CLOSED_STATUSES or not (lead.booking_date and lead.booking_time and lead.booking_room):
        return None
    since = lead.booking_at or lead.created_at
    until = since + timedelta(hours=HOLD_HOURS)
    return {"until": until.isoformat(timespec="minutes"), "expired": (at or now()) >= until,
            "left_hours": max(0, int(((until - (at or now())).total_seconds() + 3599) // 3600))}


@dataclass
class Booking:
    lead_id: int
    room: str
    start: int
    minutes: int = PARTY
    soft: bool = False      # без предоплаты и сутки прошли — время можно отдать другому
    party_start: int | None = None   # начало самого праздника; start — с ранним заездом (комната занята с него)

    @property
    def end(self) -> int:
        return self.start + self.minutes

    @property
    def party(self) -> int:
        return self.start if self.party_start is None else self.party_start


def day_leads(s: Session, day: date) -> list[Lead]:
    """Заявки с бронью комнат на этот день, без отказов и нецелевых."""
    q = select(Lead).where(Lead.booking_date == day, Lead.booking_room != "", Lead.status.not_in(CLOSED_STATUSES))
    return [l for l in s.scalars(q) if parse_hm(l.booking_time) is not None and rooms_of(l.booking_room)]


def day_bookings(s: Session, day: date, exclude_id: int | None = None) -> list[Booking]:
    """Брони дня по комнатам: бронь на две комнаты — две записи."""
    out = []
    for l in day_leads(s, day):
        if l.id == exclude_id:
            continue
        start, b4, aft = parse_hm(l.booking_time), l.extra_before or 0, l.extra_after or 0
        soft = bool((hold(l) or {}).get("expired"))
        out += [Booking(l.id, r, start - b4, h * 60 + b4 + aft, soft, start) for r, h in room_hours(l).items()]
    return sorted(out, key=lambda b: b.start)


def _offset(start: int) -> int | None:
    """Номер цепочки выходного для времени старта или None, если время вне сетки."""
    k, off = divmod(start - OPEN, CHAIN_STEP)
    return off if off in CHAIN_OFFSETS and 0 <= k <= 2 else None


def room_chains(bookings: list[Booking]) -> dict[str, int]:
    """Цепочка каждой комнаты в выходной — по её первой брони (если та в сетке)."""
    out = {}
    for b in sorted(bookings, key=lambda b: b.party):
        off = _offset(b.party)
        if b.room not in out and off is not None:
            out[b.room] = off
    return out


def check(bookings: list[Booking], day: date, room: str, start: int, minutes: int = PARTY, own_rooms: tuple = (),
          before: int = 0, after: int = 0) -> list[dict]:
    """Предупреждения для брони room/start на день. level: red — нарушение, yellow — неудобно.
    before/after — доп. время брони (ранний заезд, продление): комната занята с start − before до конца + after."""
    warn = []
    red = lambda t: warn.append({"level": "red", "text": t})  # noqa: E731
    yellow = lambda t: warn.append({"level": "yellow", "text": t})  # noqa: E731
    party = start
    start, end = start - before, start + minutes + after
    if start < OPEN or end > CLOSE:
        red(f"{'Бронь с доп. временем' if before or after else 'Праздник'} {hm(start)}–{hm(end)} выходит за часы работы 10:00–22:00")

    soft = [b for b in bookings if b.soft]
    for b in soft:                       # срок брони без предоплаты вышел — можно занять, но надо согласовать
        if b.room == room and start < b.end + ROOM_GAP and b.start < end + ROOM_GAP:
            yellow(f"{room}: {hm(b.start)}–{hm(b.end)} держат без предоплаты, сутки прошли — время можно отдать, предупредите менеджера")
    bookings = [b for b in bookings if not b.soft]
    same = [b for b in bookings if b.room == room]
    for b in same:
        if start < b.end and b.start < end:
            red(f"{room} занята: праздник {hm(b.start)}–{hm(b.end)}")
        elif 0 <= start - b.end < ROOM_GAP:
            gap = start - b.end
            (yellow if gap >= MIN_GAP else red)(f"Перерыв после праздника {hm(b.start)}–{hm(b.end)} всего {gap} мин вместо часа"
                                                + (". Требуется согласование с Татьяной" if gap >= MIN_GAP else ", минимум 30 минут"))
        elif 0 <= b.start - end < ROOM_GAP:
            gap = b.start - end
            (yellow if gap >= MIN_GAP else red)(f"Перерыв до праздника в {hm(b.start)} всего {gap} мин вместо часа"
                                                + (". Требуется согласование с Татьяной" if gap >= MIN_GAP else ", минимум 30 минут"))
    for b in bookings:
        if b.room != room and abs(b.party - party) < STAGGER:
            # не запрет, а предупреждение с кнопкой «Ок»: бронировать можно (Андрей, 03.12.2026)
            yellow(f"Не соблюдена разница 30 минут между началом праздников в разных комнатах: "
                   f"{room} в {hm(party)} и {b.room} в {hm(b.party)}")

    if is_weekend(day):
        chains = room_chains(bookings)
        off = _offset(party)
        mine = chains.get(room)
        # комнаты этой же брони (одна компания, один старт) сетку друг другу не занимают
        used = {o: r for r, o in chains.items() if r != room and r not in own_rooms}
        if off is None:
            yellow(f"Бронь {room}, {day.strftime('%d.%m')}, {hm(party)} — вне сетки выходного дня. В выходные и праздничные дни "
                   f"праздники начинаются в 10:00, 10:30 или 11:00 и дальше через 4 часа, иначе в комнате не поместятся 3 праздника")
        elif mine is not None and off != mine and not any("Перерыв" in w["text"] or "занята" in w["text"] for w in warn):
            # про короткий перерыв или занятую комнату уже сказано выше — второй раз не пугаем
            t = " / ".join(hm(OPEN + mine + CHAIN_STEP * k) for k in range(3))
            yellow(f"Выходной: {room} в этот день идёт по времени {t}, а {hm(party)} в него не попадает — "
                   f"третий праздник в комнате может не поместиться")
        elif mine is None and off in used:
            t = " / ".join(hm(OPEN + off + CHAIN_STEP * k) for k in range(3))
            yellow(f"Выходной: {used[off]} уже занимает время {t}. Если {room} тоже начнёт в {hm(party)}, "
                   f"следующие праздники в этих комнатах будут стартовать одновременно. Удобнее {' или '.join(hm(OPEN + o) for o in CHAIN_OFFSETS if o not in used.keys() and o != off) or 'другое время'}")
    return warn


def check_rooms(bookings: list[Booking], day: date, rooms: list[str], start: int, minutes: int | dict = PARTY,
                before: int = 0, after: int = 0) -> list[dict]:
    """То же для брони на несколько комнат: свои комнаты друг другу не мешают (одна компания, один старт).
    minutes — общая длительность или по комнатам {"Монако": 360, "Сингапур": 180}."""
    out = []
    for r in rooms:
        m = minutes.get(r, PARTY) if isinstance(minutes, dict) else minutes
        for w in check(bookings, day, r, start, m, tuple(rooms), before, after):
            if w not in out:
                out.append(w)
    return out


SLOT_TIMES = range(OPEN, CLOSE - PARTY + 1, 30)


def slots(bookings: list[Booking], day: date, room: str, minutes: int = PARTY) -> list[dict]:
    """Все старты с шагом 30 мин для комнаты: уровень предупреждения, входит ли время в сетку выходного (grid)
    и показывать ли его подсказкой «+ 14:30» в журнале (hint — в любой день)."""
    weekend = is_weekend(day)
    out = []
    for t in range(OPEN, CLOSE - minutes + 1, 30):
        w = check(bookings, day, room, t, minutes)
        level = "red" if any(x["level"] == "red" for x in w) else ("yellow" if w else None)
        fits = _offset(t) is not None and level is None
        # grid — сетка выходного (правила и подсказки в карточке); hint — те же времена подсказкой в журнале каждый день
        out.append({"time": hm(t), "level": level, "grid": weekend and fits, "hint": fits})
    return out


def short_gap(s: Session, lead: Lead) -> int | None:
    """Самый короткий перерыв (мин) между бронью заявки и соседними праздниками в тех же комнатах,
    если он меньше часа; иначе None."""
    start = parse_hm(lead.booking_time)
    if not lead.booking_date or start is None:
        return None
    others, gaps = day_bookings(s, lead.booking_date, lead.id), []
    b4, aft = lead.extra_before or 0, lead.extra_after or 0
    for room, h in room_hours(lead).items():
        end = start + h * 60 + aft
        start0 = start - b4
        for b in others:
            if b.room == room and not b.soft:
                gaps += [g for g in (start0 - b.end, b.start - end) if 0 <= g < ROOM_GAP]
    return min(gaps) if gaps else None
