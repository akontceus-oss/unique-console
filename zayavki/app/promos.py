"""Акции в карточке заявки (Андрей 16.12.2026): вместо постоянной «Экскурсия + 10 минут катания» — окошко с
акциями, которые сейчас идут на сайте. Сайт отдаёт их файлом /api/promos.json (собирается из src/data/promos.ts),
панель забирает его раз в 15 минут. Сайт недоступен — остаётся последний полученный список, а до первого
ответа — одна встроенная экскурсия, чтобы окошко не пустело.

Акция: id, title (как в карточке), text (что сказать клиенту), tag (метка заявки), from/to (когда идёт),
party_from/party_to (на какие даты праздника), when (нужны дата и время, как у экскурсии), match (слова в заявке
с сайта — метка ставится сама), url (страница на сайте).
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import date

from .config import get_settings

log = logging.getLogger("zayavki.promos")

EXCURSION = {"id": "ekskursiya", "title": "Экскурсия + 10 минут катания", "tag": "экскурсия", "when": True,
             "text": "Экскурсия по картингу, 10 минут катания в подарок одному участнику", "match": ["экскурс"]}
REFRESH = 15 * 60

_cache: dict = {"promos": [EXCURSION], "at": 0.0, "ok": False}
_lock = threading.Lock()


def _clean(p: dict) -> dict | None:
    """Поля акции из файла сайта; без названия или метки — пропускаем."""
    title, tag = str(p.get("title") or "").strip(), str(p.get("tag") or "").strip().lower()
    if not title or not tag:
        return None
    out = {"id": str(p.get("id") or tag)[:40], "title": title[:80], "tag": tag[:40], "text": str(p.get("text") or "")[:300],
           "when": bool(p.get("when")), "url": str(p.get("url") or "")[:200],
           "match": [str(m).lower() for m in (p.get("match") or []) if str(m).strip()][:10]}
    for k in ("from", "to", "party_from", "party_to"):
        v = str(p.get(k) or "")[:10]
        try:
            out[k] = date.fromisoformat(v).isoformat() if v else ""
        except ValueError:
            out[k] = ""
    return out


def refresh(force: bool = False, get=None) -> None:
    """Забрать акции с сайта (не чаще раза в 15 минут)."""
    if not force and time.time() - _cache["at"] < REFRESH:
        return
    url = get_settings().promos_url
    _cache["at"] = time.time()
    if not url and get is None:
        return
    try:
        if get is None:
            import httpx
            r = httpx.get(url, timeout=10, follow_redirects=True)
            r.raise_for_status()
            data = r.json()
        else:
            data = get(url)
        items = [x for x in (_clean(p) for p in (data.get("promos") or []) if isinstance(p, dict)) if x]
        with _lock:
            _cache.update(promos=items, ok=True)
    except Exception as e:     # сайт недоступен — работаем с прежним списком
        log.warning("Акции с сайта: %s", type(e).__name__)


def all_promos() -> list[dict]:
    with _lock:
        return list(_cache["promos"])


def active(today: date) -> list[dict]:
    """Акции, которые идут сегодня."""
    d = today.isoformat()
    return [p for p in all_promos() if (not p.get("from") or p["from"] <= d) and (not p.get("to") or d <= p["to"])]


def tags_for(texts: list[str], today: date) -> list[str]:
    """Метки акций по словам в заявке с сайта («Акция Лава-пол: …»)."""
    low = " ".join(t or "" for t in texts).lower()
    return [p["tag"] for p in active(today) if any(m in low for m in p.get("match") or [])]


def start() -> None:
    def run():
        while True:
            refresh()
            time.sleep(REFRESH)
    threading.Thread(target=run, daemon=True, name="promos").start()


def reset(items: list[dict] | None = None) -> None:
    """Для тестов: свой список акций."""
    with _lock:
        _cache.update(promos=[x for x in (_clean(p) for p in (items or [EXCURSION])) if x], at=time.time(), ok=items is not None)


