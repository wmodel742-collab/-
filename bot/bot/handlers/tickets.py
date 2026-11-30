"""Создание, списки, поиск и действия по заявкам (этап 2)."""

from __future__ import annotations

from datetime import date

from aiogram import F, Router
from aiogram.filters import BaseFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from sqlalchemy.orm import Session

from bot.db.models import (
    REPLACEMENT_TICKET_TYPES,
    Ticket,
    TicketInitiator,
    TicketStatus,
    TicketType,
    User,
    UserRole,
)
from bot.keyboards.datetime_pick import (
    DatePickCB,
    date_calendar_keyboard,
    lesson_time_only_keyboard,
    time_keyboard,
)
from bot.keyboards.mass import mass_ticket_card_keyboard
from bot.keyboards.menus import main_menu_keyboard
from bot.keyboards.replacement import replacement_ticket_card_keyboard
from bot.keyboards.tickets import (
    TicketCB,
    cancel_back_keyboard,
    comment_keyboard,
    initial_state_keyboard,
    initiator_keyboard,
    preview_keyboard,
    slot_mode_keyboard,
    ticket_card_keyboard,
    tickets_list_keyboard,
    transfer_type_keyboard,
    urgent_need_keyboard,
    weekday_keyboard,
)
from bot.middlewares.auth import user_has_role
from bot.services.tickets import (
    add_ticket_comment,
    can_claim_ticket,
    can_manage_ticket,
    can_view_ticket,
    change_ticket_status,
    claim_ticket,
    create_ticket,
    format_preview_from_fsm,
    format_ticket_card,
    format_ticket_list_text,
    get_ticket_by_id,
    list_active_tickets,
    list_tickets_by_creator,
    list_urgent_flag_tickets,
    list_waiting_reply_tickets,
    parse_date_ru,
    search_tickets,
    ticket_payload_from_fsm,
)

router = Router(name="tickets")


class CreateTicketFSM(StatesGroup):
    choosing_type = State()
    urgent_need = State()
    teacher = State()
    student_name = State()
    student_id = State()
    # one_time
    original_datetime = State()
    slot_mode = State()
    new_datetime = State()
    # permanent
    current_weekday = State()
    current_lesson_time = State()
    new_weekday = State()
    lesson_time = State()  # новое время (если уже согласовано)
    schedule_start_date = State()
    nearest_lesson_date = State()
    # common
    initiator = State()
    comment = State()
    initial_state = State()
    preview = State()


class SearchTicketFSM(StatesGroup):
    waiting_query = State()


class CommentTicketFSM(StatesGroup):
    waiting_text = State()


# «Уже написали?» — позже с карточки; комментарий — окошки препода / заметка.
COMMON_TAIL = ("comment", "initiator", "preview")
ONE_TIME_STEPS = (
    "teacher",
    "student_name",
    "original_datetime",
    "slot_mode",
    "new_datetime",
) + COMMON_TAIL
PERMANENT_STEPS = (
    "teacher",
    "student_name",
    "current_weekday",
    "current_lesson_time",
    "slot_mode",
    "new_weekday",
    "lesson_time",
    "schedule_start_date",
    "nearest_lesson_date",
) + COMMON_TAIL
# Срочно сегодня: без выбора нового слота — куратор решит по ходу
URGENT_STEPS = (
    "urgent_need",
    "teacher",
    "student_name",
    "original_datetime",
) + COMMON_TAIL

# Шаги нового слота — только если уже согласовано
# (current_lesson_time всегда спрашиваем — это исходное время)
_AGREED_ONLY_STEPS = frozenset(
    {"new_datetime", "new_weekday", "lesson_time", "schedule_start_date"}
)

STEP_TO_STATE: dict[str, State] = {
    "choosing_type": CreateTicketFSM.choosing_type,
    "urgent_need": CreateTicketFSM.urgent_need,
    "teacher": CreateTicketFSM.teacher,
    "student_name": CreateTicketFSM.student_name,
    "original_datetime": CreateTicketFSM.original_datetime,
    "slot_mode": CreateTicketFSM.slot_mode,
    "new_datetime": CreateTicketFSM.new_datetime,
    "current_weekday": CreateTicketFSM.current_weekday,
    "current_lesson_time": CreateTicketFSM.current_lesson_time,
    "new_weekday": CreateTicketFSM.new_weekday,
    "lesson_time": CreateTicketFSM.lesson_time,
    "schedule_start_date": CreateTicketFSM.schedule_start_date,
    "nearest_lesson_date": CreateTicketFSM.nearest_lesson_date,
    "initiator": CreateTicketFSM.initiator,
    "comment": CreateTicketFSM.comment,
    "initial_state": CreateTicketFSM.initial_state,
    "preview": CreateTicketFSM.preview,
}


def _can_create(user: User) -> bool:
    return user_has_role(
        user, UserRole.CURATOR, UserRole.SENIOR_TEACHER, UserRole.ADMIN
    )


def _can_list_active(user: User) -> bool:
    return user_has_role(
        user, UserRole.CURATOR, UserRole.ADMIN, UserRole.SENIOR_TEACHER
    )


def _can_list_mine(user: User) -> bool:
    return user_has_role(user, UserRole.SENIOR_TEACHER, UserRole.ADMIN, UserRole.CURATOR)


def _can_search(user: User) -> bool:
    return user_has_role(
        user, UserRole.CURATOR, UserRole.SENIOR_TEACHER, UserRole.ADMIN
    )


