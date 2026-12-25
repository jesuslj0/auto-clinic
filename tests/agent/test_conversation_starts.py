"""Iniciar conversación con quien nunca ha escrito: contactos sin ficha y cupo compartido.

Promesas: pacientes y contactos gastan el mismo cupo, el selector del chat no lo esquiva,
nadie recibe dos seguidas sin contestar, un «NO» es una baja (y solo cuando contesta a esa
plantilla), lo rechazado no gasta y nada cruza de clínica.
"""
import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.urls import reverse
from django.utils import timezone

from agent.conversation_starts import quota_for, start_problem
from agent.models import ChatMessage, ConversationSession, ConversationStart, WhatsAppTemplate
from agent.outreach import start_contact_conversation, start_conversation
from agent.retention import purge_conversations
from agent.services import get_or_create_session, record_message
from agent.whatsapp import WhatsAppError
from patients.models import Patient

PHONE = '+34600111222'
OTHER = '+34600111333'
URL = '/chats/nueva/'
Origin = ConversationStart.Origin


@pytest.fixture
def connected(clinic_a):
    clinic_a.whatsapp_phone_number_id = '111'
    clinic_a.whatsapp_token = 'EAAG'
    clinic_a.save()
    return clinic_a


@pytest.fixture
def template(connected):
    return WhatsAppTemplate.objects.create(
        clinic=connected, name='inicio', body='Hola {{1}}, somos {{2}}. ¿Seguimos por aquí?',
        body_examples=['Ana', 'x'], status=WhatsAppTemplate.Status.APPROVED, meta_template_id='9',
        purpose=WhatsAppTemplate.Purpose.CONVERSATION_START,
        variable_map={'1': 'patient_first_name', '2': 'clinic_name'},
    )


@pytest.fixture
def meta():
    with patch('agent.services.send_template', side_effect=lambda *a: f'wamid.{uuid.uuid4().hex}') as send:
        yield send


@pytest.fixture
def panel(client, admin_user):
    client.force_login(admin_user)
    return client


def _contact(clinic, phone=PHONE, **extra):
    return start_contact_conversation(
        clinic=clinic, phone=phone, first_name='Ana', last_name='Ruiz', origin=Origin.KNOWN, **extra
    )


def _inbound(clinic, body, phone=PHONE):
    return record_message(clinic=clinic, phone=phone, direction='inbound', sender='patient', body=body)


def _data(**extra):
    return {'first_name': 'Ana', 'last_name': 'Ruiz', 'phone': '600 111 222',
            'origin': 'known', 'accepted': 'on', **extra}


def _limits(clinic, month, day):
    clinic.conversation_start_monthly_limit = month
    clinic.conversation_start_daily_limit = day
    clinic.save()


class TestContact:
    def test_sends_without_creating_a_patient(self, connected, template, meta, admin_user):
        session, message = _contact(connected, user=admin_user)
        assert meta.call_args.args[-1] == ['Ana', 'Clinic Alpha']
        assert session.contact_name == 'Ana Ruiz' and session.patient is None
        assert not Patient.objects.exists()
        start = ConversationStart.objects.get()
        assert (start.message, start.sent_by, start.origin) == (message, admin_user, 'known')

    def test_an_unknown_origin_is_refused(self, connected, template, meta):
        with pytest.raises(ValueError):
            start_contact_conversation(clinic=connected, phone=PHONE, first_name='Ana', origin='bought')
        meta.assert_not_called()

    def test_no_second_message_until_they_answer_or_time_passes(self, connected, template, meta):
        session, _ = _contact(connected)
        with pytest.raises(ValueError, match='no ha contestado'):
            _contact(connected)
        assert meta.call_count == 1
        ConversationStart.objects.update(created_at=timezone.now() - timedelta(days=91))
        _contact(connected)
        assert meta.call_count == 2


