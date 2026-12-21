"""Подсветка строк: что менеджеру нужно сделать по заявке прямо сейчас."""
from datetime import date, datetime, time, timedelta

from .config import get_settings
from .assign import shift_day
from .models import BOOKED_STATUS, CLOSED_STATUSES, OPEN_STATUSES, STALE_HOUR, WAITING_STATUSES, Lead

# порядок = важность; сверху то, что нужно сделать в первую очередь
FLAGS = {
    "overdue": "Просрочено",
    "new": "Новая",
    "today": "Сегодня",
    "nostep": "Нет следующего шага",
    "soon": "Праздник скоро",
    "review": "Нужен отзыв",
}
FLAG_ORDER = list(FLAGS)


def lead_flag(lead: Lead, at: datetime) -> str | None:
    today = at.date()
    if lead.status == "бронь оплачена":
        event_day = lead.booking_date or lead.holiday_date
        if lead.next_contact_at and lead.next_contact_at <= at and not _touched_after(lead, lead.next_contact_at):
            return "overdue"
        if event_day and today <= event_day <= today + timedelta(days=3):
            return "soon"
        if event_day and event_day < today and not lead.review.strip():
            return "review"
        if lead.next_contact_at and lead.next_contact_at.date() == today:
            return "today"
        return None
    if lead.status in CLOSED_STATUSES:
        return None

    if lead.next_contact_at and lead.next_contact_at <= at and not _touched_after(lead, lead.next_contact_at):
        return "overdue"
    if lead.status == "новая" and lead.taken_at is None:
        return "new"
    if lead.next_contact_at and lead.next_contact_at.date() == today and lead.next_contact_at > at:
        return "today"
    if lead.status in OPEN_STATUSES and (lead.next_contact_at is None or lead.next_contact_at <= at):
        return "nostep"
    if lead.status == "новая" and lead.next_contact_at is None:
        # взяли, но статус не поставили и шаг не назначили
        return "nostep"
    return None


# что должно быть заполнено у оплаченной брони, чтобы она ушла в «Закрыты» (Андрей, 30.11.2026).
# Шоу сюда не входит: его уточняют позже — см. show_due (Андрей, 01.12.2026)
BOOKING_REQUIRED = (("name", "имя"), ("source_id", "канал"), ("child_age", "возраст"), ("kids", "участники"),
                    ("adults", "сопровождающие"), ("booking_date", "дата"), ("booking_time", "время"),
                    ("booking_room", "комната"), ("package", "пакет"))


SHOW_DAYS = 7       # за сколько дней до праздника ищем последнюю смену менеджера (уточнить шоу)


def show_due_day(lead: Lead) -> date | None:
    """День, когда пора уточнить шоу: последняя смена менеджера заявки перед праздником.
    Смен до праздника нет (или менеджера нет) — накануне праздника."""
    if not lead.booking_date:
        return None
    from sqlalchemy import func, select
    from sqlalchemy.orm import object_session
    from .models import Shift
    s = object_session(lead)
    last = None
    if s is not None and lead.manager_id:
        # смены ищем только в последнюю неделю перед праздником: расписание ставят на неделю вперёд,
        # и «последняя известная смена» за три недели до праздника — ещё не последняя (бронь Алины 20.12, 02.12)
        last = s.scalar(select(func.max(Shift.day)).where(Shift.manager_id == lead.manager_id, Shift.day < lead.booking_date,
                                                          Shift.day >= lead.booking_date - timedelta(days=SHOW_DAYS)))
    return last or lead.booking_date - timedelta(days=1)


def booking_missing(lead: Lead, at: datetime | None = None) -> list[str]:
    """Чего не хватает оплаченной брони (пусто — бронь заполнена). Шоу — только с последней смены
    менеджера перед праздником и до дня праздника: тогда бронь возвращается в «Нужно действие»."""
    if lead.status != BOOKED_STATUS:
        return []
    miss = [t for k, t in BOOKING_REQUIRED if not getattr(lead, k)]
    from .models import only_mini
    if not lead.booking_show and at is not None and lead.booking_date and not only_mini(lead.package):
        due = show_due_day(lead)
        if due and due <= shift_day(at) <= lead.booking_date:
            miss.append("шоу")
    return miss