async def _prompt_step(message: Message, state: FSMContext, step: str) -> None:
    """Показать вопрос текущего шага."""
    await state.update_data(current_step=step)
    await state.set_state(STEP_TO_STATE[step])

    prompts: dict[str, tuple[str, object]] = {
        "teacher": (
            "Введите <b>имя преподавателя</b>:",
            cancel_back_keyboard(show_back=True),
        ),
        "student_name": (
            "Введите <b>ФИО ученика</b>:",
            cancel_back_keyboard(show_back=True),
        ),
        "current_weekday": (
            "Выберите <b>текущий</b> день недели:",
            weekday_keyboard(field="current"),
        ),
        "new_weekday": (
            "Выберите <b>новый</b> день недели:",
            weekday_keyboard(field="new"),
        ),
        "initiator": (
            "Кто <b>инициатор</b> переноса?",
            initiator_keyboard(),
        ),
        "comment": (
            "Комментарий (или «Пропустить»):\n"
            "Сюда можно вписать <b>окна, которые может предложить препод</b>, "
            "и что нужно сказать ученику.\n"
            "Для срочного кейса — кратко, что случилось со связью / уроком.",
            comment_keyboard(),
        ),
        "initial_state": (
            "Начальное состояние заявки:",
            initial_state_keyboard(),
        ),
    }

    if step == "preview":
        data = await state.get_data()
        text = format_preview_from_fsm(data)
        await message.answer(text, parse_mode="HTML", reply_markup=preview_keyboard())
        return

    if step == "choosing_type":
        await message.answer(
            "Выберите тип переноса:",
            reply_markup=transfer_type_keyboard(),
        )
        return

    if step == "urgent_need":
        await message.answer(
            "🚨 <b>Срочно сегодня</b>\n"
            "Связь у препода плохая / урок вот-вот — что нужно сделать?",
            parse_mode="HTML",
            reply_markup=urgent_need_keyboard(),
        )
        return

    # Дата/время через календарь (для срочных уведомлений «урок близко»)
    today = date.today()
    if step == "original_datetime":
        data = await state.get_data()
        await state.update_data(dtp_field="orig", dtp_pending_date=None)
        if data.get("is_urgent"):
            prompt = (
                "Выберите <b>время сегодняшнего</b> занятия в календаре\n"
                "(дата — сегодня, затем время):"
            )
        else:
            prompt = (
                "Выберите <b>дату исходного</b> занятия в календаре\n"
                "(потом выберете время):"
            )
        await message.answer(
            prompt,
            parse_mode="HTML",
            reply_markup=date_calendar_keyboard("orig", today.year, today.month),
        )
        return
    if step == "current_lesson_time":
        await state.update_data(dtp_field="curlessont")
        await message.answer(
            "Выберите <b>время текущего (изначального) урока</b>:",
            parse_mode="HTML",
            reply_markup=lesson_time_only_keyboard("curlessont"),
        )
        return
    if step == "slot_mode":
        data = await state.get_data()
        if data.get("ticket_type") == TicketType.PERMANENT.value:
            text = (
                "Новый день уже согласован с учеником?\n"
                "• <b>Согласовано</b> — выберем новый день и время\n"
                "• <b>Ещё не согласовано</b> — связаться и предложить окна"
            )
        else:
            text = (
                "Новое время уже известно?\n"
                "• <b>Согласовано</b> — препод договорился с учеником\n"
                "• <b>Ещё не согласовано</b> — связаться и предложить / слот ещё ищем"
            )
        await message.answer(
            text,
            parse_mode="HTML",
            reply_markup=slot_mode_keyboard(),
        )
        return
    if step == "new_datetime":
        await state.update_data(dtp_field="newdt", dtp_pending_date=None)
        await message.answer(
            "Выберите <b>согласованную новую дату</b> в календаре\n"
            "(потом выберете время):",
            parse_mode="HTML",
            reply_markup=date_calendar_keyboard("newdt", today.year, today.month),
        )
        return
    if step == "lesson_time":
        await state.update_data(dtp_field="lessont")
        await message.answer(
            "Выберите <b>новое время</b> занятия:",
            parse_mode="HTML",
            reply_markup=lesson_time_only_keyboard("lessont"),
        )
        return
    if step == "schedule_start_date":
        await state.update_data(dtp_field="ssd", dtp_pending_date=None)
        await message.answer(
            "Выберите <b>дату начала нового расписания</b>:",
            parse_mode="HTML",
            reply_markup=date_calendar_keyboard(
                "ssd", today.year, today.month, with_time_later=False
            ),
        )
        return
    if step == "nearest_lesson_date":
        await state.update_data(dtp_field="nld", dtp_pending_date=None)
        await message.answer(
            "Выберите <b>дату ближайшего затронутого занятия</b>:",
            parse_mode="HTML",
            reply_markup=date_calendar_keyboard(
                "nld", today.year, today.month, with_time_later=False
            ),
        )
        return

    text, markup = prompts[step]
    await message.answer(text, parse_mode="HTML", reply_markup=markup)


def _steps_for(ticket_type: str) -> tuple[str, ...]:
    if ticket_type == TicketType.ONE_TIME.value:
        return ONE_TIME_STEPS
    return PERMANENT_STEPS


def _effective_steps(data: dict) -> list[str]:
    if data.get("is_urgent"):
        return list(URGENT_STEPS)
    steps = list(_steps_for(str(data["ticket_type"])))
    if data.get("slot_mode") in {"search", "later"}:
        steps = [s for s in steps if s not in _AGREED_ONLY_STEPS]
    return steps


async def _goto_next(message: Message, state: FSMContext, after_step: str) -> None:
    data = await state.get_data()
    steps = _effective_steps(data)
    idx = steps.index(after_step)
    if idx + 1 >= len(steps):
        await _prompt_step(message, state, "preview")
        return
    await _prompt_step(message, state, steps[idx + 1])


# ---------------------------------------------------------------------------
# Старт создания
# ---------------------------------------------------------------------------


