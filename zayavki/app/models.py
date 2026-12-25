from datetime import date, datetime

from sqlalchemy import Boolean, Date, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .clock import now
from .db import Base

ROLES = ("owner", "director", "admin", "senior", "manager")
# owner — разработчик, director — директор: всё. admin — администратор. senior — старший банкетный менеджер:
# работает с заявками как менеджер и ведёт расписание смен. manager — банкетный менеджер.
TOP_ROLES = {"owner", "director"}
STAFF_ROLES = TOP_ROLES | {"admin"}
MANAGER_ROLES = {"manager", "senior"}
SCHEDULE_ROLES = TOP_ROLES | {"senior"}

# Статусы взяты из выпадающего списка таблицы «Брони»; «новая» добавлена как начальный.
STATUSES = [
    "новая",
    "написали, ждём ответа",          # написали / СМС / звонили — клиент ещё не ответил (Андрей, 01.12.2026)
    "обсуждаем",
    "информация отправлена",
    "думает",
    "назначена экскурсия",
    "бронь оплачена",
    "просто покататься",
    "отказ",
    "Далеко",
    "нецелевой лид",
    "другое",
    "Перестал отвечать",
]
# Заявка в работе: по ней нужен следующий шаг.
FIRST_TOUCH = "написали, ждём ответа"
# Слова в комментарии менеджера, по которым новая заявка сама получает FIRST_TOUCH:
# пытались связаться (написали, звонили, СМС, мессенджеры), а ответа нет. Регистр и «ё» не важны.
FIRST_TOUCH_WORDS = [
    r"написал\w*", r"отправил\w*", r"скинул\w*", r"выслал\w*", r"направил\w*", r"сообщени\w*",
    r"смс\w*", r"sms", r"эсэмэс\w*",
    r"позвонил\w*", r"звонил\w*", r"набрал\w*", r"не ?дозвон\w*", r"недозвон\w*",
    r"не бер[её]т", r"не взял\w*", r"трубк\w*", r"гудк\w*", r"гудок", r"сбрасыва\w*", r"сбросил\w*", r"сброс",
    r"занято", r"вне зоны", r"недоступ\w*", r"не доступ\w*", r"автоответчик\w*", r"абонент\w*", r"не обслужива\w*",
    r"тг", r"tg", r"телег\w*", r"телеграм\w*", r"telegram", r"телеге",
    r"ват?сап\w*", r"вацап\w*", r"вотсап\w*", r"ват?с ап\w*", r"вотс ап\w*", r"whats ?app", r"ватсапп\w*", r"вотсапп\w*",
    r"макс", r"максе", r"максу", r"максом", r"макса", r"max", r"мах", r"махе",
    r"вайбер\w*", r"viber", r"вк", r"вконтакт\w*",
    r"не чита\w*", r"не прочит\w*", r"не открыва\w*", r"не открыл\w*", r"не отвеча\w*", r"без ответа", r"молчит",
    r"игнор\w*", r"тишина", r"жд[её]м ответа", r"жду ответа", r"был[аи]? давно", r"был[аи]? в сети",
]
# …но если из комментария видно, что разговор состоялся, — статус не трогаем
FIRST_TOUCH_STOP = [
    r"(?<!не )ответил\w*", r"(?<!не )ответила", r"договорил\w*", r"поговорил\w*", r"созвонил\w*", r"обсудил\w*",
    r"согласовал\w*", r"думает", r"подумает", r"бронь", r"бронир\w*", r"предоплат\w*", r"оплатил\w*", r"отказ\w*",
    r"интересует", r"приедут", r"придут", r"экскурси\w*",
]
OPEN_STATUSES = {FIRST_TOUCH, "обсуждаем", "информация отправлена", "думает", "Перестал отвечать", "назначена экскурсия"}
# «Не дозвонились» убран 27.11: то же, что «не отвечает» (Перестал отвечать). Старые заявки переводятся сами.
OLD_STATUS_RENAMES = {"не дозвонились": "Перестал отвечать"}
# Удалённая заявка: не показывается в таблице, журнале и сводке, возвращается из фильтра «Удалённые»
DELETED_STATUS = "удалена"
CLOSED_STATUSES = {"отказ", "Далеко", "нецелевой лид", "просто покататься", "другое", DELETED_STATUS}
# «Жёлтые» статусы: с клиентом ещё работаем. Заявка переносится на следующую смену своего менеджера,
# не тронули до 14:00 — строка пульсирует. «Просто покататься» сюда не входит.
WAITING_STATUSES = {FIRST_TOUCH, "информация отправлена", "обсуждаем", "думает", "назначена экскурсия", "Перестал отвечать"}
# Режим ожидания для повторных заявок: с клиентом ещё работаем — новую заявку вливаем в эту
MERGE_STATUSES = {"новая"} | WAITING_STATUSES
STALE_HOUR = 14
# Статистика менеджеров. Неквалифицированные: разговора не было или клиенту не нужен праздник.
UNQUALIFIED_STATUSES = {"новая", FIRST_TOUCH, "Перестал отвечать", "не дозвонились", "просто покататься", "нецелевой лид", DELETED_STATUS}
BOOKED_STATUS = "бронь оплачена"
# Действия менеджера с клиентом, которые он отмечает сам (звонки позже придут из АТС), и их итог
ACTION_KINDS = {"call": "Позвонил", "tg": "Написал в Telegram", "wa": "Написал в WhatsApp", "max": "Написал в MAX", "sms": "Отправил СМС"}
ACTION_RESULTS = {"answered": "ответил", "noanswer": "не ответил", "waiting": "жду ответа"}
# Цены (как на happy-birthday-msk.ru, src/data/site.ts): пакет на 3 часа, 7 участников + 7 сопровождающих.
# weekday — пн–пт (Мини — только пн–чт), weekend — сб и вс; extra — доплата за участника сверх включённых.
PRICES = {
    "packages": {"Мини": {"weekday": 23000, "weekend": None, "extra": 2000},
                 "Стандарт": {"weekday": 32000, "weekend": 39000, "extra": 2500},
                 "Медиум": {"weekday": 37000, "weekend": 44000, "extra": 3000},
                 "Премиум": {"weekday": 42000, "weekend": 49000, "extra": 3500}},
    "included": 7,            # участников и сопровождающих в пакете
    "extra_adult": 1000,      # сопровождающий сверх включённых
    "tesla": 10000,           # Тесла-шоу к пакету
    "extra_show": 5000,       # каждое шоу сверх одного включённого (предварительно, 27.11)
    "extra_hour": 5000,       # продление комнаты на час
}
HOLD_HOURS = 24          # бронь без предоплаты держим сутки, потом время можно отдавать


