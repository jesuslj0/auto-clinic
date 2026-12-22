"""Bloques del panel de control que viven en `core.dashboard`.

Las funciones reciben `today`/`now` por parámetro, así que las pruebas fijan el
reloj y no dependen de la hora a la que se ejecuten.
"""
from datetime import datetime, time, timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from agent.models import ConversationSession
from appointments.models import Appointment, ProfessionalSchedule
from core import dashboard

Status = Appointment.Status


@pytest.fixture
def today():
    return timezone.localdate()


@pytest.fixture
def noon(today):
    return timezone.make_aware(datetime.combine(today, time(12, 0)))


def _appt(clinic, patient, service, professional, start, minutes=30, status=Status.CONFIRMED, **extra):
    return Appointment.objects.create(
        clinic=clinic, patient=patient, service=service, professional=professional,
        scheduled_at=start, end_at=start + timedelta(minutes=minutes), status=status, **extra,
    )


@pytest.fixture
def base_qs():
    return Appointment.objects.all()


@pytest.mark.django_db
class TestAgenda:
    def test_marca_en_curso_siguiente_y_acciones(
        self, admin_user, clinic_a, patient_a, service_a, professional_a, noon, today, base_qs
    ):
        past = _appt(clinic_a, patient_a, service_a, professional_a, noon - timedelta(hours=3), status=Status.COMPLETED)
        current = _appt(clinic_a, patient_a, service_a, professional_a, noon - timedelta(minutes=10))
        nxt = _appt(clinic_a, patient_a, service_a, professional_a, noon + timedelta(minutes=45), status=Status.PENDING)
        later = _appt(clinic_a, patient_a, service_a, professional_a, noon + timedelta(hours=3))

        rows = {a.pk: a for a in dashboard.today_agenda(admin_user, base_qs, today, noon, None)}

        assert rows[past.pk].is_past
        assert rows[current.pk].is_current and not rows[current.pk].is_next
        assert rows[nxt.pk].is_next and rows[nxt.pk].minutes_until == 45
        assert not rows[later.pk].is_next
        # Lo pendiente se confirma; lo confirmado que ya empezó se completa.
        assert rows[nxt.pk].quick_action[0] == 'confirm'
        assert rows[current.pk].quick_action[0] == 'complete'
        assert rows[later.pk].quick_action is None

    def test_primera_visita(
        self, admin_user, clinic_a, patient_a, service_a, professional_a, noon, today, base_qs
    ):
        appt = _appt(clinic_a, patient_a, service_a, professional_a, noon)

        row = dashboard.today_agenda(admin_user, base_qs, today, noon, None)[0]
        assert row.is_first_visit

        _appt(clinic_a, patient_a, service_a, professional_a, noon - timedelta(days=30), status=Status.COMPLETED)
        row = next(a for a in dashboard.today_agenda(admin_user, base_qs, today, noon, None) if a.pk == appt.pk)
        assert not row.is_first_visit


@pytest.mark.django_db
class TestAlertas:
    def test_chat_sin_leer_genera_alerta_y_otra_clinica_no_la_ve(
        self, admin_user, admin_user_b, clinic_a, today, noon, base_qs
    ):
        ConversationSession.objects.create(
            phone='600000001', clinic=clinic_a, unread_count=2, agent_paused=True,
            last_message_at=noon - timedelta(hours=21),
        )
        ConversationSession.objects.create(
            phone='600000002', clinic=clinic_a, unread_count=3, is_test=True, last_message_at=noon,
        )

        keys = {a['key']: a for a in dashboard.dashboard_alerts(admin_user, base_qs, {}, today, noon)}
        assert keys['chats']['count'] == 1  # la de pruebas no cuenta
        assert 'window' in keys and 'human' in keys

        assert dashboard.dashboard_alerts(admin_user_b, base_qs.none(), {}, today, noon) == []

    def test_sin_nada_que_hacer_no_hay_alertas(self, admin_user, today, noon, base_qs):
        assert dashboard.dashboard_alerts(admin_user, base_qs, {}, today, noon) == []

    def test_sin_facturar_lleva_a_los_procedimientos_pendientes(
        self, client, admin_user, today, noon, base_qs, procedure_a,
    ):
        """El aviso cuenta procedimientos: lleva a ellos, de cualquier fecha, no a las facturas."""
        revenue = {'unbilled_count': 1, 'unbilled_amount': procedure_a.frozen_price}
        keys = {a['key']: a for a in dashboard.dashboard_alerts(admin_user, base_qs, revenue, today, noon)}
        url = keys['unbilled']['url']
        assert url == reverse('clinical:procedure-list') + '?cobro=pendiente&desde=&hasta='

        client.force_login(admin_user)
        listed = client.get(url).content.decode()
        assert reverse('clinical:procedure-detail', args=[procedure_a.pk]) in listed