@router.message(F.text.in_({"Добавить перенос", "Создать заявку"}))
async def start_create_ticket(
    message: Message, state: FSMContext, db_user: User
) -> None:
    if not _can_create(db_user):
        await message.answer("Недостаточно прав для создания заявки.")
        return
    await state.clear()
    await state.set_state(CreateTicketFSM.choosing_type)
    await state.update_data(
        current_step="choosing_type",
        comment="",
        initial_state="not_written",
        is_urgent=False,
    )
    await message.answer(
        "🥑 Создание заявки на перенос.\nВыберите тип:",
        reply_markup=transfer_type_keyboard(),
    )


@router.message(F.text == "🚨 Срочно сегодня")
async def start_urgent_today(
    message: Message, state: FSMContext, db_user: User
) -> None:
    if not _can_create(db_user):
        await message.answer("Недостаточно прав для создания заявки.")
        return
    await state.clear()
    await state.update_data(
        ticket_type=TicketType.ONE_TIME.value,
        is_urgent=True,
        slot_mode="search",
        new_datetime=None,
        comment="",
        initial_state="not_written",
        current_step="urgent_need",
    )
    await _prompt_step(message, state, "urgent_need")


@router.callback_query(CreateTicketFSM.choosing_type, F.data.startswith(TicketCB.TYPE))
async def choose_type(callback: CallbackQuery, state: FSMContext, db_user: User) -> None:
    if not _can_create(db_user):
        await callback.answer("Нет прав", show_alert=True)
        return
    raw = (callback.data or "").removeprefix(TicketCB.TYPE)
    if raw not in (TicketType.ONE_TIME.value, TicketType.PERMANENT.value):
        await callback.answer("Неизвестный тип", show_alert=True)
        return
    await state.update_data(
        ticket_type=raw, current_step="teacher", is_urgent=False
    )
    await callback.answer()
    if callback.message:
        await _prompt_step(callback.message, state, "teacher")


@router.callback_query(CreateTicketFSM.urgent_need, F.data.startswith(TicketCB.URGENT))
async def choose_urgent_need(
    callback: CallbackQuery, state: FSMContext, db_user: User
) -> None:
    if not _can_create(db_user):
        await callback.answer("Нет прав", show_alert=True)
        return
    raw = (callback.data or "").removeprefix(TicketCB.URGENT)
    if raw not in ("cancel", "replace", "reschedule"):
        await callback.answer("Неизвестный вариант", show_alert=True)
        return
    await state.update_data(urgent_need=raw, current_step="teacher")
    await callback.answer()
    if callback.message:
        await _prompt_step(callback.message, state, "teacher")


# ---------------------------------------------------------------------------
# Навигация Назад / Отмена
# ---------------------------------------------------------------------------


@router.callback_query(F.data == f"{TicketCB.NAV}cancel")
async def cancel_flow(
    callback: CallbackQuery, state: FSMContext, db_user: User
) -> None:
    current = await state.get_state() or ""
    await state.clear()
    await callback.answer("Отменено")
    if not callback.message:
        return
    if "CreateTicketFSM" in current:
        text = "Создание заявки отменено. Уже сохранённые заявки не затронуты."
    elif "SearchTicketFSM" in current:
        text = "Поиск отменён."
    elif "CommentTicketFSM" in current:
        text = "Ввод комментария отменён."
    else:
        text = "Действие отменено."
    await callback.message.answer(text, reply_markup=main_menu_keyboard(db_user))


@router.callback_query(F.data == f"{TicketCB.NAV}back")
async def go_back(callback: CallbackQuery, state: FSMContext, db_user: User) -> None:
    _ = db_user
    data = await state.get_data()
    current = data.get("current_step", "choosing_type")
    ticket_type = data.get("ticket_type")
    is_urgent = bool(data.get("is_urgent"))

    if current == "urgent_need":
        await state.clear()
        await callback.answer("Отменено")
        if callback.message:
            await callback.message.answer(
                "Срочная заявка отменена.",
                reply_markup=main_menu_keyboard(db_user),
            )
        return

    if current == "choosing_type" or (not ticket_type and not is_urgent):
        await state.set_state(CreateTicketFSM.choosing_type)
        await state.update_data(current_step="choosing_type")
        await callback.answer()
        if callback.message:
            await callback.message.answer(
                "Выберите тип переноса:",
                reply_markup=transfer_type_keyboard(),
            )
        return

    if current == "teacher" and is_urgent:
        await callback.answer()
        if callback.message:
            await _prompt_step(callback.message, state, "urgent_need")
        return

    if current == "teacher":
        await state.set_state(CreateTicketFSM.choosing_type)
        await state.update_data(current_step="choosing_type")
        await callback.answer()
        if callback.message:
            await callback.message.answer(
                "Выберите тип переноса:",
                reply_markup=transfer_type_keyboard(),
            )
        return

    steps = _effective_steps({**data, "ticket_type": ticket_type})
    if current not in steps:
        await callback.answer()
        return
    idx = steps.index(current)
    prev_step = steps[idx - 1] if idx > 0 else (
        "urgent_need" if is_urgent else "choosing_type"
    )
    await callback.answer()
    if callback.message:
        if prev_step == "choosing_type":
            await state.set_state(CreateTicketFSM.choosing_type)
            await state.update_data(current_step="choosing_type")
            await callback.message.answer(
                "Выберите тип переноса:",
                reply_markup=transfer_type_keyboard(),
            )
        else:
            await _prompt_step(callback.message, state, prev_step)


# ---------------------------------------------------------------------------
# Текстовые шаги формы
# ---------------------------------------------------------------------------


@router.message(CreateTicketFSM.teacher)
async def step_teacher(message: Message, state: FSMContext) -> None:
    value = (message.text or "").strip()
    if len(value) < 2:
        await message.answer("Слишком короткое имя. Введите ещё раз.")
        return
    await state.update_data(teacher_name=value)
    await _goto_next(message, state, "teacher")