class TestQuota:
    def test_patients_and_contacts_share_it(self, connected, template, meta, patient_a):
        _limits(connected, 2, 2)
        patient_a.phone = OTHER
        patient_a.save()
        _contact(connected)
        start_conversation(patient_a)
        assert quota_for(connected).remaining_month == 0
        with pytest.raises(ValueError, match='cupo de este mes'):
            _contact(connected, phone='+34600111444')
        assert not ConversationSession.objects.filter(phone='+34600111444').exists()

    def test_daily_limit_and_zero(self, connected, template, meta):
        _limits(connected, 10, 1)
        _contact(connected)
        assert 'máximo de hoy' in start_problem(connected)
        _limits(connected, 0, 1)
        assert 'no tiene activado' in start_problem(connected)

    def test_the_month_starts_in_the_clinic_timezone(self, connected, template, meta):
        from datetime import datetime, timezone as tz
        _contact(connected)
        # 31 de enero a las 23:30 UTC ya es 1 de febrero en Madrid.
        ConversationStart.objects.update(created_at=datetime(2027, 1, 31, 23, 30, tzinfo=tz.utc))
        assert quota_for(connected, now=datetime(2027, 2, 10, tzinfo=tz.utc)).used_month == 1
        # Una hora antes todavía es 31 de enero allí: no gasta el cupo de febrero.
        ConversationStart.objects.update(created_at=datetime(2027, 1, 31, 22, 30, tzinfo=tz.utc))
        assert quota_for(connected, now=datetime(2027, 2, 10, tzinfo=tz.utc)).used_month == 0

    def test_what_meta_refuses_does_not_count(self, connected, template):
        with patch('agent.services.send_template', side_effect=WhatsAppError('no')):
            with pytest.raises(WhatsAppError):
                _contact(connected)
        assert ConversationStart.objects.get().message.status == ChatMessage.Status.FAILED
        assert quota_for(connected).used_month == 0
        assert start_problem(connected, ConversationSession.objects.get()) == ''

    def test_another_clinic_has_its_own(self, connected, clinic_b, template, meta):
        _contact(connected)
        assert quota_for(clinic_b).used_month == 0


class TestThreadPicker:
    def _send(self, panel, session, template):
        return panel.post(reverse('agent:chat-send-template', args=[session.pk]),
                          {'template': template.pk, 'params': ['Ana', 'Clínica']})

    def test_a_silent_thread_goes_against_the_quota(self, connected, template, meta, panel):
        session = get_or_create_session(connected, PHONE)
        self._send(panel, session, template)
        assert ConversationStart.objects.get().origin == Origin.THREAD
        self._send(panel, session, template)
        assert meta.call_count == 1
        page = panel.get(reverse('agent:chat-thread', args=[session.pk])).content.decode()
        assert 'no ha contestado' in page and 'send-templates-data' not in page

    def test_someone_who_wrote_before_does_not_count(self, connected, template, meta, panel):
        _limits(connected, 0, 0)
        session = _inbound(connected, 'hola').session
        ConversationSession.objects.update(last_interaction=timezone.now() - timedelta(days=3))
        self._send(panel, session, template)
        assert meta.call_count == 1 and not ConversationStart.objects.exists()

    def test_an_invalid_send_gives_the_slot_back(self, connected, template, meta, panel):
        session = get_or_create_session(connected, PHONE)
        panel.post(reverse('agent:chat-send-template', args=[session.pk]), {'template': template.pk})
        assert not ConversationStart.objects.exists()


