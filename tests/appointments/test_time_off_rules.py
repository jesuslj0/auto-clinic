"""Ausencias: no se registran periodos ya pasados, se avisa de las citas que ya había dentro
y el agente no ofrece esos huecos.

Una ausencia (`ProfessionalTimeOff`) dice que falta UNA persona. Lo que se vigila aquí:

  - un periodo que ya ha acabado se rechaza, pero una baja que empezó ayer y sigue, no; y una
    ausencia antigua que ya estaba en la lista no impide guardar el resto del horario;
  - crear una ausencia NO toca las citas que hubiera dentro: se avisa (en la fila, mientras las
    haya, y al guardar con un aviso que no se va solo) para que la clínica decida;
  - ni el agente (huecos y reservas online) ni el panel dan cita dentro de una ausencia.
"""
import datetime
from datetime import time, timedelta
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

import pytest
from django.contrib.messages import get_messages
from django.utils import timezone

from appointments.filters import list_url_between
from appointments.models import (
    Appointment,
    ClinicClosure,
    ProfessionalSchedule,
    ProfessionalTimeOff,
)
from appointments.services import (
    NoProfessionalAvailable,
    appointments_inside_time_off,
    create_appointment,
    get_clinic_available_slots,
    get_professional_availability,
    time_off_warning,
)

SCHEDULE_URL = '/cuenta/horario/'
Reason = ProfessionalTimeOff.Reason


# ---------------------------------------------------------------------------
# Utilidades
# ---------------------------------------------------------------------------

@pytest.fixture
def madrid(clinic_a):
    return ZoneInfo(clinic_a.timezone)


@pytest.fixture
def lunes():
    """El próximo lunes (siempre futuro)."""
    hoy = timezone.localdate()
    return hoy + timedelta(days=(0 - hoy.weekday()) % 7 or 7)


@pytest.fixture
def mine(staff_user, service_a):
    """El profesional de `staff_user`, con los lunes de 9:00 a 18:00 y el servicio de prueba."""
    professional = staff_user.professional_profile
    professional.slot_granularity_minutes = 30
    professional.save(update_fields=['slot_granularity_minutes'])
    professional.services.add(service_a)
    ProfessionalSchedule.objects.create(
        professional=professional, day_of_week=0, start_time=time(9), end_time=time(18),
    )
    return professional


def _at(day, hour, minute, tz):
    return datetime.datetime.combine(day, time(hour, minute), tzinfo=tz)


def _local(moment, tz):
    """Un instante como lo teclea quien rellena el formulario (`datetime-local`, hora de la clínica)."""
    return moment.astimezone(tz).strftime('%Y-%m-%dT%H:%M')


def _management(**overrides):
    data = {
        'schedules-TOTAL_FORMS': '0', 'schedules-INITIAL_FORMS': '0',
        'schedules-MIN_NUM_FORMS': '0', 'schedules-MAX_NUM_FORMS': '1000',
        'timeoff-TOTAL_FORMS': '0', 'timeoff-INITIAL_FORMS': '0',
        'timeoff-MIN_NUM_FORMS': '0', 'timeoff-MAX_NUM_FORMS': '1000',
        'extra-TOTAL_FORMS': '0', 'extra-INITIAL_FORMS': '0',
        'extra-MIN_NUM_FORMS': '0', 'extra-MAX_NUM_FORMS': '1000',
    }
    data.update(overrides)
    return data


def _new_absence(starts, ends, tz, reason=Reason.MEETING):
    return {
        'timeoff-TOTAL_FORMS': '1',
        'timeoff-0-starts_at': _local(starts, tz), 'timeoff-0-ends_at': _local(ends, tz),
        'timeoff-0-reason': reason, 'timeoff-0-note': '',
    }


def _booked(clinic, patient, service, professional, start, minutes=30, status=Appointment.Status.CONFIRMED):
    return Appointment.objects.create(
        clinic=clinic, patient=patient, service=service, professional=professional,
        scheduled_at=start, end_at=start + timedelta(minutes=minutes), status=status,
    )


# ---------------------------------------------------------------------------
# Periodos ya pasados
# ---------------------------------------------------------------------------

