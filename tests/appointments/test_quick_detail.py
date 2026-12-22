"""Detalle rápido de una cita en el panel lateral de la agenda."""
from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from appointments.models import Appointment


def _appointment(clinic, service, **extra):
    when = timezone.now() + timedelta(days=3)
    return Appointment.objects.create(
        clinic=clinic, service=service, scheduled_at=when, end_at=when + timedelta(minutes=45), **extra,
    )


def _html(client, user, appointment):
    client.force_login(user)
    response = client.get(reverse('core:appointment-quick-detail', args=[appointment.pk]))
    assert response.status_code == 200
    return response.content.decode()


@pytest.mark.django_db
def test_shows_color_origin_phone_without_spanish_prefix_and_links(
    client, staff_user, clinic_a, service_a, patient_a
):
    patient_a.phone = '+34600111222'
    patient_a.save()
    appointment = _appointment(clinic_a, service_a, patient=patient_a, source=Appointment.Source.AGENT)

    html = _html(client, staff_user, appointment)

    assert service_a.color in html
    assert 'Agente WhatsApp' in html and 'Creada el' in html and '45 min' in html
    assert '600 11 12 22' in html or '600 111 222' in html
    assert '>+34<' not in html
    assert 'Ver cita completa' in html and 'Gestionar cita completa' not in html
    assert reverse('patients:detail', args=[patient_a.pk]) in html


@pytest.mark.django_db
def test_says_you_when_the_professional_is_the_user(client, clinic_a, service_a, professional_a):
    appointment = _appointment(clinic_a, service_a, professional=professional_a, patient_name='Eva')

    html = _html(client, professional_a.user, appointment)

    assert '>Tú</dd>' in html and 'Sin ficha' in html


@pytest.mark.django_db
def test_other_professional_keeps_the_name(client, staff_user, clinic_a, service_a, professional_a):
    appointment = _appointment(clinic_a, service_a, professional=professional_a, patient_name='Eva')

    assert '>Tú</dd>' not in _html(client, staff_user, appointment)


@pytest.mark.django_db
def test_full_page_shows_color_and_you(client, clinic_a, service_a, professional_a):
    appointment = _appointment(clinic_a, service_a, professional=professional_a, patient_name='Eva')
    client.force_login(professional_a.user)

    html = client.get(reverse('core:dashboard-manage-appointment', args=[appointment.pk])).content.decode()

    assert f'background-color: {service_a.color}' in html
    assert '>Tú</dd>' in html


@pytest.mark.django_db
def test_full_page_formats_the_phone_without_spanish_prefix(client, staff_user, clinic_a, service_a):
    appointment = _appointment(clinic_a, service_a, patient_name='Eva', patient_phone='+34657384949')
    client.force_login(staff_user)

    html = client.get(reverse('core:dashboard-manage-appointment', args=[appointment.pk])).content.decode()

    assert '>657 38 49 49</a>' in html


@pytest.mark.django_db
def test_search_results_format_the_phone(client, staff_user, patient_a):
    patient_a.phone = '+34657384949'
    patient_a.save()
    client.force_login(staff_user)

    html = client.get(reverse('core:search'), {'q': patient_a.first_name}).content.decode()

    assert '>657 38 49 49</span>' in html
