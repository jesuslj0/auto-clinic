"""Cierres de la clínica (`ClinicClosure`): reservas, huecos, formulario, pantalla y agenda.

Un cierre dice que NADIE atiende (un festivo, unas vacaciones, una reunión de equipo);
una ausencia (`ProfessionalTimeOff`) dice que falta UNA persona. Aquí se comprueba que:

  - un cierre bloquea por igual al agente y al panel, y a un profesional con o sin nombre;
  - el motor de huecos no ofrece lo cerrado, y el endpoint de huecos de toda la clínica
    por fin resta también las ausencias (antes ofrecía horas que luego se rechazaban);
  - el formulario entiende «un día», «del … al …» y «unas horas», en hora de la clínica;
  - solo un administrador gestiona los cierres, y nunca los de otra clínica;
  - la agenda los pinta como cerrados y no deja pulsar esas casillas.
"""
import datetime
from datetime import time, timedelta
from zoneinfo import ZoneInfo

import pytest
from django.urls import reverse
from django.utils import timezone

from appointments.forms import ClinicClosureForm
from appointments.models import (
    Appointment,
    ClinicClosure,
    ProfessionalSchedule,
    ProfessionalTimeOff,
)
from appointments.services import (
    NoProfessionalAvailable,
    ProfessionalUnavailable,
    create_appointment,
    get_clinic_available_slots,
    get_professional_availability,
    live_appointments_between,
)
from appointments.views import _day_spans
from core import dashboard
from core.models import User

Reason = ClinicClosure.Reason


# ---------------------------------------------------------------------------
# Utilidades
# ---------------------------------------------------------------------------

@pytest.fixture
def madrid(clinic_a):
    return ZoneInfo(clinic_a.timezone)


@pytest.fixture
def lunes():
    """El próximo lunes (siempre futuro: ni la antelación mínima ni el pasado estorban)."""
    hoy = timezone.localdate()
    return hoy + timedelta(days=(0 - hoy.weekday()) % 7 or 7)


def _at(day, hour, minute, tz):
    return datetime.datetime.combine(day, time(hour, minute), tzinfo=tz)


def _professional(clinic, service, email):
    """Un profesional que trabaja los lunes de 9:00 a 18:00, con huecos cada 30 min."""
    user = User.objects.create_user(email=email, password='pass', clinic=clinic)
    professional = user.professional_profile
    professional.slot_granularity_minutes = 30
    professional.save(update_fields=['slot_granularity_minutes'])
    professional.services.add(service)
    ProfessionalSchedule.objects.create(
        professional=professional, day_of_week=0, start_time=time(9), end_time=time(18),
    )
    return professional


@pytest.fixture
def prof(db, clinic_a, service_a):
    return _professional(clinic_a, service_a, 'prof1@alpha.test')


@pytest.fixture
def prof2(db, clinic_a, service_a):
    return _professional(clinic_a, service_a, 'prof2@alpha.test')


def _close(clinic, starts, ends, reason=Reason.HOLIDAY, note=''):
    return ClinicClosure.objects.create(
        clinic=clinic, starts_at=starts, ends_at=ends, reason=reason, note=note,
    )


def _times(slots, tz):
    return [slot.astimezone(tz).strftime('%H:%M') for slot in slots]


# ---------------------------------------------------------------------------
# Reservar dentro de un cierre
# ---------------------------------------------------------------------------