@pytest.mark.django_db
class TestPastPeriods:
    def test_a_period_that_has_already_ended_is_rejected(self, client, staff_user, madrid):
        ahora = timezone.now()
        client.force_login(staff_user)

        response = client.post(SCHEDULE_URL, _management(**_new_absence(
            ahora - timedelta(days=3), ahora - timedelta(days=2), madrid,
        )))

        assert response.status_code == 200
        assert 'Ese periodo ya ha pasado.' in response.content.decode()
        assert not ProfessionalTimeOff.objects.exists()

    def test_a_leave_that_started_yesterday_and_goes_on_is_fine(
        self, client, staff_user, mine, madrid,
    ):
        """Una baja se registra cuando ya ha empezado: lo que cuenta es que no haya acabado."""
        ahora = timezone.now()
        client.force_login(staff_user)

        response = client.post(SCHEDULE_URL, _management(**_new_absence(
            ahora - timedelta(days=1), ahora + timedelta(days=6), madrid, Reason.SICK_LEAVE,
        )))

        assert response.status_code == 302
        assert ProfessionalTimeOff.objects.get(professional=mine).reason == Reason.SICK_LEAVE

    def test_an_old_absence_already_in_the_list_does_not_block_saving_the_rest(
        self, client, staff_user, mine, madrid,
    ):
        """Si no, con una ausencia de hace meses en la lista no se podría guardar nada."""
        vieja = ProfessionalTimeOff.objects.create(
            professional=mine, starts_at=_at(datetime.date(2026, 7, 1), 9, 0, madrid),
            ends_at=_at(datetime.date(2026, 7, 15), 20, 0, madrid), reason=Reason.VACATION,
        )
        client.force_login(staff_user)

        response = client.post(SCHEDULE_URL, _management(**{
            'timeoff-TOTAL_FORMS': '1', 'timeoff-INITIAL_FORMS': '1',
            'timeoff-0-id': str(vieja.pk), 'timeoff-0-professional': str(mine.pk),
            'timeoff-0-starts_at': '2026-07-01T09:00', 'timeoff-0-ends_at': '2026-07-15T20:00',
            'timeoff-0-reason': 'vacation', 'timeoff-0-note': '',
            'schedules-TOTAL_FORMS': '1',
            'schedules-0-day_of_week': '2', 'schedules-0-start_time': '09:00',
            'schedules-0-end_time': '14:00', 'schedules-0-is_active': 'on',
        }))

        assert response.status_code == 302
        assert ProfessionalTimeOff.objects.filter(pk=vieja.pk).exists()
        assert ProfessionalSchedule.objects.filter(professional=mine, day_of_week=2).exists()

    def test_moving_an_old_absence_to_another_past_date_is_rejected(
        self, client, staff_user, mine, madrid,
    ):
        vieja = ProfessionalTimeOff.objects.create(
            professional=mine, starts_at=_at(datetime.date(2026, 7, 1), 9, 0, madrid),
            ends_at=_at(datetime.date(2026, 7, 15), 20, 0, madrid), reason=Reason.VACATION,
        )
        client.force_login(staff_user)

        response = client.post(SCHEDULE_URL, _management(**{
            'timeoff-TOTAL_FORMS': '1', 'timeoff-INITIAL_FORMS': '1',
            'timeoff-0-id': str(vieja.pk), 'timeoff-0-professional': str(mine.pk),
            'timeoff-0-starts_at': '2026-07-01T09:00', 'timeoff-0-ends_at': '2026-07-20T20:00',
            'timeoff-0-reason': 'vacation', 'timeoff-0-note': '',
        }))

        vieja.refresh_from_db()
        assert response.status_code == 200
        assert 'Ese periodo ya ha pasado.' in response.content.decode()
        assert vieja.ends_at == _at(datetime.date(2026, 7, 15), 20, 0, madrid)


# ---------------------------------------------------------------------------
# Citas que ya había dentro: se avisa, no se tocan
# ---------------------------------------------------------------------------

