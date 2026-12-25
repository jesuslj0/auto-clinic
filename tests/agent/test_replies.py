"""Qué se entiende cuando el paciente contesta «sí» o «no» a una plantilla.

Promesas: un SÍ a un recordatorio confirma esa cita y ninguna otra, un NO jamás cancela solo,
lo ambiguo no se adivina y n8n recibe por `should-reply` a qué se está contestando.
"""
from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from agent.models import ConversationSession, ConversationStart
from agent.replies import reply_context
from agent.services import get_or_create_session, record_message
from appointments.models import Appointment
from notifications.models import Notification

PHONE = '+34600111222'


@pytest.fixture
def patient(patient_a):
    patient_a.phone = PHONE
    patient_a.save()
    return patient_a


def _appointment(clinic, service, hours=23, **extra):
    when = timezone.now() + timedelta(hours=hours)
    return Appointment.objects.create(
        clinic=clinic, service=service, scheduled_at=when, end_at=when + timedelta(minutes=30),
        **{'status': Appointment.Status.CONFIRMED, 'reminder_24h_sent': True, **extra},
    )


def _out(clinic, body='¿Vienes? Responde SÍ o NO', raw=None, **extra):
    return record_message(
        clinic=clinic, phone=PHONE, direction='outbound', sender='agent', body=body,
        message_type='template' if raw else 'text', raw=raw, **{'status': 'sent', **extra},
    )


def _remind(appointment, **extra):
    return _out(appointment.clinic, raw={
        'kind': 'reminder_24h', 'appointment_id': str(appointment.pk),
        'scheduled_at': appointment.scheduled_at.isoformat(),
    }, **extra)


def _say(clinic, body, **extra):
    return record_message(
        clinic=clinic, phone=PHONE, direction='inbound', sender='patient', body=body, **extra
    ).session


@pytest.fixture
def appointment(clinic_a, service_a, patient):
    return _appointment(clinic_a, service_a, patient=patient)


class TestYes:
    @pytest.mark.parametrize('body', ['SÍ', 'si', 'Sí, confirmo.', 'Confirmo 👍'])
    def test_confirms_without_touching_the_status(self, clinic_a, appointment, body):
        _remind(appointment)
        session = _say(clinic_a, body)
        appointment.refresh_from_db()
        assert appointment.patient_confirmed_at and appointment.reminder_responded
        assert appointment.status == Appointment.Status.CONFIRMED
        context = reply_context(session)
        assert context['answer'] == 'yes' and context['appointments'][0]['confirmed']
        assert context['appointments'][0]['service'] == appointment.service.name

    def test_works_with_the_agent_paused(self, clinic_a, appointment):
        _remind(appointment)
        ConversationSession.objects.update(agent_paused=True)
        _say(clinic_a, 'sí')
        appointment.refresh_from_db()
        assert appointment.patient_confirmed_at

    def test_works_for_an_appointment_without_a_file(self, clinic_a, service_a):
        appointment = _appointment(clinic_a, service_a, patient_name='Luis', patient_phone=PHONE)
        _remind(appointment)
        context = reply_context(_say(clinic_a, 'sí'))
        assert context['appointments'][0]['patient_name'] == 'Luis'
        assert context['appointments'][0]['confirmed']

    @pytest.mark.parametrize('body', ['vale', 'sí, pero más tarde', '[other]', 'quizá'])
    def test_anything_ambiguous_is_left_to_the_agent(self, clinic_a, appointment, body):
        _remind(appointment)
        context = reply_context(_say(clinic_a, body))
        appointment.refresh_from_db()
        assert appointment.patient_confirmed_at is None
        assert context['direct'] and context['answer'] == ''

    def test_a_yes_to_something_else_confirms_nothing(self, clinic_a, appointment):
        _remind(appointment)
        _say(clinic_a, '¿Tenéis parking?')
        _out(clinic_a, 'Sí. ¿Quieres la dirección?')
        context = reply_context(_say(clinic_a, 'sí'))
        appointment.refresh_from_db()
        assert appointment.patient_confirmed_at is None
        assert context['kind'] == 'reminder_24h' and not context['direct'] and context['answer'] == ''

    def test_two_reminders_in_a_row_are_not_guessed(self, clinic_a, service_a, patient, appointment):
        other = _appointment(clinic_a, service_a, hours=25, patient=patient)
        _remind(appointment)
        _remind(other)
        context = reply_context(_say(clinic_a, 'sí'))
        assert len(context['appointments']) == 2
        assert not Appointment.objects.filter(patient_confirmed_at__isnull=False).exists()

    def test_a_moved_or_cancelled_appointment_is_not_confirmed(self, clinic_a, appointment):
        _remind(appointment)
        appointment.scheduled_at += timedelta(hours=2)
        appointment.save()
        assert reply_context(_say(clinic_a, 'sí'))['kind'] == ''
        appointment.refresh_from_db()
        assert appointment.patient_confirmed_at is None

    def test_a_reminder_that_failed_was_never_read(self, clinic_a, appointment):
        _remind(appointment, status='failed')
        assert reply_context(_say(clinic_a, 'sí'))['kind'] == ''


