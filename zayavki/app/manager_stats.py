"""Итоги банкетных менеджеров за месяц: конверсия, скорость обработки, качество карточки, отзывы.

Заявки берутся по дате поступления (created_at) и относятся к менеджеру, который ведёт их сейчас.
"""
from datetime import date, datetime, timedelta
from statistics import median

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from .flags import work_minutes
from .models import (
    BOOKED_STATUS, CLOSED_STATUSES, DELETED_STATUS, PROCESSED_FIELDS, QUALITY_BOOKING_FIELDS, QUALITY_FIELDS,
    MANAGER_ROLES, UNQUALIFIED_STATUSES, Lead, LeadEvent, User, only_mini,
)

FIELD_NAMES = {
    "name": "имя", "phone": "телефон", "status": "статус", "source_id": "канал", "child_age": "возраст",
    "holiday_date": "дата праздника", "kids": "участников", "adults": "сопровождающих", "package": "пакет",
    "manager_comment": "комментарий", "booking_date": "дата брони", "booking_room": "комната",
    "booking_time": "время", "booking_show": "шоу",
}



def source_label(lead: Lead) -> str:
    """Название канала для сводки: без группы («Реклама · Интернет» → «Интернет»); «Сайт» — какой именно сайт
    (Андрей, 06.12.2026)."""
    from .models import SITE_LABELS
    if not lead.source:
        return "канал не указан"
    name = lead.source.name
    if "сайт" in name.lower() and lead.channel in SITE_LABELS and lead.channel != "manual":
        return SITE_LABELS[lead.channel]
    return name

def _filled(field: str, value) -> bool:
    if field == "status":
        return bool(value) and value != "новая"
    return value not in (None, "", [])


def processed_at(lead: Lead, events: list[LeadEvent]) -> datetime | None:
    """Когда заявка стала обработанной: заполнены имя, телефон, статус, канал и возраст.
    Время каждого поля — первое заполнение (по истории); итог — самое позднее из них."""
    if not all(_filled(f, getattr(lead, f)) for f in PROCESSED_FIELDS):
        return None
    moments = []
    for f in PROCESSED_FIELDS:
        evs = [e for e in events if e.field == f]
        if not evs or _filled(f, evs[0].old):          # было заполнено при создании
            moments.append(lead.created_at)
            continue
        first = next((e.at for e in evs if _filled(f, e.new)), None)
        moments.append(first or lead.created_at)
    return max(moments)


def quality(lead: Lead) -> tuple[int, int, list[str]]:
    fields = QUALITY_FIELDS + (QUALITY_BOOKING_FIELDS if lead.status == BOOKED_STATUS else ())
    if only_mini(lead.package):
        fields = tuple(f for f in fields if f != "booking_show")   # в «Мини» шоу не входит — не требуем
    missing = [f for f in fields if not _filled(f, getattr(lead, f))]
    return len(fields) - len(missing), len(fields), missing


def month_stats(s: Session, month: date, today: date) -> dict:
    end = date(month.year + (month.month == 12), month.month % 12 + 1, 1)
    return period_stats(s, month.replace(day=1), end, today)