@pytest.mark.django_db
class TestClosureBlocksBooking:
    def _book(self, clinic, patient, service, when, professional=None, *, online):
        return create_appointment(
            clinic=clinic, patient=patient, service=service, scheduled_at=when,
            professional=professional, require_online_booking=online,
            source=Appointment.Source.AGENT if online else Appointment.Source.STAFF,
        )

    def test_staff_cannot_book_into_a_closed_day(
        self, clinic_a, patient_a, service_a, prof, lunes, madrid,
    ):
        _close(clinic_a, _at(lunes, 0, 0, madrid), _at(lunes + timedelta(days=1), 0, 0, madrid))

        with pytest.raises(ProfessionalUnavailable) as error:
            self._book(clinic_a, patient_a, service_a, _at(lunes, 10, 0, madrid), prof, online=False)

        # Dice POR QUÉ: a quien da la cita a mano le sirve más que un «no».
        message = str(error.value.detail['message'])
        assert 'cerrada' in message and 'Festivo' in message
        assert not Appointment.objects.exists()

    def test_the_agent_cannot_book_into_a_closed_day_either(
        self, clinic_a, patient_a, service_a, prof, lunes, madrid,
    ):
        _close(clinic_a, _at(lunes, 0, 0, madrid), _at(lunes + timedelta(days=1), 0, 0, madrid))

        with pytest.raises(NoProfessionalAvailable):
            self._book(clinic_a, patient_a, service_a, _at(lunes, 10, 0, madrid), online=True)

        assert not Appointment.objects.exists()

    def test_hours_only_closure_leaves_the_rest_of_the_day_open(
        self, clinic_a, patient_a, service_a, prof, lunes, madrid,
    ):
        _close(clinic_a, _at(lunes, 14, 0, madrid), _at(lunes, 15, 0, madrid), Reason.TEAM_MEETING)

        # Antes y después del cierre, con el mismo profesional y el mismo día: sí.
        assert self._book(clinic_a, patient_a, service_a, _at(lunes, 10, 0, madrid), prof, online=False)
        # Pegada por delante (13:45–14:15 pisa el cierre) y dentro: no.
        for hour, minute in ((13, 45), (14, 0), (14, 30)):
            with pytest.raises(ProfessionalUnavailable):
                self._book(clinic_a, patient_a, service_a, _at(lunes, hour, minute, madrid), prof, online=False)
        # A las 15:00 el cierre ya ha acabado: tocarse en el borde no es solaparse.
        assert self._book(clinic_a, patient_a, service_a, _at(lunes, 15, 0, madrid), prof, online=False)

    def test_a_closure_of_another_clinic_does_not_apply(
        self, clinic_a, clinic_b, patient_a, service_a, prof, lunes, madrid,
    ):
        _close(clinic_b, _at(lunes, 0, 0, madrid), _at(lunes + timedelta(days=1), 0, 0, madrid))

        assert self._book(clinic_a, patient_a, service_a, _at(lunes, 10, 0, madrid), prof, online=False)

    def test_moving_an_appointment_into_a_closure_is_rejected(
        self, admin_client, clinic_a, patient_a, service_a, prof, lunes, madrid,
    ):
        cita = self._book(clinic_a, patient_a, service_a, _at(lunes, 10, 0, madrid), prof, online=True)
        _close(clinic_a, _at(lunes, 12, 0, madrid), _at(lunes, 13, 0, madrid))
        nueva = _at(lunes, 12, 0, madrid)

        response = admin_client.patch(
            f'/api/appointments/{cita.pk}/', {'scheduled_at': nueva.isoformat()}, format='json',
        )
        cita.refresh_from_db()

        assert response.status_code == 400
        assert cita.scheduled_at != nueva


# ---------------------------------------------------------------------------
# Motor de huecos
# ---------------------------------------------------------------------------

@pytest.mark.django_db
class TestAvailability:
    def test_professional_slots_skip_the_closed_hour(self, clinic_a, prof, lunes, madrid):
        _close(clinic_a, _at(lunes, 12, 0, madrid), _at(lunes, 13, 0, madrid))

        availability = get_professional_availability(prof, lunes, duration_minutes=60)
        horas = _times(availability.slots, madrid)

        assert availability.works_this_day is True  # el contrato con n8n no cambia
        # Una hora de duración: 11:30, 12:00 y 12:30 pisarían el cierre.
        assert not {'11:30', '12:00', '12:30'} & set(horas)
        assert {'11:00', '13:00'} <= set(horas)

    def test_a_closed_day_offers_nothing(self, clinic_a, prof, lunes, madrid):
        _close(clinic_a, _at(lunes, 0, 0, madrid), _at(lunes + timedelta(days=1), 0, 0, madrid))

        assert get_professional_availability(prof, lunes, duration_minutes=30).slots == []
        assert get_clinic_available_slots(
            clinic_a, lunes, duration_minutes=30, start_hour=8, end_hour=18,
        ) == []

    def test_clinic_slots_skip_the_closed_hour_for_everybody(
        self, clinic_a, prof, prof2, lunes, madrid,
    ):
        _close(clinic_a, _at(lunes, 12, 0, madrid), _at(lunes, 13, 0, madrid))

        horas = _times(
            get_clinic_available_slots(clinic_a, lunes, duration_minutes=60, start_hour=8, end_hour=18),
            madrid,
        )

        # Trabajan los dos a las 12:00 y aun así no hay hueco: la clínica está cerrada.
        assert '12:00' not in horas
        assert {'11:00', '13:00'} <= set(horas)