def only_mini(package: str) -> bool:
    """Бронь только на «Мини» (одна комната или несколько): шоу в пакет не входит — только за доплату,
    поэтому не обязательно (Андрей, 06.12.2026)."""
    names = {p.split("×")[0].strip() for p in (package or "").split(" + ") if p.strip()}
    return names == {"Мини"}


def mixed_package(package: str) -> bool:
    """«Медиум + Премиум» — разные пакеты (нужно согласование); «Медиум ×2» — нет."""
    return len({p.split("×")[0].strip() for p in (package or "").split(" + ") if p.strip()}) > 1

# Обработанная заявка: всё, что обязательно узнать на первом созвоне
PROCESSED_FIELDS = ("name", "phone", "status", "source_id", "child_age")
# Качество карточки: что должно быть заполнено; поля брони — только у забронированных
QUALITY_FIELDS = ("status", "source_id", "holiday_date", "child_age", "kids", "adults", "manager_comment")
QUALITY_BOOKING_FIELDS = ("booking_date", "booking_room", "booking_time", "package", "booking_show")   # пакет выбирается вместе с бронью
# причины отказа (по комментариям менеджеров в таблице «Брони», 30.11.2026)
REFUSAL_REASONS = ["отменили праздник", "дорого", "далеко", "не подошло время", "выбрали другое место", "не устроили условия",
                   "не подходит формат", "передумали отмечать праздник", "были у нас, не понравилось", "другое"]