@pytest.mark.django_db
class TestCitasPorEstado:
    def test_reparte_por_estado_y_periodo(
        self, clinic_a, patient_a, service_a, professional_a, noon, today, base_qs
    ):
        _appt(clinic_a, patient_a, service_a, professional_a, noon, status=Status.PENDING)
        _appt(clinic_a, patient_a, service_a, professional_a, noon + timedelta(hours=1), status=Status.CANCELLED)
        # Fuera de «hoy», dentro de «mes» salvo que caiga en otro mes.
        _appt(clinic_a, patient_a, service_a, professional_a, noon + timedelta(days=40), status=Status.PENDING)

        card = dashboard.appointments_by_status(base_qs, 'hoy', today)
        counts = {s['status']: s['count'] for s in card['segments']}
        assert card['total'] == 2 and counts['pending'] == 1 and counts['cancelled'] == 1
        assert sum(s['pct'] for s in card['segments']) in (99, 100, 101)

        assert dashboard.appointments_by_status(base_qs, 'inventado', today)['period'] == 'hoy'

    def test_htmx_devuelve_solo_la_tarjeta(self, client, admin_user):
        client.force_login(admin_user)
        url = reverse('core:dashboard')

        fragment = client.get(url, {'bloque': 'citas', 'periodo': 'semana'}, HTTP_HX_REQUEST='true').content.decode()
        full = client.get(url, {'periodo': 'semana'}).content.decode()

        assert 'id="citas-estado"' in fragment and '<html' not in fragment
        assert 'id="citas-estado"' in full and '<html' in full


@pytest.mark.django_db
class TestOcupacion:
    def test_minutos_reservados_sobre_horario(
        self, clinic_a, patient_a, service_a, professional_a, today, base_qs
    ):
        monday = today - timedelta(days=today.weekday())
        ProfessionalSchedule.objects.filter(professional=professional_a).delete()
        ProfessionalSchedule.objects.create(
            professional=professional_a, day_of_week=0, start_time=time(9), end_time=time(13),
        )
        start = timezone.make_aware(datetime.combine(monday, time(9)))
        _appt(clinic_a, patient_a, service_a, professional_a, start, minutes=60)

        data = dashboard.week_occupancy([professional_a], base_qs, today)

        assert data['offered_h'] == 4.0 and data['booked_h'] == 1.0 and data['pct'] == 25

    def test_sin_horarios_no_hay_porcentaje(self, professional_a, today, base_qs):
        ProfessionalSchedule.objects.filter(professional=professional_a).delete()
        assert dashboard.week_occupancy([professional_a], base_qs, today)['pct'] is None


@pytest.mark.django_db
class TestRecontacto:
    def test_ultima_visita_antigua_y_sin_cita_futura(
        self, admin_user, clinic_a, patient_a, service_a, professional_a, noon
    ):
        old = _appt(clinic_a, patient_a, service_a, professional_a, noon - timedelta(days=300), status=Status.COMPLETED)
        assert dashboard.patients_to_recontact(admin_user, noon)['patients'] == [patient_a]

        _appt(clinic_a, patient_a, service_a, professional_a, noon + timedelta(days=5))
        assert dashboard.patients_to_recontact(admin_user, noon)['total'] == 0
        assert old.pk  # la visita antigua sigue existiendo


@pytest.mark.django_db
class TestPanelCompleto:
    def test_renderiza_con_datos(
        self, client, admin_user, clinic_a, patient_a, service_a, professional_a, noon
    ):
        _appt(clinic_a, patient_a, service_a, professional_a, timezone.now(), status=Status.PENDING)
        ConversationSession.objects.create(
            phone='600000003', clinic=clinic_a, patient=patient_a, unread_count=1, last_message_at=timezone.now(),
        )
        client.force_login(admin_user)

        response = client.get(reverse('core:dashboard'))

        html = response.content.decode()
        assert response.status_code == 200
        assert 'Requiere atención' in html and 'Agenda de hoy' in html
        assert 'Próximos 7 días' in html and 'Ocupación de la semana' in html


class TestAgendaPorHoras:
    """`agenda_by_hour()`: la mini agenda horizontal del panel. Pura, sin base de datos."""

    @staticmethod
    def _item(hour, minute=0, *, current=False, nxt=False):
        from datetime import datetime
        from types import SimpleNamespace

        at = timezone.make_aware(datetime(2026, 12, 3, hour, minute))
        return SimpleNamespace(scheduled_at=at, is_current=current, is_next=nxt)

    def _now(self, hour):
        from datetime import datetime

        return timezone.make_aware(datetime(2026, 12, 3, hour, 5))

    def test_sin_citas_no_hay_columnas(self):
        assert dashboard.agenda_by_hour([], self._now(10)) == []

    def test_una_columna_por_hora_incluidas_las_vacias(self):
        items = [self._item(9), self._item(9, 30), self._item(12, 15)]
        columns = dashboard.agenda_by_hour(items, self._now(8))
        assert [c['label'] for c in columns] == ['09:00', '10:00', '11:00', '12:00']
        assert [len(c['items']) for c in columns] == [2, 0, 0, 1]

    def test_el_scroll_va_a_la_cita_en_curso_antes_que_a_la_siguiente(self):
        items = [self._item(9, current=True), self._item(11, nxt=True)]
        columns = dashboard.agenda_by_hour(items, self._now(11))
        assert [c['label'] for c in columns if c['scroll_target']] == ['09:00']
        assert [c['label'] for c in columns if c['is_now']] == ['11:00']

    def test_sin_cita_en_curso_el_scroll_va_a_la_siguiente(self):
        items = [self._item(9), self._item(12, nxt=True)]
        columns = dashboard.agenda_by_hour(items, self._now(10))
        assert [c['label'] for c in columns if c['scroll_target']] == ['12:00']