@router.message(CreateTicketFSM.student_name)
async def step_student_name(message: Message, state: FSMContext) -> None:
    value = (message.text or "").strip()
    if len(value) < 2:
        await message.answer("Слишком короткое имя. Введите ещё раз.")
        return
    await state.update_data(student_name=value, student_external_id=None)
    await _goto_next(message, state, "student_name")


# ---------------------------------------------------------------------------
# Календарь даты / времени
# ---------------------------------------------------------------------------

_DTP_DATETIME = frozenset({"orig", "newdt"})
_DTP_DATE_ONLY = frozenset({"ssd", "nld"})
_DTP_TIME_ONLY = frozenset({"lessont", "curlessont"})
_DTP_TICKET_FIELDS = frozenset(
    {"orig", "newdt", "ssd", "nld", "lessont", "curlessont"}
)
_DTP_FIELD_STEP = {
    "orig": "original_datetime",
    "newdt": "new_datetime",
    "ssd": "schedule_start_date",
    "nld": "nearest_lesson_date",
    "lessont": "lesson_time",
    "curlessont": "current_lesson_time",
}


def _parse_dtp_payload(data: str, prefix: str) -> tuple[str, str] | None:
    """dtp:?:field:value → (field, value)."""
    if not data.startswith(prefix):
        return None
    rest = data[len(prefix) :]
    field, sep, value = rest.partition(":")
    if not sep or not field:
        return None
    return field, value


class _TicketDtpFilter(BaseFilter):
    """Только поля одиночного/постоянного переноса (не замена/массовый)."""

    def __init__(self, prefix: str) -> None:
        self.prefix = prefix

    async def __call__(self, callback: CallbackQuery) -> bool | dict:
        raw = callback.data or ""
        if self.prefix == DatePickCB.MANUAL:
            field = raw.removeprefix(DatePickCB.MANUAL)
            if field not in _DTP_TICKET_FIELDS:
                return False
            return {"dtp_field": field, "dtp_value": ""}
        parsed = _parse_dtp_payload(raw, self.prefix)
        if not parsed or parsed[0] not in _DTP_TICKET_FIELDS:
            return False
        return {"dtp_field": parsed[0], "dtp_value": parsed[1]}


@router.callback_query(F.data == DatePickCB.NOP)
async def dtp_nop(callback: CallbackQuery) -> None:
    await callback.answer()


@router.callback_query(_TicketDtpFilter(DatePickCB.MONTH))
async def dtp_month(
    callback: CallbackQuery,
    state: FSMContext,
    dtp_field: str,
    dtp_value: str,
) -> None:
    if not callback.message:
        await callback.answer()
        return
    try:
        year_s, month_s = dtp_value.split("-", 1)
        year, month = int(year_s), int(month_s)
    except ValueError:
        await callback.answer("Некорректный месяц", show_alert=True)
        return
    with_time = dtp_field in _DTP_DATETIME
    await callback.answer()
    await callback.message.edit_reply_markup(
        reply_markup=date_calendar_keyboard(
            dtp_field, year, month, with_time_later=with_time
        )
    )


@router.callback_query(_TicketDtpFilter(DatePickCB.DAY))
async def dtp_day(
    callback: CallbackQuery,
    state: FSMContext,
    dtp_field: str,
    dtp_value: str,
) -> None:
    if not callback.message:
        await callback.answer()
        return
    try:
        picked = date.fromisoformat(dtp_value)
    except ValueError:
        await callback.answer("Некорректная дата", show_alert=True)
        return

    if dtp_field in _DTP_DATETIME:
        await state.update_data(
            dtp_field=dtp_field, dtp_pending_date=picked.isoformat()
        )
        await callback.answer()
        await callback.message.edit_text(
            f"Дата: <b>{picked.strftime('%d.%m.%Y')}</b>\n"
            "Выберите <b>время</b> занятия:",
            parse_mode="HTML",
            reply_markup=time_keyboard(dtp_field),
        )
        return

    if dtp_field in _DTP_DATE_ONLY:
        step = _DTP_FIELD_STEP[dtp_field]
        key = "schedule_start_date" if dtp_field == "ssd" else "nearest_lesson_date"
        await state.update_data(**{key: picked.isoformat(), "dtp_pending_date": None})
        await callback.answer(picked.strftime("%d.%m.%Y"))
        await _goto_next(callback.message, state, step)
        return

    await callback.answer()


@router.callback_query(_TicketDtpFilter(DatePickCB.TIME))
async def dtp_time(
    callback: CallbackQuery,
    state: FSMContext,
    dtp_field: str,
    dtp_value: str,
) -> None:
    if not callback.message:
        await callback.answer()
        return
    hhmm = dtp_value
    data = await state.get_data()

    if dtp_field in _DTP_TIME_ONLY:
        step = _DTP_FIELD_STEP[dtp_field]
        key = "lesson_time" if dtp_field == "lessont" else "current_lesson_time"
        await state.update_data(**{key: hhmm})
        await callback.answer(hhmm)
        await _goto_next(callback.message, state, step)
        return

    if dtp_field not in _DTP_DATETIME:
        await callback.answer()
        return

    pending = data.get("dtp_pending_date")
    if not pending:
        await callback.answer("Сначала выберите дату", show_alert=True)
        return
    try:
        picked = date.fromisoformat(str(pending))
    except ValueError:
        await callback.answer("Сначала выберите дату", show_alert=True)
        return

    value = f"{picked.strftime('%d.%m.%Y')} {hhmm}"
    if dtp_field == "orig":
        await state.update_data(original_datetime=value, dtp_pending_date=None)
        step = "original_datetime"
    else:
        await state.update_data(new_datetime=value, dtp_pending_date=None)
        step = "new_datetime"
    await callback.answer(value)
    await _goto_next(callback.message, state, step)