def is_again(lead: Lead) -> bool:
    """Клиент написал ещё раз (повтор влился в заявку), а с ним после этого ещё не работали."""
    return bool(lead.bumped_at and (lead.touched_at is None or lead.touched_at < lead.bumped_at))


EARLY_DAYS = 7      # за сколько дней до «следующего контакта» ищем последнюю смену менеджера
NEXT_SHIFT = "shift"   # значение «Следующего контакта» с кнопки «Следующая смена»
CONTACT_HOUR = 10      # заявка выходит из листа ожидания к открытию, в 10:00 дня смены


def next_shift_day(lead: Lead) -> date | None:
    """Первая смена менеджера заявки после дня, когда нажали «Следующая смена». Менеджера нет — следующий день."""
    if lead.next_shift_from is None:
        return None
    if not lead.manager_id:
        return lead.next_shift_from + timedelta(days=1)
    from sqlalchemy import func, select
    from sqlalchemy.orm import object_session
    from .models import Shift
    s = object_session(lead)
    return s.scalar(select(func.min(Shift.day)).where(Shift.manager_id == lead.manager_id, Shift.day > lead.next_shift_from)) if s else None


def resolve_next_shift(lead: Lead) -> bool:
    """Расписание появилось — «Следующая смена» превращается в обычный следующий контакт: день смены, 10:00
    (Андрей, 06.12.2026). Пока смены нет, заявка лежит в листе ожидания."""
    day = next_shift_day(lead)
    if day is None:
        return False
    lead.next_contact_at, lead.next_shift_from = datetime.combine(day, time(CONTACT_HOUR)), None
    return True


def resolve_all_next_shift(s) -> None:
    from sqlalchemy import select
    for lead in s.scalars(select(Lead).where(Lead.next_shift_from.is_not(None))):
        resolve_next_shift(lead)


def contact_day(lead: Lead) -> date | None:
    """День, когда заявка выходит из листа ожидания в «Нужно действие» (Андрей, 02.12.2026).
    Обычно это день «следующего контакта». Если в этот день у менеджера заявки нет смены —
    его последняя смена перед этим днём (не раньше чем за неделю). Смен перед датой нет — сам день контакта:
    заявка будет ждать менеджера в «Нужно действие» до его первой смены после."""
    if not lead.next_contact_at:
        return None
    target = lead.next_contact_at.date()
    if not lead.manager_id:
        return target
    from sqlalchemy import func, select
    from sqlalchemy.orm import object_session
    from .models import Shift
    s = object_session(lead)
    if s is None:
        return target
    last = s.scalar(select(func.max(Shift.day)).where(Shift.manager_id == lead.manager_id, Shift.day <= target,
                                                      Shift.day >= target - timedelta(days=EARLY_DAYS)))
    return last or target


def in_waitlist(lead: Lead, at: datetime) -> bool:
    """Следующий контакт назначен на потом — заявка в листе ожидания, пока не подойдёт её день."""
    if lead.next_shift_from is not None:
        return True                                    # ждёт следующую смену менеджера, расписания ещё нет
    if not lead.next_contact_at or lead.next_contact_at <= at:
        return False
    day, today = contact_day(lead), shift_day(at)
    if day is None or day >= lead.next_contact_at.date() or today < day:
        return True                                    # ждём времени контакта (или более ранней смены)
    # более ранняя смена наступила: показываем, если с заявкой в эту смену ещё не работали
    last = max(x for x in (lead.status_at, lead.last_action_at, lead.created_at) if x)
    return shift_day(last) >= day