@pytest.mark.django_db
class TestClinicSlotsSubtractAbsences:
    """El endpoint de huecos de la clínica ofrecía horas que `create_appointment` rechazaba."""

    def test_the_only_professional_absent_leaves_no_slot(self, clinic_a, prof, lunes, madrid):
        ProfessionalTimeOff.objects.create(
            professional=prof, starts_at=_at(lunes, 12, 0, madrid), ends_at=_at(lunes, 13, 0, madrid),
            reason=ProfessionalTimeOff.Reason.MEETING,
        )

        horas = _times(
            get_clinic_available_slots(clinic_a, lunes, duration_minutes=60, start_hour=8, end_hour=18),
            madrid,
        )

        assert '12:00' not in horas
        assert {'11:00', '13:00'} <= set(horas)

    def test_a_colleague_covering_keeps_the_slot(self, clinic_a, prof, prof2, lunes, madrid):
        ProfessionalTimeOff.objects.create(
            professional=prof, starts_at=_at(lunes, 12, 0, madrid), ends_at=_at(lunes, 13, 0, madrid),
            reason=ProfessionalTimeOff.Reason.MEETING,
        )

        horas = _times(
            get_clinic_available_slots(clinic_a, lunes, duration_minutes=60, start_hour=8, end_hour=18),
            madrid,
        )

        # `prof2` sigue trabajando a las 12:00: la clínica puede atender.
        assert '12:00' in horas

    def test_everybody_absent_the_whole_day_leaves_nothing(self, clinic_a, prof, lunes, madrid):
        ProfessionalTimeOff.objects.create(
            professional=prof, starts_at=_at(lunes, 0, 0, madrid),
            ends_at=_at(lunes + timedelta(days=1), 0, 0, madrid),
            reason=ProfessionalTimeOff.Reason.VACATION,
        )

        assert get_clinic_available_slots(
            clinic_a, lunes, duration_minutes=30, start_hour=8, end_hour=18,
        ) == []


@pytest.mark.django_db
class TestLiveAppointmentsBetween:
    def _appt(self, clinic, patient, service, professional, start, minutes=30, status=Appointment.Status.CONFIRMED):
        return Appointment.objects.create(
            clinic=clinic, patient=patient, service=service, professional=professional,
            scheduled_at=start, end_at=start + timedelta(minutes=minutes), status=status,
        )

    def test_counts_only_live_appointments_that_touch_the_span(
        self, clinic_a, clinic_b, patient_a, service_a, prof, lunes, madrid,
    ):
        starts, ends = _at(lunes, 12, 0, madrid), _at(lunes, 13, 0, madrid)
        dentro = self._appt(clinic_a, patient_a, service_a, prof, _at(lunes, 12, 15, madrid))
        # Empieza antes y acaba dentro: también pisa el cierre.
        self._appt(clinic_a, patient_a, service_a, prof, _at(lunes, 11, 45, madrid), minutes=30)
        # Cancelada, justo antes y justo después: no.
        self._appt(clinic_a, patient_a, service_a, prof, _at(lunes, 12, 30, madrid),
                   status=Appointment.Status.CANCELLED)
        self._appt(clinic_a, patient_a, service_a, prof, _at(lunes, 11, 30, madrid))   # acaba a las 12:00
        self._appt(clinic_a, patient_a, service_a, prof, _at(lunes, 13, 0, madrid))    # empieza a las 13:00

        found = set(live_appointments_between(clinic_a, starts, ends).values_list('pk', flat=True))

        assert dentro.pk in found and len(found) == 2
        assert not live_appointments_between(clinic_b, starts, ends).exists()


# ---------------------------------------------------------------------------
# El modelo: cómo se lee un cierre
# ---------------------------------------------------------------------------

