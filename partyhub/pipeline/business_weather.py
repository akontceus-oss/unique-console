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


# Вес шкал в итоговой «погоде» (Андрей 13.12.2026), сумма 100. Брони вперёд и праздники месяца — главное;
# заявки в работе и конверсия — что будет дальше; позиции важны, но медленные; Директ скачет от пары заявок.
WEIGHTS = {"bookings_ahead": 30, "parties_month": 20, "in_work": 15, "conversion": 15, "seo": 8, "cpb": 7, "cpl": 5}

# статусы панели «целевая заявка в работе»: с клиентом говорили, решения ещё нет
IN_WORK_RAW = {"обсуждаем", "информация отправлена", "думает", "назначена экскурсия", "экскурсия"}


def qualified_in_work(session: Session, today: date) -> int:
    """Целевые заявки, которые сейчас в работе (обсуждаем, информация отправлена, думает, экскурсия) за 60 дней."""
    since = today - timedelta(days=60)
    rows = session.execute(select(Lead.status_raw).where(Lead.first_touch_at >= since, Lead.status_raw.is_not(None))).all()
    return sum(1 for (raw,) in rows if (raw or "").strip().lower() in IN_WORK_RAW)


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

    # Андрей 13.12.2026: нормы — по сезону из истории праздников (каникулы, Новый год, лето учитываются),
    # у каждой шкалы свой вес: главное — брони вперёд и праздники месяца, Директ скачет — вес меньше.
    from .seasonality import Season

    season = Season(session, today)
    unit = "Заезды" if get_settings().business_kind == "hotel" else "Праздники"
    # 1. брони на 30 дней вперёд против того, сколько обычно уже записано к этому дню в этот сезон
    end30 = today + timedelta(days=29)
    ahead = _booked_count(session, today, end30)
    held = _booked_count(session, today - timedelta(days=30), today - timedelta(days=1))
    expected = season.expected_on_books(today, end30)
    full30 = season.norm_sum(today, end30)
    add("bookings_ahead", "Брони на 30 дней", ahead,
        (f"обычно к этому дню {expected:.0f}, за 30 дней пройдёт ~{full30:.0f}").replace(".", ",") if expected else "не с чем сравнить",
        _score(ahead / expected) if expected else None)
    daily_norm = full30 / 30 if full30 else held / 30
    share = season.share
    # 2. праздники текущего месяца: прошедшие и записанные против сезонной нормы на сегодня
    import calendar

    m1 = today.replace(day=1)
    m2 = today.replace(day=calendar.monthrange(today.year, today.month)[1])
    parties = _booked_count(session, m1, m2)
    exp_m = season.expected_on_books(m1, m2)
    add("parties_month", f"{unit} в {MONTHS_IN[today.month - 1]}", parties,
        (f"обычно к этому дню {exp_m:.0f}, за месяц ~{season.norm_sum(m1, m2):.0f}").replace(".", ",") if exp_m else "не с чем сравнить",
        _score(parties / exp_m) if exp_m else None)
    # 3. целевые заявки в работе: хватит ли их, чтобы добрать брони на 2 недели вперёд
    target_conv = float(econ.get("target_conversion") or 0.3)
    in_work = qualified_in_work(session, today)
    end14 = today + timedelta(days=13)
    need14 = max(0.0, season.norm_sum(today, end14) - _booked_count(session, today, end14))
    add("in_work", "Целевые в работе", in_work,
        (f"чтобы добрать ~{need14:.0f} на 2 недели, нужно ~{need14 / target_conv:.0f}") if need14 else "на 2 недели уже записано по норме",
        _score(in_work * target_conv / need14) if need14 else (100 if in_work else None))
    # 4. конверсия — как в «Сводке» панели
    qual, qual_booked = qualified_conversion(session, *(period or (today - timedelta(days=30), today - timedelta(days=1))))
    conv = qual_booked / qual if qual else None
    add("conversion", "Заявка → бронь", conv, f"{qual_booked} из {qual} целевых, цель {target_conv * 100:.0f}%",
        _score(conv / target_conv) if conv is not None else None)
    # 5. позиции (оба сайта вместе)
    cur = sum(r.get("top10") or 0 for r in regions)
    prev = sum(r.get("prev_top10") or 0 for r in regions if r.get("prev_top10") is not None)
    has_prev = any(r.get("prev_top10") is not None for r in regions)
    add("seo", "Позиции в поиске", (cur - prev) if has_prev else None,
        f"в топ-10: {cur}" + (f", было {prev}" if has_prev else ""), _score(cur / prev) if has_prev and prev else None)
    # 6–7. Директ — скачет от пары заявок, поэтому вес меньше
    cpl, cpb = totals.get("cpl"), totals.get("cpb")
    cur = get_settings().currency_symbol or "₽"
    add("cpb", "Цена брони Директ", cpb, f"цель {econ['target_cpb']:,.0f} {cur}".replace(",", " "),
        _score(econ["target_cpb"] / cpb) if cpb else None, True)
    add("cpl", "Цена заявки Директ", cpl, f"цель {econ['target_cpl']:,.0f} {cur}".replace(",", " "),
        _score(econ["target_cpl"] / cpl) if cpl else None, True)
    for g in gauges:
        g["weight"] = WEIGHTS.get(g["key"], 0)
    # шкалы выключенных блоков не показываем и не считаем в итог (Андрей 13.12.2026)
    st = get_settings()
    hide = ({"cpl", "cpb"} if not st.module_on("direct") else set()) | \
           ({"seo"} if not st.module_on("topvisor") else set())
    gauges[:] = [g for g in gauges if g["key"] not in hide]

    scored = [(g["score"], g["weight"]) for g in gauges if g["score"] is not None and g["weight"]]
    wsum = sum(w for _, w in scored)
    score = int(round(sum(sc * w for sc, w in scored) / wsum)) if wsum else None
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
        norm_w = season.expected_on_books(a, b)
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
