from datetime import date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app import clock, config
from app.phones import format_phone, normalize_phone


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("ZAYAVKI_DATABASE_URL", f"sqlite:///{tmp_path}/t.db")
    monkeypatch.setenv("ZAYAVKI_INTAKE_TOKEN", "in-tok")
    monkeypatch.setenv("ZAYAVKI_EXPORT_TOKEN", "out-tok")
    config.get_settings.cache_clear()
    from app.auth import hash_password
    from app.db import session_scope
    from app.main import create_app
    from app.models import User

    app = create_app()
    with session_scope() as s:
        s.add(User(login="owner", name="Андрей", role="owner", password_hash=hash_password("secret1")))
    clock.freeze(datetime(2026, 11, 5, 12, 0))
    yield app
    clock.freeze(None)
    config.get_settings.cache_clear()


def login(app, who="owner", pw="secret1"):
    c = TestClient(app)
    r = c.post("/api/login", json={"login": who, "password": pw})
    assert r.status_code == 200, r.text
    return c


def make_manager(c, login_, name):
    r = c.post("/api/users", json={"login": login_, "name": name, "role": "manager", "password": "pass123"})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def test_phone_normalize():
    for raw in ["+79506993082", "89506993082", "+7 (950) 699-30-82", "+ 79506993082", "79506993082.0", "9506993082"]:
        assert normalize_phone(raw) == "79506993082", raw
    assert normalize_phone("МАХ") == ""
    assert format_phone("79852801092") == "+7 985 280-10-92"


def test_login_required(env):
    c = TestClient(env)
    assert c.get("/api/leads").status_code == 401
    assert c.post("/api/login", json={"login": "owner", "password": "bad"}).status_code == 401


