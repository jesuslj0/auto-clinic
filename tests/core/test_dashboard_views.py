from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from appointments.models import Appointment


@pytest.mark.django_db
class TestDashboardAppointmentActions:
    def test_dashboard_confirm_action_updates_status(self, client, admin_user, appointment_a):
        client.force_login(admin_user)
        response = client.post(
            reverse('core:dashboard-appointment-action', args=[appointment_a.pk]),
            {'action': 'confirm'},
        )

        assert response.status_code == 302
        appointment_a.refresh_from_db()
        assert appointment_a.status == Appointment.Status.CONFIRMED

    def test_dashboard_reject_action_updates_status(self, client, admin_user, appointment_a):
        client.force_login(admin_user)
        response = client.post(
            reverse('core:dashboard-appointment-action', args=[appointment_a.pk]),
            {'action': 'reject'},
        )

        assert response.status_code == 302
        appointment_a.refresh_from_db()
        assert appointment_a.status == Appointment.Status.CANCELLED

    def test_the_detail_offers_the_notes_textarea(self, client, admin_user, appointment_a):
        """La edición en línea vive en la plantilla: si se rompe, aquí se ve."""
        appointment_a.notes = 'Alergia al latex.'
        appointment_a.save(update_fields=['notes'])
        client.force_login(admin_user)

        html = client.get(
            reverse('core:dashboard-manage-appointment', args=[appointment_a.pk])
        ).content.decode()

        assert 'name="notes"' in html
        assert 'value="save_notes"' in html
        # El texto actual va dentro del textarea, listo para editar.
        assert 'Alergia al latex.' in html

    def test_notes_can_be_saved_from_the_detail(self, client, admin_user, appointment_a):
        client.force_login(admin_user)
        response = client.post(
            reverse('core:dashboard-appointment-action', args=[appointment_a.pk]),
            {'action': 'save_notes', 'notes': '  Viene acompañada de su hija.  '},
        )

        assert response.status_code == 302
        # Vuelve al detalle, que es de donde se edita, no al panel.
        assert response.url == reverse(
            'core:dashboard-manage-appointment', args=[appointment_a.pk]
        )
        appointment_a.refresh_from_db()
        assert appointment_a.notes == 'Viene acompañada de su hija.'

    def test_saving_notes_does_not_touch_the_status(self, client, admin_user, appointment_a):
        """Anotar no es una transición: no cambia el estado ni entra al historial."""
        client.force_login(admin_user)
        estado_previo = appointment_a.status

        client.post(
            reverse('core:dashboard-appointment-action', args=[appointment_a.pk]),
            {'action': 'save_notes', 'notes': 'Llamar antes de la visita.'},
        )

        appointment_a.refresh_from_db()
        assert appointment_a.status == estado_previo
        assert appointment_a.status_history.count() == 0

    def test_notes_can_be_emptied(self, client, admin_user, appointment_a):
        appointment_a.notes = 'Algo que ya no aplica.'
        appointment_a.save(update_fields=['notes'])
        client.force_login(admin_user)

        client.post(
            reverse('core:dashboard-appointment-action', args=[appointment_a.pk]),
            {'action': 'save_notes', 'notes': ''},
        )

        appointment_a.refresh_from_db()
        assert appointment_a.notes == ''

    def test_notes_of_another_clinic_are_not_writable(self, client, admin_user, appointment_b):
        client.force_login(admin_user)
        response = client.post(
            reverse('core:dashboard-appointment-action', args=[appointment_b.pk]),
            {'action': 'save_notes', 'notes': 'No deberia escribirse.'},
        )

        assert response.status_code == 302
        appointment_b.refresh_from_db()
        assert appointment_b.notes != 'No deberia escribirse.'

    def test_dashboard_actions_are_scoped_by_clinic(self, client, admin_user, appointment_b):
        client.force_login(admin_user)
        response = client.post(
            reverse('core:dashboard-appointment-action', args=[appointment_b.pk]),
            {'action': 'confirm'},
        )

        assert response.status_code == 302
        appointment_b.refresh_from_db()
        assert appointment_b.status == Appointment.Status.PENDING


