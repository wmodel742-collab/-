"""Календарь даты и выбор времени для форм переноса."""

from __future__ import annotations

import calendar
from datetime import date

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from bot.keyboards.tickets import TicketCB
from bot.services.schedule import shift_month

MONTHS_RU = (
    "",
    "январь",
    "февраль",
    "март",
    "апрель",
    "май",
    "июнь",
    "июль",
    "август",
    "сентябрь",
    "октябрь",
    "ноябрь",
    "декабрь",
)


class DatePickCB:
    """Короткие callback_data (лимит Telegram 64 байта).

    field: orig | newdt | ssd | nld | lessont | abs | ret | mld | mdn
    """

    PREFIX = "dtp:"
    MONTH = "dtp:m:"  # dtp:m:field:YYYY-MM
    DAY = "dtp:d:"  # dtp:d:field:YYYY-MM-DD
    TIME = "dtp:t:"  # dtp:t:field:HH:MM
    MANUAL = "dtp:txt:"  # dtp:txt:field
    NOP = "dtp:x"


# Типичное школьное расписание 08:00–21:00, шаг 30 мин
SCHOOL_TIMES: tuple[str, ...] = tuple(
    f"{h:02d}:{m:02d}" for h in range(8, 22) for m in (0, 30)
)


def date_calendar_keyboard(
    field: str,
    year: int,
    month: int,
    *,
    with_time_later: bool = True,
    nav_prefix: str | None = None,
) -> InlineKeyboardMarkup:
    """Сетка дней месяца + навигация. with_time_later только для подсказки в тексте."""
    _ = with_time_later
    nav = nav_prefix or TicketCB.NAV
    rows: list[list[InlineKeyboardButton]] = []
    title = f"{MONTHS_RU[month].capitalize()} {year}"
    prev_y, prev_m = shift_month(year, month, -1)
    next_y, next_m = shift_month(year, month, 1)
    rows.append(
        [
            InlineKeyboardButton(
                text="◀️",
                callback_data=f"{DatePickCB.MONTH}{field}:{prev_y:04d}-{prev_m:02d}",
            ),
            InlineKeyboardButton(text=title, callback_data=DatePickCB.NOP),
            InlineKeyboardButton(
                text="▶️",
                callback_data=f"{DatePickCB.MONTH}{field}:{next_y:04d}-{next_m:02d}",
            ),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(text=d, callback_data=DatePickCB.NOP)
            for d in ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")
        ]
    )
    today = date.today()
    for week in calendar.Calendar(firstweekday=0).monthdatescalendar(year, month):
        row: list[InlineKeyboardButton] = []
        for day in week:
            if day.month != month:
                row.append(InlineKeyboardButton(text="·", callback_data=DatePickCB.NOP))
                continue
            label = str(day.day)
            if day == today:
                label = f"[{day.day}]"
            row.append(
                InlineKeyboardButton(
                    text=label,
                    callback_data=f"{DatePickCB.DAY}{field}:{day.isoformat()}",
                )
            )
        rows.append(row)

    rows.append(
        [
            InlineKeyboardButton(
                text="⌨️ Ввести текстом",
                callback_data=f"{DatePickCB.MANUAL}{field}",
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(text="◀️ Назад", callback_data=f"{nav}back"),
            InlineKeyboardButton(text="❌ Отмена", callback_data=f"{nav}cancel"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def time_keyboard(
    field: str, *, nav_prefix: str | None = None
) -> InlineKeyboardMarkup:
    """Выбор времени занятия (шаг 30 мин)."""
    nav = nav_prefix or TicketCB.NAV
    rows: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for hhmm in SCHOOL_TIMES:
        row.append(
            InlineKeyboardButton(
                text=hhmm,
                callback_data=f"{DatePickCB.TIME}{field}:{hhmm}",
            )
        )
        if len(row) == 4:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append(
        [
            InlineKeyboardButton(
                text="⌨️ Ввести текстом",
                callback_data=f"{DatePickCB.MANUAL}{field}",
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(text="◀️ Назад", callback_data=f"{nav}back"),
            InlineKeyboardButton(text="❌ Отмена", callback_data=f"{nav}cancel"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def lesson_time_only_keyboard(field: str = "lessont") -> InlineKeyboardMarkup:
    """Время для постоянного переноса (lessont = новое, curlessont = исходное)."""
    return time_keyboard(field)
