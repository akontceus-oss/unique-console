"""Статусы заявок → Метрика как заказы CRM."""
import csv
import io
from datetime import datetime, timedelta

from partyhub.collectors import metrika_crm
from partyhub.models import CrmOrderUpload, CrmRecord, Touch
from partyhub.pipeline.merge import rebuild_leads


class Client:
    counter = "111"

    def __init__(self, goals=None):
        self.uploads, self._goals, self.created = [], goals or [], []

    def upload_orders(self, text):
        self.uploads.append(list(csv.DictReader(io.StringIO(text))))
        return {"uploading": {"uploading_id": "u1", "api_validation_status": "PASSED"}}

    def goals(self):
        return self._goals

    def create_action_goal(self, identifier, name):
        self.created.append((identifier, name))
        return {"id": 9}


def _panel_lead(session, n, status, at, amount=0, cid=None, booking_date=None):
    phone = f"+7999000{n:04d}"
    session.add(Touch(source="panel", system="zayavki", external_id=f"z{n}", created_at=at, phone=phone,
                      ym_client_id=cid))
    st = "booked" if booking_date else None
    from partyhub.collectors.zayavki import STATUS_MAP

    session.add(CrmRecord(entity="panel", external_id=f"z{n}", phone=phone, status_raw=status,
                          status=st or STATUS_MAP.get(status.lower(), "in_progress"), amount=amount, created_at=at))


def _setup(session, fixed_now, monkeypatch):
    monkeypatch.setattr(metrika_crm, "now_local", lambda: fixed_now)
    at = fixed_now - timedelta(days=2)
    _panel_lead(session, 1, "новая", at)
    _panel_lead(session, 2, "обсуждаем", at, cid="c2")
    _panel_lead(session, 3, "бронь оплачена", at, amount=10000)
    _panel_lead(session, 4, "отказ", at)
    _panel_lead(session, 5, "просто покататься", at)
    _panel_lead(session, 6, "нецелевой лид", at)
    _panel_lead(session, 7, "удалена", at)
    _panel_lead(session, 8, "не дозвонились", at)
    session.flush()
    rebuild_leads(session)


def test_statuses_map_to_orders_and_goal(session, fixed_now, monkeypatch):
    _setup(session, fixed_now, monkeypatch)
    c = Client()
    res = metrika_crm.upload(session, client=c, force=True)
    rows = {r["id"]: r for r in c.uploads[0]}
    assert "zayavki:z1" not in rows and "zayavki:z7" not in rows  # новая и удалённая не уходят
    assert rows["zayavki:z2"]["order_status"] == "IN_PROGRESS" and rows["zayavki:z2"]["goals"] == "qualified_lead"
    assert rows["zayavki:z2"]["client_ids"] == "c2" and rows["zayavki:z2"]["phones"] == "79990000002"
    assert rows["zayavki:z3"]["order_status"] == "PAID" and rows["zayavki:z3"]["revenue"] == "10000"
    assert rows["zayavki:z4"]["order_status"] == "CANCELLED" and rows["zayavki:z4"]["goals"] == "qualified_lead"
    assert rows["zayavki:z5"]["order_status"] == "CANCELLED" and rows["zayavki:z5"]["goals"] == ""
    assert rows["zayavki:z6"]["order_status"] == "SPAM" and rows["zayavki:z6"]["goals"] == ""
    assert rows["zayavki:z8"]["order_status"] == "IN_PROGRESS" and rows["zayavki:z8"]["goals"] == ""
    assert res["orders"] == 6 and res["validation"] == "PASSED"
    assert session.get(CrmOrderUpload, "zayavki:z3").order_status == "PAID"


def test_only_changed_orders_are_resent_and_hourly(session, fixed_now, monkeypatch):
    _setup(session, fixed_now, monkeypatch)
    c = Client()
    metrika_crm.upload(session, client=c)
    assert metrika_crm.upload(session, client=c)["skipped"]  # час не прошёл
    later = fixed_now + timedelta(minutes=61)
    monkeypatch.setattr(metrika_crm, "now_local", lambda: later)
    rec = session.query(CrmRecord).filter_by(external_id="z2").one()
    rec.status_raw, rec.status, rec.amount = "бронь оплачена", "prepaid", 5000
    session.flush()
    rebuild_leads(session)
    res = metrika_crm.upload(session, client=c)
    assert res["orders"] == 1
    assert c.uploads[1][0]["id"] == "zayavki:z2" and c.uploads[1][0]["order_status"] == "PAID"


def test_deleted_after_sending_goes_as_spam(session, fixed_now, monkeypatch):
    _setup(session, fixed_now, monkeypatch)
    c = Client()
    metrika_crm.upload(session, client=c, force=True)
    rec = session.query(CrmRecord).filter_by(external_id="z4").one()
    rec.status_raw, rec.status = "удалена", "spam"
    session.flush()
    rebuild_leads(session)
    metrika_crm.upload(session, client=c, force=True)
    assert [(r["id"], r["order_status"]) for r in c.uploads[1]] == [("zayavki:z4", "SPAM")]


def test_preview_sends_nothing(session, fixed_now, monkeypatch):
    _setup(session, fixed_now, monkeypatch)
    c = Client()
    res = metrika_crm.upload(session, client=c, dry_run=True)
    assert res["orders"] == 6 and res["by_status"]["IN_PROGRESS"] == 2 and not c.uploads
    assert session.query(CrmOrderUpload).count() == 0


def test_setup_goals_creates_once():
    c = Client()
    assert metrika_crm.setup_goals(client=c)["created"] is True
    c._goals = [{"id": 9, "type": "action", "name": "Квалифицированная заявка",
                 "conditions": [{"type": "exact", "url": "qualified_lead"}]},
                {"id": 10, "type": "crm", "name": "CRM: Заказ оплачен"}]
    res = metrika_crm.setup_goals(client=c)
    assert res["created"] is False and res["crm_goals"] == ["CRM: Заказ оплачен"]
    assert c.created == [("qualified_lead", "Квалифицированная заявка")]
