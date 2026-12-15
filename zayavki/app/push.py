"""Уведомления на телефон и компьютер от самой панели (Web Push), без Telegram.
Сотрудник нажимает 🔔 — браузер (или значок панели на экране телефона) подписывается; о новой, изменённой и
отменённой брони приходит системное уведомление, даже если панель закрыта.
Ключи подписи (VAPID) панель создаёт сама при первом обращении и хранит в таблице settings."""
import base64
import json
import logging
import os
import threading

from sqlalchemy import select
from sqlalchemy.orm import object_session

from .clock import now
from .models import Lead, PushSub, Setting, User, setting_on

log = logging.getLogger("zayavki.push")
PUSH_KEYS = ("date", "time", "room")          # их изменение — «Бронь перенесена»


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def keys(s) -> tuple[str, str]:
    """(закрытый, открытый) ключи подписи; создаются один раз."""
    priv, pub = s.get(Setting, "vapid_private"), s.get(Setting, "vapid_public")
    if priv and pub and priv.value and pub.value:
        return priv.value, pub.value
    from cryptography.hazmat.primitives import serialization
    from py_vapid import Vapid01
    v = Vapid01()
    v.generate_keys()
    private = _b64(v.private_key.private_numbers().private_value.to_bytes(32, "big"))
    public = _b64(v.public_key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint))
    s.merge(Setting(key="vapid_private", value=private))
    s.merge(Setting(key="vapid_public", value=public))
    s.flush()
    return private, public


def _deliver(private: str, subs: list[tuple[int, dict]], payload: str) -> None:
    from pywebpush import WebPushException, webpush
    dead = []
    for sid, info in subs:
        try:
            webpush(subscription_info=info, data=payload, vapid_private_key=private, ttl=6 * 3600, timeout=15,
                    vapid_claims={"sub": os.environ.get("ZAYAVKI_PUSH_CONTACT", "mailto:push@zayavki.drozdgid.ru")})
        except WebPushException as e:
            code = getattr(e.response, "status_code", None)
            if code in (404, 410):                 # подписку отозвали (удалили значок, запретили уведомления)
                dead.append(sid)
            else:
                log.warning("Push не доставлен: %s", code or type(e).__name__)
        except Exception as e:                      # сеть недоступна — работе панели не мешаем
            log.warning("Push не доставлен: %s", type(e).__name__)
    if dead:
        from .db import session_scope
        with session_scope() as s:
            for sub in s.scalars(select(PushSub).where(PushSub.id.in_(dead))):
                s.delete(sub)


def send(s, title: str, body: str, tag: str = "", user_id: int | None = None, users=None) -> int:
    """Отправить подписанным: одному сотруднику (user_id), выбранным (users — условие по User) или всем. Возвращает число подписок."""
    q = select(PushSub)
    if user_id is not None:
        q = q.where(PushSub.user_id == user_id)
    elif users is not None:
        q = q.join(User, User.id == PushSub.user_id).where(User.active, users)
    subs = [(x.id, {"endpoint": x.endpoint, "keys": {"p256dh": x.p256dh, "auth": x.auth}}) for x in s.scalars(q)]
    if not subs:
        return 0
    private, _ = keys(s)
    payload = json.dumps({"title": title, "body": body, "tag": tag, "url": "/"}, ensure_ascii=False)
    threading.Thread(target=_deliver, args=(private, subs, payload), daemon=True).start()
    return len(subs)


def booking(lead: Lead) -> None:
    """Вызывается после изменений заявки (вместе с отправкой в Telegram, но независимо от неё)."""
    s = object_session(lead)
    if s is None:
        return
    from .tg_booking import snapshot
    old = json.loads(lead.push_sent) if lead.push_sent else None
    snap = snapshot(lead)
    if snap == old:
        return
    lead.push_sent = json.dumps(snap, ensure_ascii=False) if snap else ""
    if not setting_on(s, "push_bookings"):
        return
    who = (lead.manager.name if lead.manager else "") or "без менеджера"
    if snap and not old:
        title = "Новая бронь"
    elif old and not snap:
        title, snap = "Бронь отменена", old
    elif any(snap.get(k) != old.get(k) for k in PUSH_KEYS):
        title = "Бронь перенесена"
    else:
        return                                      # поменяли шоу, пакет, имя — молча
    send(s, title, f"{snap['date']}, {snap['time']} · {snap['room']}\n{snap['client']} · {snap['package']} · {who}", tag=f"booking-{lead.id}",
         users=User.push_bookings_off.is_not(True))             # кроме тех, кто выключил себе брони


def lead(lead: Lead, repeat: bool = False, author_id: int | None = None) -> None:
    """Новая заявка (или клиент написал ещё раз). Руководителям и администраторам — все заявки,
    банкетному менеджеру — только его. Тому, кто сам завёл заявку, не шлём."""
    s = object_session(lead)
    if s is None:
        return
    from .models import SITE_LABELS, STAFF_ROLES
    from .phones import format_phone
    who = (lead.manager.name if lead.manager else "") or "без менеджера"
    src = SITE_LABELS.get(lead.channel, "") or ("добавлена вручную" if lead.channel == "manual" else lead.channel or "")
    title = "Клиент написал ещё раз" if repeat else "Новая заявка"
    body = " · ".join(x for x in (lead.name or "", format_phone(lead.phone_norm) or lead.phone or "", src, who) if x)
    cond = User.push_leads_off.is_not(True) & (User.role.in_(STAFF_ROLES) | (User.id == (lead.manager_id or 0)))
    if author_id:
        cond = cond & (User.id != author_id)
    send(s, title, body, tag=f"lead-{lead.id}", users=cond)


def mark_existing(s) -> None:
    """Один раз при первом запуске: уже стоящие брони считаем показанными — чтобы о старых не приходило «Новая бронь»."""
    if s.get(Setting, "push_marked"):
        return
    from .models import BOOKED_STATUS
    from .tg_booking import snapshot
    for lead in s.scalars(select(Lead).where(Lead.status == BOOKED_STATUS)):
        snap = snapshot(lead)
        lead.push_sent = json.dumps(snap, ensure_ascii=False) if snap else ""
    s.add(Setting(key="push_marked", value=now().isoformat()[:19]))