@pytest.mark.django_db
class TestBookedInsideAbsence:
    def test_the_row_warns_and_the_appointment_is_left_alone(
        self, client, staff_user, mine, clinic_a, patient_a, service_a, lunes, madrid,
    ):
        cita = _booked(clinic_a, patient_a, service_a, mine, _at(lunes, 11, 0, madrid))
        client.force_login(staff_user)

        client.post(SCHEDULE_URL, _management(**_new_absence(
            _at(lunes, 10, 0, madrid), _at(lunes, 12, 0, madrid), madrid,
        )))
        html = client.get(SCHEDULE_URL).content.decode()
        cita.refresh_from_db()

        assert 'Ya hay 1 cita reservada en este tramo.' in html
        # El aviso lleva a esas citas: los días de la ausencia y solo las de esta persona.
        assert f'desde={lunes.isoformat()}' in html and f'hasta={lunes.isoformat()}' in html
        assert f'profesional={mine.pk}' in html
        # Y la cita sigue en pie: crear una ausencia no la cancela ni la mueve.
        assert cita.status == Appointment.Status.CONFIRMED
        assert cita.scheduled_at == _at(lunes, 11, 0, madrid)

    def test_saving_leaves_a_warning_that_does_not_go_away_on_its_own(
        self, client, staff_user, mine, clinic_a, patient_a, service_a, lunes, madrid,
    ):
        _booked(clinic_a, patient_a, service_a, mine, _at(lunes, 11, 0, madrid))
        client.force_login(staff_user)

        response = client.post(SCHEDULE_URL, _management(**_new_absence(
            _at(lunes, 10, 0, madrid), _at(lunes, 12, 0, madrid), madrid,
        )))
        levels = {m.level_tag: m.message for m in get_messages(response.wsgi_request)}

        assert response.status_code == 302
        assert 'success' in levels and 'warning' in levels
        assert '1 cita dentro de una ausencia' in levels['warning']
        assert 'No se ha cancelado ni movido' in levels['warning']

    def test_a_warning_message_is_rendered_sticky(
        self, client, staff_user, mine, clinic_a, patient_a, service_a, lunes, madrid,
    ):
        _booked(clinic_a, patient_a, service_a, mine, _at(lunes, 11, 0, madrid))
        client.force_login(staff_user)

        response = client.post(
            SCHEDULE_URL,
            _management(**_new_absence(_at(lunes, 10, 0, madrid), _at(lunes, 12, 0, madrid), madrid)),
            follow=True,
        )
        html = response.content.decode()

        assert 'sticky: true' in html                  # el aviso no se va solo
        assert 'sticky: false' in html                 # el «Horario actualizado» sí
        assert "toast.type === 'warning'" in html      # y tiene su estilo ámbar

    def test_no_appointments_inside_means_no_warning(
        self, client, staff_user, mine, clinic_a, patient_a, service_a, lunes, madrid,
    ):
        _booked(clinic_a, patient_a, service_a, mine, _at(lunes, 15, 0, madrid))   # fuera del tramo
        client.force_login(staff_user)

        response = client.post(SCHEDULE_URL, _management(**_new_absence(
            _at(lunes, 10, 0, madrid), _at(lunes, 12, 0, madrid), madrid,
        )))
        levels = {m.level_tag for m in get_messages(response.wsgi_request)}

        assert levels == {'success'}
        assert 'Ya hay' not in client.get(SCHEDULE_URL).content.decode()

    def test_cancelled_and_colleagues_appointments_do_not_count(
        self, mine, clinic_a, patient_a, service_a, admin_user, lunes, madrid,
    ):
        ProfessionalTimeOff.objects.create(
            professional=mine, starts_at=_at(lunes, 10, 0, madrid), ends_at=_at(lunes, 12, 0, madrid),
            reason=Reason.MEETING,
        )
        _booked(clinic_a, patient_a, service_a, mine, _at(lunes, 10, 30, madrid),
                status=Appointment.Status.CANCELLED)
        _booked(clinic_a, patient_a, service_a, admin_user.professional_profile, _at(lunes, 11, 0, madrid))

        assert appointments_inside_time_off(mine) == 0

        _booked(clinic_a, patient_a, service_a, mine, _at(lunes, 11, 0, madrid))
        assert appointments_inside_time_off(mine) == 1

    def test_an_appointment_in_two_overlapping_absences_counts_once(
        self, mine, clinic_a, patient_a, service_a, lunes, madrid,
    ):
        for desde, hasta in ((10, 12), (11, 13)):
            ProfessionalTimeOff.objects.create(
                professional=mine, starts_at=_at(lunes, desde, 0, madrid), ends_at=_at(lunes, hasta, 0, madrid),
                reason=Reason.MEETING,
            )
        _booked(clinic_a, patient_a, service_a, mine, _at(lunes, 11, 30, madrid))

        assert appointments_inside_time_off(mine) == 1

    def test_an_absence_that_is_over_no_longer_warns(self, mine, clinic_a, patient_a, service_a, madrid):
        ayer = timezone.localdate() - timedelta(days=1)
        ProfessionalTimeOff.objects.create(
            professional=mine, starts_at=_at(ayer, 10, 0, madrid), ends_at=_at(ayer, 12, 0, madrid),
            reason=Reason.MEETING,
        )
        _booked(clinic_a, patient_a, service_a, mine, _at(ayer, 11, 0, madrid), status=Appointment.Status.COMPLETED)

        assert appointments_inside_time_off(mine) == 0

    def test_the_closures_page_also_links_to_the_affected_days(
        self, client, admin_user, clinic_a, patient_a, service_a, mine, lunes, madrid,
    ):
        ClinicClosure.objects.create(
            clinic=clinic_a, starts_at=_at(lunes, 0, 0, madrid), ends_at=_at(lunes + timedelta(days=1), 0, 0, madrid),
            reason=ClinicClosure.Reason.HOLIDAY,
        )
        _booked(clinic_a, patient_a, service_a, mine, _at(lunes, 11, 0, madrid))
        client.force_login(admin_user)

        html = client.get('/citas/cierres/').content.decode()

        assert 'Ya hay 1 cita reservada en este tramo.' in html
        assert f'desde={lunes.isoformat()}' in html and f'hasta={lunes.isoformat()}' in html