def period_stats(s: Session, d_from: date, d_to: date, today: date) -> dict:
    """Сводка за период [d_from, d_to) — месяц, сегодня или любые даты из календаря (Андрей, 07.12.2026)."""
    start, end = datetime.combine(d_from, datetime.min.time()), datetime.combine(d_to, datetime.min.time())
    leads = [l for l in s.scalars(select(Lead).where(Lead.created_at >= start, Lead.created_at < end, Lead.status != DELETED_STATUS))
             if not l.free]                       # бесплатные брони (свои, бартер) в статистике не считаются
    events: dict[int, list[LeadEvent]] = {}
    if leads:
        for e in s.scalars(select(LeadEvent).where(LeadEvent.lead_id.in_([l.id for l in leads])).order_by(LeadEvent.at, LeadEvent.id)):
            events.setdefault(e.lead_id, []).append(e)

    def block(items: list[Lead]) -> dict:
        qual = [l for l in items if l.status not in UNQUALIFIED_STATUSES]
        booked = [l for l in items if l.status == BOOKED_STATUS]
        waits = []
        for l in items:
            p = processed_at(l, events.get(l.id, []))
            if p:
                waits.append(work_minutes(l.created_at, p))      # только рабочее время 10:00–22:00: ночь не в счёт
        got = need = 0
        miss: dict[str, int] = {}
        for l in qual:
            g, n, m = quality(l)
            got, need = got + g, need + n
            for f in m:
                miss[f] = miss.get(f, 0) + 1
        past = [l for l in booked if l.booking_date and l.booking_date < today]
        reviewed = [l for l in past if (l.review or "").strip()]
        pct = lambda a, b: round(a / b * 100) if b else None  # noqa: E731
        return {
            "leads": len(items), "qualified": len(qual), "booked": len(booked),
            "conversion": pct(len(booked), len(qual)),
            "processed": len(waits), "processed_share": pct(len(waits), len(items)),
            "speed_median_min": round(median(waits)) if waits else None,
            "fast_share": pct(sum(1 for w in waits if w <= 60), len(waits)),
            "quality": pct(got, need),
            "often_missing": [FIELD_NAMES.get(f, f) for f, _ in sorted(miss.items(), key=lambda kv: -kv[1])[:3]],
            "holidays_past": len(past), "reviews": len(reviewed), "review_share": pct(len(reviewed), len(past)),
            "prepaid_sum": sum(l.prepaid_amount or 0 for l in booked),
        }

    # Брони считаем двумя способами:
    #  sold   — оформлены в этом месяце (предоплата внесена в месяце), на праздник в любом месяце;
    #  party  — праздники, которые пройдут в этом месяце (дата брони в месяце), когда бы их ни оформили;
    #  hold   — праздники этого месяца без предоплаты (время держат, но бронь не оплачена).
    d0, d1 = start.date(), end.date()
    paid = [l for l in s.scalars(select(Lead).where(Lead.status == BOOKED_STATUS)) if not l.free]
    kept = [l for l in s.scalars(select(Lead).where(Lead.cancel_kind == "keep")) if not l.free]   # отменили, предоплата у нас — бронь в зачёт
    sold = [l for l in paid if l.prepaid_at and d0 <= l.prepaid_at < d1] + \
           [l for l in paid if not l.prepaid_at and start <= l.created_at < end] + \
           [l for l in kept if l.cancelled_at and start <= l.cancelled_at < end]     # отмена без возврата — бронь периода отмены
    party = [l for l in paid if l.booking_date and d0 <= l.booking_date < d1]
    hold = s.scalars(select(Lead).where(Lead.booking_date >= d0, Lead.booking_date < d1, Lead.status.not_in(CLOSED_STATUSES),
                                        Lead.status != BOOKED_STATUS, Lead.booking_room != "")).all()
    hold = [l for l in hold if not l.free]

    def money(items: list[Lead]) -> dict:
        return {"sold": len(items), "sold_sum": sum(l.prepaid_amount or 0 for l in items),
                "sold_old": sum(1 for l in items if l.created_at < start)}   # оплатили сейчас, а заявка пришла раньше периода

    def per(items: list[Lead]) -> dict[int | None, list[Lead]]:
        out: dict[int | None, list[Lead]] = {}
        for l in items:
            out.setdefault(l.manager_id, []).append(l)
        return out

    by_id, sold_by, party_by, hold_by = per(leads), per(sold), per(party), per(hold)

    def row(mid) -> dict:
        mine = sold_by.get(mid, [])
        # Андрей 24.12.2026: у сотрудника — пакеты, а не брони, тем же счётом, что в зарплате: бронь на две комнаты —
        # 2 пакета; бронь без выбранного пакета и отмена без возврата — по одному, отдельными строками
        live, kept_n = [l for l in mine if l.cancel_kind != "keep"], sum(1 for l in mine if l.cancel_kind == "keep")
        per_lead = [sum(pkg_counts([l]).values()) for l in live]
        return {**block(by_id.get(mid, [])), **money(mine), "packages": pkg_counts(live),
                "units": sum(max(1, n) for n in per_lead) + kept_n, "no_package": per_lead.count(0), "cancel_keep": kept_n,
                "party": len(party_by.get(mid, [])), "hold": len(hold_by.get(mid, []))}

    managers = s.scalars(select(User).where(User.role.in_(MANAGER_ROLES)).order_by(User.name)).all()
    active_ids = set(by_id) | set(sold_by) | set(party_by) | set(hold_by)
    rows = [{"id": m.id, "name": m.name, "color": m.color, "active": m.active, **row(m.id)}
            for m in managers if m.active or m.id in active_ids]
    if None in active_ids:
        rows.append({"id": None, "name": "без менеджера", "color": "#86868b", "active": True, **row(None)})
    total = {**block(leads), **money(sold), "packages": pkg_counts(sold), "party": len(party),
             "party_packages": sum(max(1, sum(pkg_counts([l]).values())) for l in party), "hold": len(hold)}
    # Бронь засчитывается менеджеру в месяце оплаты (Андрей, 14.12.2026): заявка в ноябре, оплата в декабре,
    # праздник в январе — бронь декабря. Поэтому «брони» и конверсия у менеджера — по оплатам месяца, а не по тому,
    # чем стали заявки месяца: оплаченные в месяце брони ÷ квалифицированные заявки месяца.
    for d in rows + [total]:
        d["booked"] = d["sold"]
        d["conversion"] = round(d["sold"] / d["qualified"] * 100) if d["qualified"] else None
    # источники и причины отказа — по заявкам, поступившим в месяце (бывшая вкладка «Сводка»)
    src: dict[str, list[Lead]] = {}
    for l in leads:
        src.setdefault(source_label(l), []).append(l)
    sources = [{"name": k, "leads": len(v), "booked": sum(1 for l in v if l.status == BOOKED_STATUS),
                "source_id": v[0].source_id if v[0].source_id is not None else -1}
               for k, v in sorted(src.items(), key=lambda kv: -len(kv[1]))]
    reasons: dict[str, int] = {}
    for l in leads:
        if l.status in ("отказ", "нецелевой лид"):
            k = (l.refusal_reason or "не указана") if l.status == "отказ" else "нецелевой: " + (l.refusal_reason or "не указана")
            reasons[k] = reasons.get(k, 0) + 1
    return {"month": start.date().isoformat(), "from": d_from.isoformat(), "to": (d_to - timedelta(days=1)).isoformat(),
            "total": total, "managers": rows,
            "sources": sources, "refusals": sorted(reasons.items(), key=lambda kv: -kv[1]),
            "rules": {"unqualified": sorted(UNQUALIFIED_STATUSES - {DELETED_STATUS}),
                      "processed": [FIELD_NAMES[f] for f in PROCESSED_FIELDS],
                      "quality": [FIELD_NAMES[f] for f in QUALITY_FIELDS],
                      "quality_booking": [FIELD_NAMES[f] for f in QUALITY_BOOKING_FIELDS]}}


