"""Listado de visitas y detalle de visita y de procedimiento.

Lo que se defiende:

1. **Aislamiento**: solo salen (y solo se abren) las visitas y procedimientos de la
   clínica del usuario; lo dado de baja ni sale ni se abre.
2. **Auditoría**: leerlos deja `AccessLog` (listado, búsqueda, detalle a nombre del
   paciente), y sin sesión no se entra.
3. **Lo congelado**: el detalle enseña nombre e importe congelados, no el catálogo.
4. **Recuentos**: notas y procedimientos de cada visita, sin que se multipliquen entre sí.
5. **Filtros**: periodo (mes por defecto), profesional, paciente y nombre.
"""
from datetime import timedelta
from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone

from appointments.models import Appointment
from audit.models import AccessLog
from clinical.models import ClinicalNote, Episode, PerformedProcedure, Visit

LIST_URL = reverse('clinical:visit-list')


def visit_url(visit):
    return reverse('clinical:visit-detail', args=[visit.pk])


def procedure_url(procedure):
    return reverse('clinical:procedure-detail', args=[procedure.pk])


@pytest.fixture
def panel_client(client, admin_user):
    client.force_login(admin_user)
    return client


@pytest.fixture
def visit_b(db, patient_b, professional_a):
    """Visita de la otra clínica (el profesional da igual: lo que cuenta es el paciente)."""
    episode = Episode.objects.create(history=patient_b.medical_history, reason='Episodio de B')
    return Visit.objects.create(episode=episode, professional=professional_a)


@pytest.fixture
def procedure_b(db, visit_b, service_b):
    return PerformedProcedure.objects.create(visit=visit_b, service=service_b)


def visit_ids(response):
    return {v.pk for v in response.context['visits']}


@pytest.mark.django_db
class TestVisitList:
    def test_shows_the_clinics_visits(self, panel_client, visit_a):
        response = panel_client.get(LIST_URL)
        assert response.status_code == 200
        assert visit_ids(response) == {visit_a.pk}
        assert visit_url(visit_a) in response.content.decode()

    def test_other_clinics_visits_do_not_show(self, panel_client, visit_a, visit_b):
        assert visit_ids(panel_client.get(LIST_URL)) == {visit_a.pk}

    def test_soft_deleted_visit_and_episode_do_not_show(self, panel_client, visit_a):
        visit_a.episode.delete()
        assert visit_ids(panel_client.get(LIST_URL)) == set()

    def test_counts_do_not_multiply_each_other(
        self, panel_client, visit_a, service_a, draft_note_a
    ):
        """Dos notas y tres procedimientos: 2 y 3, no 6; el importe, sin duplicar."""
        ClinicalNote.objects.create(visit=visit_a, subjective='Otra')
        for _ in range(3):
            PerformedProcedure.objects.create(
                visit=visit_a, service=service_a, frozen_price=Decimal('10.00')
            )
        visit = panel_client.get(LIST_URL).context['visits'][0]
        assert visit.note_count == 2
        assert visit.signed_count == 0
        assert visit.procedure_count == 3
        assert visit.procedure_total == Decimal('30.00')

    def test_deleted_procedure_does_not_count(self, panel_client, visit_a, procedure_a):
        procedure_a.delete()
        visit = panel_client.get(LIST_URL).context['visits'][0]
        assert visit.procedure_count == 0
        assert visit.procedure_total == Decimal('0.00')

    def test_visit_without_children_has_zeroes(self, panel_client, visit_a):
        visit = panel_client.get(LIST_URL).context['visits'][0]
        assert (visit.note_count, visit.procedure_count) == (0, 0)
        assert 'Sin nota' in panel_client.get(LIST_URL).content.decode()

    def test_period_defaults_to_the_current_month(self, panel_client, visit_a):
        old = timezone.now() - timedelta(days=90)
        Visit.objects.filter(pk=visit_a.pk).update(occurred_at=old)
        assert visit_ids(panel_client.get(LIST_URL)) == set()
        assert visit_ids(panel_client.get(LIST_URL, {'desde': '', 'hasta': ''})) == {visit_a.pk}

    def test_professional_and_patient_filters(self, panel_client, visit_a, professional_a, patient_a):
        assert visit_ids(panel_client.get(LIST_URL, {'profesional': professional_a.pk})) == {visit_a.pk}
        assert visit_ids(panel_client.get(LIST_URL, {'profesional': professional_a.pk + 999})) == set()
        assert visit_ids(panel_client.get(LIST_URL, {'paciente': patient_a.pk})) == {visit_a.pk}

    def test_patient_name_search(self, panel_client, visit_a):
        assert visit_ids(panel_client.get(LIST_URL, {'q': 'doe'})) == {visit_a.pk}
        assert visit_ids(panel_client.get(LIST_URL, {'q': 'nadie'})) == set()

    def test_signed_notes_badge(self, panel_client, visit_a, draft_note_a, professional_a):
        draft_note_a.sign(professional_a)
        visit = panel_client.get(LIST_URL).context['visits'][0]
        assert visit.signed_count == visit.note_count == 1
        assert '1 firmada' in panel_client.get(LIST_URL).content.decode()

    def test_listing_is_audited(self, panel_client, admin_user, visit_a):
        panel_client.get(LIST_URL)
        assert AccessLog.objects.filter(user=admin_user, action=AccessLog.Action.LIST).exists()

    def test_search_is_audited_as_search(self, panel_client, admin_user, visit_a):
        panel_client.get(LIST_URL, {'q': 'doe'})
        assert AccessLog.objects.filter(user=admin_user, action=AccessLog.Action.SEARCH).exists()

    def test_requires_login(self, client):
        assert client.get(LIST_URL).status_code == 302

    def test_sidebar_links_to_the_list(self, panel_client, visit_a):
        assert LIST_URL in panel_client.get(reverse('core:dashboard')).content.decode()


