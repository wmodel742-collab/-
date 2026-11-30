"""Срочные алармы: флаг is_urgent, очередь, claim, уведомления старшим."""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy.orm import Session

from bot.db.models import TicketInitiator, TicketType, User, UserRole
from bot.services import schedule as schedule_service
from bot.services.notify import (
    format_new_ticket_duty_notification,
    recipients_for_new_ticket_duty,
)
from bot.services.tickets import (
    can_claim_ticket,
    can_manage_ticket,
    claim_ticket,
    create_ticket,
    format_ticket_brief,
    format_ticket_card,
    group_tickets_by_status,
    list_active_tickets,
    list_urgent_flag_tickets,
    ticket_payload_from_fsm,
)
from bot.services.urgency import list_urgent_tickets, ticket_is_urgent
from bot.services.users import create_employee


def _urgent_kwargs(**overrides):
    base = dict(
        ticket_type=TicketType.ONE_TIME,
        teacher_name="Иванова А.",
        student_name="Петров Коля",
        initiator=TicketInitiator.TEACHER,
        original_datetime="30.11.2026 14:00",
        new_datetime=None,
        initial_state="not_written",
        comment="СРОЧНО: отменить сегодняшний урок. Связь пропала",
        is_urgent=True,
    )
    base.update(overrides)
    return base


def test_create_urgent_ticket_flag(session: Session, curator_user: User):
    ticket = create_ticket(session, creator=curator_user, **_urgent_kwargs())
    session.commit()
    assert ticket.is_urgent is True
    assert ticket_is_urgent(session, ticket) is True
    assert "СРОЧНО" in format_ticket_card(ticket)
    assert format_ticket_brief(ticket).startswith("🚨")


def test_urgent_goes_first_in_active_list(
    session: Session, curator_user: User, admin_user: User
):
    normal = create_ticket(
        session,
        creator=curator_user,
        ticket_type=TicketType.ONE_TIME,
        teacher_name="Обычная",
        student_name="Ученик 1",
        initiator=TicketInitiator.TEACHER,
        original_datetime="01.12.2026 10:00",
        new_datetime="02.12.2026 10:00",
        is_urgent=False,
    )
    session.flush()
    urgent = create_ticket(
        session, creator=curator_user, **_urgent_kwargs(teacher_name="Срочная")
    )
    session.commit()

    active = list_active_tickets(session)
    assert active[0].id == urgent.id
    assert active[0].is_urgent is True
    assert {t.id for t in active} >= {normal.id, urgent.id}

    grouped = group_tickets_by_status(active)
    first_group = grouped[0][1]
    assert first_group[0].is_urgent is True


def test_urgent_notify_includes_seniors(
    session: Session, senior_user: User, admin_user: User, curator_user: User
):
    other = create_employee(
        session,
        telegram_id=4101,
        name="Ксения",
        role=UserRole.CURATOR,
        actor_telegram_id=admin_user.telegram_id,
    )
    session.commit()
    schedule_service.ensure_default_cycle(session)
    session.commit()

    # Создаёт куратор — автор исключается; второй куратор + старший в рассылке
    ticket = create_ticket(session, creator=curator_user, **_urgent_kwargs())
    session.commit()

    recipients = recipients_for_new_ticket_duty(
        session, ticket=ticket, creator=curator_user
    )
    roles = {r.role for r in recipients}
    assert UserRole.CURATOR in roles
    assert UserRole.SENIOR_TEACHER in roles
    assert senior_user.id in {r.id for r in recipients}
    assert other.id in {r.id for r in recipients}
    assert curator_user.id not in {r.id for r in recipients}
    text = format_new_ticket_duty_notification(ticket, creator=curator_user)
    assert "СРОЧНО" in text


def test_senior_can_claim_urgent(
    session: Session, senior_user: User, curator_user: User
):
    ticket = create_ticket(session, creator=curator_user, **_urgent_kwargs())
    session.commit()
    assert ticket.assignee_id == curator_user.id
    assert can_claim_ticket(senior_user, ticket) is True
    assert can_manage_ticket(senior_user, ticket) is True

    claim_ticket(session, ticket=ticket, actor=senior_user)
    session.commit()
    assert ticket.assignee_id == senior_user.id
    assert can_claim_ticket(senior_user, ticket) is False


def test_list_urgent_flag_and_payload(session: Session, curator_user: User):
    create_ticket(session, creator=curator_user, **_urgent_kwargs())
    session.commit()
    flags = list_urgent_flag_tickets(session)
    assert len(flags) == 1
    assert flags[0].is_urgent

    payload = ticket_payload_from_fsm(
        {
            "ticket_type": TicketType.ONE_TIME.value,
            "teacher_name": "А",
            "student_name": "Б",
            "initiator": TicketInitiator.TEACHER.value,
            "original_datetime": "30.11.2026 12:00",
            "is_urgent": True,
            "urgent_need": "replace",
            "comment": "нет связи",
            "initial_state": "not_written",
        }
    )
    assert payload["is_urgent"] is True
    assert "СРОЧНО: найти замену" in (payload["comment"] or "")
    assert "нет связи" in (payload["comment"] or "")


def test_deadline_urgency_still_works_without_flag(
    session: Session, curator_user: User
):
    """Без is_urgent срочность по дедлайну (урок через час) сохраняется."""
    tz = schedule_service.get_school_tz(session)
    soon = schedule_service.school_now(session) + timedelta(minutes=40)
    ticket = create_ticket(
        session,
        creator=curator_user,
        ticket_type=TicketType.ONE_TIME,
        teacher_name="Дедлайн",
        student_name="Ученик",
        initiator=TicketInitiator.TEACHER,
        original_datetime=soon.strftime("%d.%m.%Y %H:%M"),
        new_datetime=None,
        is_urgent=False,
    )
    session.commit()
    assert ticket.is_urgent is False
    assert ticket_is_urgent(session, ticket, now=schedule_service.school_now(session))
    urgent_list = list_urgent_tickets(session)
    assert ticket.id in {t.id for t in urgent_list}