def prev_month(d: date) -> date:
    return (d.replace(day=1) - timedelta(days=1)).replace(day=1)


def pkg_counts(leads: list[Lead]) -> dict[str, int]:
    """Сколько каких пакетов в бронях. Пакет каждой комнаты (booking_room_packages) — главный источник: бронь
    на Монако и Барселону по «Медиуму» — 2 Медиума (12.12.2026: раньше считалась как один). Нет пакетов по
    комнатам — по полю «Пакет»: «Медиум + Премиум» — по одному каждого, «Мини ×2» — два Мини."""
    from .models import PACKAGES
    out = {p: 0 for p in reversed(PACKAGES)}            # Премиум, Медиум, Стандарт, Мини
    from .booking import room_packages

    for l in leads:
        # только комнаты, которые сейчас в брони (Андрей 19.12.2026: комнату сменили — пакет старой комнаты
        # оставался в данных и считался вторым пакетом: 108 праздников давали 112 пакетов вместо 110)
        try:
            per_room = [v for v in room_packages(l).values() if v in out]
        except (ValueError, AttributeError, TypeError):
            per_room = []
        if per_room:
            for v in per_room:
                out[v] += 1
            continue
        for part in (l.package or "").split(" + "):
            name, _, n = part.partition("×")
            name = name.strip()
            if name in out:
                out[name] += int(n.strip()) if n.strip().isdigit() else 1
    return out