class TestSpanLabel:
    def _closure(self, clinic_a, starts, ends):
        return ClinicClosure(clinic=clinic_a, starts_at=starts, ends_at=ends)

    def test_one_whole_day(self, clinic_a, madrid):
        closure = self._closure(
            clinic_a, datetime.datetime(2030, 1, 7, tzinfo=madrid), datetime.datetime(2030, 1, 8, tzinfo=madrid),
        )
        assert closure.covers_whole_days(madrid)
        assert closure.span_label(madrid) == '07/01/2030 · todo el día'

    def test_several_days_show_the_last_closed_day_not_the_next(self, clinic_a, madrid):
        closure = self._closure(
            clinic_a, datetime.datetime(2030, 8, 5, tzinfo=madrid), datetime.datetime(2030, 8, 21, tzinfo=madrid),
        )
        assert closure.span_label(madrid) == '05/08/2030 – 20/08/2030'

    def test_some_hours_of_one_day(self, clinic_a, madrid):
        closure = self._closure(
            clinic_a, _at(datetime.date(2030, 1, 7), 14, 0, madrid), _at(datetime.date(2030, 1, 7), 15, 0, madrid),
        )
        assert not closure.covers_whole_days(madrid)
        assert closure.span_label(madrid) == '07/01/2030 · 14:00–15:00'

    def test_hours_across_midnight_show_both_dates(self, clinic_a, madrid):
        closure = self._closure(
            clinic_a, _at(datetime.date(2030, 1, 7), 22, 0, madrid), _at(datetime.date(2030, 1, 8), 6, 0, madrid),
        )
        assert closure.span_label(madrid) == '07/01/2030 22:00 – 08/01/2030 06:00'


# ---------------------------------------------------------------------------
# El formulario
# ---------------------------------------------------------------------------

def _data(**overrides):
    data = {
        'start_date': '2030-01-07', 'end_date': '', 'start_time': '', 'end_time': '',
        'reason': 'holiday', 'note': '',
    }
    data.update(overrides)
    return data


@pytest.mark.django_db
class TestClosureForm:
    def test_one_day_closes_it_whole_in_clinic_time(self, clinic_a, madrid):
        form = ClinicClosureForm(_data(), clinic=clinic_a)

        assert form.is_valid(), form.errors
        assert form.starts_at == datetime.datetime(2030, 1, 7, 0, 0, tzinfo=madrid)
        assert form.ends_at == datetime.datetime(2030, 1, 8, 0, 0, tzinfo=madrid)

    def test_a_range_includes_the_last_day(self, clinic_a, madrid):
        form = ClinicClosureForm(_data(start_date='2030-08-05', end_date='2030-08-20'), clinic=clinic_a)

        assert form.is_valid(), form.errors
        assert form.ends_at == datetime.datetime(2030, 8, 21, 0, 0, tzinfo=madrid)

    def test_hours_are_read_in_clinic_time_and_stored_in_utc(self, clinic_a):
        # Julio en Madrid es UTC+2: las 14:00 locales son las 12:00 UTC.
        form = ClinicClosureForm(
            _data(start_date='2030-07-02', start_time='14:00', end_time='15:00'), clinic=clinic_a,
        )

        assert form.is_valid(), form.errors
        assert form.starts_at.hour == 12 and form.ends_at.hour == 13

    def test_save_creates_the_closure_for_that_clinic(self, clinic_a):
        form = ClinicClosureForm(_data(reason='works', note='Pintura'), clinic=clinic_a)
        assert form.is_valid(), form.errors

        closure = form.save()

        assert closure.clinic_id == clinic_a.pk
        assert closure.reason == 'works' and closure.note == 'Pintura'

    @pytest.mark.parametrize('overrides, field', [
        ({'end_date': '2030-01-05'}, 'end_date'),                                  # fin antes que inicio
        ({'start_time': '14:00'}, 'end_time'),                                     # solo una hora
        ({'end_time': '15:00'}, 'start_time'),
        ({'start_time': '15:00', 'end_time': '14:00'}, 'end_time'),                # fin antes que inicio
        ({'start_time': '14:00', 'end_time': '14:00'}, 'end_time'),
        ({'start_time': '14:00', 'end_time': '15:00', 'end_date': '2030-01-09'}, 'end_date'),  # horas y varios días
        ({'end_date': '2031-06-01'}, 'end_date'),                                  # más de un año
        ({'reason': 'inventado'}, 'reason'),
    ])
    def test_rejects_ambiguous_or_wrong_input(self, clinic_a, overrides, field):
        form = ClinicClosureForm(_data(**overrides), clinic=clinic_a)

        assert not form.is_valid()
        assert field in form.errors

    def test_a_period_already_over_is_rejected(self, clinic_a):
        form = ClinicClosureForm(_data(start_date='2020-01-01'), clinic=clinic_a)

        assert not form.is_valid()
        assert 'ya ha pasado' in ' '.join(form.non_field_errors())


