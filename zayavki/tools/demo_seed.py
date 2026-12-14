"""Заполняет пустую базу примерами, чтобы посмотреть панель. Не запускать на рабочей базе."""
from datetime import datetime, timedelta

from sqlalchemy import func, select

from app.auth import hash_password
from app.clock import now
from app.db import init_engine, session_scope
from app.main import create_lead, seed_sources
from app.models import Lead, Shift, Source, User

init_engine()
with session_scope() as s:
    if s.scalar(select(func.count(User.id))):
        raise SystemExit("База не пустая")
    seed_sources(s)
    s.flush()
    owner = User(login="owner", name="Андрей", role="owner", password_hash=hash_password("demo123"))
    admin = User(login="admin", name="Администратор", role="admin", password_hash=hash_password("demo123"))
    ms = [User(login=l, name=n, role="manager", color=c, password_hash=hash_password("demo123"))
          for l, n, c in [("liana", "Лиана", "#d6336c"), ("ekaterina", "Екатерина", "#1c7ed6"), ("egor", "Егор", "#2f9e44"), ("nikita", "Никита", "#f08c00")]]
    s.add_all([owner, admin, *ms])
    s.flush()
    t = now()
    for i in range(-3, 10):
        s.add(Shift(day=(t + timedelta(days=i)).date(), manager_id=ms[i % 4].id))
    s.flush()
    src = {x.name: x.id for x in s.scalars(select(Source))}
    samples = [
        (-2, 11, "+79506993082", "Елена", "Поиск Яндекса", "Реклама в яндексе", {"status": "бронь оплачена", "package": "Стандарт", "booking_date": (t + timedelta(days=2)).date().isoformat(), "prepaid_at": (t - timedelta(days=1)).date().isoformat(), "prepaid_amount": "5000"}),
        (-2, 13, "+79266741324", "Ирина", "Приходили раньше", "Заходила к нам, связаться в воскресенье с 12 до 16", {"status": "думает", "next_contact_at": (t - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M")}),
        (-1, 10, "89857002777", "Милена", "Живут рядом, увидели вывеску", "Хочет узнать про День Рождения. Связь в MAX", {"status": "информация отправлена", "contact_channel": "МАКС"}),
        (-1, 15, "+79160921910", "Яна", "Реклама ВКонтакте", "Интересует проведение мероприятия", {"status": "отказ", "refusal_reason": "дорого"}),
        (-1, 17, "+79802185504", "Сергей", "Интернет, не уточнили", "Интересует проведение мероприятия 12 ноября (11 лет)", {"status": "обсуждаем", "next_contact_at": (t + timedelta(hours=2)).strftime("%Y-%m-%d %H:%M")}),
        (0, -2, "+79939209539", "Анна", "Яндекс Карты", "Интересует проведение мероприятия 15 ноября. Искали на Яндекс картах картинг", {}),
        (0, -1, "+7 (985) 280-10-92", "Екатерина", "Интернет, не уточнили", "Хочет отпраздновать день рождения", {}),
    ]
    from app import clock
    for day, hour, phone, name, source, comment, upd in samples:
        at = (t + timedelta(days=day)).replace(hour=hour % 24, minute=10) if hour >= 0 else t + timedelta(minutes=hour * 20)
        clock.freeze(at)
        lead, _ = create_lead(s, {"phone": phone, "name": name, "source_id": src[source], "admin_comment": comment}, admin, "manual", at)
        for k, v in upd.items():
            setattr(lead, k, v if k not in ("booking_date", "prepaid_at") else datetime.fromisoformat(v).date())
        if "next_contact_at" in upd:
            lead.next_contact_at = datetime.strptime(upd["next_contact_at"], "%Y-%m-%d %H:%M")
        if "prepaid_amount" in upd:
            lead.prepaid_amount = int(upd["prepaid_amount"])
        if upd:
            lead.taken_at = at + timedelta(minutes=5)
            lead.touched_at = at + timedelta(minutes=30)
    clock.freeze(None)
    # звонки ВАТС МегаФон: для вкладки «Записи разговоров» и «Истории разговоров» в карточке (записи — пример адреса)
    from app import telephony
    ms[0].ats_login, ms[1].ats_login = "liana", "ekaterina"
    s.flush()
    demo_calls = [
        (-2, "11:02", "in", "79506993082", "liana", "Success", 252, True),
        (-2, "16:40", "out", "79506993082", "liana", "Success", 95, True),
        (-1, "10:05", "in", "79857002777", "", "Missed", 0, False),
        (-1, "10:31", "out", "79857002777", "ekaterina", "Success", 178, True),
        (-1, "15:12", "in", "79160921910", "ekaterina", "Success", 341, True),
        (0, "09:48", "in", "79031234567", "", "Missed", 0, False),
        (0, "10:15", "out", "79939209539", "liana", "Busy", 0, False),
        (0, "10:22", "out", "79939209539", "liana", "Success", 64, True),
    ]
    for i, (day, hm, typ, phone, user, status, dur, rec) in enumerate(demo_calls):
        local = datetime.combine((t + timedelta(days=day)).date(), datetime.strptime(hm, "%H:%M").time())
        utc = local.replace(tzinfo=telephony.get_settings().tz).astimezone(telephony.timezone.utc)
        telephony.handle(s, {"cmd": "history", "type": typ, "callid": f"demo-{i}", "phone": phone, "user": user,
                             "diversion": "74951234567", "start": utc.strftime("%Y%m%dT%H%M%SZ"), "duration": dur,
                             "status": status, "link": f"https://records.example.com/demo-{i}.mp3" if rec else ""})
print("Готово. Вход: owner / demo123, менеджеры liana, ekaterina, egor, nikita / demo123")