@pytest.mark.django_db
class TestAgendaPorDefecto:
    """La agenda de hoy enseña por defecto las citas de quien mira."""

    def test_por_defecto_las_mias_y_todos_es_explicito(
        self, client, admin_user, staff_user, clinic_a, patient_a, service_a, professional_a
    ):
        other = staff_user.professional_profile
        mine = _appt(clinic_a, patient_a, service_a, professional_a, timezone.now())
        theirs = _appt(clinic_a, patient_a, service_a, other, timezone.now())
        client.force_login(admin_user)

        default = client.get(reverse('core:dashboard'))
        assert default.context['agenda_professional'] == professional_a.pk
        assert default.context['agenda_is_mine']
        assert {a.pk for a in default.context['agenda']} == {mine.pk}

        everyone = client.get(reverse('core:dashboard'), {'profesional': 'todos'})
        assert everyone.context['agenda_professional'] is None
        assert {a.pk for a in everyone.context['agenda']} == {mine.pk, theirs.pk}

        other_one = client.get(reverse('core:dashboard'), {'profesional': other.pk})
        assert {a.pk for a in other_one.context['agenda']} == {theirs.pk}
        assert not other_one.context['agenda_is_mine']


@pytest.mark.django_db
class TestSelectorDeProfesional:
    def test_con_un_solo_profesional_activo_no_hay_selector(
        self, client, admin_user, staff_user, professional_a
    ):
        other = staff_user.professional_profile
        client.force_login(admin_user)
        assert 'id="agenda-profesional"' in client.get(reverse('core:dashboard')).content.decode()

        other.is_active = False
        other.save()
        html = client.get(reverse('core:dashboard')).content.decode()
        assert 'id="agenda-profesional"' not in html


class TestHuecosLibresDeLaAgenda:
    """`mark_free_slots()`: dónde ofrecer «Nueva cita» en la agenda de hoy. Pura."""

    @staticmethod
    def _at(hour, minute=0):
        from datetime import datetime

        return timezone.make_aware(datetime(2026, 12, 3, hour, minute))

    def _appt(self, start, end, status='confirmed'):
        from types import SimpleNamespace

        return SimpleNamespace(
            scheduled_at=start, status=status, get_end_datetime=lambda: end, is_current=False, is_next=False
        )

    def _columns(self, items, now):
        return dashboard.mark_free_slots(dashboard.agenda_by_hour(items, now), items, now)

    def test_hora_vacia_ofrece_su_inicio_y_la_pasada_nada(self):
        items = [self._appt(self._at(9), self._at(9, 30)), self._appt(self._at(12), self._at(12, 30))]
        cols = {c['label']: c for c in self._columns(items, self._at(10, 37))}
        assert cols['09:00']['free_time'] == ''          # ya pasó
        assert cols['11:00']['free_time'] == '11:00'

    def test_hora_en_curso_ofrece_el_siguiente_multiplo_de_cinco(self):
        items = [self._appt(self._at(9), self._at(9, 30)), self._appt(self._at(12), self._at(12, 30))]
        cols = {c['label']: c for c in self._columns(items, self._at(10, 37))}
        assert cols['10:00']['free_time'] == '10:40'

    def test_hora_con_cita_ofrece_el_hueco_tras_ella(self):
        items = [self._appt(self._at(9), self._at(9, 30)), self._appt(self._at(12), self._at(12, 30))]
        cols = {c['label']: c for c in self._columns(items, self._at(8))}
        assert cols['09:00']['free_time'] == '09:30'
        assert cols['12:00']['free_time'] == '12:30'

    def test_hora_llena_o_con_hueco_menor_de_quince_minutos_no_ofrece_nada(self):
        items = [self._appt(self._at(9), self._at(9, 50)), self._appt(self._at(12), self._at(12, 30))]
        cols = {c['label']: c for c in self._columns(items, self._at(8))}
        assert cols['09:00']['free_time'] == ''

    def test_cita_larga_cubre_las_horas_siguientes(self):
        items = [self._appt(self._at(9), self._at(11, 30)), self._appt(self._at(13), self._at(13, 30))]
        cols = {c['label']: c for c in self._columns(items, self._at(8))}
        assert cols['10:00']['free_time'] == '' and cols['10:00']['is_covered']
        assert cols['11:00']['free_time'] == '11:30'

    def test_una_cita_cancelada_no_ocupa(self):
        items = [self._appt(self._at(9), self._at(10), status='cancelled'), self._appt(self._at(12), self._at(12, 30))]
        cols = {c['label']: c for c in self._columns(items, self._at(8))}
        assert cols['09:00']['free_time'] == '09:00'