def shift_since(lead: Lead, done: datetime, at: datetime) -> bool:
    """После того как с заявкой поработали, у её менеджера началась новая смена (Андрей, 02.12.2026):
    «Ждём клиента» держится до конца смены, в следующую смену менеджера заявка возвращается в «Нужно действие».
    Менеджера нет — просто на следующий день."""
    worked, today = shift_day(done), shift_day(at)
    if today <= worked:
        return False
    if not lead.manager_id:
        return True
    from sqlalchemy import select
    from sqlalchemy.orm import object_session
    from .models import Shift
    s = object_session(lead)
    if s is None:
        return True
    return s.scalar(select(Shift.id).where(Shift.manager_id == lead.manager_id, Shift.day > worked, Shift.day <= today).limit(1)) is not None


def board_group(lead: Lead, at: datetime) -> str:
    """Колонка доски заявок: new — новая, act — нужно действие, wait — отработана, ждём клиента, closed — бронь или отказ,
    later — лист ожидания (назначен следующий контакт).
    Оплаченная бронь, где заполнено не всё, — в «Нужно действие», пока не дозаполнят."""
    if lead.status == BOOKED_STATUS:
        # незаполненная бронь — задача в «Нужно действие»; назначили следующий контакт — прячется в лист ожидания
        # до его времени (Андрей, 03.12.2026). В «Брони» оплаченная бронь видна всегда — это делает доска.
        if booking_missing(lead, at) and not in_waitlist(lead, at):
            return "act"
        # у брони назначен контакт и его время пришло (или ближайшая смена перед ним), а после этого с ней не работали
        nc = lead.next_contact_at
        if nc and not in_waitlist(lead, at):
            last = max((x for x in (lead.status_at, lead.last_action_at) if x), default=None)
            if not (last and last >= nc):
                return "act"
        return "closed"
    if lead.status in CLOSED_STATUSES:
        return "closed"
    if is_again(lead):
        return "new"                                   # клиент написал ещё раз — это новое обращение (Андрей, 01.12)
    if lead.status == "новая" and lead.last_action_at is None:
        return "new"
    if in_waitlist(lead, at):
        return "later"                                 # следующий контакт назначен на потом — лист ожидания
    done = lead.last_action_at
    if done and (lead.next_contact_at is None or done >= lead.next_contact_at) and not shift_since(lead, done, at):
        return "wait"                                  # с ней поработали — ждём клиента до следующей смены её менеджера
    return "act"


WORK_FROM, WORK_TO = 10, 22          # график центра: заявки берут в работу с 10:00 до 22:00


def work_minutes(a: datetime, b: datetime) -> int:
    """Сколько минут между a и b пришлось на рабочее время 10:00–22:00."""
    total, day = 0.0, a.date()
    while day <= b.date():
        lo = max(a, datetime.combine(day, datetime.min.time()).replace(hour=WORK_FROM))
        hi = min(b, datetime.combine(day, datetime.min.time()).replace(hour=WORK_TO))
        total += max(0.0, (hi - lo).total_seconds())
        day += timedelta(days=1)
    return int(total // 60)


def is_alert(lead: Lead, at: datetime) -> bool:
    """Новая заявка висит без ответа дольше порога рабочего времени: подсветка ярче. Пришла ночью —
    счёт пойдёт с 10:00 (Андрей 21.12.2026)."""
    return (
        lead.status == "новая"
        and lead.taken_at is None
        and work_minutes(lead.created_at, at) >= get_settings().new_lead_alert_minutes
    )


def _touched_after(lead: Lead, moment: datetime) -> bool:
    return bool(lead.touched_at and lead.touched_at >= moment)


def is_stale(lead: Lead, at: datetime) -> bool:
    """Заявка в ожидании, которую со вчера никто не трогал, а уже 14:00 — пусть мигает."""
    if lead.status not in WAITING_STATUSES or at.hour < STALE_HOUR:
        return False
    last = lead.touched_at or lead.created_at
    return last < datetime.combine(at.date(), datetime.min.time())