# причины «нецелевого лида» — то же поле refusal_reason
NONTARGET_REASONS = ["спам, номер не работает", "ошиблись номером, заявку не оставляли",
                     "взрослые, корпоратив, профкартинг", "другая услуга (сертификат и т. п.)"]
REASON_RENAMES = {"передумали, отменили праздник": "передумали отмечать праздник"}
REASON_STATUSES = {"отказ": REFUSAL_REASONS, "нецелевой лид": NONTARGET_REASONS}
PACKAGES = ["Мини", "Стандарт", "Медиум", "Премиум"]
CONTACT_CHANNELS = ["МАКС", "Telegram", "WhatsApp", "звонок", "СМС"]
# С какого сайта пришла заявка: метка site в адресе приёма → название в таблице
SITE_LABELS = {
    "site": "Сайт Happy Birthday MSK",
    "hbmsk": "Сайт Happy Birthday MSK",
    "tilda-vnukovo": "Сайт Внуково Crazy Drift",
    "tilda-hbmsk": "Сайт Happy Birthday MSK (Тильда)",
    "manual": "Вручную",
}
# Адрес сайта — ссылкой под названием
# реакция бота на сообщение о заявке, когда менеджер проставил статус
PROCESSED_REACTION = "💯"      # заявку взяли в работу: взяли, статус, действие, комментарий или любое поле (Андрей, 01.12)
SITE_URLS = {"site": "happy-birthday-msk.ru", "hbmsk": "happy-birthday-msk.ru", "tilda-hbmsk": "happy-birthday-msk.ru",
             "tilda-vnukovo": "vnukovo-crazydrift.ru"}
# Вкладки карточки заявки. Значение вне списка можно вписать вручную («Другое»).
# Сетка выходного: три «цепочки» с шагом 4 часа (праздник 3 ч + час перерыва), см. app/booking.py
BOOKING_TIMES = [("Утро", ["10:00", "10:30", "11:00"]), ("Обед", ["14:00", "14:30", "15:00"]),
                 ("Вечер", ["18:00", "18:30", "19:00"])]
# порядок колонок в журнале (Андрей, 03.12.2026). Бронь привязана к комнате по названию, не по номеру колонки:
# от перестановки ни одна бронь комнату не меняет
ROOMS = ["Монако", "Барселона", "Сингапур"]
# шоу-программы как на сайте happy-birthday-msk.ru (src/data/site.ts). «ЧВК» — то же, что «Что в коробке?»
# шоу для выбора; с 09.12.2026 вместо «Усатой вечеринки» — «Лаборатория пр. Зума» (в старых бронях «Усатая вечеринка»
# остаётся как была: карточка показывает и сохраняет шоу, которого уже нет в списке)
SHOWS = ["Что в коробке?", "Шариковая дискотека", "Лаборатория пр. Зума", "Игровой бум", "Мафия", "Тесла-шоу"]
PREPAID_PRESETS = [5000]   # 10 000 убрали (Андрей, 30.11): иначе — своя сумма

