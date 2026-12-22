"""Envío del enlace de la ficha (anamnesis/consentimiento) con la plantilla «envío de cuestionario».

Promesas: con la ventana cerrada o sin conversación sale por la plantilla con el enlace;
sin plantilla, o si el paciente no quiere, no sale nada y el enlace se copia a mano; y
una plantilla sin el enlace no puede marcarse para este uso.
"""
import uuid
from unittest.mock import patch

import pytest
from django.urls import reverse

from agent.models import ChatMessage, WhatsAppTemplate
from agent.whatsapp import WhatsAppError
from clinical.models import PatientFormLink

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


def _template(clinic, variable_map=None, **extra):
    fields = dict(
        clinic=clinic, name='envio_cuestionario', body='Hola {{1}}, rellena tu ficha aquí: {{2}} Gracias.',
        body_examples=['Ana', 'https://x'], status=WhatsAppTemplate.Status.APPROVED, meta_template_id='9',
        purpose=WhatsAppTemplate.Purpose.FORM_SHARE,
        variable_map=variable_map or {'1': 'patient_first_name', '2': 'form_link'},
    )
    return WhatsAppTemplate.objects.create(**{**fields, **extra})


def _create_link(client, user, patient, template):
    client.force_login(user)
    return client.post(
        reverse('patients:form-link-create', args=[patient.pk]),
        {'questionnaire': template.pk, 'consent': '', 'episode': '', 'episode_reason': 'Primera visita'},
    )


@pytest.fixture
def questionnaire(published_version_a):
    return published_version_a.template


@pytest.mark.django_db
class TestSending:
    def test_sends_the_link_with_the_template(self, client, staff_user, connected, patient, questionnaire, meta):
        _template(connected)

        response = _create_link(client, staff_user, patient, questionnaire)

        assert response.context['sent'] is True
        params = meta.call_args.args[4]
        assert params == [patient.first_name, response.context['link_url']]
        link = PatientFormLink.objects.get()
        assert link.channel == PatientFormLink.Channel.WHATSAPP and link.sent_at is not None
        assert ChatMessage.objects.get().sender == ChatMessage.Sender.STAFF

    def test_the_page_says_it_will_go_by_template(self, client, staff_user, connected, patient, questionnaire):
        _template(connected)
        client.force_login(staff_user)

        html = client.get(reverse('patients:form-link-create', args=[patient.pk])).content.decode()

        assert 'plantilla de envío de cuestionario' in html and 'Crear y enviar' in html

    def test_without_template_the_link_is_copied_by_hand(
        self, client, staff_user, connected, patient, questionnaire, meta
    ):
        response = _create_link(client, staff_user, patient, questionnaire)

        assert response.context['sent'] is False
        assert 'no tiene activa una plantilla' in response.content.decode()
        assert PatientFormLink.objects.get().channel == PatientFormLink.Channel.MANUAL
        meta.assert_not_called()

    def test_opted_out_patient_gets_nothing(self, client, staff_user, connected, patient, questionnaire, meta):
        _template(connected)
        patient.whatsapp_messages_enabled = False
        patient.save()

        response = _create_link(client, staff_user, patient, questionnaire)

        assert response.context['sent'] is False
        assert 'no quiere' in response.content.decode()
        meta.assert_not_called()

    def test_rejected_by_meta_is_reported(self, client, staff_user, connected, patient, questionnaire):
        _template(connected)

        with patch('agent.services.send_template', side_effect=WhatsAppError('plantilla pausada')):
            response = _create_link(client, staff_user, patient, questionnaire)

        assert response.context['send_error'] == 'plantilla pausada'
        assert PatientFormLink.objects.get().channel == PatientFormLink.Channel.MANUAL


@pytest.mark.django_db
class TestMarkingTheTemplate:
    def test_a_map_without_the_link_is_refused(self, client, admin_user, connected):
        template = _template(connected, purpose='', variable_map={})
        client.force_login(admin_user)

        response = client.post(
            reverse('agent_settings:template-reminder', args=[template.pk]),
            {'uso': 'form_share', 'field_1': 'patient_first_name', 'field_2': 'clinic_name'},
        )

        assert 'enlace al cuestionario' in response.content.decode()
        template.refresh_from_db()
        assert template.purpose == ''

    def test_a_saved_map_without_the_link_does_not_send(self, connected):
        template = _template(connected, variable_map={'1': 'patient_first_name', '2': 'clinic_name'})

        assert 'enlace al cuestionario' in template.reminder_map_problem()


@pytest.mark.django_db
class TestFromTheProfile:
    def test_the_profile_offers_to_send_it_except_for_archived_files(self, client, staff_user, patient):
        client.force_login(staff_user)
        profile = reverse('patients:detail', args=[patient.pk])
        link = reverse('patients:form-link-create', args=[patient.pk])

        assert f'href="{link}"' in client.get(profile).content.decode()

        patient.archive()
        assert f'href="{link}"' not in client.get(profile).content.decode()