@pytest.mark.django_db
class TestVisitDetail:
    def test_shows_the_visit(self, panel_client, visit_a, patient_a):
        response = panel_client.get(visit_url(visit_a))
        assert response.status_code == 200
        html = response.content.decode()
        assert str(patient_a) in html
        assert visit_a.episode.reason in html
        assert visit_a.professional.display_name in html

    def test_other_clinics_visit_is_a_404(self, panel_client, visit_b):
        assert panel_client.get(visit_url(visit_b)).status_code == 404

    def test_deleted_visit_is_a_404(self, panel_client, visit_a):
        visit_a.delete()
        assert panel_client.get(visit_url(visit_a)).status_code == 404

    def test_lists_notes_and_procedures_with_total(
        self, panel_client, visit_a, draft_note_a, service_a
    ):
        PerformedProcedure.objects.create(visit=visit_a, service=service_a, frozen_price=Decimal('12.50'))
        PerformedProcedure.objects.create(visit=visit_a, service=service_a, frozen_price=Decimal('7.50'))
        response = panel_client.get(visit_url(visit_a))
        assert response.context['procedures_total'] == Decimal('20.00')
        assert [n.pk for n in response.context['notes']] == [draft_note_a.pk]
        html = response.content.decode()
        assert 'Borrador' in html
        assert reverse('patients:note-detail', args=[visit_a.episode.history.patient_id, draft_note_a.pk]) in html
        for procedure in response.context['procedures']:
            assert procedure_url(procedure) in html

    def test_note_text_is_one_line_only(self, panel_client, visit_a, draft_note_a):
        """Solo la línea de resumen (el diagnóstico); lo demás, en la pantalla de la nota."""
        html = panel_client.get(visit_url(visit_a)).content.decode()
        assert draft_note_a.assessment in html
        assert draft_note_a.plan not in html

    def test_empty_visit(self, panel_client, visit_a):
        html = panel_client.get(visit_url(visit_a)).content.decode()
        assert 'aún no tiene nota' in html
        assert 'aún no tiene procedimientos' in html

    def test_add_procedure_goes_through_the_appointment(
        self, panel_client, visit_a, appointment_a
    ):
        Visit.objects.filter(pk=visit_a.pk).update(appointment=appointment_a)
        html = panel_client.get(visit_url(visit_a)).content.decode()
        assert reverse('appointments:procedure-create', args=[appointment_a.pk]) in html

    def test_no_add_procedure_without_appointment(self, panel_client, visit_a):
        html = panel_client.get(visit_url(visit_a)).content.decode()
        assert 'Añadir procedimiento' not in html

    def test_edit_is_offered_only_while_nothing_is_signed(
        self, panel_client, visit_a, draft_note_a, patient_a
    ):
        edit = reverse('patients:visit-edit', args=[patient_a.pk, visit_a.pk])
        assert edit in panel_client.get(visit_url(visit_a)).content.decode()

    def test_edit_is_hidden_with_a_signed_note(
        self, panel_client, visit_a, draft_note_a, professional_a, patient_a
    ):
        draft_note_a.sign(professional_a)
        edit = reverse('patients:visit-edit', args=[patient_a.pk, visit_a.pk])
        assert edit not in panel_client.get(visit_url(visit_a)).content.decode()

    def test_read_is_audited_in_the_patients_name(self, panel_client, admin_user, visit_a, patient_a):
        panel_client.get(visit_url(visit_a))
        log = AccessLog.objects.filter(user=admin_user, action=AccessLog.Action.VIEW).latest('id')
        assert log.patient_id == patient_a.pk

    def test_a_404_is_not_audited(self, panel_client, admin_user, visit_b):
        panel_client.get(visit_url(visit_b))
        assert not AccessLog.objects.filter(user=admin_user).exists()

    def test_requires_login(self, client, visit_a):
        assert client.get(visit_url(visit_a)).status_code == 302

    def test_history_tab_links_to_the_detail(self, panel_client, visit_a, patient_a):
        html = panel_client.get(reverse('patients:tab-history', args=[patient_a.pk])).content.decode()
        assert visit_url(visit_a) in html


