"""Lista de la tarjeta de citas: por confirmar primero y, si no hay, las próximas."""
from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from appointments.models import Appointment

pytestmark = pytest.mark.django_db


def _appointment(clinic, service, hours, status='pending', **extra):
    when = timezone.now() + timedelta(hours=hours)
    return Appointment.objects.create(
        clinic=clinic, service=service, scheduled_at=when, end_at=when + timedelta(minutes=30),
        status=status, **{'patient_name': f'Contacto {hours}', 'patient_phone': '+34600111222', **extra},
    )


def _card(client, user, **params):
    client.force_login(user)
    return client.get(reverse('core:dashboard'), params)


def test_shows_the_next_pending_ones_in_any_period(client, staff_user, clinic_a, service_a):
    _appointment(clinic_a, service_a, -5)
    _appointment(clinic_a, service_a, 2, status='confirmed')
    expected = [_appointment(clinic_a, service_a, h) for h in (24 * 40, 24 * 41, 24 * 42)][:2]
    response = _card(client, staff_user, bloque='citas', periodo='hoy')
    assert response.context['status_card']['next'] == expected
    html = response.content.decode()
    assert 'Por confirmar' in html and reverse('core:dashboard-manage-appointment', args=[expected[0].pk]) in html


def test_falls_back_to_the_next_ones(client, staff_user, clinic_a, service_a, patient_a):
    confirmed = _appointment(clinic_a, service_a, 30, status='confirmed', patient=patient_a)
    _appointment(clinic_a, service_a, 20, status='cancelled')
    response = _card(client, staff_user)
    assert response.context['status_card']['next'] == [confirmed]
    assert 'Próximas citas' in response.content.decode()


def test_never_shows_another_clinic(client, staff_user, clinic_b, service_b):
    _appointment(clinic_b, service_b, 5)
    assert _card(client, staff_user).context['status_card']['next'] == []