# Зарплата банкетного менеджера (Андрей, 09.12.2026): выход на смену — 1 000 ₽; оформленные брони по дню оформления:
# первые 2 брони дня — по 500 ₽, с 3-й брони дня — по 3 000 ₽. Бронь считается по пакетам: «Премиум + Медиум»
# (две комнаты) — 2 брони, три комнаты — 3; без пакета — 1.
# Андрей 18.12.2026: по 500 ₽ — первые 2 брони на каждую смену месяца (3 смены — 6 броней), остальные — по 3000 ₽
SALARY = {"shift": 1000, "cheap": 500, "cheap_per_day": 2, "rich": 3000,
          # Андрей 20.12.2026: брони сверх плана — по пакету, начиная с самых дорогих (Премиум → Медиум → Стандарт → Мини);
          # бронь без пакета сверх плана не оплачивается — в карточке красным «N без пакета» (выбрать пакет в журнале)
          "over": {"Премиум": 3000, "Медиум": 2500, "Стандарт": 2000, "Мини": 500}}
OVER_ORDER = ["Премиум", "Медиум", "Стандарт", "Мини"]


KEPT = "отмена без возврата"       # праздник отменили, предоплата осталась у нас — 500 ₽, в очереди после Мини


def over_pay(packages: dict, no_package: int, over: int, kept: int = 0) -> list[dict]:
    """Сверхплановые брони — по пакетам от дорогих к дешёвым: [{package, count, rate, sum}]."""
    rows, left = [], over
    for name in OVER_ORDER + [KEPT, "без пакета"]:
        have = no_package if name == "без пакета" else kept if name == KEPT else packages.get(name, 0)
        n = min(left, have)
        if n:
            rate = 0 if name == "без пакета" else SALARY["cheap"] if name == KEPT else SALARY["over"][name]
            rows.append({"package": name, "count": n, "rate": rate, "sum": n * rate})
            left -= n
    return rows


def _pay_day(l) -> date:
    return l.prepaid_at or l.created_at.date()


def _bookings_pay(n_sh: int, booked: list, kept_n: int):
    """Оплата броней: план (2 × смены) по 500 ₽, сверх плана — по пакетам от дорогих; kept_n — отмены без возврата."""
    units = sum(max(1, sum(pkg_counts([l]).values())) for l in booked) + kept_n     # бронь = пакет
    cheap = min(units, SALARY["cheap_per_day"] * n_sh)
    rich = units - cheap
    packs = pkg_counts(booked)
    no_pkg = sum(1 for l in booked if not sum(pkg_counts([l]).values()))
    return cheap, rich, over_pay(packs, no_pkg, rich, kept_n), packs, no_pkg


def _as_booked(s: Session, l: Lead):
    """Отменённая бронь, какой она была до отмены (комната и пакет — из записи об отмене)."""
    import json
    from types import SimpleNamespace
    ev = s.scalars(select(LeadEvent).where(LeadEvent.lead_id == l.id, LeadEvent.field == "booking_cancelled")
                   .order_by(LeadEvent.id.desc())).first()
    try:
        was = json.loads(ev.old) if ev else {}
    except ValueError:
        was = {}
    return SimpleNamespace(booking_room=was.get("booking_room", ""), booking_room_packages=was.get("booking_room_packages", ""),
                           package=l.package, cancel_kind="")


def _corrections(s: Session, mid: int, late: dict, start: datetime, end: datetime) -> list[dict]:
    """Перерасчёт прошлых месяцев (Андрей 20.12.2026): бронь оплатили и засчитали в прошлом месяце, а отменили
    в этом. Считаем тот месяц заново без неё; разницу с выплаченным удерживаем сейчас. Отмена без возврата
    при этом идёт бронью этого периода (500 ₽, в конце очереди) — это считается отдельно, в основном расчёте."""
    from .models import Shift
    out = []
    for o, leads in sorted(late.items()):
        o_end = (o.replace(day=28) + timedelta(days=4)).replace(day=1)
        n_sh = len(s.scalars(select(Shift.id).where(Shift.manager_id == mid, Shift.day >= o, Shift.day < o_end)).all())

        def pay(cutoff: datetime) -> int:      # тот месяц так, как он выглядел бы без отмен, сделанных с cutoff и позже
            booked, kept_n = [], 0
            for l in s.scalars(select(Lead).where(Lead.manager_id == mid, or_(Lead.status == BOOKED_STATUS, Lead.cancel_kind != ""))):
                if l.free:
                    continue
                if l.cancel_kind:
                    if l.cancelled_at and l.cancelled_at >= cutoff and o <= _pay_day(l) < o_end:
                        booked.append(_as_booked(s, l))
                    elif l.cancel_kind == "keep" and l.cancelled_at and l.cancelled_at < cutoff and o <= l.cancelled_at.date() < o_end:
                        kept_n += 1
                elif o <= _pay_day(l) < o_end:
                    booked.append(l)
            cheap, _rich, over, _p, _n = _bookings_pay(n_sh, booked, kept_n)
            return cheap * SALARY["cheap"] + sum(r["sum"] for r in over)

        diff = pay(end) - pay(start)
        out.append({"month": o.isoformat()[:7], "sum": diff,
                    "leads": [{"id": l.id, "no": l.day_no or l.id, "name": l.name, "kind": l.cancel_kind} for l in leads]})
    return out