class TestOptOut:
    @pytest.mark.parametrize('reply', ['NO', 'no, gracias.', 'Baja'])
    def test_no_to_the_template_is_an_opt_out(self, connected, template, meta, reply):
        session, _ = _contact(connected)
        _inbound(connected, reply)
        session.refresh_from_db()
        assert session.templates_opted_out
        with pytest.raises(ValueError, match='no quiere'):
            _contact(connected)

    def test_other_answers_are_not(self, connected, template, meta):
        session, _ = _contact(connected)
        _inbound(connected, 'No sé, ¿qué horario tenéis?')
        _inbound(connected, 'no')  # ya no contesta a la plantilla
        session.refresh_from_db()
        assert not session.templates_opted_out

    def test_a_patient_opt_out_goes_to_the_file(self, connected, template, meta, patient_a):
        patient_a.phone = PHONE
        patient_a.save()
        start_conversation(patient_a)
        _inbound(connected, 'no')
        patient_a.refresh_from_db()
        assert not patient_a.whatsapp_messages_enabled and patient_a.whatsapp_reminders_enabled

    def test_it_moves_to_the_file_when_it_is_created(self, connected, template, meta, patient_a):
        _contact(connected)
        _inbound(connected, 'no')
        patient_a.phone = PHONE
        patient_a.save()
        session = get_or_create_session(connected, PHONE)
        patient_a.refresh_from_db()
        assert not patient_a.whatsapp_messages_enabled
        assert session.templates_opted_out_at is None and session.templates_opted_out

    def test_staff_can_set_and_undo_it(self, connected, template, meta, panel, clinic_b):
        session, _ = _contact(connected)
        url = reverse('agent:chat-opt-out', args=[session.pk])
        panel.post(url, {'opted_out': '1'})
        session.refresh_from_db()
        assert session.templates_opted_out
        assert 'Volver a permitirlos' in panel.get(reverse('agent:chat-thread', args=[session.pk])).content.decode()
        panel.post(url, {'opted_out': '0'})
        session.refresh_from_db()
        assert not session.templates_opted_out
        foreign = ConversationSession.objects.create(clinic=clinic_b, phone=OTHER)
        assert panel.post(reverse('agent:chat-opt-out', args=[foreign.pk]), {'opted_out': '1'}).status_code == 404


class TestNewConversationPage:
    def test_page_shows_quota_and_preview(self, panel, template):
        page = panel.get(URL).content.decode()
        assert 'de 100 este mes' in page and 'Hola Ana, somos Clinic Alpha' in page

    def test_without_template_it_is_blocked(self, panel, connected, meta):
        assert 'inicio de conversación' in panel.get(URL).content.decode()
        panel.post(URL, _data())
        meta.assert_not_called()

    def test_sends_and_opens_the_thread(self, panel, template, meta):
        response = panel.post(URL, _data())
        session = ConversationSession.objects.get()
        assert response.url == reverse('agent:chat-thread', args=[session.pk])
        assert session.phone == PHONE
        assert 'Ana Ruiz' in panel.get(response.url).content.decode()

    @pytest.mark.parametrize('missing', ['first_name', 'phone', 'origin', 'accepted'])
    def test_every_field_is_required(self, panel, template, meta, missing):
        assert panel.post(URL, _data(**{missing: ''})).status_code == 200
        meta.assert_not_called()

    def test_a_patients_phone_uses_the_file(self, panel, template, meta, patient_a):
        patient_a.phone = PHONE
        patient_a.save()
        panel.post(URL, _data(first_name='Otra'))
        assert meta.call_args.args[-1][0] == 'John'
        assert ConversationStart.objects.get().origin == Origin.PATIENT

    def test_a_patient_who_opted_out_gets_nothing(self, panel, template, meta, patient_a):
        patient_a.phone = PHONE
        patient_a.whatsapp_messages_enabled = False
        patient_a.save()
        assert 'no quiere recibir' in panel.post(URL, _data()).content.decode()
        meta.assert_not_called()

    def test_an_archived_patient_gets_nothing(self, panel, template, meta, patient_a):
        patient_a.phone = PHONE
        patient_a.save()
        patient_a.archive()
        assert 'archivada' in panel.post(URL, _data()).content.decode()
        meta.assert_not_called()

    def test_who_already_wrote_opens_the_thread_for_free(self, panel, connected, template, meta):
        session = _inbound(connected, 'hola').session
        assert panel.post(URL, _data()).url == reverse('agent:chat-thread', args=[session.pk])
        meta.assert_not_called()

    def test_needs_a_session(self, client):
        assert client.get(URL).status_code == 302


def test_the_purge_clears_name_and_old_starts(connected, template, meta):
    session, _ = _contact(connected)
    old = timezone.now() - timedelta(days=900)
    ConversationStart.objects.update(created_at=old)
    ConversationSession.objects.update(last_message_at=old)
    purge_conversations()
    session.refresh_from_db()
    assert session.contact_name == '' and not ConversationStart.objects.exists()


def test_the_agent_api_does_not_expose_them(connected, template, meta):
    from agent.serializers import ConversationSessionSerializer
    session, _ = _contact(connected)
    assert not {'contact_name', 'templates_opted_out_at'} & set(ConversationSessionSerializer(session).data)
