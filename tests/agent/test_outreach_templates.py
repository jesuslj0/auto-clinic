"""Plantillas de envío del personal que no cuelgan de una cita: abrir conversación y mandar una factura.

Promesas: sin plantilla marcada no se envía nada, el mensaje solo lleva los datos cerrados
de `agent.template_fields` (nunca servicio ni importe), un hueco vacío no se manda, una
plantilla de factura no sirve para iniciar conversación, y nada cruza de clínica.
"""
import uuid
from unittest.mock import patch

import pytest
from django.urls import reverse

from agent.models import ChatMessage, ConversationSession, WhatsAppTemplate
from agent.outreach import conversation_start_blocker, start_conversation
from agent.whatsapp import WhatsAppError
from billing.models import InvoiceShareLink

Purpose = WhatsAppTemplate.Purpose
PHONE = '+34600111222'


@pytest.fixture
def connected(clinic_a):
    clinic_a.whatsapp_phone_number_id = '111'
    clinic_a.whatsapp_token = 'EAAG'
    clinic_a.phone = '954000000'
    clinic_a.save()
    return clinic_a


@pytest.fixture
def patient(patient_a):
    patient_a.phone = PHONE
    patient_a.save()
    return patient_a


def _template(clinic, purpose, body, variable_map, **overrides):
    fields = dict(
        clinic=clinic, name=f'plantilla_{purpose}', body=body, status=WhatsAppTemplate.Status.APPROVED,
        meta_template_id='9', body_examples=['x'] * len(variable_map), purpose=purpose,
        variable_map=variable_map,
    )
    return WhatsAppTemplate.objects.create(**{**fields, **overrides})


def _start_template(clinic, **overrides):
    return _template(
        clinic, Purpose.CONVERSATION_START,
        'Hola {{1}}, te escribimos de {{2}}. Responde a este mensaje y te atendemos.',
        {'1': 'patient_first_name', '2': 'clinic_name'}, **overrides,
    )


def _invoice_template(clinic, **overrides):
    return _template(
        clinic, Purpose.INVOICE_SHARE,
        'Hola {{1}}, tu factura {{2}} de {{3}}: {{4}}',
        {'1': 'patient_first_name', '2': 'invoice_number', '3': 'clinic_name', '4': 'invoice_link'},
        **overrides,
    )


def _fake_meta():
    return patch('agent.services.send_template', side_effect=lambda *a: f'wamid.{uuid.uuid4().hex}')


class TestConversationStart:
    def test_blocked_without_a_marked_template(self, connected, patient):
        assert 'inicio de conversación' in conversation_start_blocker(patient)

    def test_blocked_without_phone_or_whatsapp(self, clinic_a, patient_a):
        _start_template(clinic_a)
        patient_a.phone = ''
        assert 'teléfono' in conversation_start_blocker(patient_a)
        patient_a.phone = PHONE
        assert 'WhatsApp' in conversation_start_blocker(patient_a)

    def test_a_template_that_is_not_approved_does_not_count(self, connected, patient):
        _start_template(connected, status=WhatsAppTemplate.Status.PENDING)
        assert conversation_start_blocker(patient)

    def test_sends_with_the_patient_and_clinic_data(self, connected, patient):
        _start_template(connected)
        with _fake_meta() as send:
            session, message = start_conversation(patient)
        assert send.call_args.args[-1] == ['John', 'Clinic Alpha']
        assert session.patient_id == patient.pk and session.phone == PHONE
        assert message.status == ChatMessage.Status.SENT
        assert message.message_type == ChatMessage.MessageType.TEMPLATE
        assert 'Hola John, te escribimos de Clinic Alpha' in message.body

    def test_a_missing_datum_sends_nothing(self, connected, patient):
        connected.phone = ''
        connected.save()
        _template(connected, Purpose.CONVERSATION_START, 'Hola {{1}}, llámanos al {{2}}.',
                  {'1': 'patient_first_name', '2': 'clinic_phone'})
        with _fake_meta() as send, pytest.raises(ValueError, match='teléfono de la clínica'):
            start_conversation(patient)
        send.assert_not_called()
        assert not ConversationSession.objects.exists()

    def test_the_invoice_template_cannot_start_a_conversation(self, connected, patient):
        _invoice_template(connected)
        assert conversation_start_blocker(patient)

    def test_meta_refusal_leaves_a_failed_message_in_the_thread(self, connected, patient):
        _start_template(connected)
        with patch('agent.services.send_template', side_effect=WhatsAppError('Número inválido')):
            with pytest.raises(WhatsAppError):
                start_conversation(patient)
        assert ChatMessage.objects.get().status == ChatMessage.Status.FAILED


