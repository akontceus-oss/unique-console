"""«Погода в бизнесе»: одна оценка 0–100 из нескольких шкал и прогноз броней на 30 дней вперёд.

Каждая шкала — от 0 (плохо) до 100 (отлично), 50 — норма. Итог — среднее шкал, у которых есть данные.
Солнце — от 75, переменная облачность — 55–74, облачно — 35–54, дождь — ниже 35.

Шкалы:
1. Брони на ближайшие 30 дней (по дате праздника) против нормы: сколько броней на эти дни обычно уже есть
   к сегодняшнему дню. Норма — праздники за прошлые 30 дней, умноженные на долю броней, которые делают
   не позже чем за столько-то дней до праздника (по истории за 90 дней). Без этой поправки дальние недели
   всегда выглядели бы пустыми: на них просто ещё не успели записаться.
2. Заявки за 7 дней против средней недели за 4 недели до этого.
3. Конверсия «заявка → бронь» за выбранный период против цели (economics.target_conversion) — как в «Сводке»
   панели: брони из целевых заявок периода, делённые на целевые заявки (без новых, «ждём ответа», «перестал
   отвечать», «не дозвонились», «просто покататься» и нецелевых).
4. Позиции: заявок на первой странице поиска (топ-10) против прошлой проверки Топвизора.
5–6. Цена заявки и цена брони из Директа против целей — только когда есть расход Директа.
"""
from __future__ import annotations

from datetime import date, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..config import get_settings, load_rules
from ..models import Lead

KINDS = [(75, "sun", "Солнечно"), (55, "part", "Переменная облачность"), (35, "cloud", "Облачно"), (0, "rain", "Дождь")]


def _score(ratio: float | None) -> int | None:
    """Отношение к норме → 0–100: 1 — 50 (норма), 1,5 и больше — 100, 0,5 и меньше — 0."""
    if ratio is None:
        return None
    return int(round(max(0.0, min(100.0, 50 + (ratio - 1) * 100))))


def _booked_count(session: Session, d1: date, d2: date) -> int:
    """Праздники с d1 по d2. С начала журнала записи панели — как в журнале (Андрей 12.12.2026), раньше — по заявкам."""
    from .bookings_by_day import panel_slots

    booked = list(load_rules()["leads"]["booked_statuses"])
    slots = panel_slots(session)
    panel_from = min((p for p, _ in slots), default=None)
    n = 0
    if panel_from is None or d1 < panel_from:
        end = d2 if panel_from is None else min(d2, panel_from - timedelta(days=1))
        n += int(session.scalar(select(func.count()).select_from(Lead)
                                .where(Lead.status.in_(booked), Lead.party_date.between(d1, end))) or 0)
    if panel_from is not None and d2 >= panel_from:
        n += sum(1 for p, _ in slots if max(d1, panel_from) <= p <= d2)
    return n


def _leads_count(session: Session, d1: date, d2: date) -> int:
    return int(session.scalar(select(func.count()).select_from(Lead)
                              .where(Lead.first_touch_at >= d1, Lead.first_touch_at < d2 + timedelta(days=1),
                                     Lead.status != "spam")) or 0)


MIN_LEAD_SAMPLES = 20  # меньше прошедших броней с датой — без поправки на срок записи


def _lead_times(session: Session, today: date) -> list[int]:
    """За сколько дней до праздника записывались: по броням с праздником за прошлые 90 дней."""
    booked = list(load_rules()["leads"]["booked_statuses"])
    rows = session.execute(select(Lead.first_touch_at, Lead.party_date).where(
        Lead.status.in_(booked), Lead.party_date.between(today - timedelta(days=90), today - timedelta(days=1)))).all()
    out = []
    for created, party in rows:
        if created is None or party is None:
            continue
        d = (party - created.date()).days
        if d >= 0:
            out.append(d)
    return out


def _on_books_share(lead_times: list[int]):
    """Функция: доля броней, которые к сегодняшнему дню уже есть у праздника через k дней."""
    if len(lead_times) < MIN_LEAD_SAMPLES:
        return lambda k: 1.0
    n = len(lead_times)
    return lambda k: max(0.05, sum(1 for t in lead_times if t >= k) / n)