def salary(s: Session, d_from: date, d_to: date, today: date) -> dict:
    """Расчёт зарплаты за период [d_from, d_to): смены по расписанию, брони по дню оформления, конверсия."""
    from .models import Shift
    stats = period_stats(s, d_from, d_to, today)
    start, end = datetime.combine(d_from, datetime.min.time()), datetime.combine(d_to, datetime.min.time())
    shifts: dict[int, int] = {}
    for mid in s.scalars(select(Shift.manager_id).where(Shift.day >= d_from, Shift.day < d_to)):
        shifts[mid] = shifts.get(mid, 0) + 1
    # оформленные брони — как «Оформлено броней» в сводке: предоплата в периоде (нет даты оплаты — день заявки).
    # Отмена без возврата считается бронью (500 ₽, в конце очереди) в периоде, когда отменили.
    pk: dict[int, list[Lead]] = {}
    kept: dict[int, int] = {}
    cancels: dict[int, dict[str, int]] = {}
    late: dict[tuple[int, date], list[Lead]] = {}        # отмены этого периода по броням, оплаченным в прошлых месяцах
    for l in s.scalars(select(Lead).where(or_(Lead.status == BOOKED_STATUS, Lead.cancel_kind != ""))):
        if l.free or not l.manager_id:
            continue
        day = _pay_day(l)
        if l.cancel_kind:
            if l.cancelled_at and start <= l.cancelled_at < end:
                c = cancels.setdefault(l.manager_id, {"keep": 0, "refund": 0})
                c[l.cancel_kind] = c.get(l.cancel_kind, 0) + 1
                if l.cancel_kind == "keep":
                    kept[l.manager_id] = kept.get(l.manager_id, 0) + 1
                if day.replace(day=1) < d_from.replace(day=1):
                    late.setdefault((l.manager_id, day.replace(day=1)), []).append(l)
            continue
        if d_from <= day < d_to and (l.prepaid_at or start <= l.created_at < end):
            pk.setdefault(l.manager_id, []).append(l)
    by_id = {m["id"]: m for m in stats["managers"]}
    rows = []
    for m in s.scalars(select(User).where(User.role.in_(MANAGER_ROLES)).order_by(User.name)):
        n_sh, mine, kept_n = shifts.get(m.id, 0), pk.get(m.id, []), kept.get(m.id, 0)
        corr = _corrections(s, m.id, {o: v for (mid, o), v in late.items() if mid == m.id}, start, end)
        if not (m.active or n_sh or mine or kept_n or corr):
            continue
        cheap, rich, over, packs, no_pkg = _bookings_pay(n_sh, mine, kept_n)
        st = by_id.get(m.id, {})
        pay_rich, pay_corr = sum(r["sum"] for r in over), sum(c["sum"] for c in corr)
        rows.append({"id": m.id, "name": m.name, "color": m.color, "shifts": n_sh, "sold": cheap + rich,
                     "cancel_keep": cancels.get(m.id, {}).get("keep", 0), "cancel_refund": cancels.get(m.id, {}).get("refund", 0),
                     "packages": packs, "no_package": no_pkg,
                     "cheap": cheap, "rich": rich, "over": over, "conversion": st.get("conversion"), "qualified": st.get("qualified", 0),
                     "booked": st.get("booked", 0), "corrections": corr, "pay_corr": pay_corr,
                     "pay_shifts": n_sh * SALARY["shift"], "pay_cheap": cheap * SALARY["cheap"], "pay_rich": pay_rich,
                     "total": n_sh * SALARY["shift"] + cheap * SALARY["cheap"] + pay_rich + pay_corr})
    return {"from": d_from.isoformat(), "to": (d_to - timedelta(days=1)).isoformat(), "rates": SALARY, "managers": rows,
            "fund": sum(r["total"] for r in rows)}