@pytest.mark.django_db
class TestDashboardView:
    def test_dashboard_shows_only_clinic_appointments(self, client, admin_user, appointment_a, appointment_b):
        client.force_login(admin_user)
        response = client.get(reverse('core:dashboard'))

        assert response.status_code == 200
        schedule = response.context['today_schedule']
        assert all(appointment.clinic_id == admin_user.clinic_id for appointment in schedule)
        assert appointment_b not in schedule

    def test_dashboard_manage_button_visible_for_pending(self, client, admin_user, clinic_a, patient_a, service_a):
        client.force_login(admin_user)
        # Hora fija de HOY en local, no `now() + 1h`: el panel solo pinta la
        # agenda del día, así que con la hora relativa el test se caía cada vez
        # que se ejecutaba a última hora y la cita se iba al día siguiente.
        start = timezone.localtime().replace(hour=12, minute=0, second=0, microsecond=0)
        appt = Appointment.objects.create(
            clinic=clinic_a,
            patient=patient_a,
            service=service_a,
            scheduled_at=start,
            end_at=start + timedelta(hours=1),
            status=Appointment.Status.PENDING,
        )

        # La cita no tiene profesional y la agenda enseña por defecto las de quien
        # mira: se pide la de todo el equipo.
        response = client.get(reverse('core:dashboard'), {'profesional': 'todos'})
        content = response.content.decode()

        assert response.status_code == 200
        assert str(appt.pk) in content
        assert 'Gestionar' in content


@pytest.mark.django_db
class TestTarjetaCanceladas:
    """La cifra de la tarjeta y la lista a la que lleva tienen que coincidir.

    Son dos sitios que responden a la misma pregunta, y basta una condición de
    más en uno para que el panel se contradiga consigo mismo: pinchar un «3» y
    encontrarse cuatro filas.
    """

    @pytest.fixture
    def canceladas(self, db, clinic_a, patient_a, service_a, professional_a):
        """Una cancelada de este mes y otra del que viene."""
        from appointments.filters import month_bounds

        hoy = timezone.localtime().replace(hour=10, minute=0, second=0, microsecond=0)
        _, fin_de_mes = month_bounds(hoy.date())
        siguiente = hoy.replace(
            year=fin_de_mes.year, month=fin_de_mes.month, day=fin_de_mes.day
        ) + timedelta(days=3)

        def _crear(cuando):
            return Appointment.objects.create(
                clinic=clinic_a, patient=patient_a, service=service_a,
                professional=professional_a, scheduled_at=cuando,
                status=Appointment.Status.CANCELLED,
            )

        return {'este_mes': _crear(hoy), 'mes_que_viene': _crear(siguiente)}

    def test_la_cifra_solo_cuenta_el_mes_en_curso(self, client, admin_user, canceladas):
        """Con solo el `gte`, la del mes que viene se colaba en el recuento."""
        client.force_login(admin_user)
        response = client.get(reverse('core:dashboard'))
        assert response.context['cancelled_appointments'] == 1

    def test_el_enlace_lleva_a_esas_mismas_citas(self, client, admin_user, canceladas):
        client.force_login(admin_user)
        panel = client.get(reverse('core:dashboard'))
        listado = client.get(reverse('appointments:list'), {
            'desde': panel.context['month_start'].isoformat(),
            'hasta': panel.context['month_end'].isoformat(),
            'profesional': '',
            'status': 'cancelled',
        })
        ids = {a.pk for a in listado.context['appointments']}
        assert ids == {canceladas['este_mes'].pk}
        assert listado.context['paginator'].count == panel.context['cancelled_appointments']


class TestGreeting:
    @pytest.mark.parametrize('hour, text', [
        (3, 'Buenas noches'), (6, 'Buenos días'), (13, 'Buenos días'),
        (14, 'Buenas tardes'), (20, 'Buenas tardes'), (21, 'Buenas noches'),
    ])
    def test_greeting_by_hour(self, hour, text):
        from datetime import datetime

        from django.utils import timezone

        from core.dashboard import greeting

        now = timezone.make_aware(datetime(2026, 10, 7, hour, 30))
        assert greeting(now) == text

    @pytest.mark.django_db
    def test_topbar_shows_greeting_and_date_on_every_page(self, client, admin_user):
        """El saludo y la fecha van en la barra superior, no bajo el título del Panel."""
        from django.utils import dateformat, timezone

        from core.dashboard import greeting

        client.force_login(admin_user)
        today = dateformat.format(timezone.localdate(), 'l, j \\d\\e F')
        for url in (reverse('core:dashboard'), reverse('patients:list')):
            response = client.get(url)
            html = response.content.decode()
            assert response.context['topbar_greeting'] == greeting(timezone.now())
            assert f"{response.context['topbar_greeting']}, {admin_user.first_name}" in html
            assert today[0].upper() + today[1:] in html
        assert 'necesita tu atención' not in html