# ---------------------------------------------------------------------------
# La pantalla de cierres
# ---------------------------------------------------------------------------

CLOSURES_URL = '/citas/cierres/'


@pytest.mark.django_db
class TestClosuresPage:
    def test_reverse_matches_the_documented_path(self):
        assert reverse('appointments:closures') == CLOSURES_URL

    def test_an_admin_sees_the_page_and_the_upcoming_closures(self, client, admin_user, clinic_a, lunes, madrid):
        _close(clinic_a, _at(lunes, 0, 0, madrid), _at(lunes + timedelta(days=1), 0, 0, madrid),
               Reason.HOLIDAY, note='Puente de la patrona')
        client.force_login(admin_user)

        response = client.get(CLOSURES_URL)

        assert response.status_code == 200
        html = response.content.decode()
        assert 'Próximos cierres' in html and 'Puente de la patrona' in html
        assert f'{lunes:%d/%m/%Y} · todo el día' in html

    def test_staff_cannot_open_or_post(self, client, staff_user, clinic_a):
        client.force_login(staff_user)

        assert client.get(CLOSURES_URL).status_code == 403
        assert client.post(CLOSURES_URL, _data()).status_code == 403
        assert not ClinicClosure.objects.exists()

    def test_an_anonymous_visitor_is_sent_to_login(self, client):
        response = client.get(CLOSURES_URL)

        assert response.status_code == 302 and 'login' in response.url

    def test_posting_a_valid_closure_saves_it_for_the_admins_clinic(self, client, admin_user, clinic_a):
        client.force_login(admin_user)

        response = client.post(CLOSURES_URL, _data(reason='vacation'))

        assert response.status_code == 302 and response.url == CLOSURES_URL
        closure = ClinicClosure.objects.get()
        assert closure.clinic_id == clinic_a.pk and closure.reason == 'vacation'

    def test_an_invalid_post_shows_the_errors_and_saves_nothing(self, client, admin_user):
        client.force_login(admin_user)

        response = client.post(CLOSURES_URL, _data(end_date='2030-01-05'))

        assert response.status_code == 200
        assert 'no puede ser anterior' in response.content.decode()
        assert not ClinicClosure.objects.exists()

    def test_the_list_warns_about_appointments_already_inside(
        self, client, admin_user, clinic_a, patient_a, service_a, prof, lunes, madrid,
    ):
        _close(clinic_a, _at(lunes, 12, 0, madrid), _at(lunes, 13, 0, madrid))
        for status in (Appointment.Status.CONFIRMED, Appointment.Status.CANCELLED):
            Appointment.objects.create(
                clinic=clinic_a, patient=patient_a, service=service_a, professional=prof,
                scheduled_at=_at(lunes, 12, 15, madrid), end_at=_at(lunes, 12, 45, madrid), status=status,
            )
        client.force_login(admin_user)

        html = client.get(CLOSURES_URL).content.decode()

        # La cancelada no cuenta, y las vivas NO se cancelan solas.
        assert 'Ya hay 1 cita reservada en este tramo' in html
        assert Appointment.objects.filter(status=Appointment.Status.CONFIRMED).count() == 1

    def test_an_admin_removes_a_closure(self, client, admin_user, clinic_a, lunes, madrid):
        closure = _close(clinic_a, _at(lunes, 0, 0, madrid), _at(lunes + timedelta(days=1), 0, 0, madrid))
        client.force_login(admin_user)

        response = client.post(reverse('appointments:closure-delete', args=[closure.pk]))

        assert response.status_code == 302 and response.url == CLOSURES_URL
        assert not ClinicClosure.objects.exists()

    def test_removing_needs_post(self, client, admin_user, clinic_a, lunes, madrid):
        closure = _close(clinic_a, _at(lunes, 0, 0, madrid), _at(lunes + timedelta(days=1), 0, 0, madrid))
        client.force_login(admin_user)

        assert client.get(reverse('appointments:closure-delete', args=[closure.pk])).status_code == 405
        assert ClinicClosure.objects.exists()

    def test_another_clinics_closure_is_a_404(self, client, admin_user_b, clinic_a, lunes, madrid):
        closure = _close(clinic_a, _at(lunes, 0, 0, madrid), _at(lunes + timedelta(days=1), 0, 0, madrid))
        client.force_login(admin_user_b)

        response = client.post(reverse('appointments:closure-delete', args=[closure.pk]))

        assert response.status_code == 404
        assert ClinicClosure.objects.filter(pk=closure.pk).exists()

    def test_staff_cannot_remove_a_closure(self, client, staff_user, clinic_a, lunes, madrid):
        closure = _close(clinic_a, _at(lunes, 0, 0, madrid), _at(lunes + timedelta(days=1), 0, 0, madrid))
        client.force_login(staff_user)

        assert client.post(reverse('appointments:closure-delete', args=[closure.pk])).status_code == 403
        assert ClinicClosure.objects.filter(pk=closure.pk).exists()