# Источники «Как узнали» из разбора чата Битрикс24. По ним консоль (pult.drozdgid.ru) считает
# заявки и брони по источникам, когда у заявки нет UTM-метки и звонка через колтрекинг.
DEFAULT_SOURCES = [
    # порядок — как в списке у менеджера (решение Андрея 25.11): реклама и интернет, потом рекомендации
    ("Реклама и интернет", "Яндекс Директ"),
    ("Реклама и интернет", "Реклама ВКонтакте"),
    ("Реклама и интернет", "Поиск Яндекса"),
    ("Реклама и интернет", "Поиск Google"),
    ("Реклама и интернет", "Яндекс Карты"),
    ("Реклама и интернет", "2ГИС"),
    ("Реклама и интернет", "Instagram"),
    ("Реклама и интернет", "Реклама на Ozon"),
    ("Реклама и интернет", "Биглион"),
    ("Реклама и интернет", "Комсомольская правда"),
    ("Реклама и интернет", "Time Out"),
    ("Реклама и интернет", "Интернет, не уточнили"),
    ("Реклама и интернет", "Сайт"),
    ("Рекомендации и знакомые", "Друзья, подруга"),
    ("Рекомендации и знакомые", "Были на чужом празднике"),
    ("Рекомендации и знакомые", "Приходили раньше"),
    ("Рекомендации и знакомые", "Живут рядом, увидели вывеску"),
]
# Убраны из списка 25.11: у старых заявок остаются, в выборе не показываются
HIDDEN_SOURCES = ["Реклама, не помнит где", "Группа ВКонтакте", "Другое"]
SOURCE_RENAMES = {"Тайм Аут": "Time Out"}
# канал «не определено» — ставит только владелец (Андрей, 01.12.2026): закрывает «Дозаполнить: канал»
OWNER_SOURCE = ("Служебное", "Не определено")


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    login: Mapped[str] = mapped_column(String(64), unique=True)
    name: Mapped[str] = mapped_column(String(128))
    role: Mapped[str] = mapped_column(String(16), default="manager")
    password_hash: Mapped[str] = mapped_column(String(256))
    phone: Mapped[str] = mapped_column(String(32), default="")
    telegram: Mapped[str] = mapped_column(String(64), default="")
    allow_table: Mapped[bool] = mapped_column(Boolean, default=False)   # разработчик разрешил вид «Таблица»
    hide_table: Mapped[bool] = mapped_column(Boolean, default=False)    # разработчик выключил «Таблицу» сам себе
    push_bookings_off: Mapped[bool] = mapped_column(Boolean, default=False)   # сам выключил уведомления о бронях на телефон
    avatar: Mapped[str | None] = mapped_column(Text, nullable=True)       # фото профиля (data:image/jpeg;base64, ~15 КБ)
    push_leads_off: Mapped[bool] = mapped_column(Boolean, default=False)      # сам выключил уведомления о новых заявках на телефон
    sound_off: Mapped[bool] = mapped_column(Boolean, default=False)     # выключил себе звук (не у банкетных менеджеров)
    # Цвет менеджера в расписании.
    color: Mapped[str] = mapped_column(String(16), default="#4f7cff")
    # логин сотрудника в ВАТС МегаФон (или внутренний номер): по нему звонок привязывается к менеджеру
    ats_login: Mapped[str] = mapped_column(String(64), default="")
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class TariffDay(Base):
    """Календарь тарифов: день, у которого тариф не по дню недели. kind: weekend — выходной/праздничный
    (цены выходного, без «Мини», сетка выходного), weekday — будний. Дней без записи это не касается: пн–пт будни, сб–вс выходные."""
    __tablename__ = "tariff_days"
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    kind: Mapped[str] = mapped_column(String(16))
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class Shift(Base):
    """Смена на день: заявки с 22:00 предыдущего дня до 21:59 этого дня получает этот менеджер.

    Поля start/end остались от прежней версии и в распределении не участвуют."""

    __tablename__ = "shifts"
    __table_args__ = (UniqueConstraint("day", "manager_id", name="uq_shift_day_manager"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    day: Mapped[date] = mapped_column(Date, index=True)
    manager_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    start: Mapped[str] = mapped_column(String(5), default="08:00")
    end: Mapped[str] = mapped_column(String(5), default="22:00")
    manager: Mapped[User] = relationship()


class Source(Base):
    __tablename__ = "sources"
    id: Mapped[int] = mapped_column(primary_key=True)
    group: Mapped[str] = mapped_column(String(64))
    name: Mapped[str] = mapped_column(String(128))
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    order: Mapped[int] = mapped_column(Integer, default=0)


class Employee(Base):
    """Сотрудник картинга (младший администратор): его выбирают в новой заявке — «кто оставил заявку».
    В панель он не входит, список ведёт администратор."""
    __tablename__ = "employees"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128))
    active: Mapped[bool] = mapped_column(Boolean, default=True)


