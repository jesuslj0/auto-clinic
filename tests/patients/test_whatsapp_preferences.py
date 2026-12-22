"""Qué quiere recibir cada paciente por WhatsApp con plantilla.

Dos interruptores, activados mientras no diga que no, que marca el personal en la ficha:
recordatorios y avisos de cita, y el resto de plantillas (factura, inicio de conversación
y las del chat). Promesas: desactivado no sale nada por ninguna vía, uno no arrastra al
otro, queda en la auditoría y el agente ni los ve ni los toca.
"""
import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.urls import reverse
from django.utils import timezone

from agent.models import ChatMessage, ConversationSession, WhatsAppTemplate
from agent.outreach import conversation_start_blocker, send_invoice_template, start_conversation
from agent.services import TEMPLATES_OPTED_OUT, sendable_templates, send_staff_template
from appointments.models import Appointment
from appointments.reminders import pending_reminder_queryset
from audit.models import ChangeLog
from notifications.whatsapp_notices import notice_blocker, send_notice
from notifications.whatsapp_reminders import send_due_reminders, send_reminder
from patients.models import Patient

Purpose = WhatsAppTemplate.Purpose
PHONE = '+34600111222'


@pytest.fixture
def connected(clinic_a):
    clinic_a.whatsapp_phone_number_id = '111'
    clinic_a.whatsapp_token = 'EAAG'
    clinic_a.save()
    return clinic_a


@pytest.fixture
def patient(patient_a):
    patient_a.phone = PHONE
    patient_a.save()
    return patient_a


@pytest.fixture
def meta():
    with patch('agent.services.send_template', side_effect=lambda *a: f'wamid.{uuid.uuid4().hex}') as send:
        yield send


def _template(clinic, purpose):
    return WhatsAppTemplate.objects.create(
        clinic=clinic, name=f'plantilla_{purpose}', body='Hola {{1}}, tenemos algo para ti.',
        body_examples=['Ana'], status=WhatsAppTemplate.Status.APPROVED, meta_template_id='9',
        purpose=purpose, variable_map={'1': 'patient_first_name'},
    )


def _appointment(clinic, service, patient=None, **extra):
    when = timezone.now() + timedelta(hours=23)
    return Appointment.objects.create(
        clinic=clinic, patient=patient, service=service, scheduled_at=when,
        end_at=when + timedelta(minutes=30), status=Appointment.Status.CONFIRMED, **extra,
    )


def _opt_out(patient, **fields):
    for name, value in fields.items():
        setattr(patient, name, value)
    patient.save()


@pytest.mark.django_db
def test_both_are_enabled_by_default(patient):
    assert patient.whatsapp_reminders_enabled and patient.whatsapp_messages_enabled


@pytest.mark.django_db
class TestReminders:
    def test_opted_out_patient_gets_no_reminder(self, connected, patient, service_a, meta):
        _template(connected, Purpose.REMINDER_24H)
        appointment = _appointment(connected, service_a, patient)
        _opt_out(patient, whatsapp_reminders_enabled=False)

        assert send_due_reminders() == {}
        assert send_reminder(appointment.pk) == 'opted_out'
        meta.assert_not_called()
        appointment.refresh_from_db()
        # No se marca como enviado: n8n lo leería como «este sí responde al recordatorio».
        assert appointment.reminder_24h_sent is False
        assert not ChatMessage.objects.exists()

    def test_other_switch_does_not_stop_reminders(self, connected, patient, service_a, meta):
        _template(connected, Purpose.REMINDER_24H)
        _appointment(connected, service_a, patient)
        _opt_out(patient, whatsapp_messages_enabled=False)

        assert send_due_reminders() == {'sent': 1}

    def test_appointments_without_file_are_still_due(self, connected, service_a):
        appointment = _appointment(connected, service_a, patient_name='Eva', patient_phone='+34600999888')

        assert appointment in pending_reminder_queryset(
            Appointment.objects.all(), window=(timezone.now(), timezone.now() + timedelta(days=2)),
        )

    def test_booked_for_a_relative_respects_who_receives_it(self, connected, patient, service_a, meta):
        _template(connected, Purpose.REMINDER_24H)
        appointment = _appointment(
            connected, service_a, patient_name='Padre', patient_phone=PHONE, booked_for_other=True,
        )
        _opt_out(patient, whatsapp_reminders_enabled=False)

        assert send_reminder(appointment.pk) == 'opted_out'
        meta.assert_not_called()


@pytest.mark.django_db
class TestNotices:
    def test_opted_out_patient_gets_no_notice(self, connected, patient, service_a, meta):
        _template(connected, Purpose.BOOKING_CONFIRMED)
        appointment = _appointment(connected, service_a, patient)
        assert notice_blocker(appointment, 'booking_confirmed') == ''
        _opt_out(patient, whatsapp_reminders_enabled=False)
        appointment.refresh_from_db()

        result = send_notice(
            appointment.pk, 'booking_confirmed', uuid.uuid4().hex, appointment.scheduled_at.isoformat(),
        )

        assert result == 'opted_out'
        assert 'no quiere' in notice_blocker(appointment, 'booking_confirmed')
        meta.assert_not_called()