def kind_of(score: int | None) -> tuple[str, str]:
    if score is None:
        return "cloud", "Мало данных"
    for floor, kind, name in KINDS:
        if score >= floor:
            return kind, name
    return "rain", "Дождь"


def qualified_conversion(session: Session, d1: date, d2: date) -> tuple[int, int]:
    """(целевых заявок, из них брони) среди пришедших в d1…d2 — как «Конверсия» в «Сводке» панели.
    Заявки не из панели целевые, если это не спам и не новая."""
    from sqlalchemy import and_, case, or_

    booked = list(load_rules()["leads"]["booked_statuses"])
    is_q = or_(Lead.qualified.is_(True), and_(Lead.qualified.is_(None), Lead.status.notin_(("new", "spam"))))
    row = session.execute(select(func.sum(case((is_q, 1), else_=0)), func.sum(case((and_(is_q, Lead.status.in_(booked)), 1), else_=0)))
                          .where(Lead.first_touch_at >= d1, Lead.first_touch_at < d2 + timedelta(days=1))).one()
    return int(row[0] or 0), int(row[1] or 0)


MONTHS_IN = ["январе", "феврале", "марте", "апреле", "мае", "июне", "июле", "августе", "сентябре", "октябре", "ноябре", "декабре"]
MONTHS_RU = ["январь", "февраль", "март", "апрель", "май", "июнь", "июль", "август", "сентябрь", "октябрь", "ноябрь", "декабрь"]


def _month_gauge(session: Session, today: date) -> tuple:
    """Заявки с 1-го числа по вчера против того же отрезка (1-е … то же число) трёх прошлых месяцев."""
    import calendar

    last = today - timedelta(days=1)
    label = f"Заявки за {MONTHS_RU[today.month - 1]}"
    if today.day == 1:
        return label, None, "месяц только начался", None
    n = _leads_count(session, today.replace(day=1), last)
    past = []
    y, m = today.year, today.month
    for _ in range(3):
        y, m = (y, m - 1) if m > 1 else (y - 1, 12)
        end = date(y, m, min(last.day, calendar.monthrange(y, m)[1]))
        past.append(_leads_count(session, date(y, m, 1), end))
    norm = sum(past) / len(past)
    note = f"обычно к {last.day}-му — {norm:.0f}".replace(".", ",") if norm else "не с чем сравнить"
    return label, n, note, _score(n / norm) if norm else None