class Setting(Base):
    """Настройки панели, которые разработчик включает во вкладке «Настройки» (ключ → "1"/"0")."""
    __tablename__ = "settings"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(String(255), default="")


# что можно включать и выключать; по умолчанию всё включено
SETTINGS = {
    "tg_overdue": "Напоминания о непринятых заявках",
    "tg_bookings": "Брони в Telegram",
    "tg_manual": "Заявки, добавленные вручную",
    "tg_site": "Заявки с сайтов",
    "tg_react": "Реакция на обработанные заявки",
    "tg_schedule": "Напоминание о расписании по воскресеньям",
    "push_bookings": "Уведомления о бронях на телефон (без Telegram)",
}


def setting_on(s, key: str) -> bool:
    row = s.get(Setting, key)
    return row is None or row.value != "0"


class PushSub(Base):
    """Подписка браузера или телефона сотрудника на уведомления панели (Web Push)."""
    __tablename__ = "push_subs"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    endpoint: Mapped[str] = mapped_column(Text, unique=True)
    p256dh: Mapped[str] = mapped_column(String(255))
    auth: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime)


class Notice(Base):
    """Разовые оповещения, которые уже отправлены (например, «расписание не проставлено» за конкретное воскресенье)."""
    __tablename__ = "notices"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime, default=now)