@router.callback_query(_TicketDtpFilter(DatePickCB.MANUAL))
async def dtp_manual(
    callback: CallbackQuery,
    state: FSMContext,
    dtp_field: str,
    dtp_value: str,
) -> None:
    _ = dtp_value
    hints = {
        "orig": "Введите исходное время текстом\n(например: 20.11.2026 14:00):",
        "newdt": "Введите новое время текстом\n(например: 21.11.2026 16:00):",
        "ssd": "Введите дату начала расписания (ДД.ММ.ГГГГ):",
        "nld": "Введите дату ближайшего занятия (ДД.ММ.ГГГГ):",
        "lessont": "Введите новое время занятия (например 14:00):",
        "curlessont": "Введите время текущего урока (например 14:00):",
    }
    text = hints.get(dtp_field, "Введите значение текстом:")
    await state.update_data(dtp_field=dtp_field, dtp_pending_date=None)
    await callback.answer()
    if callback.message:
        await callback.message.answer(
            text, reply_markup=cancel_back_keyboard(show_back=True)
        )


@router.message(CreateTicketFSM.original_datetime)
async def step_original_dt(message: Message, state: FSMContext) -> None:
    value = (message.text or "").strip()
    if len(value) < 2:
        await message.answer("Укажите исходное время.")
        return
    await state.update_data(original_datetime=value)
    await _goto_next(message, state, "original_datetime")


@router.callback_query(CreateTicketFSM.slot_mode, F.data.startswith(TicketCB.SLOT))
async def step_slot_mode(callback: CallbackQuery, state: FSMContext) -> None:
    mode = (callback.data or "").removeprefix(TicketCB.SLOT)
    # search оставлен для совместимости со старыми кнопками (= later)
    if mode not in {"agreed", "search", "later"}:
        await callback.answer("Неизвестный вариант", show_alert=True)
        return
    if mode == "search":
        mode = "later"
    updates: dict = {"slot_mode": mode}
    if mode != "agreed":
        # Новое расписание ещё не выбрано — предложим ученику
        # current_lesson_time / исходное время не трогаем
        updates["new_datetime"] = ""
        updates["new_weekday"] = None
        updates["lesson_time"] = ""
        updates["schedule_start_date"] = None
    await state.update_data(**updates)
    await callback.answer()
    if callback.message:
        await _goto_next(callback.message, state, "slot_mode")


@router.message(CreateTicketFSM.new_datetime)
async def step_new_dt(message: Message, state: FSMContext) -> None:
    value = (message.text or "").strip()
    if value in {"—", "-", "нет", "Нет", "неизвестно"}:
        value = ""
    elif len(value) < 2:
        await message.answer("Укажите новое время или «—», если неизвестно.")
        return
    await state.update_data(new_datetime=value)
    await _goto_next(message, state, "new_datetime")


@router.callback_query(
    CreateTicketFSM.current_weekday, F.data.startswith(f"{TicketCB.WEEKDAY}current:")
)
async def step_current_weekday_cb(
    callback: CallbackQuery, state: FSMContext
) -> None:
    raw = (callback.data or "").split(":")[-1]
    await state.update_data(current_weekday=int(raw))
    await callback.answer()
    if callback.message:
        await _goto_next(callback.message, state, "current_weekday")


@router.message(CreateTicketFSM.current_weekday)
async def step_current_weekday_text(message: Message, state: FSMContext) -> None:
    from bot.services.tickets import parse_weekday

    try:
        value = parse_weekday(message.text or "")
    except ValueError as exc:
        await message.answer(str(exc))
        return
    await state.update_data(current_weekday=value)
    await _goto_next(message, state, "current_weekday")


@router.callback_query(
    CreateTicketFSM.new_weekday, F.data.startswith(f"{TicketCB.WEEKDAY}new:")
)
async def step_new_weekday_cb(callback: CallbackQuery, state: FSMContext) -> None:
    raw = (callback.data or "").split(":")[-1]
    await state.update_data(new_weekday=int(raw))
    await callback.answer()
    if callback.message:
        await _goto_next(callback.message, state, "new_weekday")


@router.message(CreateTicketFSM.new_weekday)
async def step_new_weekday_text(message: Message, state: FSMContext) -> None:
    from bot.services.tickets import parse_weekday

    try:
        value = parse_weekday(message.text or "")
    except ValueError as exc:
        await message.answer(str(exc))
        return
    await state.update_data(new_weekday=value)
    await _goto_next(message, state, "new_weekday")


@router.message(CreateTicketFSM.current_lesson_time)
async def step_current_lesson_time(message: Message, state: FSMContext) -> None:
    value = (message.text or "").strip()
    if len(value) < 1:
        await message.answer("Укажите время текущего урока.")
        return
    await state.update_data(current_lesson_time=value)
    await _goto_next(message, state, "current_lesson_time")


@router.message(CreateTicketFSM.lesson_time)
async def step_lesson_time(message: Message, state: FSMContext) -> None:
    value = (message.text or "").strip()
    if len(value) < 1:
        await message.answer("Укажите новое время.")
        return
    await state.update_data(lesson_time=value)
    await _goto_next(message, state, "lesson_time")


@router.message(CreateTicketFSM.schedule_start_date)
async def step_schedule_start(message: Message, state: FSMContext) -> None:
    try:
        value = parse_date_ru(message.text or "")
    except ValueError as exc:
        await message.answer(str(exc))
        return
    await state.update_data(schedule_start_date=value.isoformat())
    await _goto_next(message, state, "schedule_start_date")


@router.message(CreateTicketFSM.nearest_lesson_date)
async def step_nearest_lesson(message: Message, state: FSMContext) -> None:
    try:
        value = parse_date_ru(message.text or "")
    except ValueError as exc:
        await message.answer(str(exc))
        return
    await state.update_data(nearest_lesson_date=value.isoformat())
    await _goto_next(message, state, "nearest_lesson_date")


