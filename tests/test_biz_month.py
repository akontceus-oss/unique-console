from datetime import date


def test_month_gauges_named_by_month(session):
    """Андрей 11.12: шкалы «Праздники в декабре» и «Заявки за декабрь» в «Из чего складывается погода»."""
    from partyhub.pipeline.business_weather import business_weather

    g = {x["key"]: x for x in business_weather(session, date(2026, 12, 11), {}, [])["gauges"]}
    assert g["parties_month"]["label"] == "Праздники в декабре" and g["leads_month"]["label"] == "Заявки за декабрь"
    assert list(g)[:3] == ["bookings_ahead", "parties_month", "leads_month"]
