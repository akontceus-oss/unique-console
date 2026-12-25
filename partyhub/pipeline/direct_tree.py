"""Цена заявки и брони по кампаниям → группам → объявлениям (Андрей 25.12.2026, вкладка «Директ»).

Расход и клики — из статистики Директа по объявлениям (DirectAdStat). Заявки — заявки Директа, пришедшие
за период; брони — оформленные за период (по дню предоплаты, пакетами — как плитка «Цена пакета из Директа»).
Заявку к группе и объявлению привязывает номер в её метке utm_content: номер объявления, группы или условия
показа (ключа, автотаргетинга). Не нашли — заявка остаётся у кампании в строке «Заявки без группы».
Показываем только работающие кампании; остановленные и заявки без кампании — итогом в direct_tree_note.
"""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import date, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..models import AdStat, DirectAdStat, DirectObject
from . import metrics as M

UNKNOWN = 0  # номер «не определено» на любом уровне


def _tokens(*values) -> list[int]:
    out = []
    for v in values:
        out += [int(t) for t in re.findall(r"\d{6,}", str(v or ""))]
    return out


def _empty() -> dict:
    return {"cost": 0.0, "clicks": 0, "impressions": 0, "leads": 0, "bookings": 0}


def running_campaigns(session: Session) -> set[int] | None:
    """Работающие кампании: State = ON в последнем снимке кабинета. Мастер кампаний API может в списке не отдать —
    такая кампания работает, если тратила в последние 3 дня статистики. Снимков нет — None (не отсеиваем)."""
    from ..direct.common import latest_snapshots

    snaps = latest_snapshots(session)
    if not snaps:
        return None
    on = {cid for cid, d in snaps.items() if d.get("State") == "ON"}
    last = session.scalar(select(func.max(AdStat.date)))
    if last:
        spent = session.execute(select(AdStat.campaign_id).where(AdStat.date > last - timedelta(days=3))
                                .group_by(AdStat.campaign_id).having(func.sum(AdStat.cost) > 0)).scalars()
        on |= {int(c) for c in spent if int(c) not in snaps}
    return on


def _tone(v, good, bad) -> str | None:
    return None if v is None else "good" if v <= good else "bad" if v >= bad else None


def direct_tree(session: Session, d1: date, d2: date) -> list[dict]:
    return direct_tree_sets(session, d1, d2)["direct_tree"]


def direct_tree_sets(session: Session, d1: date, d2: date) -> dict[str, list[dict]]:
    rows, note = _build(session, d1, d2)
    return {"direct_tree": rows, "direct_tree_note": [note] if note else []}


