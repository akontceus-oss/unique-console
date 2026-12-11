"""Качество заявок по площадкам — на заявках 09.12.2026 из панели."""
from datetime import date, datetime

from partyhub.models import CrmRecord, Touch
from partyhub.pipeline.lead_quality import lead_quality
from partyhub.pipeline.merge import rebuild_leads

TODAY = [  # №, время, статус панели, статус консоли, канал панели
    (484, "17:18", "новая", "new", "Сайт"), (483, "15:15", "написали, ждём ответа", "in_progress", "Сайт"),
    (482, "14:01", "бронь оплачена", "prepaid", "Яндекс Карты"), (481, "13:58", "написали, ждём ответа", "in_progress", "Были на чужом празднике"),
    (480, "11:32", "отказ", "lost", "Яндекс Директ"), (479, "10:34", "новая", "new", "Сайт"),
    (478, "10:14", "написали, ждём ответа", "in_progress", "Яндекс Директ"),
    (477, "09:00", "просто покататься", "lost", "Яндекс Директ"), (476, "09:10", "удалена", "spam", "Яндекс Директ"),
]


def test_quality_by_platform(session):
    for n, hm, raw, st, src in TODAY:
        at = datetime.combine(date(2026, 12, 9), datetime.strptime(hm, "%H:%M").time())
        ph = f"+7902000{n:04d}"
        session.add(Touch(source="panel", system="zayavki", external_id=f"lead:{n}", created_at=at, phone=ph,
                          extra={"tag": src, **({"panel_channel": "tilda-vnukovo" if n != 479 else "tilda-hbmsk"} if src == "Сайт" else {})}))
        session.add(CrmRecord(entity="panel", external_id=str(n), phone=ph, status_raw=raw, status=st, created_at=at))
    session.flush()
    rebuild_leads(session)
    rows = {r["source"]: r for r in lead_quality(session, date(2026, 12, 9), date(2026, 12, 9))}
    allr = rows["Все площадки"]
    assert (allr["leads"], allr["qualified"], allr["pending"], allr["ride"]) == (8, 2, 5, 1)  # удалённая не считается
    assert allr["bookings"] == 1 and allr["conversion"] == 0.5
    d = rows["Яндекс Директ"]
    assert (d["leads"], d["qualified"], d["pending"], d["ride"]) == (3, 1, 1, 1)
    assert rows["Яндекс Карты"]["qualified"] == 1 and rows["Яндекс Карты"]["bookings"] == 1
    assert list(rows)[0] == "Все площадки"
    # «Сайт» — по сайтам (Андрей 11.12)
    assert "Сайт" not in rows
    assert rows["Сайт · vnukovo-crazydrift.ru"]["leads"] == 2 and rows["Сайт · happy-birthday-msk.ru"]["leads"] == 1