class TestWarningText:
    def test_singular_and_plural(self):
        assert time_off_warning(1).startswith('Ojo: ya hay 1 cita dentro de una ausencia.')
        assert 'No se ha cancelado ni movido: revísala' in time_off_warning(1)
        assert time_off_warning(3).startswith('Ojo: ya hay 3 citas dentro de una ausencia.')
        assert 'No se han cancelado ni movido: revísalas' in time_off_warning(3)


class TestListUrlBetween:
    TZ = ZoneInfo('Europe/Madrid')

    def _query(self, url):
        return {k: v[0] for k, v in parse_qs(urlparse(url).query, keep_blank_values=True).items()}

    def test_a_whole_day_closure_ends_at_midnight_but_covers_one_day(self):
        day = datetime.date(2030, 1, 7)

        query = self._query(list_url_between(_at(day, 0, 0, self.TZ), _at(day + timedelta(days=1), 0, 0, self.TZ)))

        assert (query['desde'], query['hasta']) == ('2030-01-07', '2030-01-07')

    def test_several_days_end_on_the_last_one_covered(self):
        day = datetime.date(2030, 1, 7)

        query = self._query(list_url_between(_at(day, 0, 0, self.TZ), _at(day + timedelta(days=3), 0, 0, self.TZ)))

        assert (query['desde'], query['hasta']) == ('2030-01-07', '2030-01-09')

    def test_hours_within_a_day(self):
        day = datetime.date(2030, 1, 7)

        query = self._query(list_url_between(_at(day, 14, 0, self.TZ), _at(day, 15, 0, self.TZ)))

        assert (query['desde'], query['hasta']) == ('2030-01-07', '2030-01-07')

    def test_the_professional_is_everybody_unless_given(self):
        day = datetime.date(2030, 1, 7)
        span = (_at(day, 14, 0, self.TZ), _at(day, 15, 0, self.TZ))

        # Vacío es «todos» (ausente sería «lo mío»): un cierre afecta a toda la clínica.
        assert self._query(list_url_between(*span))['profesional'] == ''
        assert self._query(list_url_between(*span, professional_id=7))['profesional'] == '7'


# ---------------------------------------------------------------------------
# El agente no ofrece (ni reserva) dentro de una ausencia
# ---------------------------------------------------------------------------

@pytest.fixture
def lo_de_la_ausencia(clinic_a, mine, lunes, madrid):
    """Ausencia de 12:00 a 13:00 el próximo lunes."""
    return ProfessionalTimeOff.objects.create(
        professional=mine, starts_at=_at(lunes, 12, 0, madrid), ends_at=_at(lunes, 13, 0, madrid),
        reason=Reason.MEETING,
    )


@pytest.mark.django_db
class TestAgentRespectsAbsence:
    def _times(self, slots, tz):
        return [slot.astimezone(tz).strftime('%H:%M') for slot in slots]

    def test_the_professional_slots_skip_the_absence(self, mine, lunes, madrid, lo_de_la_ausencia):
        availability = get_professional_availability(mine, lunes, duration_minutes=60)
        horas = self._times(availability.slots, madrid)

        assert availability.works_this_day is True
        # Con una hora de duración, 11:30, 12:00 y 12:30 pisarían la ausencia.
        assert not {'11:30', '12:00', '12:30'} & set(horas)
        assert {'11:00', '13:00'} <= set(horas)

    def test_the_clinic_slots_skip_it_too_when_nobody_else_covers(
        self, clinic_a, mine, lunes, madrid, lo_de_la_ausencia,
    ):
        horas = self._times(
            get_clinic_available_slots(clinic_a, lunes, duration_minutes=60, start_hour=8, end_hour=18),
            madrid,
        )

        assert '12:00' not in horas
        assert {'11:00', '13:00'} <= set(horas)

    def test_the_agent_cannot_book_inside_it(
        self, clinic_a, patient_a, service_a, mine, lunes, madrid, lo_de_la_ausencia,
    ):
        with pytest.raises(NoProfessionalAvailable):
            create_appointment(
                clinic=clinic_a, patient=patient_a, service=service_a, scheduled_at=_at(lunes, 12, 0, madrid),
                professional=None, require_online_booking=True, source=Appointment.Source.AGENT,
            )
        assert not Appointment.objects.exists()
