"""Resumen de la pestaña «Perfil» (`patients/summary.py`)."""
from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from appointments.models import Appointment
from clinical.models import Episode, Lesion, MedicalHistory

pytestmark = pytest.mark.django_db


def _get(client, user, patient):
    client.force_login(user)
    return client.get(reverse('patients:detail', args=[patient.pk]))


def test_empty_file_lists_what_is_missing(client, admin_user, patient_a):
    response = _get(client, admin_user, patient_a)

    assert response.status_code == 200
    assert [todo['text'] for todo in response.context['todos']] == [
        'Falta la anamnesis', 'Sin consentimiento firmado',
    ]
    assert response.context['next_appointment'] is None
    assert response.context['timeline'] == []


def test_active_lesion_links_to_its_detail(client, admin_user, patient_a, clinic_a):
    episode = Episode.objects.create(
        history=MedicalHistory.objects.get_or_create(patient=patient_a, defaults={'clinic': clinic_a})[0], reason='Dolor en el talón',
    )
    lesion = Lesion.objects.create(
        episode=episode, laterality=Lesion.Laterality.LEFT, view=Lesion.View.PLANTAR,
        anatomical_zone='heel', lesion_type='ulcer', x=0.5, y=0.5,
    )

    html = _get(client, admin_user, patient_a).content.decode()

    assert reverse('patients:lesion-detail', args=[patient_a.pk, lesion.pk]) in html
    assert 'Dolor en el talón' in html


def test_next_appointment_and_attendance(client, admin_user, patient_a, clinic_a, service_a):
    def book(days, status):
        start = timezone.now() + timedelta(days=days)
        return Appointment.objects.create(
            clinic=clinic_a, patient=patient_a, service=service_a, status=status,
            scheduled_at=start, end_at=start + timedelta(minutes=30),
        )

    book(-20, Appointment.Status.COMPLETED)
    book(-10, Appointment.Status.NO_SHOW)
    upcoming = book(5, Appointment.Status.CONFIRMED)

    context = _get(client, admin_user, patient_a).context

    assert context['next_appointment'] == upcoming
    assert (context['attended'], context['attendance_total']) == (1, 2)
    assert len(context['timeline']) == 3