# ---------------------------------------------------------------------------
# La agenda
# ---------------------------------------------------------------------------

MONDAY = datetime.date(2030, 1, 7)  # lunes


def _week(client, user, week_start=MONDAY):
    client.force_login(user)
    return client.get(reverse('appointments:calendar'), {'week': week_start.isoformat()})


def _monday_column(response):
    day = next(d for d in response.context['visible_days_info'] if d['date'] == MONDAY)
    return day, {cell['time']: cell for cell in day['cells']}


@pytest.fixture
def lunes_9_13(professional_a):
    """Solo los lunes, de 9:00 a 13:00: la rejilla va de 9:00 a 12:30 (8 casillas)."""
    ProfessionalSchedule.objects.filter(professional=professional_a).delete()
    ProfessionalSchedule.objects.create(
        professional=professional_a, day_of_week=0, start_time=time(9), end_time=time(13),
    )
    return professional_a


NEW_APPT_BUTTON = 'aria-label="Nueva cita el'


@pytest.mark.django_db
class TestCalendar:
    def test_a_closed_day_is_painted_closed_and_its_slots_are_not_clickable(
        self, client, admin_user, clinic_a, lunes_9_13, madrid,
    ):
        _close(clinic_a, _at(MONDAY, 0, 0, madrid), _at(MONDAY + timedelta(days=1), 0, 0, madrid))

        response = _week(client, admin_user)
        day, cells = _monday_column(response)

        assert day['closed_label'] == 'Cerrado · Festivo'
        assert {cell['state'] for cell in cells.values()} == {'closed'}
        html = response.content.decode()
        assert NEW_APPT_BUTTON not in html          # ni una casilla pulsable
        assert 'Cerrado · Festivo' in html

    def test_closed_hours_are_labelled_once_and_the_rest_stays_open(
        self, client, admin_user, clinic_a, lunes_9_13, madrid,
    ):
        _close(clinic_a, _at(MONDAY, 10, 0, madrid), _at(MONDAY, 11, 0, madrid), Reason.TEAM_MEETING)

        response = _week(client, admin_user)
        day, cells = _monday_column(response)

        assert [cells[t]['state'] for t in ('09:00', '09:30', '10:00', '10:30', '11:00')] == [
            'work', 'work', 'closed', 'closed', 'work',
        ]
        assert cells['10:00']['label'] == 'Cerrado · Reunión de equipo'
        assert cells['10:30']['label'] == ''            # la etiqueta, solo en la primera casilla
        assert day['closed_label'] == ''                # no está cerrado el día entero
        assert response.content.decode().count(NEW_APPT_BUTTON) == 6   # 8 casillas menos 2

    def test_a_closure_with_reason_other_shows_its_note(
        self, client, admin_user, clinic_a, lunes_9_13, madrid,
    ):
        _close(clinic_a, _at(MONDAY, 0, 0, madrid), _at(MONDAY + timedelta(days=1), 0, 0, madrid),
               Reason.OTHER, note='Cortan la luz')

        day, _ = _monday_column(_week(client, admin_user))

        assert day['closed_label'] == 'Cerrado · Cortan la luz'

    def test_a_closure_of_another_clinic_is_not_painted(
        self, client, admin_user, clinic_b, lunes_9_13, madrid,
    ):
        _close(clinic_b, _at(MONDAY, 0, 0, madrid), _at(MONDAY + timedelta(days=1), 0, 0, madrid))

        day, cells = _monday_column(_week(client, admin_user))

        assert day['closed_label'] == '' and {c['state'] for c in cells.values()} == {'work'}

    def test_your_own_absence_is_painted_but_a_colleagues_is_not(
        self, client, admin_user, staff_user, lunes_9_13, madrid,
    ):
        ProfessionalTimeOff.objects.create(
            professional=lunes_9_13, starts_at=_at(MONDAY, 11, 0, madrid), ends_at=_at(MONDAY, 12, 0, madrid),
            reason=ProfessionalTimeOff.Reason.MEDICAL_APPOINTMENT,
        )
        ProfessionalTimeOff.objects.create(
            professional=staff_user.professional_profile,
            starts_at=_at(MONDAY, 9, 0, madrid), ends_at=_at(MONDAY, 13, 0, madrid),
            reason=ProfessionalTimeOff.Reason.SICK_LEAVE,
        )

        _, cells = _monday_column(_week(client, admin_user))

        assert [cells[t]['state'] for t in ('10:30', '11:00', '11:30', '12:00')] == [
            'work', 'absent', 'absent', 'work',
        ]
        # Genérica a propósito: el motivo («Cita médica», «Baja») es un dato personal y la
        # agenda la ve todo el personal. Solo se ve que no está.
        assert cells['11:00']['label'] == 'Ausencia'
        assert {cell['label'] for cell in cells.values()} <= {'', 'Ausencia'}

    def test_only_admins_get_the_button_that_leads_to_the_closures(
        self, client, admin_user, staff_user,
    ):
        link = f'href="{reverse("appointments:closures")}"'

        assert link in _week(client, admin_user).content.decode()
        assert link not in _week(client, staff_user).content.decode()