@router.callback_query(CreateTicketFSM.initiator, F.data.startswith(TicketCB.INIT))
async def step_initiator_cb(callback: CallbackQuery, state: FSMContext) -> None:
    raw = (callback.data or "").removeprefix(TicketCB.INIT)
    try:
        TicketInitiator(raw)
    except ValueError:
        await callback.answer("Неизвестный инициатор", show_alert=True)
        return
    await state.update_data(initiator=raw)
    await callback.answer()
    if callback.message:
        await _goto_next(callback.message, state, "initiator")


@router.callback_query(CreateTicketFSM.comment, F.data == f"{TicketCB.SKIP}comment")
async def skip_comment(callback: CallbackQuery, state: FSMContext) -> None:
    await state.update_data(comment="")
    await callback.answer()
    if callback.message:
        await _goto_next(callback.message, state, "comment")


@router.message(CreateTicketFSM.comment)
async def step_comment(message: Message, state: FSMContext) -> None:
    await state.update_data(comment=(message.text or "").strip())
    await _goto_next(message, state, "comment")


@router.callback_query(CreateTicketFSM.initial_state, F.data.startswith(TicketCB.STATE))
async def step_initial_state(callback: CallbackQuery, state: FSMContext) -> None:
    raw = (callback.data or "").removeprefix(TicketCB.STATE)
    if raw not in ("not_written", "written", "done"):
        await callback.answer("Неизвестное состояние", show_alert=True)
        return
    await state.update_data(initial_state=raw)
    await callback.answer()
    if callback.message:
        await _goto_next(callback.message, state, "initial_state")


# ---------------------------------------------------------------------------
# Превью
# ---------------------------------------------------------------------------


@router.callback_query(CreateTicketFSM.preview, F.data == f"{TicketCB.PREVIEW}edit")
async def preview_edit(callback: CallbackQuery, state: FSMContext) -> None:
    """Вернуться к первому полю формы, сохранив уже введённые данные."""
    await callback.answer()
    if callback.message:
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        await _prompt_step(callback.message, state, "teacher")


@router.callback_query(F.data == f"{TicketCB.PREVIEW}edit")
async def preview_edit_stale(callback: CallbackQuery) -> None:
    await callback.answer(
        "Форма устарела. Начните создание заявки заново.",
        show_alert=True,
    )


@router.callback_query(F.data == f"{TicketCB.PREVIEW}create")
async def preview_create(
    callback: CallbackQuery,
    state: FSMContext,
    session: Session,
    db_user: User,
) -> None:
    """Создать заявку: сначала answer(), потом БД (иначе кнопка «молчит»)."""
    if not _can_create(db_user):
        await callback.answer("Нет прав", show_alert=True)
        return
    data = await state.get_data()
    if not data.get("ticket_type") or not data.get("teacher_name"):
        await callback.answer(
            "Форма устарела или неполная. Начните создание заявки заново.",
            show_alert=True,
        )
        return

    await callback.answer("Создаю…")
    if callback.message:
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass

    try:
        payload = ticket_payload_from_fsm(data)
        ticket = create_ticket(session, creator=db_user, **payload)
        session.flush()
    except (ValueError, KeyError) as exc:
        if callback.message:
            await callback.message.answer(f"⚠️ Не удалось создать: {exc}")
        return
    except Exception as exc:
        if callback.message:
            await callback.message.answer(f"⚠️ Не удалось создать: {exc}")
        return

    await state.clear()
    if callback.message:
        ticket = get_ticket_by_id(session, ticket.id) or ticket
        from bot.services.notify import notify_new_ticket

        notify_status = await notify_new_ticket(
            callback.bot, session, ticket=ticket, creator=db_user
        )
        await callback.message.answer(
            "✅ Заявка создана.\n"
            f"{notify_status}\n\n"
            + format_ticket_card(ticket, with_history=False),
            parse_mode="HTML",
            reply_markup=_card_markup_for(ticket, viewer=db_user),
        )
        await callback.message.answer(
            "Главное меню:",
            reply_markup=main_menu_keyboard(db_user),
        )


# ---------------------------------------------------------------------------
# Списки и поиск
# ---------------------------------------------------------------------------


async def _send_ticket_list(
    message: Message,
    tickets: list[Ticket],
    *,
    title: str,
    empty: str,
) -> None:
    if not tickets:
        await message.answer(empty)
        return
    await message.answer(
        format_ticket_list_text(tickets[:30], title=title),
        parse_mode="HTML",
        reply_markup=tickets_list_keyboard(tickets),
    )


async def _notify_comment_recipients(bot, recipients, text: str) -> int:
    notified = 0
    for user in recipients:
        try:
            await bot.send_message(user.telegram_id, text, parse_mode="HTML")
            notified += 1
        except Exception:
            continue
    return notified


@router.message(F.text == "Активные заявки")
async def menu_active(
    message: Message, session: Session, db_user: User, state: FSMContext
) -> None:
    if not _can_list_active(db_user):
        await message.answer("Раздел доступен кураторам, старшим и администратору.")
        return
    await state.clear()
    tickets = list_active_tickets(session)
    if db_user.role == UserRole.SENIOR_TEACHER:
        tickets = [t for t in tickets if can_view_ticket(db_user, t)]
    await _send_ticket_list(
        message,
        tickets,
        title="Активные заявки",
        empty="Активных заявок нет.",
    )


@router.message(F.text == "🚨 Срочные")
async def menu_urgent(
    message: Message, session: Session, db_user: User, state: FSMContext
) -> None:
    if not _can_list_active(db_user):
        await message.answer("Раздел доступен кураторам, старшим и администратору.")
        return
    await state.clear()
    tickets = list_urgent_flag_tickets(session)
    if db_user.role == UserRole.SENIOR_TEACHER:
        tickets = [t for t in tickets if can_view_ticket(db_user, t)]
    await _send_ticket_list(
        message,
        tickets,
        title="🚨 Срочные (вне очереди)",
        empty="Срочных алармов сейчас нет.",
    )