@pytest.mark.django_db
class TestStaffTemplates:
    def test_cannot_start_a_conversation(self, connected, patient, meta):
        _template(connected, Purpose.CONVERSATION_START)
        _opt_out(patient, whatsapp_messages_enabled=False)

        assert conversation_start_blocker(patient) == TEMPLATES_OPTED_OUT
        with pytest.raises(ValueError):
            start_conversation(patient)
        meta.assert_not_called()
        assert not ConversationSession.objects.exists()

    def test_cannot_send_the_invoice_template(self, connected, patient, meta):
        _opt_out(patient, whatsapp_messages_enabled=False)
        invoice = type('Invoice', (), {'clinic': connected, 'patient': patient})()

        with pytest.raises(ValueError, match='no quiere'):
            send_invoice_template(invoice=invoice, link=None, url='https://example.test')
        meta.assert_not_called()

    def test_chat_offers_and_accepts_no_template(self, connected, patient, meta):
        template = _template(connected, Purpose.CONVERSATION_START)
        session = ConversationSession.objects.create(clinic=connected, phone=PHONE, patient=patient)
        _opt_out(patient, whatsapp_messages_enabled=False)

        assert sendable_templates(session) == []
        with pytest.raises(ValueError, match='no quiere'):
            send_staff_template(session=session, template=template, params=['Ana'])
        meta.assert_not_called()
        assert not ChatMessage.objects.exists()

    def test_composer_says_why(self, client, staff_user, connected, patient):
        session = ConversationSession.objects.create(clinic=connected, phone=PHONE, patient=patient)
        _opt_out(patient, whatsapp_messages_enabled=False)
        client.force_login(staff_user)

        html = client.get(reverse('agent:chat-thread', args=[session.pk])).content.decode()

        assert 'no quiere recibir mensajes por plantilla' in html

    def test_reminder_switch_does_not_stop_staff_templates(self, connected, patient, meta):
        _template(connected, Purpose.CONVERSATION_START)
        _opt_out(patient, whatsapp_reminders_enabled=False)

        start_conversation(patient)

        meta.assert_called_once()


@pytest.mark.django_db
class TestPanel:
    def _url(self, patient):
        return reverse('patients:whatsapp-preference', args=[patient.pk])

    def test_profile_shows_the_two_switches(self, client, staff_user, patient):
        client.force_login(staff_user)

        html = client.get(reverse('patients:detail', args=[patient.pk])).content.decode()

        assert html.count('role="switch" aria-checked="true"') == 2

    def test_staff_turns_it_off_and_on_and_it_is_audited(self, client, staff_user, patient):
        client.force_login(staff_user)

        response = client.post(self._url(patient), {'preference': 'reminders', 'enabled': '0'})

        assert response.status_code == 302
        patient.refresh_from_db()
        assert patient.whatsapp_reminders_enabled is False and patient.whatsapp_messages_enabled is True
        log = ChangeLog.objects.filter(object_id=str(patient.pk)).order_by('-pk').first()
        assert 'whatsapp_reminders_enabled' in str(log.changes)

        client.post(self._url(patient), {'preference': 'reminders', 'enabled': '1'})
        patient.refresh_from_db()
        assert patient.whatsapp_reminders_enabled is True

    @pytest.mark.parametrize('data', [
        {'preference': 'otra', 'enabled': '0'},
        {'preference': 'messages', 'enabled': 'no'},
        {'preference': 'messages'},
    ])
    def test_bad_values_change_nothing(self, client, staff_user, patient, data):
        client.force_login(staff_user)

        assert client.post(self._url(patient), data).status_code == 400
        patient.refresh_from_db()
        assert patient.whatsapp_messages_enabled is True

    def test_get_is_not_allowed(self, client, staff_user, patient):
        client.force_login(staff_user)

        assert client.get(self._url(patient)).status_code == 405

    def test_other_clinic_is_404(self, client, staff_user, clinic_b):
        other = Patient.objects.create(clinic=clinic_b, first_name='B', last_name='B', phone=PHONE)
        client.force_login(staff_user)

        response = client.post(self._url(other), {'preference': 'messages', 'enabled': '0'})

        assert response.status_code == 404
        other.refresh_from_db()
        assert other.whatsapp_messages_enabled is True


@pytest.mark.django_db
def test_the_api_neither_shows_nor_writes_them(patient):
    from patients.serializers import PatientSerializer

    fields = PatientSerializer().fields

    assert 'whatsapp_reminders_enabled' not in fields
    assert 'whatsapp_messages_enabled' not in fields