class TestDaySpans:
    """Trocear un cierre en minutos locales de cada día de la semana."""

    WEEK = [MONDAY + timedelta(days=i) for i in range(7)]

    def test_several_days_give_whole_days_in_between(self, madrid):
        starts = datetime.datetime(2030, 1, 6, 0, 0, tzinfo=madrid)    # domingo, fuera de la semana
        ends = datetime.datetime(2030, 1, 9, 0, 0, tzinfo=madrid)      # miércoles 00:00

        spans = _day_spans(starts, ends, self.WEEK, madrid)

        assert spans == {MONDAY: (0, 1440), MONDAY + timedelta(days=1): (0, 1440)}

    def test_hours_give_minutes_of_that_day(self, madrid):
        spans = _day_spans(_at(MONDAY, 10, 0, madrid), _at(MONDAY, 11, 30, madrid), self.WEEK, madrid)

        assert spans == {MONDAY: (600, 690)}

    def test_something_outside_the_week_gives_nothing(self, madrid):
        spans = _day_spans(
            datetime.datetime(2030, 2, 1, tzinfo=madrid), datetime.datetime(2030, 2, 2, tzinfo=madrid),
            self.WEEK, madrid,
        )

        assert spans == {}


# ---------------------------------------------------------------------------
# Panel de control
# ---------------------------------------------------------------------------

@pytest.mark.django_db
class TestOccupancy:
    def test_closures_reduce_the_offered_hours_without_double_counting_absences(
        self, clinic_a, professional_a, madrid,
    ):
        today = timezone.localdate()
        monday = today - timedelta(days=today.weekday())
        ProfessionalSchedule.objects.filter(professional=professional_a).delete()
        ProfessionalSchedule.objects.create(
            professional=professional_a, day_of_week=0, start_time=time(9), end_time=time(13),
        )
        # Cierre 10:00–11:00 y ausencia 10:30–11:30: juntas tapan 10:00–11:30 (1,5 h), no 2 h.
        _close(clinic_a, _at(monday, 10, 0, madrid), _at(monday, 11, 0, madrid))
        ProfessionalTimeOff.objects.create(
            professional=professional_a, starts_at=_at(monday, 10, 30, madrid), ends_at=_at(monday, 11, 30, madrid),
            reason=ProfessionalTimeOff.Reason.MEETING,
        )

        data = dashboard.week_occupancy([professional_a], Appointment.objects.all(), today)

        assert data['offered_h'] == 2.5