class Lead(Base):
    __tablename__ = "leads"
    id: Mapped[int] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now, index=True)
    # № за день у менеджера, как «№ п/п» в таблице
    day_no: Mapped[int] = mapped_column(Integer, default=0)
    # откуда пришла: manual / tilda-landing / tilda-site / site / ...
    channel: Mapped[str] = mapped_column(String(32), default="manual")
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    employee_id: Mapped[int | None] = mapped_column(Integer, nullable=True)   # кто из сотрудников оставил заявку
    # последнее действие менеджера с клиентом (позвонил, написал) — для доски заявок
    last_action_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_action_kind: Mapped[str | None] = mapped_column(String(16), nullable=True)
    last_action_result: Mapped[str | None] = mapped_column(String(16), nullable=True)
    actions_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # напоминания в Telegram «заявка не обработана»: [[id сообщения, текст], ...] и отметка, что её взяли
    overdue_tg: Mapped[str | None] = mapped_column(Text, nullable=True)
    # «клиент написал ещё раз, 30 минут без ответа»: {"bumped": когда написал, "mid": id сообщения, "text": текст}
    again_tg: Mapped[str | None] = mapped_column(Text, nullable=True)
    # отмена праздника директором (Андрей 20.12.2026): keep — предоплата остаётся у нас (бронь засчитывается
    # менеджеру, без пакета), refund — вернули предоплату (бронь не засчитывается)
    cancel_kind: Mapped[str] = mapped_column(String(8), default="")
    # бесплатная бронь (свои, блогеры, бартер — Андрей 20.12.2026): время в журнале занято как у оплаченной,
    # но в сводке, зарплате и статистике заявка не считается. Ставят только разработчик и директор.
    free: Mapped[bool | None] = mapped_column(Boolean, default=False, nullable=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # перенесена с прошлой смены: от кого и когда
    moved_from_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    moved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # бронь в карточке менялась, а в Telegram ещё не отправляли: уйдёт при закрытии карточки (или через 3 минуты)
    tg_dirty_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    phone: Mapped[str] = mapped_column(String(32), default="")
    phone_norm: Mapped[str] = mapped_column(String(16), default="", index=True)
    name: Mapped[str] = mapped_column(String(128), default="")
    source_id: Mapped[int | None] = mapped_column(ForeignKey("sources.id"), nullable=True)
    source_text: Mapped[str] = mapped_column(Text, default="")
    utm_source: Mapped[str] = mapped_column(String(128), default="")
    utm_medium: Mapped[str] = mapped_column(String(128), default="")
    utm_campaign: Mapped[str] = mapped_column(String(256), default="")
    utm_content: Mapped[str] = mapped_column(String(256), default="")
    utm_term: Mapped[str] = mapped_column(String(256), default="")
    holiday_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    holiday_text: Mapped[str] = mapped_column(String(128), default="")
    admin_comment: Mapped[str] = mapped_column(Text, default="")

    manager_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True, index=True)
    # пришла вне смены, менеджер увидит её на следующей смене
    late: Mapped[bool] = mapped_column(Boolean, default=False)
    taken_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # что ушло в Telegram о брони (JSON); пусто — не отправляли
    booking_sent: Mapped[str | None] = mapped_column(Text, nullable=True, default="")
    push_sent: Mapped[str | None] = mapped_column(Text, nullable=True, default="")      # бронь, о которой уже ушло уведомление на телефон
    booking_msg_id: Mapped[int | None] = mapped_column(Integer, nullable=True)   # id этого сообщения в чате
    # сообщение «Новая заявка» в чате (с сайта или вручную): id и поставлена ли реакция «обработана»
    new_msg_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    new_msg_reacted: Mapped[bool] = mapped_column(Boolean, default=False)   # реакция стоит — больше не трогаем
    new_msg_reaction: Mapped[str] = mapped_column(String(8), default="")     # какая реакция стоит сейчас
    new_msg_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)   # когда ушло сообщение (повтор — новое сообщение и новая реакция)

    status: Mapped[str] = mapped_column(String(32), default="новая")
    refusal_reason: Mapped[str] = mapped_column(String(64), default="")
    refusal_note: Mapped[str] = mapped_column(Text, default="")      # «Подробнее»: куда ушли, что не устроило
    contact_channel: Mapped[str] = mapped_column(String(64), default="")      # несколько — «Telegram + WhatsApp»
    child_age: Mapped[str] = mapped_column(String(16), default="")
    kids: Mapped[str] = mapped_column(String(16), default="")
    adults: Mapped[str] = mapped_column(String(16), default="")
    package: Mapped[str] = mapped_column(String(64), default="")
    next_contact_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    # «Следующий контакт» → «Следующая смена», а расписания ещё нет: день смены, когда нажали. Появится смена
    # менеджера позже этого дня — next_contact_at встанет на неё (10:00), поле очистится
    next_shift_from: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    excursion_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)   # когда экскурсия (+10 минут катания)
    manager_comment: Mapped[str] = mapped_column(Text, default="")
    review: Mapped[str] = mapped_column(Text, default="")
    tint: Mapped[str] = mapped_column(String(9), default="")
    prepaid_set_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)   # когда поставили дату оплаты (в тот же день её можно поправить)    # свой цвет карточки (#rrggbb): правые 30% карточки на доске

    # Бронь (как сообщение «Бронь: …» в чате)
    booking_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    booking_time: Mapped[str] = mapped_column(String(32), default="")
    booking_room: Mapped[str] = mapped_column(String(128), default="")
    booking_show: Mapped[str] = mapped_column(String(128), default="")
    booking_hours: Mapped[int | None] = mapped_column(Integer, nullable=True)   # длительность брони, ч (пусто — 3)
    # доп. время брони, мин (шаг 15): ранний заезд до начала праздника и продление после конца — комната занята
    extra_before: Mapped[int | None] = mapped_column(Integer, nullable=True)
    extra_after: Mapped[int | None] = mapped_column(Integer, nullable=True)
    booking_room_hours: Mapped[str | None] = mapped_column(Text, nullable=True)   # JSON {"Монако": 6}: длительность по комнатам, если разная
    booking_room_packages: Mapped[str | None] = mapped_column(Text, nullable=True)   # JSON {"Монако": "Стандарт"}: пакет каждой комнаты
    status_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)   # последнее изменение человеком (по нему — день в «Ждём» и «Закрыты»)
    booking_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # когда поставили бронь (для 24 ч без предоплаты)
    prepaid_at: Mapped[date | None] = mapped_column(Date, nullable=True)
    prepaid_amount: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # Пометки через запятую: «экскурсия» — клиент просил экскурсию (назначают отдельно)
    tags: Mapped[str] = mapped_column(String(128), default="")
    # Повторные заявки клиента за 24 часа вливаются сюда: сколько влилось и когда последняя
    merged_count: Mapped[int] = mapped_column(Integer, default=0)
    bumped_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # Клиент уже обращался раньше (больше суток назад): прошлая заявка
    prev_lead_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # ClientID Метрики (cookie _ym_uid) из форм сайта через пробел: по нему консоль находит все визиты
    # клиента и строит путь «первое, второе, третье касание». У повторных заявок дописываются новые
    ym_client_ids: Mapped[str] = mapped_column(String(255), default="")

    # когда заявку последний раз меняли (не считая автоматических полей)
    touched_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now, onupdate=now)

    manager: Mapped[User | None] = relationship(foreign_keys=[manager_id])
    source: Mapped[Source | None] = relationship()