@pytest.mark.django_db
class TestProcedureDetail:
    def test_shows_the_frozen_name_and_price(self, panel_client, procedure_a, service_a):
        """Cambiar el catálogo después no mueve lo que se ve."""
        original = procedure_a.frozen_price
        service_a.name = 'Renombrado'
        service_a.price = original + 100
        service_a.save()
        response = panel_client.get(procedure_url(procedure_a))
        html = response.content.decode()
        assert response.status_code == 200
        assert procedure_a.frozen_service_name in html
        assert 'Renombrado' not in html
        assert str(int(original)) in html

    def test_links_to_visit_and_patient(self, panel_client, procedure_a, visit_a, patient_a):
        html = panel_client.get(procedure_url(procedure_a)).content.decode()
        assert visit_url(visit_a) in html
        assert reverse('patients:detail', args=[patient_a.pk]) in html

    def test_links_to_the_appointment_when_there_is_one(
        self, panel_client, procedure_a, visit_a, appointment_a
    ):
        Visit.objects.filter(pk=visit_a.pk).update(appointment=appointment_a)
        html = panel_client.get(procedure_url(procedure_a)).content.decode()
        assert reverse('core:dashboard-manage-appointment', args=[appointment_a.pk]) in html

    def test_unbilled_and_invoiced(self, panel_client, procedure_a):
        assert 'Sin facturar' in panel_client.get(procedure_url(procedure_a)).content.decode()

    def test_invoiced_links_to_the_invoice(self, panel_client, procedure_a, issued_invoice_a):
        html = panel_client.get(procedure_url(procedure_a)).content.decode()
        assert reverse('billing:invoice-detail', args=[issued_invoice_a.pk]) in html
        assert 'Sin facturar' not in html

    def test_other_clinics_procedure_is_a_404(self, panel_client, procedure_b):
        assert panel_client.get(procedure_url(procedure_b)).status_code == 404

    def test_deleted_procedure_is_a_404(self, panel_client, procedure_a):
        procedure_a.delete()
        assert panel_client.get(procedure_url(procedure_a)).status_code == 404

    def test_read_is_audited_in_the_patients_name(
        self, panel_client, admin_user, procedure_a, patient_a
    ):
        panel_client.get(procedure_url(procedure_a))
        log = AccessLog.objects.filter(user=admin_user, action=AccessLog.Action.VIEW).latest('id')
        assert log.patient_id == patient_a.pk

    def test_requires_login(self, client, procedure_a):
        assert client.get(procedure_url(procedure_a)).status_code == 302

    def test_global_list_and_patient_tab_link_to_the_detail(
        self, panel_client, procedure_a, patient_a
    ):
        url = procedure_url(procedure_a)
        assert url in panel_client.get(reverse('clinical:procedure-list')).content.decode()
        assert url in panel_client.get(
            reverse('patients:tab-procedures', args=[patient_a.pk])
        ).content.decode()


NEW_URL = reverse('clinical:visit-new')


def start_url(patient):
    return reverse('patients:visit-new', args=[patient.pk])


def start_data(professional, **extra):
    data = {
        'professional': professional.pk,
        'occurred_at': timezone.localtime().strftime('%Y-%m-%dT%H:%M'),
    }
    data.update(extra)
    return data