class TestStartConversationView:
    def url(self, patient):
        return reverse('patients:start-conversation', args=[patient.pk])

    def test_button_only_when_it_can_be_sent(self, client, admin_user, connected, patient):
        client.force_login(admin_user)
        page = client.get(reverse('patients:detail', args=[patient.pk])).content.decode()
        assert self.url(patient) not in page and 'inicio de conversación' in page
        _start_template(connected)
        page = client.get(reverse('patients:detail', args=[patient.pk])).content.decode()
        assert self.url(patient) in page

    def test_post_sends_and_goes_to_the_thread(self, client, admin_user, connected, patient):
        _start_template(connected)
        client.force_login(admin_user)
        with _fake_meta():
            response = client.post(self.url(patient))
        session = ConversationSession.objects.get()
        assert response.status_code == 302 and str(session.id) in response.url

    def test_get_is_not_allowed(self, client, admin_user, patient):
        client.force_login(admin_user)
        assert client.get(self.url(patient)).status_code == 405

    def test_another_clinics_patient_is_a_404(self, client, admin_user, patient_b):
        client.force_login(admin_user)
        assert client.post(self.url(patient_b)).status_code == 404

    def test_without_template_it_explains_and_sends_nothing(self, client, admin_user, connected, patient):
        client.force_login(admin_user)
        with _fake_meta() as send:
            response = client.post(self.url(patient), follow=True)
        send.assert_not_called()
        assert 'inicio de conversación' in response.content.decode()


class TestInvoiceByTemplate:
    def _post(self, client, invoice):
        return client.post(reverse('billing:invoice-share', args=[invoice.pk]), {'send': 'whatsapp'})

    def test_sends_with_the_template_when_there_is_no_conversation(
        self, client, admin_user, connected, patient, issued_invoice_a
    ):
        _invoice_template(connected)
        client.force_login(admin_user)
        with _fake_meta() as send:
            response = self._post(client, issued_invoice_a)
        values = send.call_args.args[-1]
        assert values[0] == 'John' and values[1] == issued_invoice_a.number and '/factura/' in values[3]
        assert not any(c in ' '.join(values) for c in ('Consultation', '50'))   # ni servicio ni importe
        assert 'Enviado por WhatsApp' in response.content.decode()
        assert InvoiceShareLink.objects.get().channel == 'whatsapp'

    def test_without_template_it_says_why_and_keeps_the_link(
        self, client, admin_user, connected, patient, issued_invoice_a
    ):
        client.force_login(admin_user)
        with _fake_meta() as send:
            response = self._post(client, issued_invoice_a)
        send.assert_not_called()
        html = response.content.decode()
        assert 'envío de factura' in html and '/factura/' in html
        assert InvoiceShareLink.objects.get().sent_at is None

    def test_detail_offers_the_template_button_only_with_a_template(
        self, client, admin_user, connected, patient, issued_invoice_a
    ):
        client.force_login(admin_user)
        url = reverse('billing:invoice-detail', args=[issued_invoice_a.pk])
        assert 'Enviar por WhatsApp (plantilla)' not in client.get(url).content.decode()
        _invoice_template(connected)
        assert 'Enviar por WhatsApp (plantilla)' in client.get(url).content.decode()


class TestPanelMapping:
    def test_a_conversation_template_only_accepts_its_own_fields(self, client, admin_user, connected):
        template = _template(connected, '', 'Hola {{1}}, de {{2}}.', {})
        client.force_login(admin_user)
        url = reverse('agent_settings:template-reminder', args=[template.pk])
        # `date` es un dato de cita: no vale para iniciar conversación.
        bad = client.post(url, {'uso': 'conversation_start', 'field_1': 'date', 'field_2': 'clinic_name'})
        template.refresh_from_db()
        assert template.purpose == ''
        assert 'Elige un dato' in bad.content.decode()
        ok = client.post(url, {'uso': 'conversation_start', 'field_1': 'patient_first_name',
                               'field_2': 'clinic_name'})
        template.refresh_from_db()
        assert ok.status_code == 302 and template.purpose == 'conversation_start'
        assert template.variable_map == {'1': 'patient_first_name', '2': 'clinic_name'}

    def test_the_tab_lists_the_two_new_uses(self, client, admin_user, connected):
        client.force_login(admin_user)
        html = client.get(reverse('agent_settings:templates')).content.decode()
        assert 'Envío de factura' in html and 'Inicio de conversación' in html