def test_lead_goes_to_manager_on_shift(env):
    c = login(env)
    liana = make_manager(c, "liana", "Лиана")
    egor = make_manager(c, "egor", "Егор")
    c.put("/api/shifts", json={"day": "2026-11-05", "manager_id": liana, "start": "08:00", "end": "22:00"})
    c.put("/api/shifts", json={"day": "2026-11-06", "manager_id": egor})

    r = c.post("/api/leads", json={"phone": "+7 (985) 280-10-92", "name": "Екатерина", "admin_comment": "Хочет ДР"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["assignment"]["reason"] == "shift"
    assert body["lead"]["manager"] == "Лиана"
    assert body["lead"]["phone"] == "+7 985 280-10-92"
    assert body["lead"]["day_no"] == 1
    assert body["lead"]["flag"] == "new"

    # сутки смены 6.11 начинаются 5.11 в 22:00: в 21:59 ещё Лиана, с 22:00 уже Егор
    clock.freeze(datetime(2026, 11, 5, 21, 59))
    assert c.post("/api/leads", json={"phone": "89161112230"}).json()["lead"]["manager"] == "Лиана"
    clock.freeze(datetime(2026, 11, 5, 22, 0))
    r = c.post("/api/leads", json={"phone": "89161112233", "name": "Яна"}).json()
    assert r["lead"]["manager"] == "Егор" and r["lead"]["late"] is False
    assert r["assignment"]["reason"] == "shift"


def test_no_shift_goes_to_next_and_bulk_days(env):
    c = login(env)
    liana = make_manager(c, "liana", "Лиана")
    # натыкали Лиане 5, 6 и 9 ноября одним запросом
    r = c.post("/api/shifts/bulk", json={"manager_id": liana, "days": ["2026-11-05", "2026-11-06", "2026-11-09"]})
    assert r.json()["changed"] == 3
    assert [x["day"] for x in c.get("/api/shifts", params={"month": "2026-11"}).json()] == ["2026-11-05", "2026-11-06", "2026-11-09"]
    # снять 6-е
    assert c.post("/api/shifts/bulk", json={"manager_id": liana, "days": ["2026-11-06"], "on": False}).json()["changed"] == 1
    # 6-го смены нет: заявка 5.11 в 22:30 уходит на смену 9-го с пометкой «поздняя»
    clock.freeze(datetime(2026, 11, 5, 22, 30))
    lead = c.post("/api/leads", json={"phone": "+79260000009"}).json()["lead"]
    assert lead["manager"] == "Лиана" and lead["late"] is True
    assert c.post("/api/shifts/bulk", json={"manager_id": liana, "days": []}).status_code == 422


def test_repeat_client_goes_to_same_manager(env):
    c = login(env)
    liana = make_manager(c, "liana", "Лиана")
    egor = make_manager(c, "egor", "Егор")
    c.put("/api/shifts", json={"day": "2026-11-05", "manager_id": liana})
    c.post("/api/leads", json={"phone": "+79991234567", "name": "Анна"})
    c.put("/api/shifts", json={"day": "2026-11-06", "manager_id": egor})
    clock.freeze(datetime(2026, 11, 6, 12, 0))
    chk = c.get("/api/leads/check-phone", params={"phone": "8 999 123-45-67"}).json()
    assert chk["duplicates"][0]["manager"] == "Лиана"
    assert chk["suggested"]["reason"] == "repeat"
    r = c.post("/api/leads", json={"phone": "8 999 123-45-67", "name": "Анна"}).json()
    assert r["lead"]["manager"] == "Лиана"


def test_one_manager_per_shift_and_past_days(env):
    """На смене один менеджер: новый заменяет прежнего. Прошедшие дни меняют только директор и разработчик."""
    c = login(env)
    a = make_manager(c, "a", "А")
    b = make_manager(c, "b", "Б")
    clock.freeze(datetime(2026, 11, 5, 12, 0))
    for m in (a, b):
        c.put("/api/shifts", json={"day": "2026-11-05", "manager_id": m})
    assert [x["manager"] for x in c.get("/api/shifts?month=2026-11").json() if x["day"] == "2026-11-05"] == ["Б"]
    got = {c.post("/api/leads", json={"phone": f"+7916000000{i}"}).json()["lead"]["manager"] for i in range(3)}
    assert got == {"Б"}
    c.post("/api/shifts/bulk", json={"manager_id": a, "days": ["2026-11-05", "2026-11-06"], "on": True})
    assert [x["manager"] for x in c.get("/api/shifts?month=2026-11").json() if x["day"] in ("2026-11-05", "2026-11-06")] == ["А", "А"]
    # старший менеджер ведёт расписание, но прошедшие дни не трогает
    c.post("/api/users", json={"login": "sen", "name": "Старший", "role": "senior", "password": "pass123"})
    sen = login(env, "sen", "pass123")
    assert sen.put("/api/shifts", json={"day": "2026-11-04", "manager_id": b}).status_code == 403
    assert sen.post("/api/shifts/bulk", json={"manager_id": b, "days": ["2026-11-04", "2026-11-07"], "on": True}).status_code == 403
    assert sen.put("/api/shifts", json={"day": "2026-11-07", "manager_id": b}).status_code == 200
    assert c.put("/api/shifts", json={"day": "2026-11-04", "manager_id": b}).status_code == 200    # разработчику можно
    # соседние дни: в ноябре видны смены первой недели декабря
    c.put("/api/shifts", json={"day": "2026-12-03", "manager_id": a})
    assert "2026-12-03" in [x["day"] for x in c.get("/api/shifts?month=2026-11").json()]


def test_manager_sees_only_own_and_flags(env):
    c = login(env)
    liana = make_manager(c, "liana", "Лиана")
    make_manager(c, "egor", "Егор")
    c.put("/api/shifts", json={"day": "2026-11-05", "manager_id": liana})
    lead_id = c.post("/api/leads", json={"phone": "+79260000001"}).json()["lead"]["id"]

    egor = login(env, "egor", "pass123")
    assert egor.get("/api/leads").json()["total"] == 0
    assert egor.get(f"/api/leads/{lead_id}").status_code == 404

    m = login(env, "liana", "pass123")
    data = m.get("/api/leads").json()
    assert data["counters"]["new"] == 1

    # взял, поставил «думает» без следующего шага → жёлтая
    m.post(f"/api/leads/{lead_id}/take")
    r = m.patch(f"/api/leads/{lead_id}", json={"status": "думает"}).json()
    assert r["lead"]["flag"] == "nostep"
    # назначил контакт на сегодня 16:00 → оранжевая
    r = m.patch(f"/api/leads/{lead_id}", json={"next_contact_at": "2026-11-05T16:00"}).json()
    assert r["lead"]["flag"] == "today"
    # время прошло, заявку не трогали → красная
    clock.freeze(datetime(2026, 11, 5, 16, 30))
    assert m.get(f"/api/leads/{lead_id}").json()["lead"]["flag"] == "overdue"
    # уведомление о подошедшем контакте
    n = m.get("/api/notifications", params={"since": "2026-11-05T15:59"}).json()
    assert [x["id"] for x in n["due"]] == [lead_id]
    # написал комментарий → просрочка снята, снова нет следующего шага
    r = m.patch(f"/api/leads/{lead_id}", json={"manager_comment": "Не дозвонилась, написала в МАКС"}).json()
    assert r["lead"]["flag"] == "nostep"
    # менеджер не может отдать заявку другому
    assert m.patch(f"/api/leads/{lead_id}", json={"manager_id": 1}).status_code == 403


def test_booking_flags(env):
    c = login(env)
    liana = make_manager(c, "liana", "Лиана")
    c.put("/api/shifts", json={"day": "2026-11-05", "manager_id": liana})
    lid = c.post("/api/leads", json={"phone": "+79260000002"}).json()["lead"]["id"]
    r = c.patch(f"/api/leads/{lid}", json={"status": "бронь оплачена", "booking_date": "2026-11-07", "package": "Премиум",
                                           "prepaid_at": "2026-11-05", "prepaid_amount": "5 000"}).json()
    assert r["lead"]["flag"] == "soon" and r["lead"]["prepaid_amount"] == 5000
    clock.freeze(datetime(2026, 11, 8, 10, 0))
    assert c.get(f"/api/leads/{lid}").json()["lead"]["flag"] == "review"
    assert c.patch(f"/api/leads/{lid}", json={"review": "Всё понравилось"}).json()["lead"]["flag"] is None


def test_history_kept(env):
    c = login(env)
    lid = c.post("/api/leads", json={"phone": "+79260000003"}).json()["lead"]["id"]
    c.patch(f"/api/leads/{lid}", json={"status": "отказ", "refusal_reason": "дорого"})
    h = c.get(f"/api/leads/{lid}").json()["history"]
    assert [e["field"] for e in h][-2:] == ["status", "refusal_reason"]
    assert c.patch(f"/api/leads/{lid}", json={"status": "непонятно"}).status_code == 422


def test_intake_tilda_and_export(env):
    c = login(env)
    liana = make_manager(c, "liana", "Лиана")
    c.put("/api/shifts", json={"day": "2026-11-05", "manager_id": liana})
    anon = TestClient(env)
    assert anon.post("/api/intake?token=bad", data={"Phone": "+79260000004"}).status_code == 403
    assert anon.post("/api/intake?token=in-tok", data={"test": "test"}).json()["test"] is True
    r = anon.post("/api/intake?token=in-tok&site=tilda-landing",
                  data={"Name": "Вероника", "Phone": "+7 (963) 969-00-38", "utm_source": "yandex", "utm_campaign": "dr"})
    assert r.status_code == 200, r.text
    lead = c.get(f"/api/leads/{r.json()['id']}").json()["lead"]
    assert lead["manager"] == "Лиана" and lead["channel"] == "tilda-landing"
    assert lead["source"] == "Реклама и интернет · Яндекс Директ" and lead["utm"]["campaign"] == "dr"

    assert anon.get("/api/export/leads").status_code == 403
    exp = anon.get("/api/export/leads", headers={"x-export-token": "out-tok"}).json()
    assert exp["leads"][0]["utm"]["source"] == "yandex"
    # Андрей 13.12: ссылка с Яндекс Карт (utm_source=ya_maps) — это Яндекс Карты, а не Директ (№509)
    r = anon.post("/api/intake?token=in-tok", data={"Phone": "+79260000099", "utm_source": "ya_maps"})
    assert c.get(f"/api/leads/{r.json()['id']}").json()["lead"]["source"] == "Реклама и интернет · Яндекс Карты"



def test_intake_own_site_fields(env):
    """Свой сайт (happy-birthday-msk.ru) шлёт JSON: дата, возраст, дети, пакет и связь раскладываются по полям."""
    c = login(env)
    anon = TestClient(env)
    r = anon.post("/api/intake?site=site", headers={"x-intake-token": "in-tok"},
                  json={"phone": "+7 926 000-00-05", "name": "Ольга", "date": "2026-12-12", "age": "8", "kids": "10",
                        "pkg": "Медиум", "contact": "MAX", "comment": "Страница: /7-let", "source_name": "Яндекс Директ"})
    assert r.status_code == 200, r.text
    lead = c.get(f"/api/leads/{r.json()['id']}").json()["lead"]
    assert lead["holiday_date"] == "2026-12-12" and lead["child_age"] == "8" and lead["kids"] == "10"
    assert lead["package"] == "Медиум" and lead["contact_channel"] == "МАКС" and lead["channel"] == "site"
    assert lead["source"] == "Реклама и интернет · Яндекс Директ" and "/7-let" in lead["admin_comment"]
    # непонятная дата и пакет вне списка заявку не ломают
    r = anon.post("/api/intake?site=site", headers={"x-intake-token": "in-tok"},
                  json={"phone": "+79260000006", "date": "на выходных", "pkg": "Колесо подарков"})
    assert r.status_code == 200, r.text

def test_users_and_shift_copy(env):
    c = login(env)
    m = make_manager(c, "nikita", "Никита")
    c.put("/api/shifts", json={"day": "2026-11-02", "manager_id": m, "start": "10:00", "end": "20:00"})
    assert c.post("/api/shifts/copy-week", json={"src": "2026-11-02", "dst": "2026-11-09"}).json()["created"] == 1
    days = [x["day"] for x in c.get("/api/shifts", params={"month": "2026-11"}).json()]
    assert days == ["2026-11-02", "2026-11-09"]
    # уволенный менеджер не получает заявок
    c.patch(f"/api/users/{m}", json={"active": False})
    clock.freeze(datetime(2026, 11, 9, 12, 0))
    assert c.post("/api/leads", json={"phone": "+79260000005"}).json()["lead"]["manager_id"] is None
    mgr = login(env, "owner")
    assert mgr.get("/api/stats").status_code == 200


def test_new_sources_and_export_for_console(env):
    from app.db import session_scope
    from app.main import seed_sources
    from app.models import Source

    c = login(env)
    names = {x["name"]: x for x in c.get("/api/meta").json()["sources"]}
    assert {"Instagram", "2ГИС", "Реклама на Ozon", "Были на чужом празднике", "Яндекс Директ"} <= set(names)
    # в работающей базе новые каналы дописываются, а скрытые админом не возвращаются и не дублируются
    with session_scope() as s:
        for x in s.query(Source).filter(Source.name.in_(["2ГИС", "Реклама на Ozon"])):
            s.delete(x)
        s.query(Source).filter(Source.name == "Instagram").one().active = False
    with session_scope() as s:
        seed_sources(s)
    with session_scope() as s:
        assert s.query(Source).filter(Source.name == "2ГИС").count() == 1
        assert s.query(Source).filter(Source.name == "Instagram").one().active is False

    gis = c.get("/api/meta").json()["sources"]
    gis = next(x for x in gis if x["name"] == "2ГИС")
    r = c.post("/api/leads", json={"phone": "+79260000011", "source_id": gis["id"]})
    assert r.status_code == 200, r.text
    anon = TestClient(env)
    assert anon.post("/api/intake?token=in-tok", data={"Phone": "+79260000012", "utm_source": "instagram"}).status_code == 200
    h = {"x-export-token": "out-tok"}
    leads = anon.get("/api/export/leads", headers=h, params={"created_from": "2026-11-05", "created_to": "2026-11-05"}).json()["leads"]
    by_phone = {x["phone_norm"]: x for x in leads}
    assert by_phone["79260000011"]["source_group"] == "Реклама и интернет" and by_phone["79260000011"]["source_name"] == "2ГИС"
    assert by_phone["79260000012"]["source_name"] == "Instagram"
    assert anon.get("/api/export/leads", headers=h, params={"created_from": "2026-11-06"}).json()["leads"] == []


def test_several_holiday_dates(env):
    c = login(env)
    lead = c.post("/api/leads", json={"phone": "+79260000010", "holiday_dates": ["2026-11-15", "2026-11-14"]}).json()["lead"]
    assert lead["holiday_dates"] == ["2026-11-14", "2026-11-15"] and lead["holiday_date"] == "2026-11-14"
    r = c.patch(f"/api/leads/{lead['id']}", json={"holiday_dates": ["2026-11-21"]}).json()["lead"]
    assert r["holiday_dates"] == ["2026-11-21"] and r["holiday_text"] == ""
    assert c.patch(f"/api/leads/{lead['id']}", json={"holiday_dates": []}).json()["lead"]["holiday_dates"] == []
    assert c.patch(f"/api/leads/{lead['id']}", json={"holiday_dates": ["завтра"]}).status_code == 422


def test_journal_and_booking_check(env):
    """Журнал записи: брони комнат на день, точки в календаре, проверка правил, чужие брони у менеджера."""
    c = login(env)
    olga = make_manager(c, "olga", "Ольга")
    lead = lambda phone, **kw: c.post("/api/leads", json={"phone": phone, "manager_id": olga, **kw}).json()["lead"]["id"]  # noqa: E731
    a = lead("+79260000101", name="Ирина", booking_date="2026-11-28", booking_time="11:00", booking_room="Монако",
             package="Премиум", kids="9", adults="7", booking_show="Игровой бум", prepaid_amount="5000")
    lead("+79260000102", booking_date="2026-11-28", booking_time="14:30", booking_room="Сингапур")
    refused = lead("+79260000103", booking_date="2026-11-28", booking_time="18:00", booking_room="Барселона")
    c.patch(f"/api/leads/{refused}", json={"status": "отказ"})
    lead("+79260000104", booking_date="2026-11-28", booking_time="когда-нибудь", booking_room="Барселона")

    j = c.get("/api/journal?date=2026-11-28").json()
    assert j["weekend"] and [b["start"] for b in j["bookings"]] == ["11:00", "14:30"]   # без отказа и без непонятного времени
    mon = next(b for b in j["bookings"] if b["id"] == a)
    assert mon["end"] == "14:00" and mon["paid"] and mon["show"] == "Игровой бум" and mon["name"] == "Ирина"
    sl = {x["time"]: x for x in j["slots"]["Монако"]}
    assert sl["15:00"]["grid"] and sl["14:30"]["level"] == "yellow"
    assert c.get("/api/journal/month?month=2026-11").json()["days"] == {"2026-11-28": 2}

    w = c.get("/api/bookings/check", params={"date": "2026-11-28", "room": "Монако", "time": "14:30"}).json()["warnings"]
    assert w and not any(x["level"] == "red" for x in w) and any("разница 30 минут" in x["text"] for x in w)
    # своя бронь не мешает сама себе при переносе
    assert c.get("/api/bookings/check", params={"date": "2026-11-28", "room": "Монако", "time": "11:00", "exclude_id": a}).json()["warnings"] == []

    # менеджер без своих броней видит чужие только как «занято»
    c.post("/api/users", json={"login": "lena", "name": "Лена", "role": "manager", "password": "pass123"})
    other = login(env, "lena", "pass123").get("/api/journal?date=2026-11-28").json()["bookings"]
    assert len(other) == 2 and not other[0]["own"] and "phone" not in other[0]


def test_delete_and_restore_booking(env):
    """Удалить бронь можно, она уходит в «Удалённые» и возвращается, если место свободно."""
    c = login(env)
    olga = make_manager(c, "olga2", "Ольга")
    new = lambda phone, t: c.post("/api/leads", json={"phone": phone, "manager_id": olga, "booking_date": "2026-11-28",  # noqa: E731
                                                     "booking_time": t, "booking_room": "Монако"}).json()["lead"]["id"]
    a = new("+79260000201", "11:00")
    r = c.post(f"/api/leads/{a}/booking/delete")
    assert r.status_code == 200 and r.json()["lead"]["booking_date"] is None
    assert c.get("/api/journal?date=2026-11-28").json()["bookings"] == []
    deleted = c.get("/api/bookings/deleted").json()
    assert len(deleted) == 1 and deleted[0]["booking_time"] == "11:00" and deleted[0]["booking_room"] == "Монако"
    assert c.post(f"/api/leads/{a}/booking/delete").status_code == 422          # брони уже нет

    # на это место поставили другой праздник — вернуть можно только принудительно
    b = new("+79260000202", "11:30")
    ev = deleted[0]["event_id"]
    r = c.post(f"/api/bookings/deleted/{ev}/restore")
    assert r.status_code == 409 and r.json()["conflict"]
    c.post(f"/api/leads/{b}/booking/delete")
    r = c.post(f"/api/bookings/deleted/{ev}/restore")
    assert r.status_code == 200 and r.json()["lead"]["booking_time"] == "11:00"
    assert [x["lead_id"] for x in c.get("/api/bookings/deleted").json()] == [b]   # вернувшаяся ушла из списка
    assert c.post(f"/api/bookings/deleted/{ev}/restore").status_code == 404
    # чужой менеджер не видит и не удаляет
    c.post("/api/users", json={"login": "lena2", "name": "Лена", "role": "manager", "password": "pass123"})
    lena = login(env, "lena2", "pass123")
    assert lena.get("/api/bookings/deleted").json() == [] and lena.post(f"/api/leads/{b}/booking/delete").status_code == 404
    # банкетный менеджер снимает и возвращает бронь своей заявки
    ol = login(env, "olga2", "pass123")
    r = ol.post(f"/api/leads/{a}/booking/delete")
    assert r.status_code == 200 and r.json()["lead"]["booking_date"] is None
    mine = [x for x in ol.get("/api/bookings/deleted").json() if x["lead_id"] == a]
    assert len(mine) == 1
    assert ol.post(f"/api/bookings/deleted/{mine[0]['event_id']}/restore").json()["lead"]["booking_time"] == "11:00"


def test_waiting_leads_carry_to_managers_next_shift(env):
    """«Жёлтая» заявка остаётся у своего менеджера и поднимается в его следующую смену."""
    c = login(env)
    olga = make_manager(c, "olga3", "Ольга")
    clock.freeze(datetime(2026, 11, 24, 12, 0))
    lid = c.post("/api/leads", json={"phone": "+79260000301", "manager_id": olga}).json()["lead"]["id"]
    c.patch(f"/api/leads/{lid}", json={"status": "думает"})
    clock.freeze(datetime(2026, 11, 26, 15, 0))   # через день, после 14:00
    rows = lambda: {r["id"]: r for r in c.get("/api/leads?date_from=2026-11-26&date_to=2026-11-26").json()["leads"]}  # noqa: E731
    assert lid not in rows()                         # Ольга не на смене — заявка не поднимается
    c.put("/api/shifts", json={"day": "2026-11-26", "manager_id": olga})
    r = rows()[lid]
    assert r["carry"] and r["stale"] and r["manager_id"] == olga   # на смене: поднялась и мигает, менеджер тот же
    c.patch(f"/api/leads/{lid}", json={"manager_comment": "перезвонила, думает до пятницы"})
    assert not rows()[lid]["stale"]                  # обработали сегодня — не мигает
    # «не отвечает» тоже переносится, «покататься» и отказ — нет
    for st, carried in (("Перестал отвечать", True), ("просто покататься", False), ("отказ", False), ("назначена экскурсия", True)):
        c.patch(f"/api/leads/{lid}", json={"status": st, "refusal_reason": "дорого" if st == "отказ" else ""})
        assert (lid in rows()) == carried, st



def test_sources_relayout_once_on_old_database(env):
    """Старая база: каналы встают в новый порядок, «Тайм Аут» → «Time Out», лишние скрыты — один раз."""
    from app.db import session_scope
    from app.main import seed_sources
    from app.models import Source
    from sqlalchemy import delete, select
    c = login(env)
    with session_scope() as s:   # имитируем базу до 25.11
        s.execute(delete(Source))
        for i, (g, n) in enumerate([("Реклама", "Яндекс Директ"), ("Реклама", "Тайм Аут"), ("Реклама", "Реклама, не помнит где"),
                                    ("Поиск и карты", "2ГИС"), ("Знакомые", "Друзья, подруга"), ("Свои", "Партнёр Х")]):
            s.add(Source(group=g, name=n, order=i))
    with session_scope() as s:
        seed_sources(s)
    src = c.get("/api/meta").json()["sources"]
    names = [x["name"] for x in src if x["active"]]
    assert names[:4] == ["Яндекс Директ", "Реклама ВКонтакте", "Поиск Яндекса", "Поиск Google"]
    assert "Time Out" in names and "Тайм Аут" not in names and "Реклама, не помнит где" not in names
    assert "Партнёр Х" in names                                   # свой канал администратора остался
    assert next(x for x in src if x["name"] == "Друзья, подруга")["group"] == "Рекомендации и знакомые"
    # повторный запуск порядок не трогает: администратор вернул скрытый канал — он остаётся
    with session_scope() as s:
        s.scalar(select(Source).where(Source.name == "Реклама, не помнит где")).active = True
    with session_scope() as s:
        seed_sources(s)
    assert any(x["name"] == "Реклама, не помнит где" and x["active"] for x in c.get("/api/meta").json()["sources"])


def test_delete_and_restore_lead(env):
    """Тестовую заявку удаляют (только администратор); она пропадает из таблицы и журнала, возвращается с прежним статусом."""
    c = login(env)
    olga = make_manager(c, "olga4", "Ольга")
    lid = c.post("/api/leads", json={"phone": "+79260000401", "manager_id": olga, "booking_date": "2026-11-28",
                                     "booking_time": "11:00", "booking_room": "Монако"}).json()["lead"]["id"]
    c.patch(f"/api/leads/{lid}", json={"status": "думает"})
    ids = lambda q="": [l["id"] for l in c.get("/api/leads" + q).json()["leads"]]  # noqa: E731
    c.post("/api/users", json={"login": "olga4m", "name": "Мен", "role": "manager", "password": "pass123"})
    assert login(env, "olga4m", "pass123").post(f"/api/leads/{lid}/delete").status_code == 403   # менеджер не может
    c.post("/api/users", json={"login": "adm4", "name": "Админ", "role": "admin", "password": "pass123"})
    adm = login(env, "adm4", "pass123")
    assert adm.post(f"/api/leads/{lid}/delete").status_code == 403                                # администратор тоже не может
    assert adm.post(f"/api/leads/{lid}/booking/delete").status_code == 403                        # чужую бронь — тоже нет
    assert c.post(f"/api/leads/{lid}/delete").status_code == 200
    assert lid not in ids() and lid in ids("?status=удалена")
    assert c.get("/api/journal?date=2026-11-28").json()["bookings"] == []
    assert c.get("/api/leads/check-phone?phone=%2B79260000401").json()["duplicates"] == []
    r = c.post(f"/api/leads/{lid}/restore")
    assert r.status_code == 200 and r.json()["lead"]["status"] == "думает" and lid in ids()


def test_repeat_requests_merge_within_24h_and_link_after(env):
    """Повторная заявка вливается в прошлую, пока та в режиме ожидания; после закрытой — новая с пометкой о прошлой."""
    c = login(env)
    olga = make_manager(c, "olga5", "Ольга")
    c.put("/api/shifts", json={"day": "2026-11-05", "manager_id": olga})
    anon = TestClient(env)
    send = lambda **kw: anon.post("/api/intake?site=site", headers={"x-intake-token": "in-tok"}, json={"phone": "+79200100141", **kw}).json()  # noqa: E731
    clock.freeze(datetime(2026, 11, 5, 9, 45))
    first = send(comment="Мероприятие: Экскурсия по картингу\nПодарок: 10 минут катания", utm_source="yandex")
    lid = first["id"]
    c.patch(f"/api/leads/{lid}", json={"status": "обсуждаем"})          # менеджер успел поработать
    clock.freeze(datetime(2026, 11, 5, 9, 47))
    second = send(name="Ольга", date="2026-12-06", pkg="Стандарт", comment="Форма: Карточка тарифа")
    assert second["merged"] and second["id"] == lid
    lead = next(l for l in c.get("/api/leads").json()["leads"] if l["id"] == lid)
    assert lead["merged_count"] == 1 and lead["again"] and lead["status"] == "обсуждаем"
    assert lead["name"] == "Ольга" and lead["package"] == "Стандарт" and lead["holiday_date"] == "2026-12-06"
    assert "экскурсия" in lead["tags"] and "+ ещё заявка 05.11 09:47" in lead["admin_comment"]
    assert len([l for l in c.get("/api/leads").json()["leads"] if l["phone_norm"] == "79200100141"]) == 1
    assert [l["id"] for l in c.get(f"/api/notifications?since=2026-11-05T09:46:00").json()["again"]] == [lid]
    c.patch(f"/api/leads/{lid}", json={"manager_comment": "перезвонила"})
    assert not next(l for l in c.get("/api/leads").json()["leads"] if l["id"] == lid)["again"]   # отреагировали — не наверху
    # через сутки, но заявка ещё «обсуждаем» (режим ожидания) — снова вливаем в неё
    clock.freeze(datetime(2026, 11, 6, 10, 0))
    third = send(comment="Хочу на 7 декабря")
    assert third["merged"] and third["id"] == lid
    # прошлая заявка закрыта (отказ) — новая строка, с пометкой о прошлой; имя подтянуто, пакет — нет
    c.patch(f"/api/leads/{lid}", json={"status": "отказ", "refusal_reason": "дорого"})
    clock.freeze(datetime(2026, 11, 6, 10, 5))
    fourth = send(comment="Передумали")
    assert "merged" not in fourth and fourth["id"] != lid
    new = next(l for l in c.get("/api/leads").json()["leads"] if l["id"] == fourth["id"])
    assert new["prev"]["id"] == lid and new["prev"]["manager"] == "Ольга" and new["name"] == "Ольга" and not new["package"]
    assert new["tags"] == []


def test_untaken_new_lead_triggers_alarm_after_8_minutes(env):
    c = login(env)
    olga = make_manager(c, "olga6", "Ольга")
    clock.freeze(datetime(2026, 11, 5, 12, 0))
    lid = c.post("/api/leads", json={"phone": "+79260000601", "manager_id": olga}).json()["lead"]["id"]
    m = login(env, "olga6", "pass123")
    clock.freeze(datetime(2026, 11, 5, 12, 7))
    assert m.get("/api/notifications?since=2026-11-05T12:06:30").json()["waiting"] == []        # 7 минут — ещё нет
    assert not [l for l in m.get("/api/leads").json()["leads"] if l["id"] == lid][0]["alert"]
    clock.freeze(datetime(2026, 11, 5, 12, 8))
    w = m.get("/api/notifications?since=2026-11-05T12:07:30").json()["waiting"]
    assert [x["id"] for x in w] == [lid] and w[0]["minutes"] == 8                                 # 8 минут — сирена
    assert [l for l in m.get("/api/leads").json()["leads"] if l["id"] == lid][0]["alert"]
    m.patch(f"/api/leads/{lid}", json={"manager_comment": "звоню"})                              # менеджер взял
    assert m.get("/api/notifications?since=2026-11-05T12:07:30").json()["waiting"] == []



def test_manual_repeat_merges_too(env):
    c = login(env)
    olga = make_manager(c, "olga7", "Ольга")
    a = c.post("/api/leads", json={"phone": "+79888888888", "manager_id": olga, "holiday_dates": ["2026-11-28"]}).json()
    assert c.get("/api/leads/check-phone?phone=%2B79888888888").json()["merge_into"]["id"] == a["lead"]["id"]
    b = c.post("/api/leads", json={"phone": "+7 988 888-88-88", "name": "Тест", "admin_comment": "Хочет экскурсию"}).json()
    assert b["merged"] and b["lead"]["id"] == a["lead"]["id"] and b["lead"]["name"] == "Тест" and "экскурсия" in b["lead"]["tags"]
    assert len([l for l in c.get("/api/leads").json()["leads"] if l["phone_norm"] == "79888888888"]) == 1


def test_index_busts_cache(env):
    r = TestClient(env).get("/")
    assert "/static/app.js?v=" in r.text and "/static/style.css?v=" in r.text and r.headers["cache-control"] == "no-cache"


def test_comment_columns_belong_to_roles(env):
    """Комментарий администратора — администратор и владелец; банкетного менеджера — менеджер и владелец."""
    c = login(env)
    olga = make_manager(c, "olga8", "Ольга")
    c.post("/api/users", json={"login": "adm8", "name": "Админ", "role": "admin", "password": "pass123"})
    lid = c.post("/api/leads", json={"phone": "+79260000801", "manager_id": olga}).json()["lead"]["id"]
    adm, man = login(env, "adm8", "pass123"), login(env, "olga8", "pass123")
    assert adm.patch(f"/api/leads/{lid}", json={"admin_comment": "звонила"}).status_code == 200
    assert adm.patch(f"/api/leads/{lid}", json={"manager_comment": "x"}).status_code == 403
    assert man.patch(f"/api/leads/{lid}", json={"manager_comment": "перезвоню"}).status_code == 200
    assert man.patch(f"/api/leads/{lid}", json={"admin_comment": "x"}).status_code == 403
    assert man.patch(f"/api/leads/{lid}", json={"review": "всё понравилось"}).status_code == 200
    assert adm.patch(f"/api/leads/{lid}", json={"review": "отзыв на Картах"}).status_code == 403   # чужая заявка — только комментарий
    assert c.patch(f"/api/leads/{lid}", json={"admin_comment": "в", "manager_comment": "л"}).status_code == 200


def test_manager_stats_month(env):
    """Итоги менеджера: квалифицированные без «покататься» и «новых», конверсия, скорость обработки, качество."""
    c = login(env)
    olga = make_manager(c, "olga9", "Ольга")
    src = c.get("/api/meta").json()["sources"][0]["id"]
    clock.freeze(datetime(2026, 11, 10, 12, 0))
    mk = lambda ph: c.post("/api/leads", json={"phone": ph, "manager_id": olga}).json()["lead"]["id"]  # noqa: E731
    a, b, d, e = mk("+79260000901"), mk("+79260000902"), mk("+79260000903"), mk("+79260000904")
    m = login(env, "olga9", "pass123")
    clock.freeze(datetime(2026, 11, 10, 12, 10))
    m.patch(f"/api/leads/{a}", json={"name": "Аня", "source_id": src, "child_age": "7", "status": "бронь оплачена", "prepaid_amount": 5000,
                                     "holiday_date": "2026-11-20", "kids": "8", "adults": "6", "package": "Стандарт", "manager_comment": "ок",
                                     "booking_date": "2026-11-20", "booking_room": "Монако", "booking_time": "11:00", "booking_show": "Мафия"})
    clock.freeze(datetime(2026, 11, 10, 13, 0))
    m.patch(f"/api/leads/{b}", json={"name": "Боря", "source_id": src, "child_age": "9", "status": "думает"})
    m.patch(f"/api/leads/{d}", json={"status": "просто покататься"})
    c.post("/api/users", json={"login": "adm9", "name": "Админ", "role": "admin", "password": "pass123"})
    assert login(env, "adm9", "pass123").get("/api/manager-stats?month=2026-11").status_code == 200   # сводку видят все роли
    clock.freeze(datetime(2026, 11, 25, 12, 0))
    r = c.get("/api/manager-stats?month=2026-11").json()["cur"]
    o = next(x for x in r["managers"] if x["name"] == "Ольга")
    assert (o["leads"], o["qualified"], o["booked"], o["conversion"]) == (4, 2, 1, 50)
    assert o["processed"] == 2 and o["speed_median_min"] == 35 and o["fast_share"] == 100           # 10 и 60 минут
    assert o["holidays_past"] == 1 and o["review_share"] == 0
    assert 0 < o["quality"] < 100 and "участников" in o["often_missing"]
    m.patch(f"/api/leads/{a}", json={"review": "супер"})
    assert next(x for x in c.get("/api/manager-stats?month=2026-11").json()["cur"]["managers"] if x["name"] == "Ольга")["review_share"] == 100


def test_booking_telegram_one_live_message(env, monkeypatch):
    """Бронь — в чат; изменили — прежнее удаляется и приходит «изменена»; сняли — прежнее зачёркнуто."""
    from app import tg_booking
    sent = []
    monkeypatch.setenv("ZAYAVKI_TG_BOT_TOKEN", "t")
    monkeypatch.setenv("ZAYAVKI_TG_BOOKING_CHAT", "-1")
    monkeypatch.setattr(tg_booking, "send", lambda lead_id, text, old_id=None, old_text=None, cancel=False: sent.append((text, old_id, cancel)))
    c = login(env)
    olga = make_manager(c, "olga10", "Лиана")
    lid = c.post("/api/leads", json={"phone": "+79629311665", "name": "Константин", "manager_id": olga}).json()["lead"]["id"]
    c.patch(f"/api/leads/{lid}", json={"status": "бронь оплачена", "prepaid_amount": 5000, "package": "Премиум"})
    c.post(f"/api/leads/{lid}/tg-flush")
    assert sent == []                                                              # даты и комнаты ещё нет
    c.patch(f"/api/leads/{lid}", json={"booking_date": "2026-12-05", "booking_time": "14:30", "booking_room": "Барселона"})
    assert sent == []                                                              # пока карточка открыта — не шлём
    c.post(f"/api/leads/{lid}/tg-flush")                                           # закрыли карточку
    text = sent[-1][0]
    assert "🎉 Бронь" in text and "Менеджер: Лиана" in text and "Дата: 5 декабря" in text and "Время: 14:30–17:30" in text
    assert "Шоу: выбирают" in text and "Оплачено ✅ 5 000 ₽" in text and "Заказчик: Константин" in text and "Номер: +7 962 931-16-65" in text
    from app.db import session_scope
    from app.models import Lead
    with session_scope() as s:                                                     # будто Telegram вернул id сообщения
        s.get(Lead, lid).booking_msg_id = 77
    c.patch(f"/api/leads/{lid}", json={"admin_comment": "просто комментарий", "name": "Костя"})
    c.post(f"/api/leads/{lid}/tg-flush")
    assert len(sent) == 1                                                          # не бронь — молчим
    c.patch(f"/api/leads/{lid}", json={"booking_time": "16:00"})
    c.post(f"/api/leads/{lid}/tg-flush")
    text, old_id, cancel = sent[-1]
    assert old_id == 77 and not cancel and "🎉 Бронь</b> · ✏️ изменена" in text and "(было: 14:30–17:30)" in text
    c.post(f"/api/leads/{lid}/booking/delete")
    assert sent[-1][0] is None and sent[-1][2] is True                             # отмена: старое зачёркнуто


def test_booking_telegram_old_booking_without_message_is_silent(env, monkeypatch):
    """Старая бронь без сообщения в чате: поменяли шоу, пакет, перенесли дату или время — молчим."""
    from app import tg_booking
    from app.db import session_scope
    from app.models import Lead
    sent = []
    monkeypatch.setenv("ZAYAVKI_TG_BOT_TOKEN", "t")
    monkeypatch.setenv("ZAYAVKI_TG_BOOKING_CHAT", "-1")
    monkeypatch.setattr(tg_booking, "send", lambda lead_id, text, old_id=None, old_text=None, cancel=False: sent.append((text, old_id, cancel)))
    c = login(env)
    lid = c.post("/api/leads", json={"phone": "+79153777779", "name": "Наталья"}).json()["lead"]["id"]
    c.patch(f"/api/leads/{lid}", json={"status": "бронь оплачена", "package": "Премиум", "booking_date": "2026-12-05",
                                       "booking_time": "11:00", "booking_room": "Сингапур"})
    c.post(f"/api/leads/{lid}/tg-flush")
    assert len(sent) == 1                                                          # сообщение ушло, но id не запомнен — как у старой брони
    c.patch(f"/api/leads/{lid}", json={"booking_show": "Выберут на месте"})
    c.post(f"/api/leads/{lid}/tg-flush")
    assert len(sent) == 1                                                          # шоу — молчим
    with session_scope() as s:
        assert "Выберут на месте" in s.get(Lead, lid).booking_sent                 # запись обновилась
    c.patch(f"/api/leads/{lid}", json={"booking_time": "15:00", "booking_date": "2026-12-17"})
    c.post(f"/api/leads/{lid}/tg-flush")
    assert len(sent) == 1                                                          # перенос даты и времени — тоже молчим


def test_booking_telegram_post_edits_in_place(env, monkeypatch):
    """Бронь изменили — прежнее сообщение исправляется на месте, новое не шлём; не вышло исправить — шлём новое;
    отмена — прежнее зачёркивается."""
    from app import tg_booking
    from app.db import session_scope
    from app.models import Lead
    calls, broken = [], []

    def api(method, **p):
        calls.append((method, p))
        if method == "editMessageText" and broken:
            raise RuntimeError("сообщение удалили")
        return {"message_id": 501} if method == "sendMessage" else True
    monkeypatch.setattr(tg_booking, "_api", api)
    c = login(env)
    lid = c.post("/api/leads", json={"phone": "+79260001001"}).json()["lead"]["id"]
    tg_booking._post(lid, "новая", 77, "старая", cancel=False)
    assert [m for m, _ in calls] == ["editMessageText"] and calls[0][1]["message_id"] == 77 and calls[0][1]["text"] == "новая"
    with session_scope() as s:
        assert s.get(Lead, lid).booking_msg_id == 77
    calls.clear(); broken.append(1)
    tg_booking._post(lid, "новая", 77, "старая", cancel=False)
    assert [m for m, _ in calls] == ["editMessageText", "sendMessage"]
    with session_scope() as s:
        assert s.get(Lead, lid).booking_msg_id == 501
    calls.clear(); broken.clear()
    tg_booking._post(lid, None, 501, "старая", cancel=True)
    assert [m for m, _ in calls] == ["editMessageText"] and "<s>старая</s>" in calls[0][1]["text"] and "отменена" in calls[0][1]["text"]


def test_booking_telegram_mixed_package_note():
    from app.models import mixed_package
    assert mixed_package("Медиум + Премиум") and mixed_package("Стандарт ×2 + Медиум")
    assert not mixed_package("Медиум ×2") and not mixed_package("Премиум") and not mixed_package("")
    from datetime import date
    from app import tg_booking
    from app.models import Lead
    l = Lead(status="бронь оплачена", booking_date=date(2026, 12, 5), booking_time="14:30", booking_room="Барселона",
             package="Медиум + Премиум", phone_norm="79629311665", prepaid_amount=5000)
    assert tg_booking.snapshot(l)["package"] == "Медиум + Премиум (согласовано с Татьяной)"
    l.package = "Премиум ×2"
    assert tg_booking.snapshot(l)["package"] == "Премиум ×2"


def test_booking_several_rooms_and_long_party(env):
    """Одна бронь на 2 комнаты с одного времени и на 6 часов: журнал, правила, Telegram."""
    from app import tg_booking
    c = login(env)
    lid = c.post("/api/leads", json={"phone": "+79260001101", "name": "Компания"}).json()["lead"]["id"]
    c.patch(f"/api/leads/{lid}", json={"booking_date": "2026-12-02", "booking_time": "10:00",
                                       "booking_room": "Монако + Сингапур", "booking_hours": 6, "booking_show": "Мафия + Тесла-шоу"})
    j = c.get("/api/journal?date=2026-12-02").json()
    mine = [b for b in j["bookings"] if b["id"] == lid]
    assert sorted(b["room"] for b in mine) == ["Монако", "Сингапур"] and all(b["end"] == "16:00" and b["minutes"] == 360 for b in mine)
    assert c.get(f"/api/journal?date=2026-12-02&exclude_id={lid}").json()["bookings"] == []       # выбор брони в журнале
    chk = lambda q: c.get("/api/bookings/check?date=2026-12-02&" + q).json()["warnings"]  # noqa: E731
    assert any(w["level"] == "red" for w in chk("room=Монако&time=15:00"))                        # 6 часов: занято до 16:00
    assert any(w["level"] == "red" for w in chk("room=Монако&time=16:15"))                        # перерыв меньше 30 минут — нельзя
    assert any("согласование с Татьяной" in w["text"] for w in chk("room=Монако&time=16:30"))     # 30 минут — по согласованию
    assert not any(w["level"] == "red" for w in chk("room=Монако&time=17:00"))
    assert not any(w["level"] == "red" for w in chk(f"room=Монако%20%2B%20Сингапур&time=10:00&exclude_id={lid}"))  # свои комнаты не мешают
    w = chk("room=Барселона&time=10:00")                                                           # чужой старт в то же время — можно, с предупреждением
    assert w and {x["level"] for x in w} == {"yellow"} and "разница 30 минут" in w[0]["text"]
    lead = c.get(f"/api/leads/{lid}").json()["lead"]
    assert lead["booking_hours"] == 6
    from app.db import session_scope
    from app.models import Lead
    with session_scope() as s:
        l = s.get(Lead, lid)
        l.status, l.prepaid_amount = "бронь оплачена", 10000
        snap = tg_booking.snapshot(l)
    assert snap["room"] == "Монако + Сингапур" and snap["time"] == "10:00–16:00 (6 ч)" and snap["show"] == "Мафия + Тесла-шоу"



def test_booking_without_prepaid_held_24_hours(env):
    """Бронь без предоплаты держится сутки, потом «срок вышел»: другая бронь на это время — жёлтое предупреждение."""
    c = login(env)
    clock.freeze(datetime(2026, 12, 1, 12, 0))
    a = c.post("/api/leads", json={"phone": "+79260001201"}).json()["lead"]["id"]
    c.patch(f"/api/leads/{a}", json={"booking_date": "2026-12-05", "booking_time": "14:00", "booking_room": "Монако"})
    h = c.get(f"/api/leads/{a}").json()["lead"]["hold"]
    assert h["until"] == "2026-12-02T12:00" and not h["expired"] and h["left_hours"] == 24
    chk = lambda: c.get("/api/bookings/check?date=2026-12-05&room=Монако&time=15:00").json()["warnings"]  # noqa: E731
    assert any(w["level"] == "red" for w in chk())                                  # пока держим — занято
    clock.freeze(datetime(2026, 12, 2, 12, 30))
    j = [b for b in c.get("/api/journal?date=2026-12-05").json()["bookings"] if b["id"] == a][0]
    assert j["hold"]["expired"] and not j["paid"]
    w = chk()
    assert w and not any(x["level"] == "red" for x in w) and "сутки прошли" in w[0]["text"]
    c.patch(f"/api/leads/{a}", json={"prepaid_amount": 5000, "status": "бронь оплачена"})
    assert c.get(f"/api/leads/{a}").json()["lead"]["hold"] is None                  # оплатили — держим без срока
    assert any(x["level"] == "red" for x in chk())



def test_refusal_releases_booking_to_archive(env):
    """Отказ или нецелевой: время в журнале освобождается, бронь — в «Удалённые», вернуть можно."""
    c = login(env)
    lid = c.post("/api/leads", json={"phone": "+79260001301"}).json()["lead"]["id"]
    c.patch(f"/api/leads/{lid}", json={"booking_date": "2026-12-06", "booking_time": "10:00", "booking_room": "Монако"})
    c.patch(f"/api/leads/{lid}", json={"status": "нецелевой лид"})
    l = c.get(f"/api/leads/{lid}").json()["lead"]
    assert not l["booking_date"] and not l["booking_room"]
    assert [d for d in c.get("/api/bookings/deleted").json() if d["lead_id"] == lid]
    assert not any(w["level"] == "red" for w in c.get("/api/bookings/check?date=2026-12-06&room=Монако&time=10:00").json()["warnings"])



def test_weekend_two_rooms_one_booking_no_chain_warning(env):
    """Суббота: в Сингапуре уже есть 14:00; бронь Монако + Сингапур на 10:00 — без «двум комнатам не разойтись»."""
    c = login(env)
    a = c.post("/api/leads", json={"phone": "+79260001701"}).json()["lead"]["id"]
    c.patch(f"/api/leads/{a}", json={"booking_date": "2026-12-05", "booking_time": "14:00", "booking_room": "Сингапур"})
    w = c.get("/api/bookings/check?date=2026-12-05&room=Монако%20%2B%20Сингапур&time=10:00").json()["warnings"]
    assert w == []
    w = c.get("/api/bookings/check?date=2026-12-05&room=Монако&time=10:00").json()["warnings"]
    assert w and "стартовать одновременно" in w[0]["text"] and "10:30 или 11:00" in w[0]["text"]          # отдельная бронь другой компании — предупреждение остаётся


def test_booking_rooms_with_different_hours(env):
    """Одна бронь: Монако на 6 часов, Сингапур на 3 — журнал, правила и Telegram считают по комнатам."""
    from app import tg_booking
    from app.db import session_scope
    from app.models import Lead
    c = login(env)
    lid = c.post("/api/leads", json={"phone": "+79260001901"}).json()["lead"]["id"]
    c.patch(f"/api/leads/{lid}", json={"booking_date": "2026-12-09", "booking_time": "10:00", "booking_room": "Монако + Сингапур",
                                       "booking_hours": 6, "booking_room_hours": {"Монако": 6, "Сингапур": 3}})
    assert c.get(f"/api/leads/{lid}").json()["lead"]["booking_room_hours"] == {"Монако": 6, "Сингапур": 3}
    ends = {b["room"]: b["end"] for b in c.get("/api/journal?date=2026-12-09").json()["bookings"]}
    assert ends == {"Монако": "16:00", "Сингапур": "13:00"}
    red = lambda q: any(w["level"] == "red" for w in c.get("/api/bookings/check?date=2026-12-09&" + q).json()["warnings"])  # noqa: E731
    assert red("room=Монако&time=14:30") and not red("room=Сингапур&time=14:30")       # Сингапур свободен после 14:00
    assert not red(f"room=Монако%20%2B%20Сингапур&time=10:00&hours=Монако:6,Сингапур:3&exclude_id={lid}")
    with session_scope() as s:
        l = s.get(Lead, lid)
        l.status, l.prepaid_amount = "бронь оплачена", 5000
        snap = tg_booking.snapshot(l)
    assert snap["room"] == "Монако (6 ч) + Сингапур (3 ч)" and snap["time"] == "10:00–16:00 (6 ч)"



def test_short_gap_goes_to_telegram(env, monkeypatch):
    """Перерыв 30 минут между праздниками: бронь ставится, в Telegram — «согласовано с Татьяной»."""
    from app import tg_booking
    sent = []
    monkeypatch.setenv("ZAYAVKI_TG_BOT_TOKEN", "t")
    monkeypatch.setenv("ZAYAVKI_TG_BOOKING_CHAT", "-1")
    monkeypatch.setattr(tg_booking, "send", lambda lead_id, text, old_id=None, old_text=None, cancel=False: sent.append(text))
    c = login(env)
    a = c.post("/api/leads", json={"phone": "+79260002001"}).json()["lead"]["id"]
    c.patch(f"/api/leads/{a}", json={"booking_date": "2026-12-10", "booking_time": "10:00", "booking_room": "Монако"})
    b = c.post("/api/leads", json={"phone": "+79260002002"}).json()["lead"]["id"]
    c.patch(f"/api/leads/{b}", json={"booking_date": "2026-12-10", "booking_time": "13:30", "booking_room": "Монако",
                                     "status": "бронь оплачена", "prepaid_amount": 5000})
    c.post(f"/api/leads/{b}/tg-flush")
    assert "Перерыв между праздниками: 30 мин (согласовано с Татьяной)" in sent[-1]
    c.patch(f"/api/leads/{a}", json={"status": "бронь оплачена", "prepaid_amount": 5000})
    c.post(f"/api/leads/{a}/tg-flush")
    assert "Перерыв между праздниками" in sent[-1]                                 # и у соседней брони


def test_svodka_sold_vs_party_month(env):
    """Бронь оформлена в ноябре на праздник в декабре: в ноябре — «оформлено», в декабре — «праздников в месяце»."""
    c = login(env)
    olga = make_manager(c, "olga12", "Ольга")
    clock.freeze(datetime(2026, 11, 20, 12, 0))
    a = c.post("/api/leads", json={"phone": "+79260002201", "manager_id": olga}).json()["lead"]["id"]
    c.patch(f"/api/leads/{a}", json={"status": "бронь оплачена", "prepaid_amount": 5000,
                                     "booking_date": "2026-12-05", "booking_time": "10:00", "booking_room": "Монако"})
    b = c.post("/api/leads", json={"phone": "+79260002202", "manager_id": olga}).json()["lead"]["id"]
    c.patch(f"/api/leads/{b}", json={"booking_date": "2026-12-12", "booking_time": "10:00", "booking_room": "Монако"})
    c.patch(f"/api/leads/{b}", json={"status": "отказ", "refusal_reason": "дорого"})
    nov = c.get("/api/manager-stats?month=2026-11").json()["cur"]
    dec = c.get("/api/manager-stats?month=2026-12").json()["cur"]
    assert (nov["total"]["sold"], nov["total"]["sold_sum"], nov["total"]["party"]) == (1, 5000, 0)
    assert (dec["total"]["sold"], dec["total"]["party"], dec["total"]["leads"]) == (0, 1, 0)
    assert next(m for m in dec["managers"] if m["name"] == "Ольга")["party"] == 1
    assert nov["refusals"] == [["дорого", 1]] and nov["sources"][0]["leads"] == 2


def test_roles_senior_and_director(env):
    """Старший менеджер ведёт расписание и работает с заявками как менеджер; администратор расписание только смотрит;
    директор может всё, как разработчик."""
    c = login(env)
    for lg, role in (("sen1", "senior"), ("adm1", "admin"), ("dir1", "director")):
        assert c.post("/api/users", json={"login": lg, "name": lg, "role": role, "password": "pass123"}).status_code == 200
    sen, adm, dr = login(env, "sen1", "pass123"), login(env, "adm1", "pass123"), login(env, "dir1", "pass123")
    sid = next(u["id"] for u in c.get("/api/users").json() if u["login"] == "sen1")
    shift = {"manager_id": sid, "days": ["2026-12-01"], "on": True}
    assert sen.post("/api/shifts/bulk", json=shift).status_code == 200                       # старший — ведёт расписание
    assert adm.post("/api/shifts/bulk", json=shift).status_code == 403                       # администратор — только смотрит
    assert adm.get("/api/shifts?month=2026-12").status_code == 200
    assert sid in [m["id"] for m in c.get("/api/meta").json()["managers"]]                  # старший получает заявки
    lid = c.post("/api/leads", json={"phone": "+79260002301", "manager_id": sid}).json()["lead"]["id"]
    assert sen.get(f"/api/leads/{lid}").status_code == 200 and sen.get("/api/users").status_code == 403
    assert dr.get("/api/manager-stats?month=2026-11").status_code == 200                    # директор — как разработчик
    assert dr.post(f"/api/leads/{lid}/delete").status_code == 200
    assert adm.post("/api/users", json={"login": "x1", "name": "x", "role": "director", "password": "pass123"}).status_code == 403


def test_only_developer_changes_roles(env):
    """Роль существующего сотрудника меняет только разработчик; директор и администратор — нет."""
    c = login(env)
    for lg, role in (("m9", "manager"), ("dir9", "director"), ("adm9", "admin")):
        assert c.post("/api/users", json={"login": lg, "name": lg, "role": role, "password": "pass123"}).status_code == 200
    ids = {u["login"]: u["id"] for u in c.get("/api/users").json()}
    for lg in ("dir9", "adm9"):
        r = login(env, lg, "pass123").patch(f"/api/users/{ids['m9']}", json={"role": "senior"})
        assert r.status_code == 403
    assert c.patch(f"/api/users/{ids['m9']}", json={"role": "senior"}).json()["role"] == "senior"
    me = next(u for u in c.get("/api/users").json() if u["role"] == "owner")
    assert c.patch(f"/api/users/{me['id']}", json={"role": "manager"}).status_code == 422


def test_admin_manages_only_own_leads(env):
    """Администратор видит все заявки и брони, создаёт свои; в чужих — только комментарий администратора.
    Вкладки «Менеджеры» и «Источники» ему закрыты."""
    c = login(env)
    c.post("/api/users", json={"login": "adm7", "name": "Админ", "role": "admin", "password": "pass123"})
    adm = login(env, "adm7", "pass123")
    foreign = c.post("/api/leads", json={"phone": "+79260007001"}).json()["lead"]["id"]
    own = adm.post("/api/leads", json={"phone": "+79260007002", "name": "Свой", "source_id": 1}).json()["lead"]
    assert own["created_by_id"] is not None
    assert adm.get(f"/api/leads/{foreign}").status_code == 200                                  # смотреть можно
    assert adm.patch(f"/api/leads/{foreign}", json={"admin_comment": "перезвонить"}).status_code == 200
    for body in ({"name": "x"}, {"status": "думает"}, {"booking_date": "2026-12-05"}):
        assert adm.patch(f"/api/leads/{foreign}", json=body).status_code == 403
    assert adm.patch(f"/api/leads/{own['id']}", json={"status": "думает", "name": "Анна"}).status_code == 200
    adm.post(f"/api/leads/{foreign}/take")
    assert c.get(f"/api/leads/{foreign}").json()["lead"]["taken_at"] is None                    # чужую не «берёт»
    for url in ("/api/users",):
        assert adm.get(url).status_code == 403
    assert adm.post("/api/sources", json={"name": "Новый"}).status_code == 403


def test_employees_and_who_left_lead(env):
    """Администратор ведёт список сотрудников и в новой заявке обязан выбрать, кто её оставил."""
    c = login(env)
    c.post("/api/users", json={"login": "adm5", "name": "Админ", "role": "admin", "password": "pass123"})
    c.post("/api/users", json={"login": "man5", "name": "Мен", "role": "manager", "password": "pass123"})
    adm, man = login(env, "adm5", "pass123"), login(env, "man5", "pass123")
    assert adm.post("/api/leads", json={"phone": "+79260005001", "source_id": 1}).status_code == 200          # списка ещё нет — не требуем
    assert man.post("/api/employees", json={"name": "Иван Петров"}).status_code == 403
    eid = adm.post("/api/employees", json={"name": "Иван  Петров"}).json()["id"]
    assert adm.post("/api/employees", json={"name": "иван петров"}).status_code == 422       # дубль
    assert [e["name"] for e in man.get("/api/meta").json()["employees"]] == ["Иван Петров"]
    assert adm.post("/api/leads", json={"phone": "+79260005002", "source_id": 1}).status_code == 422          # не выбрал — нельзя
    lead = adm.post("/api/leads", json={"phone": "+79260005002", "employee_id": eid, "source_id": 1}).json()["lead"]
    assert lead["employee_id"] == eid
    assert man.post("/api/leads", json={"phone": "+79260005003"}).status_code == 200          # менеджеру поле не нужно
    adm.patch(f"/api/employees/{eid}", json={"active": False})
    assert adm.post("/api/leads", json={"phone": "+79260005004", "employee_id": eid, "source_id": 1}).status_code == 422


def test_board_groups_and_actions(env):
    """Доска: новая → после отмеченного действия «ждём клиента» → на другой день снова «нужно действие» → закрыта."""
    from app import clock
    c = login(env)
    mid = make_manager(c, "bm1", "Лиана")
    m = login(env, "bm1", "pass123")
    lid = c.post("/api/leads", json={"phone": "+79260008001", "manager_id": mid}).json()["lead"]["id"]
    get = lambda: next(l for l in m.get("/api/board").json()["leads"] if l["id"] == lid)
    assert get()["group"] == "new"
    assert m.post(f"/api/leads/{lid}/action", json={"kind": "fax", "result": "answered"}).status_code == 422
    r = m.post(f"/api/leads/{lid}/action", json={"kind": "wa", "result": "noanswer"}).json()["lead"]
    assert r["group"] == "wait" and r["actions_count"] == 1 and r["last_action"]["kind"] == "wa"
    m.post(f"/api/leads/{lid}/view", json={"seconds": 3})        # меньше 5 секунд не пишем
    m.post(f"/api/leads/{lid}/view", json={"seconds": 95})
    hist = m.get(f"/api/leads/{lid}").json()["history"]
    assert [h["new"] for h in hist if h["field"] == "viewed"] == ["95"]
    assert [(h["old"], h["new"]) for h in hist if h["field"] == "action"] == [("wa", "noanswer")]
    real = clock.now()
    c.put("/api/shifts", json={"day": (real + timedelta(days=1)).date().isoformat(), "manager_id": mid})
    import app.main as main_mod
    orig = main_mod.now
    main_mod.now = lambda: real + timedelta(days=1)
    try:
        assert get()["group"] == "act"                           # в следующую смену менеджера снова ждёт действия
        m.patch(f"/api/leads/{lid}", json={"status": "думает"})
        assert get()["group"] == "wait"                          # смена статуса — тоже работа
        m.patch(f"/api/leads/{lid}", json={"status": "отказ", "refusal_reason": "дорого"})
        assert get()["group"] == "closed"
    finally:
        main_mod.now = orig
    # администратор в чужой заявке действие не отмечает
    c.post("/api/users", json={"login": "adm8", "name": "А", "role": "admin", "password": "pass123"})
    assert login(env, "adm8", "pass123").post(f"/api/leads/{lid}/action", json={"kind": "tg", "result": "waiting"}).status_code == 403


def test_tg_overdue_and_schedule_alerts(env):
    """Напоминания: через 60 и 90 минут рабочего времени, ночью молчим, «✅ Взята» дописывается; воскресенье — расписание."""
    from app import tg_alerts
    from app.db import session_scope
    from app.models import Lead, Shift, User
    sent, edits = [], []
    def api(method, **kw):
        (sent if method == "sendMessage" else edits).append(kw)
        return {"message_id": len(sent)}
    assert tg_alerts.work_minutes(datetime(2026, 11, 28, 21, 30), datetime(2026, 11, 29, 10, 30)) == 60   # ночь не считается
    c = login(env)
    mid = make_manager(c, "bm7", "Лиана")
    c.patch(f"/api/users/{mid}", json={"telegram": "@liana_crazy"})
    lid = c.post("/api/leads", json={"phone": "+79268119113", "name": "Ксения", "manager_id": mid}).json()["lead"]["id"]
    t0 = datetime(2026, 11, 29, 8, 17)                       # пришла утром до открытия
    with session_scope() as s:
        s.get(Lead, lid).created_at = t0
    def tick(at):
        with session_scope() as s:
            tg_alerts.check_leads(s, at, api)
    tick(datetime(2026, 11, 29, 10, 59)); assert not sent      # рабочих минут 59
    tick(datetime(2026, 11, 29, 11, 0)); assert len(sent) == 1
    assert "не обработана 1 ч 00 мин" in sent[0]["text"] and "@liana_crazy" in sent[0]["text"] and "сегодня в 08:17" in sent[0]["text"]
    tick(datetime(2026, 11, 29, 11, 10)); assert len(sent) == 1
    tick(datetime(2026, 11, 29, 11, 30)); assert len(sent) == 2 and "Повторно" in sent[1]["text"]
    tick(datetime(2026, 11, 29, 13, 0)); assert len(sent) == 2   # больше двух не шлём
    m = login(env, "bm7", "pass123")
    m.post(f"/api/leads/{lid}/take")
    tick(datetime(2026, 11, 29, 13, 1))
    assert len(edits) == 2 and all("✅ Взята" in e["text"] and "Лиана" in e["text"] for e in edits)
    tick(datetime(2026, 11, 29, 13, 2)); assert len(edits) == 2
    # ночью новых напоминаний нет
    lid2 = c.post("/api/leads", json={"phone": "+79268119114"}).json()["lead"]["id"]
    with session_scope() as s:
        s.get(Lead, lid2).created_at = datetime(2026, 11, 29, 20, 0)
    tick(datetime(2026, 11, 29, 23, 30)); assert len(sent) == 2
    # расписание: воскресенье, на следующей неделе нет смен в пн и вт
    with session_scope() as s:
        for i in range(3, 8):                                          # ср 02.12 … вс 06.12
            s.add(Shift(day=datetime(2026, 11, 29).date() + timedelta(days=i), manager_id=mid))
    def sched(at):
        with session_scope() as s:
            tg_alerts.check_schedule(s, at, api)
    c.post("/api/users", json={"login": "dir7", "name": "Татьяна", "role": "director", "password": "pass123"})
    c.post("/api/users", json={"login": "sen7", "name": "Екатерина", "role": "senior", "password": "pass123"})
    sched(datetime(2026, 11, 29, 11, 0)); assert len(sent) == 2            # раньше 12:00 — нет
    sched(datetime(2026, 11, 29, 12, 5)); assert len(sent) == 3
    assert "Екатерина" in sent[2]["text"] and "Татьяна" not in sent[2]["text"]   # отмечаем только старшего менеджера
    assert "не полностью" in sent[2]["text"] and "пн 30.11" in sent[2]["text"] and "вт 01.12" in sent[2]["text"]
    sched(datetime(2026, 11, 29, 12, 6)); assert len(sent) == 3            # один раз
    sched(datetime(2026, 11, 28, 12, 5)); assert len(sent) == 3            # не воскресенье


def test_handover_new_lead_to_today_shift(env):
    """Новая заявка, не обработанная вчера, сама переходит менеджеру сегодняшней смены — с пометкой."""
    from app import clock
    from app.db import session_scope
    from app.models import Lead, Shift
    c = login(env)
    liana, kate = make_manager(c, "bm8", "Лиана"), make_manager(c, "bm9", "Екатерина")
    lid = c.post("/api/leads", json={"phone": "+79268110001", "manager_id": liana}).json()["lead"]["id"]
    done = c.post("/api/leads", json={"phone": "+79268110002", "manager_id": liana}).json()["lead"]["id"]
    login(env, "bm8", "pass123").post(f"/api/leads/{done}/take")            # эту взяли — её не трогаем
    real = clock.now()
    with session_scope() as s:
        for i in (lid, done):
            s.get(Lead, i).created_at = real - timedelta(days=1)
        s.add(Shift(day=__import__("app.assign", fromlist=["shift_day"]).shift_day(real), manager_id=kate))
    leads = {l["id"]: l for l in c.get("/api/board").json()["leads"]}
    assert leads[lid]["manager"] == "Екатерина" and leads[lid]["moved_from"] == "Лиана" and leads[lid]["moved_at"]
    assert leads[done]["manager"] == "Лиана" and leads[done]["moved_at"] is None
    hist = c.get(f"/api/leads/{lid}").json()["history"]
    assert [(h["old"], h["new"]) for h in hist if h["field"] == "handover"] == [("Лиана", "Екатерина")]
    c.get("/api/board")                                                      # повторно не переносит
    assert len([h for h in c.get(f"/api/leads/{lid}").json()["history"] if h["field"] == "handover"]) == 1


def test_table_view_allowed_only_by_developer(env):
    """Вид «Таблица» менеджеру разрешает только разработчик."""
    c = login(env)
    mid = make_manager(c, "bm11", "Лиана")
    c.post("/api/users", json={"login": "dir11", "name": "Дир", "role": "director", "password": "pass123"})
    m = login(env, "bm11", "pass123")
    assert m.get("/api/me").json()["allow_table"] is False
    assert login(env, "dir11", "pass123").patch(f"/api/users/{mid}", json={"allow_table": True}).status_code == 403
    assert c.patch(f"/api/users/{mid}", json={"allow_table": True}).status_code == 200
    assert m.get("/api/me").json()["allow_table"] is True


def test_settings_toggle_telegram_alerts(env):
    """Вкладка «Настройки»: только разработчик; выключенные напоминания не отправляются."""
    from app import tg_alerts
    from app.db import session_scope
    from app.models import Lead
    c = login(env)
    c.post("/api/users", json={"login": "dir12", "name": "Дир", "role": "director", "password": "pass123"})
    assert login(env, "dir12", "pass123").get("/api/settings").status_code == 403
    assert all(x["on"] for x in c.get("/api/settings").json())
    assert c.put("/api/settings", json={"nope": True}).status_code == 422
    assert {x["key"]: x["on"] for x in c.put("/api/settings", json={"tg_overdue": False}).json()}["tg_overdue"] is False
    lid = c.post("/api/leads", json={"phone": "+79268111212"}).json()["lead"]["id"]
    with session_scope() as s:
        s.get(Lead, lid).created_at = datetime(2026, 11, 29, 8, 0)
    sent = []
    with session_scope() as s:
        tg_alerts.check_leads(s, datetime(2026, 11, 29, 12, 0), lambda m, **kw: sent.append(kw) or {"message_id": 1})
    assert not sent
    c.put("/api/settings", json={"tg_overdue": True})
    with session_scope() as s:
        tg_alerts.check_leads(s, datetime(2026, 11, 29, 12, 0), lambda m, **kw: sent.append(kw) or {"message_id": 1})
    assert len(sent) == 1


def test_sound_off_only_for_staff(env):
    """Звук выключают себе разработчик, директор и администратор; банкетный менеджер — нет."""
    c = login(env)
    make_manager(c, "bm13", "Лиана")
    c.post("/api/users", json={"login": "adm13", "name": "Адм", "role": "admin", "password": "pass123"})
    assert login(env, "bm13", "pass123").patch("/api/me", json={"sound_off": True}).status_code == 403
    adm = login(env, "adm13", "pass123")
    assert adm.patch("/api/me", json={"sound_off": True}).json()["sound_off"] is True
    assert adm.get("/api/me").json()["sound_off"] is True
    assert c.patch("/api/me", json={"sound_off": True}).json()["sound_off"] is True


def test_repeat_client_prefill_rules(env):
    """Из прошлой заявки всегда берём имя и связь; возраст, участников и пакет — только если тот же праздник ещё обсуждаем."""
    from app.db import session_scope
    from app.models import Lead
    c = login(env)
    old = c.post("/api/leads", json={"phone": "+79261230001", "name": "Анна", "contact_channel": "WhatsApp", "child_age": "8", "package": "Премиум"}).json()["lead"]["id"]
    c.patch(f"/api/leads/{old}", json={"status": "нецелевой лид"})
    with session_scope() as s:
        s.get(Lead, old).created_at -= timedelta(days=3)
    new = c.post("/api/leads", json={"phone": "+79261230001"}).json()["lead"]
    assert new["name"] == "Анна" and new["contact_channel"] == "WhatsApp"
    assert not new["child_age"] and not new["package"]                       # закрытая — другой праздник
    assert new["prev"]["copied"] == ["name", "contact_channel"]
    open_ = c.post("/api/leads", json={"phone": "+79261230002", "name": "Олег", "child_age": "9", "package": "Медиум"}).json()["lead"]["id"]
    c.patch(f"/api/leads/{open_}", json={"status": "думает"})
    with session_scope() as s:
        s.get(Lead, open_).created_at -= timedelta(days=5)
    new2 = c.post("/api/leads", json={"phone": "+79261230002"}).json()["lead"]
    assert new2["child_age"] == "9" and new2["package"] == "Медиум"           # тот же праздник ещё обсуждаем


def test_repeat_after_closed_goes_to_shift_manager(env):
    """После закрытой заявки повторная — новая и уходит менеджеру смены, а не прежнему."""
    c = login(env)
    liana, kate = make_manager(c, "bm21", "Лиана"), make_manager(c, "bm22", "Екатерина")
    clock.freeze(datetime(2026, 11, 5, 12, 0))
    old = c.post("/api/leads", json={"phone": "+79261239901", "manager_id": liana}).json()["lead"]["id"]
    c.patch(f"/api/leads/{old}", json={"status": "нецелевой лид"})
    c.put("/api/shifts", json={"day": "2026-11-06", "manager_id": kate})
    clock.freeze(datetime(2026, 11, 6, 12, 0))
    r = c.post("/api/leads", json={"phone": "+79261239901"}).json()
    assert r["lead"]["id"] != old and r["lead"]["manager"] == "Екатерина"


def test_repeat_merge_rules_by_status(env):
    """Объединение: ожидание — 30 дней; бронь — до дня праздника; отказ/нецелевой/покататься — новая заявка с пометкой."""
    from app.db import session_scope
    from app.models import Lead
    c = login(env)
    clock.freeze(datetime(2026, 11, 5, 12, 0))
    def case(phone, status, shift_days, **extra):
        lid = c.post("/api/leads", json={"phone": phone}).json()["lead"]["id"]
        with session_scope() as s:
            l = s.get(Lead, lid)
            l.status = status
            for k, v in extra.items():
                setattr(l, k, v)
        clock.freeze(datetime(2026, 11, 5, 12, 0) + timedelta(days=shift_days))
        r = c.post("/api/leads", json={"phone": phone}).json()["lead"]
        clock.freeze(datetime(2026, 11, 5, 12, 0))
        return r["id"] == lid, r
    assert case("+79261110101", "думает", 20)[0]                          # ожидание, 20 дней — объединяем
    assert not case("+79261110102", "думает", 40)[0]                      # больше 30 дней — новая
    from datetime import date
    assert case("+79261110103", "бронь оплачена", 10, booking_date=date(2026, 11, 15))[0]      # в день праздника
    assert not case("+79261110104", "бронь оплачена", 11, booking_date=date(2026, 11, 15))[0]  # после праздника
    for i, st in enumerate(("отказ", "нецелевой лид", "просто покататься")):
        merged, r = case(f"+7926111020{i}", st, 3)
        assert not merged and r["prev"] and r["prev"]["status"] == st                 # новая, но с пометкой
    merged, r = case("+79261110301", "отказ", 45)
    assert not merged and r["prev"] is None                                            # старше 30 дней — без пометки


def test_developer_can_hide_table_for_himself(env):
    c = login(env)
    me = c.get("/api/me").json()
    assert me["allow_table"] is True
    assert c.patch(f"/api/users/{me['id']}", json={"allow_table": False}).status_code == 200
    assert c.get("/api/me").json()["allow_table"] is False
    c.patch(f"/api/users/{me['id']}", json={"allow_table": True})
    assert c.get("/api/me").json()["allow_table"] is True


def test_adult_fee_waiver_resets_when_adults_change(env):
    """Доплату за сопровождающих убрали крестиком (метка) — при новом числе сопровождающих метка снимается."""
    c = login(env)
    lid = c.post("/api/leads", json={"phone": "+79260000311", "adults": "9"}).json()["lead"]["id"]
    tag = "без доплаты за сопровождающих"
    assert tag in c.patch(f"/api/leads/{lid}", json={"tags": tag}).json()["lead"]["tags"]
    assert tag in c.patch(f"/api/leads/{lid}", json={"kids": "8"}).json()["lead"]["tags"]     # другие поля метку не трогают
    assert tag not in c.patch(f"/api/leads/{lid}", json={"adults": "8"}).json()["lead"]["tags"]



def test_prepaid_toggled_off_before_close_sends_nothing(env, monkeypatch):
    """Поставили 5 000 и сразу сняли, не закрывая карточку, — в Telegram ничего не уходит."""
    from app import tg_booking
    sent = []
    monkeypatch.setenv("ZAYAVKI_TG_BOT_TOKEN", "t")
    monkeypatch.setenv("ZAYAVKI_TG_BOOKING_CHAT", "-1")
    monkeypatch.setattr(tg_booking, "send", lambda *a, **kw: sent.append(a))
    c = login(env)
    lid = c.post("/api/leads", json={"phone": "+79629310001", "name": "Тест"}).json()["lead"]["id"]
    c.patch(f"/api/leads/{lid}", json={"booking_date": "2026-12-12", "booking_time": "12:00", "booking_room": "Монако"})
    c.patch(f"/api/leads/{lid}", json={"status": "бронь оплачена", "prepaid_amount": 5000})
    c.patch(f"/api/leads/{lid}", json={"status": "думает", "prepaid_amount": ""})
    c.post(f"/api/leads/{lid}/tg-flush")
    assert sent == []


def test_refusal_and_nontarget_reasons(env):
    """Причина и «Подробнее» — у отказа и нецелевого, каждый из своего списка; другой статус — стираются."""
    c = login(env)
    meta = c.get("/api/meta").json()
    assert "не устроили условия" in meta["refusal_reasons"] and "спам, номер не работает" in meta["nontarget_reasons"]
    lid = c.post("/api/leads", json={"phone": "+79629311680", "name": "Анна"}).json()["lead"]["id"]
    r = c.patch(f"/api/leads/{lid}", json={"status": "отказ", "refusal_reason": "выбрали другое место", "refusal_note": "аквапарк"}).json()["lead"]
    assert (r["refusal_reason"], r["refusal_note"]) == ("выбрали другое место", "аквапарк")
    r = c.patch(f"/api/leads/{lid}", json={"status": "нецелевой лид"}).json()["lead"]
    assert r["refusal_reason"] == "" and r["refusal_note"] == "аквапарк"          # причина из чужого списка — стёрта
    r = c.patch(f"/api/leads/{lid}", json={"refusal_reason": "спам, номер не работает", "refusal_note": "номер не обслуживается"}).json()["lead"]
    assert r["refusal_reason"] == "спам, номер не работает"
    r = c.patch(f"/api/leads/{lid}", json={"status": "думает"}).json()["lead"]
    assert r["refusal_reason"] == "" and r["refusal_note"] == ""


def test_manual_lead_telegram(env, monkeypatch):
    """Заявку завели вручную — сообщение в чат; ползунок в «Настройках» выключает; повтор (слияние) — без сообщения."""
    from app import tg_booking
    sent = []
    monkeypatch.setenv("ZAYAVKI_TG_BOT_TOKEN", "t")
    monkeypatch.setenv("ZAYAVKI_TG_BOOKING_CHAT", "-1")
    monkeypatch.setattr(tg_booking, "_bg", lambda text, lead_id=None, merged=None: sent.append(text))
    monkeypatch.setattr(tg_booking.threading, "Thread", lambda target, args, daemon: type("T", (), {"start": lambda self: target(*args)})())
    c = login(env)
    olga = make_manager(c, "olga11", "Лиана")
    c.post("/api/leads", json={"phone": "+79629311670", "name": "Марина", "manager_id": olga, "admin_comment": "ДР 12 декабря, 9 детей"})
    assert len(sent) == 1 and "добавлена вручную" in sent[0] and "Марина" in sent[0] and "Лиана" in sent[0] and "9 детей" in sent[0]
    c.post("/api/leads", json={"phone": "+79629311670", "name": "Марина"})              # тот же клиент — слияние
    assert len(sent) == 1
    c.put("/api/settings", json={"tg_manual": False})
    c.post("/api/leads", json={"phone": "+79629311671", "name": "Ирина", "manager_id": olga})
    assert len(sent) == 1


def test_new_lead_message_and_reaction(env, monkeypatch):
    """Новая заявка с сайта и вручную — сообщение в чат, id запоминается; взяли в работу — бот ставит 💯
    только на это сообщение (не на напоминания «не обработана»). «Взяли» без статуса и удаление — не считается."""
    from app import tg_alerts, tg_booking
    from app.db import session_scope
    from app.models import Lead
    monkeypatch.setenv("ZAYAVKI_TG_BOT_TOKEN", "t")
    monkeypatch.setenv("ZAYAVKI_TG_BOOKING_CHAT", "-1")
    calls = []
    def api(method, **kw):
        calls.append((method, kw))
        return {"message_id": 100 + len(calls)}
    monkeypatch.setattr(tg_booking, "_api", api)
    monkeypatch.setattr(tg_booking.threading, "Thread", lambda target, args, daemon: type("T", (), {"start": lambda self: target(*args)})())
    c = login(env)
    mid = make_manager(c, "bm9", "Лиана")
    r = c.post("/api/intake?site=tilda-vnukovo", headers={"x-intake-token": "in-tok"},
               data={"phone": "+7 926 811-91-20", "name": "Ксения", "comment": "ДР 14 декабря"}).json()
    site_id = r["id"]
    assert calls[-1][0] == "sendMessage" and "Новая заявка — Сайт Внуково Crazy Drift" in calls[-1][1]["text"] and "Ксения" in calls[-1][1]["text"]
    man_id = c.post("/api/leads", json={"phone": "+79268119121", "name": "Ольга", "manager_id": mid}).json()["lead"]["id"]
    assert "добавлена вручную" in calls[-1][1]["text"]
    with session_scope() as s:
        assert s.get(Lead, site_id).new_msg_id == 101 and s.get(Lead, man_id).new_msg_id == 102
        s.get(Lead, site_id).overdue_tg = '{"msgs": [[555, "‼️ Заявка не обработана"]], "done": false}'
    def tick():
        with session_scope() as s:
            tg_alerts.check_leads(s, datetime(2026, 11, 5, 23, 0), tg_alerts_api)
    reacts = []
    def tg_alerts_api(method, **kw):
        if method == "setMessageReaction":
            reacts.append((kw["message_id"], kw["reaction"]))
        return {"message_id": 1}
    tick(); assert reacts == []                               # ещё не трогали
    clock.freeze(clock.now() + timedelta(minutes=1))
    c.post(f"/api/leads/{site_id}/take")                     # взяли — уже в работе
    tick()
    assert [m for m, _ in reacts] == [101] and "💯" in reacts[0][1]
    tick(); assert len(reacts) == 1                           # один раз
    c.post(f"/api/leads/{man_id}/delete")                     # удалили — не обработана
    tick(); assert len(reacts) == 1
    c.put("/api/settings", json={"tg_site": False})
    n = len(calls)
    c.post("/api/intake?site=tilda-vnukovo", headers={"x-intake-token": "in-tok"}, data={"phone": "+79268119122"})
    assert len(calls) == n


def test_booked_incomplete_needs_action(env):
    """Оплаченная бронь, где заполнено не всё, — в «Нужно действие»; заполнили всё — в «Закрыты»."""
    c = login(env)
    src = c.get("/api/meta").json()["sources"][0]["id"]
    lid = c.post("/api/leads", json={"phone": "+79629311690", "name": "Ольга"}).json()["lead"]["id"]
    r = c.patch(f"/api/leads/{lid}", json={"status": "бронь оплачена", "prepaid_amount": 5000}).json()["lead"]
    assert r["group"] == "act" and "дата" in r["booking_missing"] and "шоу" not in r["booking_missing"]
    assert any(x["id"] == lid and x["group"] == "act" for x in c.get("/api/board").json()["leads"])
    r = c.patch(f"/api/leads/{lid}", json={"source_id": src, "child_age": "7", "kids": "9", "adults": "7", "booking_date": "2026-12-12",
                                           "booking_time": "14:00", "booking_room": "Монако", "package": "Стандарт", "booking_show": "Игровой бум"}).json()["lead"]
    assert r["group"] == "closed" and r["booking_missing"] == []


def test_repeat_is_new_and_visible_to_shift_manager(env):
    """Повтор влился в заявку Лианы — заявка в «Новых»; её видит и менеджер сегодняшней смены (Егор),
    он может отметить действие и написать комментарий, но не менять поля; после действия — уходит из «Новых», остаётся за Лианой."""
    from app import clock
    from datetime import datetime
    c = login(env)
    liana, egor = make_manager(c, "liana7", "Лиана"), make_manager(c, "egor7", "Егор")
    c.put("/api/shifts", json={"day": "2026-11-05", "manager_id": liana})
    c.put("/api/shifts", json={"day": "2026-11-06", "manager_id": egor})
    h = {"x-intake-token": "in-tok"}
    first = c.post("/api/intake?site=site", headers=h, json={"phone": "+7 999 999-99-98", "name": "Тест"}).json()
    lc = login(env, "liana7", "pass123")
    lc.patch(f"/api/leads/{first['id']}", json={"status": "Перестал отвечать"})
    clock.freeze(datetime(2026, 11, 6, 12, 0))
    again = c.post("/api/intake?site=site", headers=h, json={"phone": "+7 999 999-99-98"}).json()
    assert again["merged"]
    ec = login(env, "egor7", "pass123")
    row = [x for x in ec.get("/api/board").json()["leads"] if x["id"] == first["id"]]
    assert row and row[0]["group"] == "new" and row[0]["again"] and row[0]["manager"] == "Лиана"
    assert ec.patch(f"/api/leads/{first['id']}", json={"status": "думает"}).status_code == 403
    assert ec.patch(f"/api/leads/{first['id']}", json={"manager_comment": "перезвонил, думает"}).status_code == 200
    r = ec.post(f"/api/leads/{first['id']}/action", json={"kind": "call", "result": "answered"})
    assert r.status_code == 200, r.text
    lead = r.json()["lead"]
    assert lead["group"] != "new" and lead["manager"] == "Лиана"
    assert not [x for x in ec.get("/api/board").json()["leads"] if x["id"] == first["id"]]       # Егору больше не видна


def test_site_repeat_goes_to_telegram(env, monkeypatch):
    """Тот же номер с сайта, прежняя заявка в ожидании — заявка вливается в прежнюю, а в чат приходит «Клиент написал ещё раз»."""
    from app import tg_booking
    sent = []
    monkeypatch.setenv("ZAYAVKI_TG_BOT_TOKEN", "t")
    monkeypatch.setenv("ZAYAVKI_TG_BOOKING_CHAT", "-1")
    monkeypatch.setattr(tg_booking, "_bg", lambda text, lead_id=None, merged=None: sent.append(text))
    monkeypatch.setattr(tg_booking.threading, "Thread", lambda target, args, daemon: type("T", (), {"start": lambda self: target(*args)})())
    c = login(env)
    h = {"x-intake-token": "in-tok"}
    first = c.post("/api/intake?site=site", headers=h, json={"phone": "+7 999 999-99-99", "name": "Тест"}).json()
    c.patch(f"/api/leads/{first['id']}", json={"status": "Перестал отвечать"})
    again = c.post("/api/intake?site=site", headers=h, json={"phone": "+7 999 999-99-99", "name": "Тест"}).json()
    assert again["merged"] and again["id"] == first["id"]
    assert len(sent) == 2 and "Новая заявка" in sent[0] and "Клиент написал ещё раз" in sent[1] and "обращений: 2" in sent[1]


def test_show_needed_on_last_shift_before_party(env):
    """Бронь без шоу — в «Закрыты»; в последнюю смену менеджера перед праздником — снова в «Нужно действие», «Дозаполнить: шоу»."""
    from app import clock
    c = login(env)
    mid = make_manager(c, "bm6", "Лиана")
    for d in ("2026-12-03", "2026-12-04"):
        c.put("/api/shifts", json={"day": d, "manager_id": mid})
    src = c.get("/api/meta").json()["sources"][0]["id"]
    lid = c.post("/api/leads", json={"phone": "+79162716765", "name": "Жанна", "manager_id": mid}).json()["lead"]["id"]
    full = {"status": "бронь оплачена", "prepaid_amount": 5000, "source_id": src, "child_age": "7", "kids": "9", "adults": "7",
            "booking_date": "2026-12-06", "booking_time": "14:00", "booking_room": "Монако", "package": "Стандарт"}
    assert c.patch(f"/api/leads/{lid}", json=full).json()["lead"]["group"] == "closed"
    for day, group in (("2026-12-03", "closed"), ("2026-12-04", "act"), ("2026-12-05", "act"), ("2026-12-07", "closed")):
        clock.freeze(datetime.fromisoformat(day + "T12:00"))
        r = c.get(f"/api/leads/{lid}").json()["lead"]
        assert r["group"] == group, (day, r["group"])
        assert ("шоу" in r["booking_missing"]) == (group == "act")
    clock.freeze(datetime(2026, 12, 4, 12, 0))
    assert c.patch(f"/api/leads/{lid}", json={"booking_show": "Игровой бум"}).json()["lead"]["group"] == "closed"


def test_closed_goes_to_day_of_status(env):
    """Заявка за ноябрь, отказ поставили в декабре — в «Закрыты» за декабрь, а не за ноябрь."""
    from app import clock
    c = login(env)
    lid = c.post("/api/leads", json={"phone": "+79853631881", "name": "Гиля"}).json()["lead"]["id"]   # 05.11
    clock.freeze(datetime(2026, 12, 1, 12, 20))
    c.patch(f"/api/leads/{lid}", json={"status": "отказ", "refusal_reason": "не подходит формат"})
    dec = c.get("/api/board", params={"date_from": "2026-12-01", "date_to": "2026-12-01"}).json()["leads"]
    nov = c.get("/api/board", params={"date_from": "2026-11-01", "date_to": "2026-11-30"}).json()["leads"]
    assert [x["group"] for x in dec if x["id"] == lid] == ["closed"]
    assert not [x for x in nov if x["id"] == lid]


def test_owner_only_unknown_source(env):
    """«Не определено» в канале ставит только владелец; менеджеру — 403."""
    c = login(env)
    src = [x for x in c.get("/api/meta").json()["sources"] if x["name"] == "Не определено"][0]["id"]
    mid = make_manager(c, "bm5", "Лиана")
    lid = c.post("/api/leads", json={"phone": "+79162716700", "name": "Жанна", "manager_id": mid}).json()["lead"]["id"]
    mc = login(env, "bm5", "pass123")
    assert mc.patch(f"/api/leads/{lid}", json={"source_id": src}).status_code == 403
    assert c.patch(f"/api/leads/{lid}", json={"source_id": src}).json()["lead"]["source_id"] == src


def test_site_people_become_numbers(env):
    """С сайта «До 7 — входит в пакет» → участников 7; возраст «7 лет» → 7."""
    c = login(env)
    r = c.post("/api/intake?site=site", headers={"x-intake-token": "in-tok"},
               json={"phone": "+79161168400", "kids": "До 7 — входит в пакет", "age": "7 лет"}).json()
    lead = c.get(f"/api/leads/{r['id']}").json()["lead"]
    assert (lead["kids"], lead["child_age"]) == ("7", "7")


def test_booking_shows_in_month_of_payment_only(env):
    """Ноябрьская бронь (оплачена 05.11, праздник 20.12): дозаполнили канал в декабре — она всё равно в ноябре,
    ни в дне правки, ни в дне праздника её нет (Андрей, 01.12)."""
    from app import clock
    c = login(env)
    src = c.get("/api/meta").json()["sources"][0]["id"]
    lid = c.post("/api/leads", json={"phone": "+79161168431", "name": "Ирина"}).json()["lead"]["id"]          # 05.11
    c.patch(f"/api/leads/{lid}", json={"status": "бронь оплачена", "prepaid_amount": 5000, "prepaid_at": "2026-11-05", "child_age": "7",
                                       "kids": "9", "adults": "7", "booking_date": "2026-12-20", "booking_time": "14:00",
                                       "booking_room": "Монако", "package": "Стандарт"})
    clock.freeze(datetime(2026, 12, 1, 13, 5))
    assert c.patch(f"/api/leads/{lid}", json={"source_id": src}).json()["lead"]["group"] == "closed"
    def days(a, b):
        return [x["id"] for x in c.get("/api/board", params={"date_from": a, "date_to": b}).json()["leads"]]
    assert lid in days("2026-11-01", "2026-11-30")        # месяц оплаты
    assert lid not in days("2026-12-01", "2026-12-01")    # сегодня поменяли — не в счёт
    assert lid not in days("2026-12-01", "2026-12-31")    # праздник в декабре — не в счёт


def test_first_touch_status(env):
    """Новая заявка: «Отправил СМС → жду ответа» — статус сам «написали, ждём ответа», заявка в «Ждём клиента»; «ответил» — статус не трогаем."""
    c = login(env)
    lid = c.post("/api/leads", json={"phone": "+79262651166"}).json()["lead"]["id"]
    r = c.post(f"/api/leads/{lid}/action", json={"kind": "sms", "result": "waiting"}).json()["lead"]
    assert r["status"] == "написали, ждём ответа" and r["group"] == "wait"
    lid2 = c.post("/api/leads", json={"phone": "+79262651167"}).json()["lead"]["id"]
    assert c.post(f"/api/leads/{lid2}/action", json={"kind": "call", "result": "answered"}).json()["lead"]["status"] == "новая"


def test_first_touch_from_comment(env):
    """Новая заявка, менеджер пишет «В максе закрытый аккаунт, написала смс» — статус сам «написали, ждём ответа».
    «Позвонила, договорились на субботу» — не трогаем. Не новая — не трогаем."""
    c = login(env)
    a = c.post("/api/leads", json={"phone": "+79262651170"}).json()["lead"]["id"]
    r = c.patch(f"/api/leads/{a}", json={"manager_comment": "В максе закрытый аккаунт, написала смс, в тг была последний раз в апреле"}).json()["lead"]
    assert r["status"] == "написали, ждём ответа"
    b = c.post("/api/leads", json={"phone": "+79262651171"}).json()["lead"]["id"]
    assert c.patch(f"/api/leads/{b}", json={"manager_comment": "Позвонила, договорились на субботу"}).json()["lead"]["status"] == "новая"
    d = c.post("/api/leads", json={"phone": "+79262651172"}).json()["lead"]["id"]
    c.patch(f"/api/leads/{d}", json={"status": "думает"})
    assert c.patch(f"/api/leads/{d}", json={"manager_comment": "не берёт трубку"}).json()["lead"]["status"] == "думает"


def test_reaction_on_marked_action_and_on_repeat(env, monkeypatch):
    """💯 ставится и когда статус «новая», но отметили действие («СМС · жду ответа»); повтор — новое сообщение и своя реакция."""
    from app import tg_alerts, tg_booking
    from app.db import session_scope
    monkeypatch.setenv("ZAYAVKI_TG_BOT_TOKEN", "t")
    monkeypatch.setenv("ZAYAVKI_TG_BOOKING_CHAT", "-1")
    calls = []
    def api(method, **kw):
        calls.append((method, kw))
        return {"message_id": 200 + len(calls)}
    monkeypatch.setattr(tg_booking, "_api", api)
    monkeypatch.setattr(tg_booking.threading, "Thread", lambda target, args, daemon: type("T", (), {"start": lambda self: target(*args)})())
    c = login(env)
    h = {"x-intake-token": "in-tok"}
    lid = c.post("/api/intake?site=site", headers=h, json={"phone": "+79262651164"}).json()["id"]
    first = calls[-1]
    clock.freeze(clock.now() + timedelta(minutes=1))
    assert c.post(f"/api/leads/{lid}/action", json={"kind": "sms", "result": "waiting"}).status_code == 200
    with session_scope() as s:
        tg_alerts.react_processed(s, api)
    assert calls[-1][0] == "setMessageReaction"
    # повтор: новое сообщение, реакция только после работы с ним
    clock.freeze(datetime(2026, 11, 5, 13, 0))
    c.post("/api/intake?site=site", headers=h, json={"phone": "+79262651164"})
    n = len(calls)
    with session_scope() as s:
        tg_alerts.react_processed(s, api)
    assert len(calls) == n                                   # ещё не работали
    clock.freeze(datetime(2026, 11, 5, 13, 5))
    c.post(f"/api/leads/{lid}/action", json={"kind": "call", "result": "answered"})
    with session_scope() as s:
        tg_alerts.react_processed(s, api)
    assert calls[-1][0] == "setMessageReaction" and calls[-1][1]["message_id"] != first and len(calls) == n + 1


def test_reaction_100_for_comment(env, monkeypatch):
    """Статуса нет, но написали комментарий — 💯, один раз."""
    from app import tg_alerts, tg_booking
    from app.db import session_scope
    monkeypatch.setenv("ZAYAVKI_TG_BOT_TOKEN", "t")
    monkeypatch.setenv("ZAYAVKI_TG_BOOKING_CHAT", "-1")
    calls = []
    def api(method, **kw):
        calls.append((method, kw))
        return {"message_id": 300 + len(calls)}
    monkeypatch.setattr(tg_booking, "_api", api)
    monkeypatch.setattr(tg_booking.threading, "Thread", lambda target, args, daemon: type("T", (), {"start": lambda self: target(*args)})())
    c = login(env)
    lid = c.post("/api/intake?site=site", headers={"x-intake-token": "in-tok"}, json={"phone": "+79262651165"}).json()["id"]
    with session_scope() as s:
        tg_alerts.react_processed(s, api)
    assert calls[-1][0] == "sendMessage"
    clock.freeze(clock.now() + timedelta(minutes=1))
    c.patch(f"/api/leads/{lid}", json={"manager_comment": "В максе закрытый аккаунт, написала смс"})
    with session_scope() as s:
        tg_alerts.react_processed(s, api)
        tg_alerts.react_processed(s, api)
    assert [x[1]["reaction"] for x in calls if x[0] == "setMessageReaction"] == ['[{"type": "emoji", "emoji": "💯"}]']


def test_backfill_first_touch_for_old_actions(env):
    """Старые заявки: действие «не ответил / жду ответа» отмечено, статус «новая» — при запуске ставится голубь."""
    from app.db import session_scope
    from app.main import backfill_first_touch
    from app.models import Lead
    c = login(env)
    a = c.post("/api/leads", json={"phone": "+79262651180"}).json()["lead"]["id"]
    b = c.post("/api/leads", json={"phone": "+79262651181"}).json()["lead"]["id"]
    with session_scope() as s:
        for lid, res in ((a, "waiting"), (b, "answered")):
            l = s.get(Lead, lid)
            l.last_action_at, l.last_action_kind, l.last_action_result, l.status = datetime(2026, 11, 5, 11, 0), "sms", res, "новая"
    with session_scope() as s:
        backfill_first_touch(s)
    assert c.get(f"/api/leads/{a}").json()["lead"]["status"] == "написали, ждём ответа"
    assert c.get(f"/api/leads/{b}").json()["lead"]["status"] == "новая"


def test_booked_on_board_by_prepaid_day(env):
    """Оплаченная бронь стоит на доске только в дне (месяце) оплаты («Дата предоплаты»); правки её не двигают.
    Перенесённым до 1.12 броням дата оплаты берётся из комментария («Оплатила 29.11»), иначе — день заявки."""
    from app.db import session_scope
    from app.main import backfill_prepaid_at, paid_day_from_text
    from app.models import Lead
    assert paid_day_from_text("Бронь оплачена 7 ноября ✅") == date(2026, 11, 7)
    assert paid_day_from_text("Предоплата внесена 01.11; пакет") == date(2026, 11, 1)
    assert paid_day_from_text("Предополата 500₽") is None
    c = login(env)
    lid = c.post("/api/leads", json={"phone": "+79856623602", "name": "Маргарита"}).json()["lead"]["id"]
    src = c.get("/api/meta").json()["sources"][0]["id"]
    c.patch(f"/api/leads/{lid}", json={"status": "бронь оплачена", "prepaid_amount": 5000, "source_id": src, "child_age": "8", "kids": "9",
                                       "adults": "7", "booking_date": "2026-12-07", "booking_time": "16:00", "booking_room": "Барселона",
                                       "package": "Медиум", "booking_show": "Игровой бум", "manager_comment": "Оплатила 29.11. Связь в тг"})
    with session_scope() as s:
        l = s.get(Lead, lid)
        l.created_at, l.prepaid_at = datetime(2026, 11, 29, 20, 14), None
        backfill_prepaid_at(s)
        assert l.prepaid_at == date(2026, 11, 29)
    ids = lambda a, b: [x["id"] for x in c.get(f"/api/board?date_from={a}&date_to={b}").json()["leads"]]
    c.patch(f"/api/leads/{lid}", json={"kids": "12"})            # правка сегодня (05.11 по часам теста)
    assert lid not in ids("2026-11-05", "2026-11-05")
    assert lid in ids("2026-11-01", "2026-11-30")               # месяц оплаты
    assert lid not in ids("2026-12-01", "2026-12-31")           # праздник в декабре — но оплачена в ноябре
    assert lid not in ids("2026-11-28", "2026-11-28")


def test_paid_day_locked_and_owner_alarm(env):
    """Прошедший день оплаты менеджер не меняет (попытка — в «Сводке»), снятие суммы день оплаты не стирает;
    руководитель может, но перенос виден в «Сводке». Снятие оплаченной брони после дня оплаты — тоже сигнал."""
    from app import clock
    c = login(env)
    mid = make_manager(c, "bm21", "Лиана")
    lid = c.post("/api/leads", json={"phone": "+79856623609", "name": "Маргарита", "manager_id": mid}).json()["lead"]["id"]
    m = login(env, "bm21", "pass123")
    r = m.patch(f"/api/leads/{lid}", json={"status": "бронь оплачена", "prepaid_amount": 5000, "prepaid_at": "2026-11-05"})
    assert r.status_code == 200 and r.json()["lead"]["prepaid_at"].startswith("2026-11-05")
    assert m.patch(f"/api/leads/{lid}", json={"prepaid_at": "2026-11-04"}).status_code == 200   # в тот же день — можно
    clock.freeze(datetime(2026, 12, 2, 12, 0))                                                    # день оплаты прошёл
    r = m.patch(f"/api/leads/{lid}", json={"prepaid_at": "2026-12-02"})
    assert r.status_code == 403 and "руководитель" in r.json()["detail"]
    r = m.patch(f"/api/leads/{lid}", json={"prepaid_amount": None, "prepaid_at": "", "status": "думает"})   # тихо снять нельзя
    assert r.status_code == 409 and r.json()["detail"]["code"] == "cancel_booking"
    r = c.patch(f"/api/leads/{lid}", json={"prepaid_amount": None, "status": "думает"})   # руководитель снял
    assert r.status_code == 200 and r.json()["lead"]["prepaid_at"].startswith("2026-11-04")
    r = m.patch(f"/api/leads/{lid}", json={"status": "бронь оплачена", "prepaid_amount": 5000})            # вернули — день оплаты прежний
    assert r.json()["lead"]["prepaid_at"].startswith("2026-11-04")
    assert c.patch(f"/api/leads/{lid}", json={"prepaid_at": "2026-12-01"}).status_code == 200                # руководитель может
    moves = c.get("/api/manager-stats?month=2026-12").json()["paid_moves"]
    txt = " | ".join(x["what"] for x in moves)
    assert "пытались перенести дату оплаты 04.11.2026 → 02.12.2026" in txt
    assert "снята оплаченная бронь" in txt and "дата оплаты 04.11.2026 → 01.12.2026" in txt
    assert len(moves) == 3 and m.get("/api/manager-stats?month=2026-12").json()["paid_moves"] == []


def test_no_reaction_for_untouched_after_restart(env, monkeypatch):
    """Заявку никто не трогал, панель перезапустили — 💯 не ставится (заявка №390)."""
    from app import tg_alerts, tg_booking
    from app.db import session_scope
    from app.main import backfill_status_at
    monkeypatch.setenv("ZAYAVKI_TG_BOT_TOKEN", "t")
    monkeypatch.setenv("ZAYAVKI_TG_BOOKING_CHAT", "-1")
    calls = []
    def api(method, **kw):
        calls.append(method)
        return {"message_id": 500 + len(calls)}
    monkeypatch.setattr(tg_booking, "_api", api)
    monkeypatch.setattr(tg_booking.threading, "Thread", lambda target, args, daemon: type("T", (), {"start": lambda self: target(*args)})())
    c = login(env)
    lid = c.post("/api/intake?site=site", headers={"x-intake-token": "in-tok"}, json={"phone": "+79154202536"}).json()["id"]
    with session_scope() as s:
        backfill_status_at(s)
    with session_scope() as s:
        tg_alerts.react_processed(s, api)
    assert "setMessageReaction" not in calls


def test_prepaid_date_set_today_can_be_cleared(env):
    """Менеджер сегодня ошибся датой оплаты (вчерашняя) — может стереть её в тот же день; завтра уже нет."""
    from app import clock
    c = login(env)
    mid = make_manager(c, "kat5", "Екатерина")
    lid = c.post("/api/leads", json={"phone": "+79154202537", "manager_id": mid}).json()["lead"]["id"]
    mc = login(env, "kat5", "pass123")
    clock.freeze(datetime(2026, 12, 2, 9, 45))
    assert mc.patch(f"/api/leads/{lid}", json={"prepaid_at": "2026-12-01"}).json()["lead"]["prepaid_at"] == "2026-12-01"
    assert mc.patch(f"/api/leads/{lid}", json={"prepaid_at": ""}).json()["lead"]["prepaid_at"] is None
    mc.patch(f"/api/leads/{lid}", json={"prepaid_at": "2026-12-01"})
    clock.freeze(datetime(2026, 12, 3, 12, 0))
    assert mc.patch(f"/api/leads/{lid}", json={"prepaid_at": "2026-12-03"}).status_code == 403


def test_waitlist_and_surface_on_nearest_shift(env):
    """Следующий контакт 1.02: заявка в листе ожидания; выходит в «Нужно действие» в последнюю смену менеджера перед датой
    (30.01), а если смен перед датой нет — в день контакта. Менеджер у заявки не меняется."""
    from app import clock
    c = login(env)
    mid = make_manager(c, "wl1", "Лиана")
    lid = c.post("/api/leads", json={"phone": "+79160000101", "manager_id": mid}).json()["lead"]["id"]
    c.patch(f"/api/leads/{lid}", json={"status": "думает", "next_contact_at": "2027-02-01T12:00"})
    def group(day, hm="12:00"):
        clock.freeze(datetime.fromisoformat(f"{day}T{hm}"))
        return c.get(f"/api/leads/{lid}").json()["lead"]["group"]
    assert group("2027-01-20") == "later"
    assert group("2027-01-30") == "later" and group("2027-02-01", "11:00") == "later"     # смен нет — ждём времени контакта
    assert group("2027-02-01", "12:30") == "act"
    for d in ("2027-01-28", "2027-01-30", "2027-02-03"):
        c.put("/api/shifts", json={"day": d, "manager_id": mid})
    assert group("2027-01-28") == "later"                 # не последняя смена перед датой
    assert group("2027-01-30") == "act"                   # последняя смена перед 1.02
    row = [x for x in c.get("/api/board", params={"date_from": "2027-01-30", "date_to": "2027-01-30"}).json()["leads"] if x["id"] == lid][0]
    assert row["group"] == "act" and row["manager"] == "Лиана"
    assert group("2027-01-20") == "later"
    assert lid in [x["id"] for x in c.get("/api/board", params={"date_from": "2027-01-20", "date_to": "2027-01-20"}).json()["leads"]]


def test_booking_with_next_contact_in_both_lists(env):
    """Бронь с назначенным контактом: в «Брони» и в листе ожидания; пришло время — в «Нужно действие»; поработали — обратно в «Брони»."""
    from app import clock
    c = login(env)
    src = c.get("/api/meta").json()["sources"][0]["id"]
    lid = c.post("/api/leads", json={"phone": "+79160000102", "name": "Ольга"}).json()["lead"]["id"]
    c.patch(f"/api/leads/{lid}", json={"status": "бронь оплачена", "prepaid_amount": 5000, "source_id": src, "child_age": "7", "kids": "9", "adults": "7",
                                       "booking_date": "2027-03-20", "booking_time": "14:00", "booking_room": "Монако", "package": "Стандарт",
                                       "booking_show": "Мафия", "next_contact_at": "2027-02-01T12:00"})
    def lead(day, hm="12:30"):
        clock.freeze(datetime.fromisoformat(f"{day}T{hm}"))
        return c.get(f"/api/leads/{lid}").json()["lead"]
    r = lead("2027-01-10")
    assert r["group"] == "closed" and r["waitlist"]
    assert lid in [x["id"] for x in c.get("/api/board", params={"date_from": "2027-01-10", "date_to": "2027-01-10"}).json()["leads"]]
    r = lead("2027-02-01")
    assert r["group"] == "act" and not r["waitlist"]
    c.patch(f"/api/leads/{lid}", json={"manager_comment": "уточнила меню"})
    assert lead("2027-02-01", "12:40")["group"] == "closed"



def test_wait_until_managers_next_shift_and_always_visible(env):
    """Отработали заявку — она в «Ждём клиента» и видна при любом периоде; в следующую смену её менеджера — в «Нужно действие»."""
    from app import clock
    c = login(env)
    mid = make_manager(c, "ws1", "Лиана")
    for d in ("2026-11-05", "2026-11-08"):
        c.put("/api/shifts", json={"day": d, "manager_id": mid})
    lid = c.post("/api/leads", json={"phone": "+79160000201", "manager_id": mid}).json()["lead"]["id"]
    c.post(f"/api/leads/{lid}/action", json={"kind": "tg", "result": "waiting"})
    def group(day):
        clock.freeze(datetime.fromisoformat(day + "T12:00"))
        return c.get(f"/api/leads/{lid}").json()["lead"]["group"]
    assert group("2026-11-05") == "wait" and group("2026-11-07") == "wait"       # у менеджера выходные — ждём
    rows = c.get("/api/board", params={"date_from": "2026-11-07", "date_to": "2026-11-07"}).json()["leads"]
    assert lid in [x["id"] for x in rows]                                         # видна, хотя работали 05.11
    assert group("2026-11-08") == "act"                                           # его следующая смена


def test_show_not_required_weeks_before_party(env):
    """Праздник 20.12, сегодня 02.12 и у менеджера сегодня смена (дальше расписания ещё нет) — шоу не требуем, бронь в «Брони»."""
    from app import clock
    c = login(env)
    mid = make_manager(c, "dan5", "Даниил")
    c.put("/api/shifts", json={"day": "2026-12-02", "manager_id": mid})
    src = c.get("/api/meta").json()["sources"][0]["id"]
    lid = c.post("/api/leads", json={"phone": "+79160374295", "name": "Алина", "manager_id": mid}).json()["lead"]["id"]
    clock.freeze(datetime(2026, 12, 2, 13, 30))
    r = c.patch(f"/api/leads/{lid}", json={"status": "бронь оплачена", "prepaid_amount": 5000, "source_id": src, "child_age": "7", "kids": "9", "adults": "7",
                                           "booking_date": "2026-12-20", "booking_time": "14:00", "booking_room": "Монако", "package": "Стандарт"}).json()["lead"]
    assert r["group"] == "closed" and r["booking_missing"] == []
    clock.freeze(datetime(2026, 12, 19, 12, 0))                      # накануне праздника — пора уточнить
    assert c.get(f"/api/leads/{lid}").json()["lead"]["group"] == "act"


def test_web_push_for_bookings(env, monkeypatch):
    """Подписка на уведомления панели; новая бронь, перенос и отмена — уведомление; ползунок выключает."""
    import json
    from app import push
    sent = []
    monkeypatch.setattr(push, "_deliver", lambda private, subs, payload: sent.append((len(subs), json.loads(payload))))
    monkeypatch.setattr(push.threading, "Thread", lambda target, args, daemon: type("T", (), {"start": lambda self: target(*args)})())
    c = login(env)
    key = c.get("/api/push/key").json()["key"]
    assert len(key) > 80 and c.get("/api/push/key").json()["key"] == key              # ключ создаётся один раз
    assert c.post("/api/push/subscribe", json={"endpoint": "http://x", "keys": {}}).status_code == 422
    sub = {"endpoint": "https://push.example/abc", "keys": {"p256dh": "p" * 80, "auth": "a" * 20}}
    assert c.post("/api/push/subscribe", json=sub).status_code == 200
    assert c.post("/api/push/subscribe", json=sub).status_code == 200                # повтор — та же подписка
    assert c.post("/api/push/test").json()["sent"] == 1 and sent[-1][1]["title"] == "Уведомления включены"
    lid = c.post("/api/leads", json={"phone": "+79160000301", "name": "Ольга"}).json()["lead"]["id"]
    book = {"status": "бронь оплачена", "prepaid_amount": 5000, "booking_date": "2026-12-20", "booking_time": "14:00", "booking_room": "Монако", "package": "Стандарт"}
    c.patch(f"/api/leads/{lid}", json=book)
    c.post(f"/api/leads/{lid}/tg-flush")
    assert sent[-1][1]["title"] == "Новая бронь" and "Монако" in sent[-1][1]["body"] and "Ольга" in sent[-1][1]["body"]
    n = len(sent)
    c.patch(f"/api/leads/{lid}", json={"booking_show": "Мафия"}); c.post(f"/api/leads/{lid}/tg-flush")
    assert len(sent) == n                                                             # шоу — молча
    c.patch(f"/api/leads/{lid}", json={"booking_time": "15:00"}); c.post(f"/api/leads/{lid}/tg-flush")
    assert sent[-1][1]["title"] == "Бронь перенесена"
    c.put("/api/settings", json={"push_bookings": False})
    n = len(sent)
    c.patch(f"/api/leads/{lid}", json={"status": "отказ"}); c.post(f"/api/leads/{lid}/tg-flush")
    assert len(sent) == n


def test_push_personal_prefs(env, monkeypatch):
    """Директор оставил себе только брони: о новой заявке ему не приходит, о брони — приходит. Менеджеру — только его заявки."""
    import json
    from app import push
    sent = []
    monkeypatch.setattr(push, "_deliver", lambda private, subs, payload: sent.append((sorted(i["endpoint"][-3:] for _, i in subs), json.loads(payload)["title"])))
    monkeypatch.setattr(push.threading, "Thread", lambda target, args, daemon: type("T", (), {"start": lambda self: target(*args)})())
    c = login(env)
    c.post("/api/users", json={"login": "dir1", "password": "pass123", "name": "Директор", "role": "director"})
    m1, m2 = make_manager(c, "pm1", "Лиана"), make_manager(c, "pm2", "Егор")
    d, a, b = login(env, "dir1", "pass123"), login(env, "pm1", "pass123"), login(env, "pm2", "pass123")
    for cl, tail in ((d, "dir"), (a, "pm1"), (b, "pm2")):
        cl.post("/api/push/subscribe", json={"endpoint": "https://push.example/" + tail, "keys": {"p256dh": "p" * 80, "auth": "a" * 20}})
    assert d.get("/api/me").json()["push_leads"] is True
    assert d.patch("/api/me", json={"push_leads": False}).json()["push_leads"] is False
    lid = c.post("/api/leads", json={"phone": "+79160000401", "name": "Ольга", "manager_id": m1}).json()["lead"]["id"]
    assert sent[-1] == (["pm1"], "Новая заявка")                       # директору — нет, чужому менеджеру — нет
    c.patch(f"/api/leads/{lid}", json={"status": "бронь оплачена", "prepaid_amount": 5000, "booking_date": "2026-12-20",
                                       "booking_time": "14:00", "booking_room": "Монако", "package": "Стандарт"})
    c.post(f"/api/leads/{lid}/tg-flush")
    assert sent[-1] == (["dir", "pm1", "pm2"], "Новая бронь")


def test_tariff_calendar(env):
    """Календарь тарифов: праздничный будний день — выходной тариф (сетка выходного, признак в журнале);
    менять могут разработчик, директор и старший менеджер; смотреть — все."""
    c = login(env)
    mid = make_manager(c, "tf1", "Лиана")
    m = login(env, "tf1", "pass123")
    wed = "2026-12-09"                                      # среда
    assert c.get("/api/journal", params={"date": wed}).json()["weekend"] is False
    assert m.put("/api/tariffs", json={"day": wed, "kind": "weekend"}).status_code == 403
    r = c.put("/api/tariffs", json={"day": wed, "kind": "weekend"}).json()
    assert r["days"] == {wed: "weekend"} and r["bookings"] == 0
    assert m.get("/api/tariffs").json() == {"days": {wed: "weekend"}, "can_edit": False}
    j = c.get("/api/journal", params={"date": wed}).json()
    assert j["weekend"] is True and any(x["grid"] for x in j["slots"]["Монако"])
    assert c.get("/api/meta").json()["tariff_days"] == {wed: "weekend"}
    assert c.put("/api/tariffs", json={"day": wed, "kind": "weekday"}).json()["days"] == {}        # вернули как обычно — записи нет
    sat = "2026-12-12"
    assert c.put("/api/tariffs", json={"day": sat, "kind": "weekday"}).json()["days"] == {sat: "weekday"}
    assert c.get("/api/journal", params={"date": sat}).json()["weekend"] is False
    c.post("/api/users", json={"login": "sen1", "password": "pass123", "name": "Старший", "role": "senior"})
    assert login(env, "sen1", "pass123").put("/api/tariffs", json={"day": wed, "kind": "weekend"}).status_code == 200


def test_room_order_keeps_bookings_and_no_false_message(env, monkeypatch):
    """Порядок колонок: Монако, Барселона, Сингапур. Бронь остаётся в своих комнатах; у брони на две комнаты
    сохранённый текст со старым порядком не даёт ложного «Бронь изменена»."""
    import json
    from app import tg_booking
    from app.db import session_scope
    from app.models import Lead, Setting
    c = login(env)
    assert c.get("/api/meta").json()["rooms"] == ["Монако", "Барселона", "Сингапур"]
    lid = c.post("/api/leads", json={"phone": "+79160000501", "name": "Ольга"}).json()["lead"]["id"]
    c.patch(f"/api/leads/{lid}", json={"status": "бронь оплачена", "prepaid_amount": 5000, "booking_date": "2026-12-20", "booking_time": "10:00",
                                       "booking_room": "Сингапур + Барселона", "booking_room_hours": {"Сингапур": 6}, "package": "Стандарт"})
    j = c.get("/api/journal", params={"date": "2026-12-20"}).json()
    assert j["rooms"] == ["Монако", "Барселона", "Сингапур"]
    assert {b["room"]: b["end"] for b in j["bookings"] if b["id"] == lid} == {"Сингапур": "16:00", "Барселона": "13:00"}
    sent = []
    monkeypatch.setenv("ZAYAVKI_TG_BOT_TOKEN", "t")
    monkeypatch.setenv("ZAYAVKI_TG_BOOKING_CHAT", "-1")
    monkeypatch.setattr(tg_booking, "send", lambda *a, **k: sent.append(a))
    with session_scope() as s:                         # как было сохранено до перестановки
        lead = s.get(Lead, lid)
        snap = tg_booking.snapshot(lead)
        assert snap["room"] == "Барселона (3 ч) + Сингапур (6 ч)"
        lead.booking_sent = json.dumps({**snap, "room": "Сингапур (6 ч) + Барселона (3 ч)"}, ensure_ascii=False)
        s.delete(s.get(Setting, "room_order_v2"))
    with session_scope() as s:
        tg_booking.refresh_room_order(s)
    with session_scope() as s:
        tg_booking.sync(s.get(Lead, lid))
    assert sent == []


def test_incomplete_booking_hidden_until_next_contact(env):
    """Незаполненная бронь: задача в «Нужно действие». Назначили следующий контакт — уходит в лист ожидания
    (и остаётся бронью выбранного периода); пришло время — снова «Нужно действие»."""
    from app import clock
    c = login(env)
    lid = c.post("/api/leads", json={"phone": "+79160000601", "name": "Ольга"}).json()["lead"]["id"]
    r = c.patch(f"/api/leads/{lid}", json={"status": "бронь оплачена", "prepaid_amount": 5000, "booking_date": "2026-12-20",
                                           "booking_time": "14:00", "booking_room": "Монако", "package": "Стандарт"}).json()["lead"]
    assert r["group"] == "act" and "участники" in r["booking_missing"]
    def row(day, hm="12:00"):
        clock.freeze(datetime.fromisoformat(f"{day}T{hm}"))
        return [x for x in c.get("/api/board", params={"date_from": "2026-11-01", "date_to": "2026-11-30"}).json()["leads"] if x["id"] == lid][0]
    x = row("2026-11-05")
    assert x["group"] == "act" and x["in_period"]                      # и задача, и бронь ноября (оплачена 05.11)
    c.patch(f"/api/leads/{lid}", json={"next_contact_at": "2026-11-10T12:00"})
    x = row("2026-11-06")
    assert x["group"] == "closed" and x["waitlist"] and x["in_period"] and x["booking_missing"]
    assert row("2026-11-10", "12:30")["group"] == "act"
    dec = [x for x in c.get("/api/board", params={"date_from": "2026-12-01", "date_to": "2026-12-31"}).json()["leads"] if x["id"] == lid][0]
    assert dec["group"] == "act" and dec["in_period"] is False         # в декабре — только задача, в «Брони» декабря её нет


def test_next_contact_next_shift(env):
    """«Следующий контакт» → «Следующая смена»: есть смена — её день 10:00; нет расписания — лист ожидания,
    а появилась смена — заявка выходит в неё."""
    from app import clock
    c = login(env)
    liana = make_manager(c, "liana61", "Лиана")
    clock.freeze(datetime(2026, 12, 6, 11, 0))
    lid = c.post("/api/leads", json={"phone": "+79260006101", "manager_id": liana}).json()["lead"]["id"]
    group = lambda: next(x for x in c.get("/api/board").json()["leads"] if x["id"] == lid)["group"]  # noqa: E731
    l = c.patch(f"/api/leads/{lid}", json={"status": "думает", "next_contact_at": "shift"}).json()["lead"]
    assert l["next_contact_at"] is None and l["next_shift_wait"] is True
    assert group() == "later"                                                      # расписания нет — лист ожидания
    clock.freeze(datetime(2026, 12, 9, 11, 0))
    assert group() == "later"                                                      # дни идут, смен нет — ждёт
    c.put("/api/shifts", json={"day": "2026-12-06", "manager_id": liana})          # смена в тот же день не считается
    c.put("/api/shifts", json={"day": "2026-12-11", "manager_id": liana})
    assert group() == "later"
    l = c.get(f"/api/leads/{lid}").json()["lead"]
    assert l["next_contact_at"].startswith("2026-12-11T10:00") and l["next_shift_wait"] is False
    clock.freeze(datetime(2026, 12, 11, 10, 30))
    assert group() == "act"                                                        # первая смена — в работу
    # смена уже в расписании — дата ставится сразу; очистили — ожидание снимается
    clock.freeze(datetime(2026, 12, 11, 12, 0))
    c.put("/api/shifts", json={"day": "2026-12-14", "manager_id": liana})
    l = c.patch(f"/api/leads/{lid}", json={"next_contact_at": "shift"}).json()["lead"]
    assert l["next_contact_at"].startswith("2026-12-14T10:00") and not l["next_shift_wait"]
    lid2 = c.post("/api/leads", json={"phone": "+79260006102", "manager_id": make_manager(c, "egor61", "Егор")}).json()["lead"]["id"]
    assert c.patch(f"/api/leads/{lid2}", json={"next_contact_at": "shift"}).json()["lead"]["next_shift_wait"]
    l = c.patch(f"/api/leads/{lid2}", json={"next_contact_at": ""}).json()["lead"]
    assert not l["next_shift_wait"] and l["next_contact_at"] is None
def test_mini_package_needs_no_show():
    """В «Мини» шоу не входит: бронь на «Мини» без шоу не просит дозаполнить (Андрей, 06.12.2026)."""
    from app.flags import booking_missing
    from app.models import Lead, only_mini
    assert only_mini("Мини") and only_mini("Мини ×2") and not only_mini("Мини + Стандарт") and not only_mini("Стандарт") and not only_mini("")
    full = dict(status="бронь оплачена", name="Аня", source_id=1, child_age="7", kids="7", adults="7",
                booking_date=date(2026, 12, 10), booking_time="11:00", booking_room="Монако")
    at = datetime(2026, 12, 9, 12, 0)                                              # накануне праздника — шоу уже спрашиваем
    assert "шоу" in booking_missing(Lead(package="Стандарт", **full), at)
    assert booking_missing(Lead(package="Мини", **full), at) == []
    assert "шоу" in booking_missing(Lead(package="Мини + Стандарт", **full), at)


def test_me_avatar(env):
    """Фото профиля: сохраняется картинкой, чужое — отказ, "" — убрать."""
    c = login(env)
    assert c.get("/api/me").json()["avatar"] == ""
    pic = "data:image/jpeg;base64," + "A" * 1000
    assert c.patch("/api/me", json={"avatar": pic}).json()["avatar"] == pic
    assert c.get("/api/me").json()["avatar"] == pic
    assert c.patch("/api/me", json={"avatar": "javascript:alert(1)"}).status_code == 422
    assert c.patch("/api/me", json={"avatar": "data:image/png;base64," + "A" * 500_000}).status_code == 422
    assert c.patch("/api/me", json={"avatar": ""}).json()["avatar"] == ""
def test_site_repeats_merge_into_one_telegram_message(env, monkeypatch):
    """Три одинаковые заявки подряд, первую ещё не взяли — в чате одно сообщение: повторы дописываются в него
    («Объединены 3 одинаковые заявки»), реакция одна. Взяли заявку — следующий повтор приходит отдельным сообщением."""
    from datetime import timedelta as _td
    from app import clock, push, tg_booking
    calls = []
    def api(method, **kw):
        calls.append((method, kw))
        return {"message_id": 700 + len(calls)}
    monkeypatch.setenv("ZAYAVKI_TG_BOT_TOKEN", "t")
    monkeypatch.setenv("ZAYAVKI_TG_BOOKING_CHAT", "-1")
    monkeypatch.setattr(tg_booking, "_api", api)
    monkeypatch.setattr(tg_booking.threading, "Thread", lambda target, args, daemon: type("T", (), {"start": lambda self: target(*args)})())
    monkeypatch.setattr(push, "lead", lambda *a, **k: None)
    c = login(env)
    h = {"x-intake-token": "in-tok"}
    lid = c.post("/api/intake?site=site", headers=h, json={"phone": "+7 999 111-22-33", "name": "Мария"}).json()["id"]
    c.post("/api/intake?site=site", headers=h, json={"phone": "+7 999 111-22-33", "comment": "Экскурсия + 10 минут катания"})
    c.post("/api/intake?site=site", headers=h, json={"phone": "+7 999 111-22-33"})
    sends = [k for m, k in calls if m == "sendMessage"]
    edits = [k for m, k in calls if m == "editMessageText"]
    assert len(sends) == 1 and len(edits) == 2
    assert all(e["message_id"] == 701 for e in edits)
    assert "Объединены 3 одинаковые заявки" in edits[-1]["text"] and "Экскурсия" in edits[-1]["text"]
    # заявку взяли — следующий повтор отдельным сообщением «Клиент написал ещё раз»
    clock.freeze(clock.now() + _td(minutes=1))
    c.post(f"/api/leads/{lid}/take")
    clock.freeze(clock.now() + _td(minutes=1))
    c.post("/api/intake?site=site", headers=h, json={"phone": "+7 999 111-22-33"})
    sends = [k for m, k in calls if m == "sendMessage"]
    assert len(sends) == 2 and "Клиент написал ещё раз" in sends[-1]["text"] and "обращений: 4" in sends[-1]["text"]


def test_intake_client_id_for_customer_journey(env):
    """ClientID Метрики из формы сайта и из COOKIES Тильды копится в заявке; повторная заявка — отдельное касание в выгрузке."""
    c = login(env)
    olga = make_manager(c, "olga_cid", "Ольга")
    c.put("/api/shifts", json={"day": "2026-11-05", "manager_id": olga})
    anon = TestClient(env)
    clock.freeze(datetime(2026, 11, 5, 10, 0))
    r = anon.post("/api/intake?site=site", headers={"x-intake-token": "in-tok"},
                  json={"phone": "+79200100777", "ym_client_id": "1733000000123456789", "utm_source": "yandex"}).json()
    lid = r["id"]
    clock.freeze(datetime(2026, 11, 5, 18, 30))
    # Тильда: метки и _ym_uid только в строке COOKIES
    r2 = anon.post("/api/intake?site=tilda-vnukovo", headers={"x-intake-token": "in-tok"},
                   data={"Phone": "+7 920 010-07-77",
                         "COOKIES": "_ym_uid=1699999999000111222; utm_source=2gis; tildauid=1"}).json()
    assert r2["merged"] and r2["id"] == lid
    # мусор вместо ClientID не сохраняется
    anon.post("/api/intake?site=site", headers={"x-intake-token": "in-tok"},
              json={"phone": "+79200100777", "ym_client_id": "undefined"})
    exp = anon.get("/api/export/leads", headers={"x-export-token": "out-tok"}).json()["leads"]
    row = next(x for x in exp if x["id"] == lid)
    assert row["ym_client_ids"] == ["1733000000123456789", "1699999999000111222"]
    assert row["merges"][0]["ym_client_id"] == "1699999999000111222" and row["merges"][0]["utm_source"] == "2gis"
    assert row["merges"][0]["at"].startswith("2026-11-05T18:30") and row["merges"][0]["channel"] == "tilda-vnukovo"
    assert len(row["merges"]) == 2 and "ym_client_id" not in row["merges"][1]
def test_director_reassigns_manager(env):
    """Директор переназначает банкетного менеджера на заявку; сам банкетный менеджер — нет."""
    c = login(env)
    a, b = make_manager(c, "mgrA", "Анна"), make_manager(c, "mgrB", "Борис")
    c.post("/api/users", json={"login": "dir9", "name": "Директор", "role": "director", "password": "pass123"})
    lid = c.post("/api/leads", json={"phone": "+79260009901", "manager_id": a}).json()["lead"]["id"]
    d = login(env, "dir9", "pass123")
    r = d.patch(f"/api/leads/{lid}", json={"manager_id": b}).json()["lead"]
    assert r["manager_id"] == b and r["manager"] == "Борис"
    m = login(env, "mgrB", "pass123")
    assert m.patch(f"/api/leads/{lid}", json={"manager_id": a}).status_code == 403


def test_filter_by_source(env):
    """Фильтр «Источник» в заявках: по id источника; -1 — канал не указан."""
    c = login(env)
    src = c.get("/api/meta").json()["sources"]
    a, b = src[0]["id"], src[1]["id"]
    la = c.post("/api/leads", json={"phone": "+79260007001", "source_id": a}).json()["lead"]["id"]
    lb = c.post("/api/leads", json={"phone": "+79260007002", "source_id": b}).json()["lead"]["id"]
    ln = c.post("/api/leads", json={"phone": "+79260007003"}).json()["lead"]["id"]
    ids = lambda url: {x["id"] for x in c.get(url).json()["leads"]}  # noqa: E731
    assert la in ids(f"/api/board?source_id={a}") and lb not in ids(f"/api/board?source_id={a}")
    assert ids("/api/board?source_id=-1") >= {ln} and la not in ids("/api/board?source_id=-1")
    assert lb in ids(f"/api/leads?source_id={b}") and la not in ids(f"/api/leads?source_id={b}")
    assert {la, lb, ln} <= ids("/api/board")


def test_team_stats_any_period(env):
    """Сводка за «Сегодня» и за даты из календаря: сравнение — с таким же периодом перед ним."""
    from app import clock
    c = login(env)
    clock.freeze(datetime(2026, 12, 6, 12, 0))
    c.post("/api/leads", json={"phone": "+79260008801"})
    clock.freeze(datetime(2026, 12, 7, 12, 0))
    c.post("/api/leads", json={"phone": "+79260008802"})
    c.post("/api/leads", json={"phone": "+79260008803"})
    r = c.get("/api/manager-stats?date_from=2026-12-07&date_to=2026-12-07").json()
    assert r["cur"]["total"]["leads"] == 2 and r["prev"]["total"]["leads"] == 1          # сегодня 2, вчера 1
    assert r["cur"]["from"] == r["cur"]["to"] == "2026-12-07" and r["prev"]["from"] == "2026-12-06"
    r = c.get("/api/manager-stats?date_from=2026-12-06&date_to=2026-12-07").json()
    assert r["cur"]["total"]["leads"] == 3 and r["prev"]["from"] == "2026-12-04" and r["prev"]["to"] == "2026-12-05"
    assert c.get("/api/manager-stats?month=2026-12").json()["cur"]["total"]["leads"] == 3  # месяц — как раньше


def test_salary_and_packages(env):
    """Зарплата: смена — 1 000 ₽; первые 2 брони дня — по 500 ₽, с 3-й — по 3 000 ₽. Пакеты — в сводке."""
    from app import clock
    c = login(env)
    mid = make_manager(c, "sal1", "Лиана")
    for d in ("2026-12-01", "2026-12-02", "2026-12-03"):
        c.put("/api/shifts", json={"day": d, "manager_id": mid})
    def booking(day, n, pkg):
        clock.freeze(datetime(2026, 12, day, 12, 0))
        lid = c.post("/api/leads", json={"phone": f"+7926555{day:02d}{n:02d}", "manager_id": mid}).json()["lead"]["id"]
        r = c.patch(f"/api/leads/{lid}", json={"status": "бронь оплачена", "prepaid_amount": 5000, "package": pkg})
        assert r.status_code == 200, r.text
    for n, pkg in enumerate(["Премиум", "Премиум", "Медиум", "Мини"]):
        booking(1, n, pkg)                                          # 1 декабря — 4 брони: 2 по 500 + 2 по 3 000
    booking(2, 0, "Стандарт")                                       # 2 декабря — 1 бронь по 500
    r = c.get("/api/salary?month=2026-12").json()
    m = next(x for x in r["managers"] if x["id"] == mid)
    assert (m["shifts"], m["sold"], m["cheap"], m["rich"]) == (3, 5, 5, 0)        # 3 смены — до 6 броней по 500
    assert (m["pay_shifts"], m["pay_cheap"], m["pay_rich"], m["total"]) == (3000, 2500, 0, 5500)
    assert m["packages"] == {"Премиум": 2, "Медиум": 1, "Стандарт": 1, "Мини": 1}
    booking(3, 0, "Премиум + Медиум")                               # две комнаты — 2 брони (по пакетам)
    m = next(x for x in c.get("/api/salary?month=2026-12").json()["managers"] if x["id"] == mid)
    assert (m["sold"], m["cheap"], m["rich"]) == (7, 6, 1) and m["packages"]["Премиум"] == 3
    st = c.get("/api/manager-stats?month=2026-12").json()["cur"]
    assert st["total"]["packages"] == {"Премиум": 3, "Медиум": 2, "Стандарт": 1, "Мини": 1}
    assert next(x for x in st["managers"] if x["id"] == mid)["packages"]["Премиум"] == 3
    assert login(env, "sal1", "pass123").get("/api/salary").status_code == 403    # менеджеру зарплата не видна




def test_show_list_zoom(env):
    """В выборе — «Лаборатория пр. Зума» вместо «Усатой вечеринки»; в старой брони «Усатая вечеринка» остаётся."""
    c = login(env)
    shows = c.get("/api/meta").json()["shows"]
    assert "Лаборатория пр. Зума" in shows and "Усатая вечеринка" not in shows
    lid = c.post("/api/leads", json={"phone": "+79260009911"}).json()["lead"]["id"]
    c.patch(f"/api/leads/{lid}", json={"booking_show": "Усатая вечеринка"})
    l = c.patch(f"/api/leads/{lid}", json={"name": "Ольга"}).json()["lead"]
    assert l["booking_show"] == "Усатая вечеринка"


def test_packages_by_room(env):
    """Бронь на две комнаты с одним пакетом в поле «Пакет» — 2 пакета (по пакетам комнат); «праздников | пакетов»."""
    from app import clock
    c = login(env)
    clock.freeze(datetime(2026, 12, 2, 12, 0))
    lid = c.post("/api/leads", json={"phone": "+79260001212"}).json()["lead"]["id"]
    r = c.patch(f"/api/leads/{lid}", json={"status": "бронь оплачена", "prepaid_amount": 5000, "package": "Медиум",
                                           "booking_date": "2026-12-23", "booking_time": "12:00", "booking_room": "Монако + Барселона",
                                           "booking_room_packages": '{"Монако": "Медиум", "Барселона": "Медиум"}'})
    assert r.status_code == 200, r.text
    t = c.get("/api/manager-stats?month=2026-12").json()["cur"]["total"]
    assert t["packages"]["Медиум"] == 2 and t["party"] == 1 and t["party_packages"] == 2


def test_again_alert_after_30_minutes(env, monkeypatch):
    """Клиент написал ещё раз, 30 рабочих минут без ответа — сообщение в чат с менеджером смены; связались — «✅»."""
    from app import clock, tg_alerts
    from app.db import session_scope
    calls = []
    def api(method, **kw):
        calls.append((method, kw))
        return {"message_id": 900 + len(calls)}
    c = login(env)
    dan, lia = make_manager(c, "dan13", "Даниил"), make_manager(c, "lia13", "Лиана")
    c.patch("/api/settings", json={"tg_overdue": True})
    clock.freeze(datetime(2026, 12, 13, 11, 0))
    c.put("/api/shifts", json={"day": "2026-12-13", "manager_id": lia})
    lid = c.post("/api/leads", json={"phone": "+79163164930", "manager_id": dan}).json()["lead"]["id"]
    c.patch(f"/api/leads/{lid}", json={"status": "информация отправлена"})
    clock.freeze(datetime(2026, 12, 13, 15, 0))
    c.post("/api/intake?site=site", headers={"x-intake-token": "in-tok"}, json={"phone": "+7 916 316-49-30"})
    def run(h, m):
        clock.freeze(datetime(2026, 12, 13, h, m))
        with session_scope() as s:
            tg_alerts.check_again(s, clock.now(), api)
    run(15, 20)
    assert not [x for x in calls if x[0] == "sendMessage"]                      # 20 минут — рано
    run(15, 31)
    sent = [k for m, k in calls if m == "sendMessage"]
    assert len(sent) == 1 and "с ним не связались" in sent[0]["text"] and "Лиана" in sent[0]["text"] and "Даниил" in sent[0]["text"]
    run(15, 40)
    assert len([x for x in calls if x[0] == "sendMessage"]) == 1                 # второй раз не пишем
    lc = login(env, "lia13", "pass123")
    lc.patch(f"/api/leads/{lid}", json={"manager_comment": "Позвонила, клиент думает"})
    run(15, 42)
    assert not [x for x in calls if x[0] == "editMessageText"]                   # только комментарий — ещё не «связались»
    r = lc.post(f"/api/leads/{lid}/action", json={"kind": "call", "result": "answered"})
    assert r.status_code == 200, r.text
    run(15, 45)
    edits = [k for m, k in calls if m == "editMessageText"]
    assert edits and "✅ С клиентом связались" in edits[-1]["text"]


def test_booking_counts_in_payment_month(env):
    """Бронь засчитывается в месяце оплаты: заявка в ноябре, оплата в декабре, праздник в январе — бронь декабря."""
    c = login(env)
    olga = make_manager(c, "olga8", "Ольга")
    clock.freeze(datetime(2026, 11, 28, 12, 0))
    lid = c.post("/api/leads", json={"phone": "+79260000801", "manager_id": olga}).json()["lead"]["id"]
    m = login(env, "olga8", "pass123")
    m.patch(f"/api/leads/{lid}", json={"status": "думает"})
    clock.freeze(datetime(2026, 12, 2, 12, 0))
    m.patch(f"/api/leads/{lid}", json={"status": "бронь оплачена", "prepaid_amount": 5000, "prepaid_at": "2026-12-02", "booking_date": "2027-01-15",
                                       "booking_room": "Монако", "booking_time": "11:00"})
    clock.freeze(datetime(2026, 12, 10, 12, 0))
    mine = lambda mon: next(x for x in c.get(f"/api/manager-stats?month={mon}").json()["cur"]["managers"] if x["name"] == "Ольга")  # noqa: E731
    nov, dec = mine("2026-11"), mine("2026-12")
    assert (nov["leads"], nov["sold"], nov["booked"]) == (1, 0, 0)          # в ноябре — только заявка
    assert (dec["leads"], dec["sold"], dec["booked"], dec["sold_old"]) == (0, 1, 1, 1)   # бронь — в декабре
def test_async_handlers_do_not_touch_db_on_event_loop():
    """Асинхронный обработчик с синхронной базой останавливает весь сервер (белый экран 15.12.2026):
    в async def — никаких Depends(db)/Depends(current_user), база только через run_in_threadpool."""
    import ast
    import pathlib
    src = pathlib.Path(__file__).resolve().parents[1].joinpath("app", "main.py").read_text(encoding="utf-8")
    bad = []
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.AsyncFunctionDef):
            args = ast.unparse(node.args)
            if "Depends(" in args:
                bad.append(node.name)
    assert not bad, bad


def test_watchdog_restarts_when_panel_hangs():
    """Сторож: панель не отвечает несколько раз подряд — процесс завершается (Docker поднимает заново)."""
    from app.__main__ import watchdog
    codes, calls = [], []

    def check():
        calls.append(1)
        if len(calls) == 2:
            return                                    # один ответ посередине сбрасывает счёт
        raise OSError("нет ответа")
    watchdog(1, every=0, fails=3, delay=0, check=check, stop=codes.append).join(3)
    assert codes == [1] and len(calls) == 5           # 1 ошибка, ответ, 3 ошибки подряд — перезапуск


def test_free_slots_for_quick_booking(env):
    """Быстрая бронь из карточки: свободные слоты дня по комнатам, занятое время не предлагается."""
    c = login(env)
    free = c.get("/api/bookings/free?date=2026-12-22").json()["rooms"]
    assert set(free) == {"Монако", "Барселона", "Сингапур"} and "10:00" in free["Монако"]
    lid = c.post("/api/leads", json={"phone": "+79260001122"}).json()["lead"]["id"]
    c.patch(f"/api/leads/{lid}", json={"booking_date": "2026-12-22", "booking_time": "10:00", "booking_room": "Монако",
                                       "booking_hours": 3, "booking_room_packages": {"Монако": "Стандарт"}})
    again = c.get("/api/bookings/free?date=2026-12-22").json()["rooms"]
    assert "10:00" not in again["Монако"] and again["Барселона"]
    mine = c.get(f"/api/bookings/free?date=2026-12-22&exclude_id={lid}").json()["rooms"]
    assert "10:00" in mine["Монако"]                      # своя бронь не мешает


def test_promos_from_site(env):
    """Акции с сайта (16.12.2026): в /api/meta — идущие сегодня; заявка «Акция Лава-пол: …» получает метку сама."""
    from app import promos
    clock.freeze(datetime(2026, 12, 16, 12, 0))
    site = {"promos": [
        {"id": "ekskursiya", "title": "Экскурсия + 10 минут катания", "tag": "экскурсия", "when": True, "match": ["экскурс"]},
        {"id": "lava", "title": "Лава-пол в подарок", "tag": "лава в подарок", "from": "2026-12-16", "to": "2026-12-20",
         "party_from": "2026-12-19", "party_to": "2026-12-20", "match": ["акция лава-пол"]},
        {"title": "", "tag": "без названия"},                                  # битая — пропускаем
    ]}
    promos.refresh(force=True, get=lambda url: site)
    c = login(env)
    meta = c.get("/api/meta").json()
    assert [p["tag"] for p in meta["promos"]] == ["экскурсия", "лава в подарок"]
    r = c.post("/api/intake?site=crazydrift", headers={"x-intake-token": "in-tok"},
               json={"phone": "+79260007788", "formname": "Акция Лава-пол: первый экран"}).json()
    lead = c.get(f"/api/leads/{r['id']}").json()["lead"]
    assert "лава в подарок" in lead["tags"]
    site["promos"][1]["match"].append("лава-пол в подарок")
    promos.refresh(force=True, get=lambda url: site)
    r2 = c.post("/api/intake?site=site", headers={"x-intake-token": "in-tok"},
                json={"phone": "+79260007799", "promo": "🎁 Лава-пол в подарок"}).json()       # отдельное поле promo сайта
    assert "лава в подарок" in c.get(f"/api/leads/{r2['id']}").json()["lead"]["tags"]
    clock.freeze(datetime(2026, 12, 21, 12, 0))                                # акция прошла — в окошке её нет,
    meta = c.get("/api/meta").json()
    assert [p["tag"] for p in meta["promos"]] == ["экскурсия"]
    assert "лава в подарок" in [p["tag"] for p in meta["promos_all"]]          # но у старой заявки она видна
    promos.refresh(force=True, get=lambda url: (_ for _ in ()).throw(OSError("сайт недоступен")))
    assert len(promos.all_promos()) == 2                                       # сайт не ответил — список прежний
    promos.reset()


def test_booking_extra_time_blocks_room(env):
    """Доп. время брони (Андрей, 19.12): ранний заезд 17:15 к празднику в 18:00 занимает комнату —
    праздник до 17:00 рядом не встанет без предупреждения; сетка выходного считается по началу праздника."""
    from app import tg_booking
    from app.db import session_scope
    from app.models import Lead
    c = login(env)
    olga = make_manager(c, "olga2", "Ольга")
    lid = c.post("/api/leads", json={"phone": "+79772652087", "name": "Ирина", "manager_id": olga, "booking_date": "2026-12-29",
                                     "booking_time": "18:00", "booking_room": "Барселона"}).json()["lead"]["id"]
    r = c.patch(f"/api/leads/{lid}", json={"extra_before": 45, "extra_after": 7}).json()["lead"]
    assert r["extra_before"] == 45 and r["extra_after"] == 0          # шаг 15 минут
    b = next(x for x in c.get("/api/journal?date=2026-12-29").json()["bookings"] if x["id"] == lid)
    assert b["start"] == "18:00" and b["before"] == 45
    chk = lambda t, **q: c.get("/api/bookings/check", params={"date": "2026-12-29", "room": "Барселона", "time": t, **q}).json()["warnings"]  # noqa: E731
    assert any(w["level"] == "red" and "минимум 30 минут" in w["text"] for w in chk("14:00"))   # 17:00 → 17:15 — 15 мин
    assert not any(w["level"] == "red" for w in chk("13:00"))                                  # 16:00 → 17:15 — час с лишним
    # своя бронь: доп. время берётся из заявки; выход за 10:00 — красным
    assert any("выходит за часы" in w["text"] for w in chk("10:00", exclude_id=lid, before=30))
    with session_scope() as s:
        snap = tg_booking.snapshot(s.get(Lead, lid)) or {}
        l = s.get(Lead, lid)
        l.status, l.prepaid_amount = "бронь оплачена", 5000
        snap = tg_booking.snapshot(l)
    assert snap["early"] == "с 17:15 (праздник с 18:00)" and "late" not in snap
    # снятие брони очищает доп. время
    c.patch(f"/api/leads/{lid}", json={"status": "отказ"})
    assert c.get(f"/api/leads/{lid}").json()["lead"]["extra_before"] == 0


def test_export_has_booking_slot_and_packages_only_current_rooms(env):
    """Андрей 19.12.2026: консоль считала 112 праздников против 108 в панели — в выгрузке не было времени
    и комнаты брони. И 108 праздников давали 112 пакетов: пакет старой комнаты оставался после смены комнаты."""
    from app.db import session_scope
    from app.manager_stats import pkg_counts
    from app.models import Lead

    with session_scope() as s:
        l = Lead(phone="+79260000111", phone_norm="79260000111", channel="manual", status="бронь оплачена",
                 created_at=datetime(2026, 11, 5, 10), updated_at=datetime(2026, 11, 5, 10),
                 booking_date=date(2026, 12, 26), booking_time="14:00", booking_room="Сингапур", package="Премиум",
                 booking_room_packages='{"Монако": "Премиум", "Сингапур": "Премиум"}')
        s.add(l)
        s.flush()
        assert sum(pkg_counts([l]).values()) == 1
    exp = TestClient(env).get("/api/export/leads", headers={"x-export-token": "out-tok"}).json()["leads"]
    row = [r for r in exp if r["booking_date"] == "2026-12-26"][0]
    assert row["booking_time"] == "14:00" and row["booking_room"] == "Сингапур"


def test_paid_twin_warns(env):
    """Дубль №440/№441 (20.12.2026): вторая заявка того же клиента «бронь оплачена» без своей брони — 409,
    с confirm_duplicate — можно; другая дата брони — другой праздник, без вопроса."""
    c = login(env)
    clock.freeze(datetime(2026, 12, 6, 17, 0))
    a = c.post("/api/leads", json={"phone": "+79153999963"}).json()["lead"]["id"]
    c.patch(f"/api/leads/{a}", json={"status": "бронь оплачена", "prepaid_amount": 5000, "booking_date": "2026-12-11",
                                     "booking_time": "14:00", "booking_room": "Монако"})
    from app.models import Lead
    from app.db import session_scope
    with session_scope() as s:                       # вторая карточка того же клиента (как было 06.12)
        b = Lead(phone="+79153999963", phone_norm="79153999963", status="новая", channel="manual", created_at=datetime(2026, 12, 6, 17, 8))
        s.add(b); s.flush(); bid = b.id
    r = c.patch(f"/api/leads/{bid}", json={"status": "бронь оплачена", "prepaid_amount": 5000})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "duplicate_paid"
    r = c.patch(f"/api/leads/{bid}", json={"status": "бронь оплачена", "prepaid_amount": 5000, "booking_date": "2026-12-27",
                                           "booking_time": "10:00", "booking_room": "Барселона"})
    assert r.status_code == 200                      # другая дата — другой праздник
    c.patch(f"/api/leads/{bid}", json={"status": "думает"})
    r = c.patch(f"/api/leads/{bid}", json={"status": "бронь оплачена", "booking_date": "2026-12-11", "confirm_duplicate": True})
    assert r.status_code == 200                      # подтвердили — отмечено
def test_salary_over_plan_by_package():
    """Пример Андрея 20.12.2026: 10 смен, 50 броней (Мини 2, Стандарт 13, Медиум 15, Премиум 20).
    Смены 10 000, первые 20 по 500 — 10 000, сверх 30: Премиум 20 × 3000 + Медиум 10 × 2500 = 85 000. Итого 105 000."""
    from app.manager_stats import SALARY, over_pay
    over = over_pay({"Мини": 2, "Стандарт": 13, "Медиум": 15, "Премиум": 20}, 0, 50 - 2 * 10)
    assert [(o["package"], o["count"], o["sum"]) for o in over] == [("Премиум", 20, 60000), ("Медиум", 10, 25000)]
    assert 10 * SALARY["shift"] + 20 * SALARY["cheap"] + sum(o["sum"] for o in over) == 105000
    # мало дорогих — дальше Стандарт, Мини; брони без пакета сверх плана не оплачиваются
    over = over_pay({"Премиум": 1, "Стандарт": 1, "Мини": 1}, 2, 5)
    assert [(o["package"], o["count"], o["rate"]) for o in over] == [("Премиум", 1, 3000), ("Стандарт", 1, 2000), ("Мини", 1, 500), ("без пакета", 2, 0)]


def test_cancel_booking_keep_and_refund(env):
    """Отмена праздника (Андрей 20.12.2026): только директор/разработчик. Без возврата — бронь засчитывается
    менеджеру (без пакета), с возвратом — нет. Время в журнале освобождается; в сводке — список отказов."""
    c = login(env)
    mid = make_manager(c, "lana9", "Лана")
    clock.freeze(datetime(2026, 12, 10, 12, 0))
    ids = []
    for i in range(3):
        lid = c.post("/api/leads", json={"phone": f"+7926000770{i}", "manager_id": mid}).json()["lead"]["id"]
        c.patch(f"/api/leads/{lid}", json={"status": "бронь оплачена", "prepaid_amount": 5000, "prepaid_at": "2026-12-10",
                                         "booking_date": f"2026-12-2{i}", "booking_time": "10:00", "booking_room": "Монако",
                                         "booking_room_packages": {"Монако": "Медиум"}})
        ids.append(lid)
    m = login(env, "lana9", "pass123")
    other = make_manager(c, "oth9", "Чужой")
    o = login(env, "oth9", "pass123")
    assert o.post(f"/api/leads/{ids[0]}/cancel", json={"kind": "keep"}).status_code in (403, 404)   # чужому нельзя
    assert c.post(f"/api/leads/{ids[0]}/cancel", json={"kind": "maybe"}).status_code == 422
    r = c.post(f"/api/leads/{ids[0]}/cancel", json={"kind": "keep"}).json()["lead"]
    assert r["cancel_kind"] == "keep" and r["status"] == "отказ" and not r["booking_date"]
    assert c.post(f"/api/leads/{ids[1]}/cancel", json={"kind": "refund"}).json()["lead"]["cancel_kind"] == "refund"
    sal = next(x for x in c.get("/api/salary?month=2026-12").json()["managers"] if x["id"] == mid)
    assert (sal["sold"], sal["cancel_keep"], sal["cancel_refund"], sal["no_package"]) == (2, 1, 1, 0)
    from app.manager_stats import over_pay                    # отмена без возврата — 500 ₽, после Мини
    assert [(o["package"], o["rate"]) for o in over_pay({"Медиум": 1, "Мини": 1}, 0, 3, kept=1)] == \
        [("Медиум", 2500), ("Мини", 500), ("отмена без возврата", 500)]
    exp = c.get("/api/export/leads?created_from=2026-12-01&created_to=2026-12-31&token=out-tok").json()
    assert {x["cancel_kind"] for x in exp["leads"] if x["id"] in ids} == {"keep", "refund", ""}
    st = c.get("/api/manager-stats?month=2026-12").json()
    assert sorted(x["kind"] for x in st["cancels"]) == ["keep", "refund"]
    assert {x["party"] for x in st["cancels"]} == {"2026-12-20", "2026-12-21"}
    assert next(x for x in st["cur"]["managers"] if x["id"] == mid)["sold"] == 2


def test_free_booking_not_counted(env):
    """Бесплатная бронь (свои, бартер — Андрей 20.12.2026): ставит только директор; время в журнале держится,
    в сводке, зарплате и статистике не считается; в выгрузке для консоли — free."""
    c = login(env)
    mid = make_manager(c, "dan7", "Дан")
    clock.freeze(datetime(2026, 12, 10, 12, 0))
    lid = c.post("/api/leads", json={"phone": "+79260008767", "manager_id": mid}).json()["lead"]["id"]
    c.patch(f"/api/leads/{lid}", json={"status": "бронь оплачена", "prepaid_at": "2026-12-10", "booking_date": "2026-12-27",
                                       "booking_time": "10:00", "booking_room": "Монако", "booking_room_packages": {"Монако": "Премиум"}})
    mine = lambda: next(x for x in c.get("/api/manager-stats?month=2026-12").json()["cur"]["managers"] if x["id"] == mid)  # noqa: E731
    assert (mine()["leads"], mine()["sold"]) == (1, 1)
    m = login(env, "dan7", "pass123")
    assert m.post(f"/api/leads/{lid}/free", json={"on": True}).status_code == 403
    assert c.post(f"/api/leads/{lid}/free", json={"on": True}).json()["lead"]["free"] is True
    assert (mine()["leads"], mine()["sold"], mine()["party"]) == (0, 0, 0)
    assert not [x for x in c.get("/api/salary?month=2026-12").json()["managers"] if x["id"] == mid and x["sold"]]
    assert "10:00" not in c.get("/api/bookings/free?date=2026-12-27").json()["rooms"]["Монако"]      # время занято
    exp = c.get("/api/export/leads?created_from=2026-12-01&created_to=2026-12-31&token=out-tok").json()
    assert next(x for x in exp["leads"] if x["id"] == lid)["free"] is True
    c.post(f"/api/leads/{lid}/free", json={"on": False})
    assert mine()["sold"] == 1


def test_cancel_after_payout_recalculates_month(env):
    """Андрей 20.12.2026: бронь оплатили менеджеру в октябре, отменили в ноябре. Октябрь: 3 смены, 8 броней
    (план 6 по 500; сверх — Премиум 3000 и Медиум 2500). Отмена Премиума с возвратом: в ноябре −3000.
    Отмена Медиума без возврата: октябрь без него (ещё −2500), а в ноябре он — бронь на 500 ₽."""
    c = login(env)
    mid = make_manager(c, "okt1", "Окт")
    clock.freeze(datetime(2026, 10, 5, 12, 0))
    c.post("/api/shifts/bulk", json={"manager_id": mid, "days": ["2026-10-05", "2026-10-06", "2026-10-07"]})
    ids = {}
    for i, pkg in enumerate(["Премиум", "Медиум"] + ["Стандарт"] * 6):
        lid = c.post("/api/leads", json={"phone": f"+7926000880{i}", "manager_id": mid}).json()["lead"]["id"]
        c.patch(f"/api/leads/{lid}", json={"status": "бронь оплачена", "prepaid_amount": 5000, "prepaid_at": "2026-10-05",
                                         "booking_date": f"2026-11-{20 + i}", "booking_time": "10:00", "booking_room": "Монако",
                                         "booking_room_packages": {"Монако": pkg}})
        ids.setdefault(pkg, lid)
    row = lambda mon: next(x for x in c.get(f"/api/salary?month={mon}").json()["managers"] if x["id"] == mid)  # noqa: E731
    assert row("2026-10")["total"] == 3000 + 6 * 500 + 3000 + 2500
    clock.freeze(datetime(2026, 11, 10, 12, 0))
    c.post(f"/api/leads/{ids['Премиум']}/cancel", json={"kind": "refund"})
    nov = row("2026-11")
    assert nov["pay_corr"] == -3000 and nov["total"] == -3000 and nov["corrections"][0]["month"] == "2026-10"
    c.post(f"/api/leads/{ids['Медиум']}/cancel", json={"kind": "keep"})
    nov = row("2026-11")
    assert nov["pay_corr"] == -5500 and nov["sold"] == 1 and nov["pay_rich"] == 500 and nov["total"] == -5000
    assert row("2026-10")["total"] == 3000 + 6 * 500                # октябрь теперь: 6 броней, все в плане
    assert row("2026-12")["pay_corr"] == 0                          # удержали один раз — в месяце отмены


def test_search_by_lead_number(env):
    """Поиск по номеру заявки: «441», «№441», «#441» (Андрей 20.12.2026)."""
    c = login(env)
    a = c.post("/api/leads", json={"phone": "+79260001001", "name": "Анна"}).json()["lead"]["id"]
    c.post("/api/leads", json={"phone": "+79260001002", "name": "Борис"})
    for q in (str(a), f"№{a}", f"%23{a}"):
        assert [l["id"] for l in c.get(f"/api/leads?q={q}").json()["leads"]] == [a]


def test_early_arrival_blocks_time(env):
    """Ранний заезд занимает комнату (Андрей 20.12.2026): бронь Монако 18:00 с заездом за 45 мин — 17:15–21:00.
    В свободных слотах 14:00 (до 17:00 + час перерыва) уже нет, проверка брони на 14:00 — красная."""
    c = login(env)
    lid = c.post("/api/leads", json={"phone": "+79260009911"}).json()["lead"]["id"]
    c.patch(f"/api/leads/{lid}", json={"booking_date": "2026-12-23", "booking_time": "18:00", "booking_room": "Монако",
                                       "booking_hours": 3, "booking_room_packages": {"Монако": "Премиум"}})
    assert "14:00" in c.get("/api/bookings/free?date=2026-12-23").json()["rooms"]["Монако"]
    c.patch(f"/api/leads/{lid}", json={"extra_before": 45})
    assert "14:00" not in c.get("/api/bookings/free?date=2026-12-23").json()["rooms"]["Монако"]
    w = c.get("/api/bookings/check?date=2026-12-23&room=Монако&time=14:00").json()["warnings"]
    assert any(x["level"] == "red" for x in w)


def test_night_lead_counts_from_10(env):
    """Заявка пришла в 23:00 — до 10:00 таймер стоит (Андрей 21.12.2026): нет сирены и подсветки,
    скорость обработки — только рабочее время."""
    from app.flags import is_alert, work_minutes
    from app.models import Lead
    assert work_minutes(datetime(2026, 12, 20, 23, 0), datetime(2026, 12, 21, 10, 30)) == 30
    assert work_minutes(datetime(2026, 12, 20, 21, 50), datetime(2026, 12, 21, 10, 5)) == 15
    l = Lead(status="новая", created_at=datetime(2026, 12, 20, 23, 0))
    assert not is_alert(l, datetime(2026, 12, 21, 9, 50))
    assert not is_alert(l, datetime(2026, 12, 21, 10, 5))
    assert is_alert(l, datetime(2026, 12, 21, 10, 9))
    c = login(env)
    clock.freeze(datetime(2026, 12, 20, 23, 0))
    lid = c.post("/api/intake?site=site", headers={"x-intake-token": "in-tok"}, json={"phone": "+79260001212"}).json()["id"]
    clock.freeze(datetime(2026, 12, 21, 9, 30))
    assert c.get("/api/notifications?since=2026-12-21T09:00:00").json()["waiting"] == []
    clock.freeze(datetime(2026, 12, 21, 10, 20))
    c.patch(f"/api/leads/{lid}", json={"status": "написали, ждём ответа", "name": "Ира", "contact_channel": "Telegram", "child_age": "7"})
    st = c.get("/api/manager-stats?month=2026-12").json()["cur"]["total"]
    assert st["speed_median_min"] == 20


def test_team_counts_packages_like_salary(env):
    """Андрей 24.12.2026: одна бронь на Монако и Барселону (Стандарт + Стандарт) — у сотрудника 2 пакета, как в зарплате;
    вверху сводки — по-прежнему 1 бронь, конверсия — по броням."""
    c = login(env)
    mid = make_manager(c, "mar24", "Мар")
    clock.freeze(datetime(2026, 12, 23, 12, 0))
    a = c.post("/api/leads", json={"phone": "+79650000054", "manager_id": mid}).json()["lead"]["id"]
    c.patch(f"/api/leads/{a}", json={"status": "бронь оплачена", "prepaid_amount": 10000, "prepaid_at": "2026-12-23",
                                     "booking_date": "2027-01-10", "booking_time": "14:00", "booking_room": "Монако + Барселона",
                                     "booking_room_packages": {"Монако": "Стандарт", "Барселона": "Стандарт"}})
    get = lambda: c.get("/api/manager-stats?month=2026-12").json()["cur"]  # noqa: E731
    row = lambda: next(x for x in get()["managers"] if x["id"] == mid)  # noqa: E731
    sal = lambda: next(x for x in c.get("/api/salary?month=2026-12").json()["managers"] if x["id"] == mid)["sold"]  # noqa: E731
    assert (row()["units"], row()["packages"]["Стандарт"], row()["sold"]) == (2, 2, 1) and sal() == 2
    b = c.post("/api/leads", json={"phone": "+79650000055", "manager_id": mid}).json()["lead"]["id"]
    c.patch(f"/api/leads/{b}", json={"status": "бронь оплачена", "prepaid_amount": 5000, "prepaid_at": "2026-12-23"})
    assert (row()["units"], row()["no_package"]) == (3, 1) and sal() == 3      # пакет не выбран — отдельной строкой
    c.post(f"/api/leads/{a}/cancel", json={"kind": "keep"})
    assert (row()["units"], row()["cancel_keep"], row()["packages"]["Стандарт"]) == (2, 1, 0) and sal() == 2


def test_several_contact_channels(env):
    """Способов связи может быть несколько: сохраняются все, помещаются в колонку, переходят в следующую заявку клиента."""
    from app.models import CONTACT_CHANNELS, Lead
    c = login(env)
    both = "Telegram + WhatsApp"
    r = c.post("/api/leads", json={"phone": "+79262651401", "contact_channel": both}).json()["lead"]
    assert r["contact_channel"] == both
    every = " + ".join(CONTACT_CHANNELS)
    assert len(every) <= Lead.__table__.c.contact_channel.type.length
    assert c.patch(f"/api/leads/{r['id']}", json={"contact_channel": every}).json()["lead"]["contact_channel"] == every
    assert c.patch(f"/api/leads/{r['id']}", json={"contact_channel": ""}).json()["lead"]["contact_channel"] == ""

def test_evening_lead_stays_with_manager_till_morning(env):
    """Заявка в 21:58 не исчезает у менеджера в 22:00: вечером он может её взять; не взял — в 10:00 переходит новой смене."""
    from datetime import date
    from app.db import session_scope
    from app.models import Lead, Shift
    c = login(env)
    liana, dan = make_manager(c, "bm8", "Лиана"), make_manager(c, "bm9", "Даниил")
    with session_scope() as s:
        s.add_all([Shift(day=date(2026, 12, 24), manager_id=liana), Shift(day=date(2026, 12, 25), manager_id=dan)])
    h = {"x-intake-token": "in-tok"}
    clock.freeze(datetime(2026, 12, 24, 21, 58))
    a = c.post("/api/intake?site=site", headers=h, json={"phone": "+79262651301"}).json()["id"]
    b = c.post("/api/intake?site=site", headers=h, json={"phone": "+79262651302"}).json()["id"]
    who = lambda: {x["id"]: x["manager"] for x in c.get("/api/board").json()["leads"]}
    for at in (datetime(2026, 12, 24, 22, 13), datetime(2026, 12, 25, 9, 59)):
        clock.freeze(at)
        assert who()[a] == who()[b] == "Лиана"
    clock.freeze(datetime(2026, 12, 24, 22, 14))
    lc = login(env, "bm8", "pass123")
    assert {a, b} <= {x["id"] for x in lc.get("/api/board").json()["leads"]}   # Лиана видит обе
    assert lc.post(f"/api/leads/{a}/take").status_code == 200
    c = login(env)
    clock.freeze(datetime(2026, 12, 25, 10, 0))
    assert who()[a] == "Лиана" and who()[b] == "Даниил"

def test_new_lead_message_retries(env, monkeypatch):
    """Telegram не ответил на «Новая заявка» — бот повторяет сам; заявку успели взять — не повторяет."""
    from app import tg_booking
    monkeypatch.setenv("ZAYAVKI_TG_BOT_TOKEN", "t")
    monkeypatch.setenv("ZAYAVKI_TG_BOOKING_CHAT", "-1")
    sent, pauses, state = [], [], {"fail": 2, "on_sleep": None}
    def api(method, **kw):
        if state["fail"]:
            state["fail"] -= 1
            raise TimeoutError
        sent.append(kw["text"])
        return {"message_id": 900 + len(sent)}
    def sleep(sec):
        pauses.append(sec)
        if state["on_sleep"]:
            state["on_sleep"]()
    monkeypatch.setattr(tg_booking, "_api", api)
    monkeypatch.setattr(tg_booking.time, "sleep", sleep)
    monkeypatch.setattr(tg_booking.threading, "Thread", lambda target, args, daemon: type("T", (), {"start": lambda self: target(*args)})())
    c = login(env)
    h = {"x-intake-token": "in-tok"}
    c.post("/api/intake?site=site", headers=h, json={"phone": "+79262651201"})
    assert len(sent) == 1 and pauses == [15, 45]                     # с третьего раза, одно сообщение
    # заявку взяли, пока ждали повтора, — сообщение уже не нужно
    from app.db import session_scope
    from app.models import Lead
    def take():
        with session_scope() as s:
            s.query(Lead).filter(Lead.phone_norm.like("%9262651202")).one().taken_at = clock.now()
    state.update(fail=1, on_sleep=take)
    pauses.clear()
    c.post("/api/leads", json={"phone": "+79262651202", "name": "Анна"})
    assert len(sent) == 1 and pauses == [15]
    # Telegram лежит долго — попытки кончаются, панель работает
    state.update(fail=99, on_sleep=None)
    pauses.clear()
    assert c.post("/api/intake?site=site", headers=h, json={"phone": "+79262651203"}).status_code == 200
    assert pauses == list(tg_booking.RETRY) and len(sent) == 1



def test_booked_lead_cancel_only_via_dialog(env):
    """Андрей 27.12.2026 (Анастасия №566): менеджер снял оплату и поставил «отказ» мимо окна отмены.
    Теперь оплаченную бронь менеджер снимает только через «с возвратом / без возврата»."""
    from app import clock
    c = login(env)
    mid = make_manager(c, "li27", "Лиана")
    clock.freeze(datetime(2026, 12, 21, 12, 0))
    lid = c.post("/api/leads", json={"phone": "+79260002701", "manager_id": mid}).json()["lead"]["id"]
    m = login(env, "li27", "pass123")
    r = m.patch(f"/api/leads/{lid}", json={"status": "бронь оплачена", "prepaid_amount": 5000, "prepaid_at": "2026-12-21",
                                         "booking_date": "2027-01-03", "booking_time": "11:00", "booking_room": "Сингапур"})
    assert r.status_code == 200
    clock.freeze(datetime(2026, 12, 21, 12, 5))                       # ошиблись кнопкой — 15 минут можно снять
    assert m.patch(f"/api/leads/{lid}", json={"status": "думает", "prepaid_amount": ""}).status_code == 200
    m.patch(f"/api/leads/{lid}", json={"status": "бронь оплачена", "prepaid_amount": 5000, "prepaid_at": "2026-12-21"})
    clock.freeze(datetime(2026, 12, 21, 21, 59))                      # тот же вечер — уже нельзя
    for body in ({"status": "отказ", "refusal_reason": "отменили праздник"}, {"status": "новая"},
                 {"prepaid_amount": ""}, {"prepaid_amount": 0}):
        r = m.patch(f"/api/leads/{lid}", json=body)
        assert r.status_code == 409 and r.json()["detail"]["code"] == "cancel_booking", body
    assert m.post(f"/api/leads/{lid}/booking/delete").status_code == 409
    r = m.patch(f"/api/leads/{lid}", json={"prepaid_at": ""})          # дату оплаты не стирают
    assert r.status_code == 200 and r.json()["lead"]["prepaid_at"].startswith("2026-12-21")
    assert m.patch(f"/api/leads/{lid}", json={"manager_comment": "ок", "booking_time": "12:00"}).status_code == 200
    l = m.get(f"/api/leads/{lid}").json()["lead"]
    assert l["status"] == "бронь оплачена" and l["booking_date"]
    r = m.post(f"/api/leads/{lid}/cancel", json={"kind": "keep"})      # через окно — можно
    assert r.status_code == 200 and r.json()["lead"]["cancel_kind"] == "keep" and r.json()["lead"]["status"] == "отказ"
    assert not r.json()["lead"]["booking_date"]