def _build(session: Session, d1: date, d2: date) -> tuple[list[dict], dict]:
    from .news import _cfg

    cfg = _cfg()   # пороги цен — те же, что у новостей «Главного»
    rows = list(session.execute(select(DirectAdStat).where(DirectAdStat.date.between(d1, d2))).scalars())
    # дни, за которые объявлений ещё не собирали, — из статистики групп: иначе расход занижен, а заявки все
    have = {r.date for r in rows}
    rows += [r for r in session.execute(select(AdStat).where(AdStat.date.between(d1, d2))).scalars() if r.date not in have]
    if not rows:
        return [], {}
    camp_name, group_name, group_camp, ad_group = {}, {}, {}, {}
    stat: dict[tuple, dict] = defaultdict(_empty)  # (camp, group, ad) → цифры
    for r in sorted(rows, key=lambda r: r.date):
        camp_name[r.campaign_id] = r.campaign_name or camp_name.get(r.campaign_id) or str(r.campaign_id)
        g = r.ad_group_id or UNKNOWN
        if r.ad_group_id:
            group_name[g] = r.ad_group_name or group_name.get(g) or str(g)
            group_camp[g] = r.campaign_id
        ad = getattr(r, "ad_id", None) or UNKNOWN
        if ad:
            ad_group[ad] = g
        s = stat[(r.campaign_id, g, ad)]
        s["cost"] += float(r.cost or 0)
        s["clicks"] += r.clicks or 0
        s["impressions"] += r.impressions or 0

    objs = session.execute(select(DirectObject)).scalars().all()
    titles = {o.obj_id: o.title for o in objs if o.kind == "ad"}
    crit_group = {o.obj_id: o.ad_group_id for o in objs if o.kind == "criterion" and o.ad_group_id}
    for o in objs:
        if o.kind == "ad" and o.ad_group_id and o.obj_id not in ad_group:
            ad_group[o.obj_id] = o.ad_group_id

    def place(lead) -> tuple[int, int, int]:
        camp = int(lead["campaign_id"]) if lead.get("campaign_id") == lead.get("campaign_id") and lead.get("campaign_id") else None
        for t in _tokens(lead.get("utm_content"), lead.get("utm_term")):
            if t in ad_group:
                g = ad_group[t]
                return group_camp.get(g, camp or UNKNOWN), g, t
            if t in group_camp:
                return group_camp[t], t, UNKNOWN
            if t in crit_group:
                g = crit_group[t]
                return group_camp.get(g, camp or UNKNOWN), g, UNKNOWN
        return camp or UNKNOWN, UNKNOWN, UNKNOWN

    leads = M._leads(session, d1, d2)
    if not leads.empty:
        for lead in leads[leads["is_direct"] & ~leads["is_spam"]].to_dict("records"):
            stat[place(lead)]["leads"] += 1
    bk = M._booked_in(session, d1, d2)
    if not bk.empty:
        for lead in bk[bk["is_direct"]].to_dict("records"):
            stat[place(lead)]["bookings"] += int(lead.get("pk") or 1)

    def finish(row: dict) -> dict:
        row["cost"] = round(row["cost"], 2)
        row["cpl"] = round(row["cost"] / row["leads"], 2) if row["leads"] and row["cost"] else None
        row["cpb"] = round(row["cost"] / row["bookings"], 2) if row["bookings"] and row["cost"] else None
        row["cpl_tone"] = _tone(row["cpl"], cfg["cpl_good"], cfg["cpl_bad"])
        row["cpb_tone"] = _tone(row["cpb"], cfg["cpb_good"], cfg["cpb_bad"])
        return row

    tree: dict[int, dict[int, dict[int, dict]]] = defaultdict(lambda: defaultdict(dict))
    for (c, g, a), s in stat.items():
        tree[c][g][a] = s
    out: list[dict] = []

    def total(items) -> dict:
        t = _empty()
        for s in items:
            for k in t:
                t[k] += s[k]
        return t

    def order(d: dict) -> list:
        return sorted(d.items(), key=lambda kv: (kv[0] == UNKNOWN, -total(_flat(kv[1]))["cost"]))

    on = running_campaigns(session)
    note = {"stopped": 0, "stopped_cost": 0.0, "stopped_leads": 0, "stopped_bookings": 0, "lost_leads": 0, "lost_bookings": 0}
    for c, groups in order(tree):
        t = total(_flat(groups))
        if c == UNKNOWN:
            note["lost_leads"], note["lost_bookings"] = t["leads"], t["bookings"]
            continue
        if on is not None and c not in on:
            if t["cost"] or t["leads"] or t["bookings"]:
                note["stopped"] += 1
                note["stopped_cost"] = round(note["stopped_cost"] + t["cost"], 2)
                note["stopped_leads"] += t["leads"]
                note["stopped_bookings"] += t["bookings"]
            continue
        out.append(finish({"level": "campaign", "id": str(c), "parent": "", "name": camp_name.get(c) or f"Кампания {c}", **t}))
        if set(groups) == {UNKNOWN}:   # Мастер кампаний: групп и объявлений нет — хватает строки кампании
            continue
        for g, ads in order(groups):
            gt = total(ads.values())
            if not (gt["cost"] or gt["clicks"] or gt["leads"] or gt["bookings"]):
                continue                # за период не показывалась — пустая строка только путает
            gid = f"{c}:{g}"
            out.append(finish({"level": "group", "id": gid, "parent": str(c),
                               "name": group_name.get(g) or ("Заявки без группы" if g == UNKNOWN else f"Группа {g}"), **gt}))
            rest = ads.get(UNKNOWN) or _empty()
            partial = rest["cost"] > 0.05 * gt["cost"]   # расход по объявлениям собран не весь — цену не считаем
            for a, s in sorted(ads.items(), key=lambda kv: (kv[0] == UNKNOWN, -kv[1]["cost"])):
                if g == UNKNOWN or not (s["cost"] or s["clicks"] or s["leads"] or s["bookings"]):
                    continue
                name = titles.get(a) or f"Объявление {a}"
                if a == UNKNOWN:
                    name = "Расход, ещё не разбитый по объявлениям" if s["cost"] else "Заявки без объявления"
                row = finish({"level": "ad", "id": f"{gid}:{a}", "parent": gid, "name": name, "ad_id": a or None, **dict(s)})
                if partial and a != UNKNOWN:
                    row.update(cpl=None, cpb=None, cpl_tone=None, cpb_tone=None)
                out.append(row)
    return out, note


def _flat(d: dict) -> list[dict]:
    out = []
    for v in d.values():
        out += _flat(v) if v and isinstance(next(iter(v.values()), None), dict) else [v]
    return out