def test_a_no_never_cancels_nor_opts_out(clinic_a, patient, appointment):
    _remind(appointment)
    context = reply_context(_say(clinic_a, 'No'))
    appointment.refresh_from_db()
    patient.refresh_from_db()
    assert appointment.status == Appointment.Status.CONFIRMED
    assert patient.whatsapp_messages_enabled
    assert (context['kind'], context['answer'], context['opted_out']) == ('reminder_24h', 'no', False)


def test_no_to_a_conversation_start(clinic_a):
    session = get_or_create_session(clinic_a, PHONE)
    message = _out(clinic_a, raw={'template': 'inicio'})
    ConversationStart.objects.create(clinic=clinic_a, session=session, message=message, origin='known')
    context = reply_context(_say(clinic_a, 'NO'))
    assert context['kind'] == 'conversation_start' and context['opted_out']


def test_should_reply_hands_it_to_n8n(clinic_a, appointment):
    _remind(appointment)
    _say(clinic_a, 'no')
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f'Api-Key {clinic_a.agent_api_key}')
    data = client.get('/api/agent/sessions/should-reply/', {'phone': PHONE.lstrip('+'), 'history': 0}).json()
    assert data['agent_should_reply'] is True
    assert data['reply_to']['answer'] == 'no'
    assert data['reply_to']['appointments'][0]['id'] == str(appointment.pk)


def test_a_no_tells_the_staff_once_and_keeps_the_name_out_of_the_push(
    clinic_a, patient, appointment, staff_user, django_capture_on_commit_callbacks
):
    _remind(appointment)
    with django_capture_on_commit_callbacks(execute=True):
        _say(clinic_a, 'No puedo ir')
    notice = Notification.objects.get(user=staff_user, kind=Notification.Kind.REMINDER_DECLINED)
    assert patient.first_name in notice.detail
    assert patient.first_name not in notice.title + notice.body


def test_a_yes_does_not_bother_the_staff(clinic_a, appointment, staff_user, django_capture_on_commit_callbacks):
    _remind(appointment)
    with django_capture_on_commit_callbacks(execute=True):
        _say(clinic_a, 'sí')
    assert not Notification.objects.filter(kind=Notification.Kind.REMINDER_DECLINED).exists()


def test_yes_and_thanks_in_a_row_read_as_one_answer(clinic_a, appointment):
    _remind(appointment)
    _say(clinic_a, 'Sí')
    context = reply_context(_say(clinic_a, 'gracias'))
    assert context['answer'] == 'yes' and context['appointments'][0]['confirmed']


def test_an_old_answer_is_not_dragged_into_a_later_message(clinic_a, appointment):
    _remind(appointment)
    session = _say(clinic_a, 'no')
    # Cada uno a su hora: con la misma, el orden entre recordatorio y respuesta sería al azar.
    for message in session.messages.all():
        session.messages.filter(pk=message.pk).update(created_at=message.created_at - timedelta(hours=1))
    context = reply_context(_say(clinic_a, '¿Tenéis parking?'))
    assert not context['direct'] and context['answer'] == ''
