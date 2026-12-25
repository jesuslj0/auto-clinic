"""«Ver todos» de la tarjeta de nuevos pacientes: lleva a los que cuenta la cifra."""
from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from patients.models import Patient

pytestmark = pytest.mark.django_db


def test_links_to_this_months_patients(client, staff_user, patient_a):
    client.force_login(staff_user)
    url = f"{reverse('patients:list')}?alta=mes"
    assert f'href="{url}"' in client.get(reverse('core:dashboard')).content.decode()
    assert patient_a in client.get(url).context['patients']


def test_without_new_patients_it_does_not_lead_to_an_empty_list(client, staff_user, patient_a):
    Patient.objects.filter(pk=patient_a.pk).update(created_at=timezone.now() - timedelta(days=60))
    client.force_login(staff_user)
    html = client.get(reverse('core:dashboard')).content.decode()
    assert 'Ver todos →' in html and '?alta=mes' not in html