class LeadEvent(Base):
    """История изменений заявки."""

    __tablename__ = "lead_events"
    id: Mapped[int] = mapped_column(primary_key=True)
    lead_id: Mapped[int] = mapped_column(ForeignKey("leads.id"), index=True)
    at: Mapped[datetime] = mapped_column(DateTime, default=now)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    field: Mapped[str] = mapped_column(String(64))
    old: Mapped[str] = mapped_column(Text, default="")
    new: Mapped[str] = mapped_column(Text, default="")
    user: Mapped[User | None] = relationship()


class AtsUser(Base):
    """Сотрудник ВАТС МегаФон (справочник из АТС): чтобы у звонка было видно имя учётной записи АТС,
    даже если она не закреплена за менеджером панели — например, общий телефон администраторов."""
    __tablename__ = "ats_users"
    login: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(128), default="")
    ext: Mapped[str] = mapped_column(String(32), default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now, onupdate=now)


class Call(Base):
    """Звонок через ВАТС МегаФон. Строку создаёт событие (event) или итог звонка (history);
    итог дописывает длительность, статус и ссылку на запись. Ключ — callid АТС."""

    __tablename__ = "calls"
    id: Mapped[int] = mapped_column(primary_key=True)
    callid: Mapped[str] = mapped_column(String(64), unique=True)
    # hook — звонок пришёл сообщением АТС; пусто — из истории АТС. history_uid — id того же звонка в истории,
    # если он отличается от id в сообщении (тогда звонок из сообщения и из истории сведены в одну строку).
    source: Mapped[str] = mapped_column(String(8), default="")
    history_uid: Mapped[str] = mapped_column(String(64), default="", index=True)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=now, index=True)
    direction: Mapped[str] = mapped_column(String(8), default="in")        # in | out
    # Success / Missed / Cancel / Busy / NotAvailable / NotAllowed / NotFound; пока звонок идёт — пусто
    status: Mapped[str] = mapped_column(String(16), default="")
    # последнее событие: INCOMING / ACCEPTED / COMPLETED / CANCELLED / OUTGOING / TRANSFERRED
    state: Mapped[str] = mapped_column(String(16), default="")
    phone: Mapped[str] = mapped_column(String(32), default="")
    phone_norm: Mapped[str] = mapped_column(String(16), default="", index=True)
    diversion: Mapped[str] = mapped_column(String(32), default="")         # номер АТС, на который звонили
    ats_user: Mapped[str] = mapped_column(String(64), default="")
    ext: Mapped[str] = mapped_column(String(16), default="")
    group_name: Mapped[str] = mapped_column(String(128), default="")
    duration_sec: Mapped[int | None] = mapped_column(Integer, nullable=True)
    record_url: Mapped[str] = mapped_column(Text, default="")
    rating: Mapped[int | None] = mapped_column(Integer, nullable=True)
    manager_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True, index=True)
    lead_id: Mapped[int | None] = mapped_column(ForeignKey("leads.id"), nullable=True, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now, onupdate=now, index=True)

    manager: Mapped[User | None] = relationship()