@router.callback_query(F.data == f"{TicketCB.PREFIX}auto:active")
async def callback_open_active(
    callback: CallbackQuery, session: Session, db_user: User, state: FSMContext
) -> None:
    """Кнопка «Открыть задачи» из утренней/вечерней сводки."""
    if not _can_list_active(db_user):
        await callback.answer("Недоступно для вашей роли.", show_alert=True)
        return
    await state.clear()
    await callback.answer()
    tickets = list_active_tickets(session)
    if db_user.role == UserRole.SENIOR_TEACHER:
        tickets = [t for t in tickets if can_view_ticket(db_user, t)]
    if callback.message:
        await _send_ticket_list(
            callback.message,
            tickets,
            title="Активные заявки",
            empty="Активных заявок нет.",
        )


@router.message(F.text == "Мои заявки")
async def menu_my(
    message: Message, session: Session, db_user: User, state: FSMContext
) -> None:
    if not _can_list_mine(db_user):
        await message.answer("Раздел недоступен для вашей роли.")
        return
    await state.clear()
    tickets = list_tickets_by_creator(session, db_user)
    await _send_ticket_list(
        message,
        tickets,
        title="Мои заявки",
        empty="Вы ещё не создавали заявок.",
    )


@router.message(F.text == "На контроле")
async def menu_on_control(
    message: Message, session: Session, db_user: User, state: FSMContext
) -> None:
    if not _can_list_active(db_user):
        await message.answer("Раздел доступен кураторам и администратору.")
        return
    await state.clear()
    tickets = list_waiting_reply_tickets(session)
    await _send_ticket_list(
        message,
        tickets,
        title="На контроле (ждём ответа)",
        empty="Заявок на контроле нет.",
    )


@router.message(F.text.in_({"Поиск заявки", "Найти заявку"}))
async def menu_search_start(
    message: Message, state: FSMContext, db_user: User
) -> None:
    if not _can_search(db_user):
        await message.answer("Поиск недоступен для вашей роли.")
        return
    await state.set_state(SearchTicketFSM.waiting_query)
    await message.answer(
        "🔍 Введите номер заявки, имя ученика или преподавателя:",
        reply_markup=cancel_back_keyboard(show_back=False),
    )


@router.message(SearchTicketFSM.waiting_query)
async def menu_search_query(
    message: Message, state: FSMContext, session: Session, db_user: User
) -> None:
    query = (message.text or "").strip()
    if not query:
        await message.answer("Введите строку поиска.")
        return
    await state.clear()
    tickets = search_tickets(session, query)
    # Старший: свои + переносы/замены, к которым есть доступ (заметка о замене)
    if db_user.role == UserRole.SENIOR_TEACHER:
        tickets = [t for t in tickets if can_view_ticket(db_user, t)]
    await _send_ticket_list(
        message,
        tickets,
        title=f"Результаты по «{query}»",
        empty=f"Ничего не найдено по запросу «{query}».",
    )


# ---------------------------------------------------------------------------
# Карточка и действия
# ---------------------------------------------------------------------------


def _card_markup_for(
    ticket: Ticket, *, detailed: bool = False, viewer: User | None = None
):
    if ticket.ticket_type == TicketType.MASS:
        return mass_ticket_card_keyboard(ticket, detailed=detailed)
    if ticket.ticket_type in REPLACEMENT_TICKET_TYPES:
        return replacement_ticket_card_keyboard(ticket, detailed=detailed)
    return ticket_card_keyboard(ticket, detailed=detailed, viewer=viewer)


@router.callback_query(F.data.startswith(TicketCB.OPEN))
async def open_ticket_card(
    callback: CallbackQuery, session: Session, db_user: User
) -> None:
    raw = (callback.data or "").removeprefix(TicketCB.OPEN)
    if not raw.isdigit():
        await callback.answer("Некорректная заявка", show_alert=True)
        return
    ticket = get_ticket_by_id(session, int(raw))
    if ticket is None:
        await callback.answer("Заявка не найдена", show_alert=True)
        return
    if not can_view_ticket(db_user, ticket):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await callback.answer()
    if callback.message:
        await callback.message.answer(
            format_ticket_card(ticket, with_history=False),
            parse_mode="HTML",
            reply_markup=_card_markup_for(
                ticket, detailed=False, viewer=db_user
            ),
        )


@router.callback_query(F.data.startswith(TicketCB.DETAILS))
async def open_ticket_details(
    callback: CallbackQuery, session: Session, db_user: User
) -> None:
    raw = (callback.data or "").removeprefix(TicketCB.DETAILS)
    if not raw.isdigit():
        await callback.answer("Некорректная заявка", show_alert=True)
        return
    ticket = get_ticket_by_id(session, int(raw))
    if ticket is None:
        await callback.answer("Заявка не найдена", show_alert=True)
        return
    if not can_view_ticket(db_user, ticket):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await callback.answer()
    if callback.message:
        await callback.message.answer(
            format_ticket_card(ticket, with_history=True),
            parse_mode="HTML",
            reply_markup=_card_markup_for(
                ticket, detailed=True, viewer=db_user
            ),
        )


@router.callback_query(F.data.startswith(TicketCB.CLAIM))
async def action_claim(
    callback: CallbackQuery, session: Session, db_user: User
) -> None:
    raw = (callback.data or "").removeprefix(TicketCB.CLAIM)
    if not raw.isdigit():
        await callback.answer("Некорректная заявка", show_alert=True)
        return
    ticket = get_ticket_by_id(session, int(raw))
    if ticket is None:
        await callback.answer("Заявка не найдена", show_alert=True)
        return
    if not can_claim_ticket(db_user, ticket):
        await callback.answer("Нельзя забрать эту заявку", show_alert=True)
        return
    try:
        claim_ticket(session, ticket=ticket, actor=db_user)
        session.commit()
    except PermissionError as exc:
        await callback.answer(str(exc), show_alert=True)
        return
    ticket = get_ticket_by_id(session, ticket.id) or ticket
    await callback.answer("Заявка у вас")
    if callback.message:
        await callback.message.answer(
            f"✅ Вы забрали заявку №{ticket.number}.\n\n"
            + format_ticket_card(ticket, with_history=False),
            parse_mode="HTML",
            reply_markup=_card_markup_for(
                ticket, detailed=False, viewer=db_user
            ),
        )