def business_weather(session: Session, today: date, totals: dict, regions: list[dict],
                     period: tuple[date, date] | None = None) -> dict:
    """today — первый день прогноза; totals — итоги сводки за 30 дней; regions — регионы Топвизора."""
    rules = load_rules()
    econ = rules["economics"]
    gauges = []

    def add(key, label, value, note, score, lower_better=False):
        gauges.append({"key": key, "label": label, "value": value, "note": note, "score": score, "lower_better": lower_better})

    # 1. брони вперёд против нормы с поправкой на срок записи
    ahead = _booked_count(session, today, today + timedelta(days=29))
    held = _booked_count(session, today - timedelta(days=30), today - timedelta(days=1))
    share = _on_books_share(_lead_times(session, today))
    daily_norm = held / 30
    expected = sum(daily_norm * share(k) for k in range(30))
    add("bookings_ahead", "Брони на 30 дней", ahead,
        f"обычно к этому дню {expected:.0f}".replace(".", ",") if expected else "не с чем сравнить",
        _score(ahead / expected) if expected else None)
    # праздники в текущем месяце (Андрей 11.12.2026): прошедшие и записанные вперёд, против нормы
    # с поправкой на срок записи — к сегодня у будущих дней обычно забронирована только часть
    import calendar

    m1 = today.replace(day=1)
    m2 = today.replace(day=calendar.monthrange(today.year, today.month)[1])
    parties = _booked_count(session, m1, m2)
    exp_m = sum(daily_norm * (1.0 if d < today else share((d - today).days))
                for d in (m1 + timedelta(days=i) for i in range((m2 - m1).days + 1)))
    add("parties_month", f"{'Заезды' if get_settings().business_kind == 'hotel' else 'Праздники'} в {MONTHS_IN[today.month - 1]}", parties,
        f"обычно к этому дню {exp_m:.0f}".replace(".", ",") if exp_m else "не с чем сравнить",
        _score(parties / exp_m) if exp_m else None)
    # 2. заявки за текущий месяц (Андрей 11.12.2026) — по вчерашний день против тех же дней трёх прошлых месяцев
    add("leads_month", *_month_gauge(session, today))
    # «Заявки за неделю» убрана (Андрей 12.12.2026: бесполезная)
    # 3. конверсия — как в «Сводке» панели
    target_conv = float(econ.get("target_conversion") or 0.3)
    qual, qual_booked = qualified_conversion(session, *(period or (today - timedelta(days=30), today - timedelta(days=1))))
    conv = qual_booked / qual if qual else None
    add("conversion", "Заявка → бронь", conv, f"{qual_booked} из {qual} целевых, цель {target_conv * 100:.0f}%",
        _score(conv / target_conv) if conv is not None else None)
    # 4. позиции
    cur = sum(r.get("top10") or 0 for r in regions)
    prev = sum(r.get("prev_top10") or 0 for r in regions if r.get("prev_top10") is not None)
    has_prev = any(r.get("prev_top10") is not None for r in regions)
    add("seo", "Позиции в поиске", (cur - prev) if has_prev else None,
        f"в топ-10: {cur}" + (f", было {prev}" if has_prev else ""), _score(cur / prev) if has_prev and prev else None)
    # 5–6. Директ
    cpl, cpb = totals.get("cpl"), totals.get("cpb")
    cur = get_settings().currency_symbol or "₽"
    add("cpl", "Цена заявки Директ", cpl, f"цель {econ['target_cpl']:,.0f} {cur}".replace(",", " "),
        _score(econ["target_cpl"] / cpl) if cpl else None, True)
    add("cpb", "Цена брони Директ", cpb, f"цель {econ['target_cpb']:,.0f} {cur}".replace(",", " "),
        _score(econ["target_cpb"] / cpb) if cpb else None, True)
    # шкалы выключенных блоков не показываем и не считаем в итог (Андрей 13.12.2026)
    st = get_settings()
    hide = ({"cpl", "cpb"} if not st.module_on("direct") else set()) | \
           ({"seo"} if not st.module_on("topvisor") else set())
    gauges[:] = [g for g in gauges if g["key"] not in hide]

    scored = [g["score"] for g in gauges if g["score"] is not None]
    score = int(round(sum(scored) / len(scored))) if scored else None
    kind, name = kind_of(score)

    # прогноз броней по неделям и по дням недели
    booked = list(rules["leads"]["booked_statuses"])
    rows = session.execute(select(Lead.party_date, func.count()).where(
        Lead.status.in_(booked), Lead.party_date.between(today, today + timedelta(days=29))).group_by(Lead.party_date)).all()
    per_day = {d: int(n) for d, n in rows}
    weeks = []
    for i in range(0, 30, 7):
        a, b = today + timedelta(days=i), today + timedelta(days=min(i + 6, 29))
        n = sum(v for d, v in per_day.items() if a <= d <= b)
        days = (b - a).days + 1
        norm_w = sum(daily_norm * share(k) for k in range(i, i + days))
        # меньше трёх ожидаемых броней — слишком мало, чтобы судить о погоде недели
        wk_kind = kind_of(_score(n / norm_w))[0] if norm_w >= 3 else "na"
        weeks.append({"from": a.isoformat(), "to": b.isoformat(), "days": days, "bookings": n,
                      "expected": round(norm_w, 1), "kind": wk_kind})
    weekdays = [0] * 7
    for d, v in per_day.items():
        weekdays[d.weekday()] += v
    names = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
    return {
        "summary": {"score": score, "kind": kind, "name": name, "bookings_ahead": ahead, "bookings_held": held,
                    "bookings_expected": round(expected, 1),
                    "from": today.isoformat(), "to": (today + timedelta(days=29)).isoformat()},
        "gauges": gauges,
        "weeks": weeks,
        "weekdays": [{"day": names[i], "bookings": weekdays[i]} for i in range(7)],
    }