@pytest.mark.django_db
class TestNewVisit:
    """El botón del listado lleva a elegir paciente y de ahí al formulario de la visita."""

    def test_list_has_the_button(self, panel_client):
        html = panel_client.get(LIST_URL).content.decode()
        assert NEW_URL in html and 'Nueva visita' in html

    def test_picker_links_each_patient_to_the_visit_form(self, panel_client, patient_a):
        response = panel_client.get(NEW_URL)
        assert response.status_code == 200
        assert start_url(patient_a) in response.content.decode()

    def test_picker_only_offers_patients_of_the_users_clinic(self, panel_client, patient_a, patient_b):
        pks = {p.pk for p in panel_client.get(NEW_URL).context['patients']}
        assert patient_a.pk in pks and patient_b.pk not in pks

    def test_picker_searches_and_is_audited(self, panel_client, admin_user, patient_a):
        assert [p.pk for p in panel_client.get(NEW_URL, {'q': 'doe'}).context['patients']] == [patient_a.pk]
        assert AccessLog.objects.filter(user=admin_user, action=AccessLog.Action.SEARCH).exists()

    def test_procedure_picker_still_points_to_the_procedure_form(self, panel_client, patient_a):
        html = panel_client.get(reverse('clinical:procedure-new')).content.decode()
        assert reverse('patients:procedure-create', args=[patient_a.pk]) in html
        assert start_url(patient_a) not in html

    def test_form_offers_the_open_episode(self, panel_client, patient_a, episode_a):
        response = panel_client.get(start_url(patient_a))
        assert response.status_code == 200
        assert response.context['form'].fields['episode'].initial == episode_a.pk

    def test_creates_the_visit_in_the_chosen_episode(
        self, panel_client, patient_a, episode_a, professional_a
    ):
        response = panel_client.post(
            start_url(patient_a), start_data(professional_a, episode=episode_a.pk)
        )
        visit = Visit.objects.get()
        assert visit.episode_id == episode_a.pk
        assert visit.professional_id == professional_a.pk
        assert response.status_code == 302 and response.url == visit_url(visit)

    def test_opens_a_new_episode_with_its_reason(self, panel_client, patient_a, professional_a):
        panel_client.post(
            start_url(patient_a), start_data(professional_a, episode='', episode_reason='Uña encarnada')
        )
        episode = Episode.objects.get()
        assert episode.reason == 'Uña encarnada'
        assert Visit.objects.get().episode_id == episode.pk

    def test_without_episode_or_reason_nothing_is_saved(self, panel_client, patient_a, professional_a):
        response = panel_client.post(start_url(patient_a), start_data(professional_a, episode=''))
        assert response.status_code == 200
        assert 'episode_reason' in response.context['form'].errors
        assert not Episode.objects.exists() and not Visit.objects.exists()

    def test_future_date_is_refused_and_leaves_no_episode(self, panel_client, patient_a, professional_a):
        future = (timezone.localtime() + timedelta(days=2)).strftime('%Y-%m-%dT%H:%M')
        response = panel_client.post(
            start_url(patient_a),
            start_data(professional_a, episode='', episode_reason='X', occurred_at=future),
        )
        assert response.status_code == 200
        assert not Episode.objects.exists() and not Visit.objects.exists()

    def test_then_note_goes_to_the_note(self, panel_client, patient_a, episode_a, professional_a):
        response = panel_client.post(
            start_url(patient_a), start_data(professional_a, episode=episode_a.pk, then='note')
        )
        visit = Visit.objects.get()
        assert response.url == reverse('patients:note-create', args=[patient_a.pk, visit.pk])

    def test_a_closed_episode_is_not_accepted(self, panel_client, patient_a, episode_a, professional_a):
        episode_a.close()
        response = panel_client.post(
            start_url(patient_a), start_data(professional_a, episode=episode_a.pk)
        )
        assert response.status_code == 200
        assert not Visit.objects.exists()

    def test_other_clinics_patient_is_a_404(self, panel_client, patient_b):
        assert panel_client.get(start_url(patient_b)).status_code == 404

    def test_other_patients_episode_is_refused(
        self, panel_client, patient_a, visit_b, professional_a
    ):
        response = panel_client.post(
            start_url(patient_a), start_data(professional_a, episode=visit_b.episode_id)
        )
        assert response.status_code == 200
        assert 'episode' in response.context['form'].errors
        assert Visit.objects.count() == 1  # solo la de la otra clínica

    def test_requires_login(self, client, patient_a):
        assert client.get(NEW_URL).status_code == 302
        assert client.get(start_url(patient_a)).status_code == 302