async def _apply_status_action(
    callback: CallbackQuery,
    session: Session,
    db_user: User,
    *,
    ticket_id: int,
    new_status: TicketStatus,
    comment: str | None,
) -> None:
    ticket = get_ticket_by_id(session, ticket_id)
    if ticket is None:
        await callback.answer("Заявка не найдена", show_alert=True)
        return
    if not can_manage_ticket(db_user, ticket):
        await callback.answer("Нет прав", show_alert=True)
        return
    try:
        change_ticket_status(
            session,
            ticket=ticket,
            new_status=new_status,
            actor=db_user,
            comment=comment,
        )
    except PermissionError as exc:
        await callback.answer(str(exc), show_alert=True)
        return
    ticket = get_ticket_by_id(session, ticket_id) or ticket
    await callback.answer("Обновлено")
    if callback.message:
        await callback.message.answer(
            format_ticket_card(ticket, with_history=False),
            parse_mode="HTML",
            reply_markup=ticket_card_keyboard(ticket, viewer=db_user),
        )


@router.callback_query(F.data.startswith(f"{TicketCB.ACTION}wrote:"))
async def action_wrote(
    callback: CallbackQuery, session: Session, db_user: User
) -> None:
    tid = int((callback.data or "").split(":")[-1])
    await _apply_status_action(
        callback,
        session,
        db_user,
        ticket_id=tid,
        new_status=TicketStatus.WAITING_REPLY,
        comment="Написали ученику",
    )


@router.callback_query(F.data.startswith(f"{TicketCB.ACTION}done:"))
async def action_done(
    callback: CallbackQuery, session: Session, db_user: User
) -> None:
    tid = int((callback.data or "").split(":")[-1])
    await _apply_status_action(
        callback,
        session,
        db_user,
        ticket_id=tid,
        new_status=TicketStatus.DONE,
        comment="Отмечено выполненным",
    )


@router.callback_query(F.data.startswith(f"{TicketCB.ACTION}reject:"))
async def action_reject(
    callback: CallbackQuery, session: Session, db_user: User
) -> None:
    tid = int((callback.data or "").split(":")[-1])
    await _apply_status_action(
        callback,
        session,
        db_user,
        ticket_id=tid,
        new_status=TicketStatus.REJECTED,
        comment="Отказ",
    )


@router.callback_query(F.data.startswith(f"{TicketCB.ACTION}no_reply:"))
async def action_no_reply(
    callback: CallbackQuery, session: Session, db_user: User
) -> None:
    tid = int((callback.data or "").split(":")[-1])
    # Остаёмся в waiting_reply — не авто-закрываем
    await _apply_status_action(
        callback,
        session,
        db_user,
        ticket_id=tid,
        new_status=TicketStatus.WAITING_REPLY,
        comment="Ответа пока нет",
    )


@router.callback_query(F.data.startswith(f"{TicketCB.ACTION}other_time:"))
async def action_other_time(
    callback: CallbackQuery, session: Session, db_user: User
) -> None:
    tid = int((callback.data or "").split(":")[-1])
    await _apply_status_action(
        callback,
        session,
        db_user,
        ticket_id=tid,
        new_status=TicketStatus.WAITING_REPLY,
        comment="Предложили другое время",
    )


@router.callback_query(F.data.startswith(f"{TicketCB.ACTION}comment:"))
async def action_comment_start(
    callback: CallbackQuery, state: FSMContext, session: Session, db_user: User
) -> None:
    from bot.services.notify import can_comment_ticket

    tid = int((callback.data or "").split(":")[-1])
    ticket = get_ticket_by_id(session, tid)
    if ticket is None:
        await callback.answer("Заявка не найдена", show_alert=True)
        return
    if not can_comment_ticket(db_user, ticket):
        await callback.answer("Нет прав", show_alert=True)
        return
    await state.set_state(CommentTicketFSM.waiting_text)
    await state.update_data(comment_ticket_id=tid)
    await callback.answer()
    if callback.message:
        await callback.message.answer(
            f"📌 Заметка о замене / комментарий к заявке №{ticket.number}\n"
            "(куратор увидит текст на карточке):",
            reply_markup=cancel_back_keyboard(show_back=False),
        )


@router.message(CommentTicketFSM.waiting_text)
async def action_comment_save(
    message: Message, state: FSMContext, session: Session, db_user: User
) -> None:
    data = await state.get_data()
    ticket_id = int(data.get("comment_ticket_id") or 0)
    await state.clear()
    ticket = get_ticket_by_id(session, ticket_id)
    if ticket is None:
        await message.answer("Заявка не найдена.")
        return
    try:
        ticket, recipients, notify_text = add_ticket_comment(
            session,
            ticket=ticket,
            actor=db_user,
            comment=message.text or "",
        )
    except (ValueError, PermissionError) as exc:
        await message.answer(f"⚠️ {exc}")
        return
    session.commit()
    notified = await _notify_comment_recipients(message.bot, recipients, notify_text)
    ticket = get_ticket_by_id(session, ticket_id) or ticket
    note = f"\nУведомлены: {notified}" if recipients else ""
    await message.answer(
        "Комментарий сохранён."
        + note
        + "\n\n"
        + format_ticket_card(ticket, with_history=False),
        parse_mode="HTML",
        reply_markup=_card_markup_for(ticket),
    )
