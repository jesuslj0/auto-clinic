"""Ampliación del horario un solo día (`ProfessionalExtraHours`): «hoy cierro a las 21:00».

Solo vale para las citas que da el personal desde el panel. Aquí se comprueba que:

  - el personal (`require_online_booking=False`) puede dar cita dentro de la ampliación y el
    agente (`True`) no, en un día que ya se trabajaba y en uno que no;
  - la ampliación pegada a la jornada forma con ella un solo tramo (una cita puede cruzar de
    una a otra), y una suelta no se pega a nada;
  - un cierre de la clínica o una ausencia siguen mandando sobre la ampliación;
  - el motor de huecos que lee el agente NO la ve;
  - el formulario valida día y horas, y un envío sin su bloque de gestión no estropea nada;
  - la agenda pinta las casillas ampliadas, y el panel de control cuenta las horas sin duplicar.
"""
import datetime
from datetime import time, timedelta
from zoneinfo import ZoneInfo

import pytest
from django.urls import reverse
from django.utils import timezone

from appointments.forms import ProfessionalExtraHoursForm, build_schedule_formsets
from appointments.models import (
    Appointment,
    ClinicClosure,
    ProfessionalExtraHours,
    ProfessionalSchedule,
    ProfessionalTimeOff,
)
from appointments.services import (
    NoProfessionalAvailable,
    ProfessionalUnavailable,
    SlotUnavailable,
    create_appointment,
    get_clinic_available_slots,
    get_professional_availability,
    ineligibility_reason,
)
from appointments.views import _extended_label, _uncovered
from core import dashboard
from core.models import User

SCHEDULE_URL = '/cuenta/horario/'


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


@pytest.fixture
def prof(db, clinic_a, service_a):
    """Un profesional que trabaja los lunes de 9:00 a 18:00, con huecos cada 30 min."""
    user = User.objects.create_user(email='prof1@alpha.test', password='pass', clinic=clinic_a)
    professional = user.professional_profile
    professional.slot_granularity_minutes = 30
    professional.save(update_fields=['slot_granularity_minutes'])
    professional.services.add(service_a)
    ProfessionalSchedule.objects.create(
        professional=professional, day_of_week=0, start_time=time(9), end_time=time(18),
    )
    return professional


def _extend(professional, day, start, end, note=''):
    return ProfessionalExtraHours.objects.create(
        professional=professional, date=day, start_time=start, end_time=end, note=note,
    )


def _reason(clinic, service, professional, start, end, *, online, tz):
    """El motivo por el que NO puede atender (o None), con el hueco libre."""
    return ineligibility_reason(
        professional=professional, clinic=clinic, service=service,
        scheduled_at=start, end_at=end, require_online_booking=online, ignore_overlap=True,
    )


# ---------------------------------------------------------------------------
# Reservar dentro de una ampliación
# ---------------------------------------------------------------------------

@pytest.mark.django_db
class TestEligibility:
    def _book(self, clinic, patient, service, when, professional=None, *, online):
        return create_appointment(
            clinic=clinic, patient=patient, service=service, scheduled_at=when,
            professional=professional, require_online_booking=online,
            source=Appointment.Source.AGENT if online else Appointment.Source.STAFF,
        )

    def test_staff_can_book_into_the_extension_of_a_working_day(
        self, clinic_a, patient_a, service_a, prof, lunes, madrid,
    ):
        _extend(prof, lunes, time(18), time(21))

        cita = self._book(clinic_a, patient_a, service_a, _at(lunes, 19, 30, madrid), prof, online=False)

        assert cita.professional == prof

    def test_without_the_extension_the_same_hour_is_refused(
        self, clinic_a, patient_a, service_a, prof, lunes, madrid,
    ):
        with pytest.raises(ProfessionalUnavailable) as error:
            self._book(clinic_a, patient_a, service_a, _at(lunes, 19, 30, madrid), prof, online=False)

        assert 'dentro del horario' in str(error.value.detail['message'])

    def test_the_agent_never_sees_the_extension(
        self, clinic_a, patient_a, service_a, prof, lunes, madrid,
    ):
        _extend(prof, lunes, time(18), time(21))

        with pytest.raises(NoProfessionalAvailable):
            self._book(clinic_a, patient_a, service_a, _at(lunes, 19, 30, madrid), online=True)
        with pytest.raises(ProfessionalUnavailable):
            self._book(clinic_a, patient_a, service_a, _at(lunes, 19, 30, madrid), prof, online=True)
        assert not Appointment.objects.exists()

    def test_staff_can_book_on_a_day_the_professional_does_not_work(
        self, clinic_a, patient_a, service_a, prof, lunes, madrid,
    ):
        martes = lunes + timedelta(days=1)
        # Sin ampliación, ese día no trabaja.
        reason = _reason(
            clinic_a, service_a, prof, _at(martes, 10, 0, madrid), _at(martes, 10, 30, madrid),
            online=False, tz=madrid,
        )
        assert reason == 'El profesional no trabaja los martes.'

        _extend(prof, martes, time(10), time(12))

        assert self._book(clinic_a, patient_a, service_a, _at(martes, 11, 0, madrid), prof, online=False)
        # Y al agente le sigue pareciendo un día libre.
        reason = _reason(
            clinic_a, service_a, prof, _at(martes, 11, 0, madrid), _at(martes, 11, 30, madrid),
            online=True, tz=madrid,
        )
        assert reason == 'El profesional no trabaja los martes.'

    def test_it_only_opens_its_own_day_and_its_own_professional(
        self, clinic_a, patient_a, service_a, prof, lunes, madrid, staff_user,
    ):
        _extend(prof, lunes, time(18), time(21))
        otra_semana = lunes + timedelta(days=7)

        with pytest.raises(ProfessionalUnavailable):
            self._book(clinic_a, patient_a, service_a, _at(otra_semana, 19, 0, madrid), prof, online=False)

        # Un compañero con la misma jornada no hereda la ampliación de otro.
        colega = staff_user.professional_profile
        colega.services.add(service_a)
        ProfessionalSchedule.objects.create(
            professional=colega, day_of_week=0, start_time=time(9), end_time=time(18),
        )
        reason = _reason(
            clinic_a, service_a, colega, _at(lunes, 19, 0, madrid), _at(lunes, 19, 30, madrid),
            online=False, tz=madrid,
        )
        assert reason is not None and 'dentro del horario' in reason

    def test_an_appointment_can_cross_from_the_schedule_into_a_touching_extension(
        self, clinic_a, service_a, prof, lunes, madrid,
    ):
        _extend(prof, lunes, time(18), time(21))

        # 17:45–18:15: empieza en la jornada y acaba en la ampliación. Las dos pegadas son un tramo.
        cruza = _reason(
            clinic_a, service_a, prof, _at(lunes, 17, 45, madrid), _at(lunes, 18, 15, madrid),
            online=False, tz=madrid,
        )
        assert cruza is None
        # Por la vía online, no: solo existe el horario de siempre.
        online = _reason(
            clinic_a, service_a, prof, _at(lunes, 17, 45, madrid), _at(lunes, 18, 15, madrid),
            online=True, tz=madrid,
        )
        assert online is not None

    def test_a_detached_extension_does_not_join_the_schedule(
        self, clinic_a, service_a, prof, lunes, madrid,
    ):
        _extend(prof, lunes, time(19), time(20))

        # El hueco entre las 18:00 y las 19:00 sigue cerrado.
        entre = _reason(
            clinic_a, service_a, prof, _at(lunes, 18, 15, madrid), _at(lunes, 18, 45, madrid),
            online=False, tz=madrid,
        )
        cruza = _reason(
            clinic_a, service_a, prof, _at(lunes, 18, 45, madrid), _at(lunes, 19, 15, madrid),
            online=False, tz=madrid,
        )
        dentro = _reason(
            clinic_a, service_a, prof, _at(lunes, 19, 15, madrid), _at(lunes, 19, 45, madrid),
            online=False, tz=madrid,
        )

        assert entre is not None and cruza is not None
        assert dentro is None

    def test_the_refusal_lists_the_merged_hours(self, clinic_a, service_a, prof, lunes, madrid):
        _extend(prof, lunes, time(18), time(21))

        reason = _reason(
            clinic_a, service_a, prof, _at(lunes, 21, 0, madrid), _at(lunes, 21, 30, madrid),
            online=False, tz=madrid,
        )

        assert reason is not None and '09:00–21:00' in reason

    def test_a_closure_still_wins_over_the_extension(
        self, clinic_a, patient_a, service_a, prof, lunes, madrid,
    ):
        _extend(prof, lunes, time(18), time(21))
        ClinicClosure.objects.create(
            clinic=clinic_a, starts_at=_at(lunes, 19, 0, madrid), ends_at=_at(lunes, 20, 0, madrid),
            reason=ClinicClosure.Reason.TEAM_MEETING,
        )

        with pytest.raises(ProfessionalUnavailable) as error:
            self._book(clinic_a, patient_a, service_a, _at(lunes, 19, 0, madrid), prof, online=False)

        assert 'cerrada' in str(error.value.detail['message'])
        assert self._book(clinic_a, patient_a, service_a, _at(lunes, 20, 0, madrid), prof, online=False)

    def test_an_absence_still_wins_over_the_extension(
        self, clinic_a, patient_a, service_a, prof, lunes, madrid,
    ):
        _extend(prof, lunes, time(18), time(21))
        ProfessionalTimeOff.objects.create(
            professional=prof, starts_at=_at(lunes, 19, 0, madrid), ends_at=_at(lunes, 20, 0, madrid),
            reason=ProfessionalTimeOff.Reason.MEETING,
        )

        with pytest.raises(ProfessionalUnavailable):
            self._book(clinic_a, patient_a, service_a, _at(lunes, 19, 0, madrid), prof, online=False)

    def test_an_overlapping_appointment_is_still_a_conflict(
        self, clinic_a, patient_a, service_a, prof, lunes, madrid,
    ):
        _extend(prof, lunes, time(18), time(21))
        self._book(clinic_a, patient_a, service_a, _at(lunes, 19, 0, madrid), prof, online=False)

        with pytest.raises(SlotUnavailable):
            self._book(clinic_a, patient_a, service_a, _at(lunes, 19, 0, madrid), prof, online=False)


# ---------------------------------------------------------------------------
# El motor de huecos (lo que lee el agente) no la ve
# ---------------------------------------------------------------------------

@pytest.mark.django_db
class TestAvailabilityEngineIgnoresIt:
    def test_professional_slots_do_not_include_the_extension(self, prof, lunes, madrid):
        _extend(prof, lunes, time(18), time(21))

        availability = get_professional_availability(prof, lunes, duration_minutes=30)
        horas = [slot.astimezone(madrid).strftime('%H:%M') for slot in availability.slots]

        assert '17:00' in horas
        assert not {'18:00', '19:00', '20:30'} & set(horas)

    def test_a_day_off_stays_a_day_off_for_the_agent(self, prof, lunes, madrid):
        martes = lunes + timedelta(days=1)
        _extend(prof, martes, time(10), time(12))

        availability = get_professional_availability(prof, martes, duration_minutes=30)

        assert availability.works_this_day is False
        assert availability.slots == []

    def test_clinic_slots_do_not_include_the_extension(self, clinic_a, prof, lunes, madrid):
        _extend(prof, lunes, time(18), time(21))

        horas = [
            slot.astimezone(madrid).strftime('%H:%M')
            for slot in get_clinic_available_slots(
                clinic_a, lunes, duration_minutes=30, start_hour=8, end_hour=22,
            )
        ]

        assert '17:00' in horas
        assert not {'18:00', '19:00', '20:30'} & set(horas)


# ---------------------------------------------------------------------------
# Modelo y formulario
# ---------------------------------------------------------------------------

@pytest.mark.django_db
class TestModelAndForm:
    def test_the_end_must_come_after_the_start(self, prof, lunes):
        extra = ProfessionalExtraHours(professional=prof, date=lunes, start_time=time(21), end_time=time(20))

        with pytest.raises(Exception) as error:
            extra.full_clean()

        assert 'posterior' in str(error.value)

    def test_two_extensions_of_the_same_day_cannot_overlap(self, prof, lunes):
        _extend(prof, lunes, time(18), time(20))
        otra = ProfessionalExtraHours(professional=prof, date=lunes, start_time=time(19), end_time=time(21))

        with pytest.raises(Exception) as error:
            otra.full_clean()

        assert 'se solapa' in str(error.value)

    def test_the_same_hours_on_another_day_are_fine(self, prof, lunes):
        _extend(prof, lunes, time(18), time(20))
        otra = ProfessionalExtraHours(
            professional=prof, date=lunes + timedelta(days=7), start_time=time(18), end_time=time(20),
        )

        otra.full_clean()  # no lanza

    def test_a_past_day_is_rejected_for_a_new_row(self, madrid):
        ayer = datetime.datetime.now(madrid).date() - timedelta(days=1)
        form = ProfessionalExtraHoursForm(
            {'date': ayer.isoformat(), 'start_time': '20:00', 'end_time': '21:00'}, clinic_tz=madrid,
        )

        assert not form.is_valid()
        assert 'Ese día ya ha pasado.' in form.errors['date']

    def test_today_is_allowed(self, madrid):
        hoy = datetime.datetime.now(madrid).date()
        form = ProfessionalExtraHoursForm(
            {'date': hoy.isoformat(), 'start_time': '20:00', 'end_time': '21:00'}, clinic_tz=madrid,
        )

        assert 'date' not in form.errors

    def test_a_year_typo_is_rejected(self, madrid):
        lejos = datetime.datetime.now(madrid).date() + timedelta(days=800)
        form = ProfessionalExtraHoursForm(
            {'date': lejos.isoformat(), 'start_time': '20:00', 'end_time': '21:00'}, clinic_tz=madrid,
        )

        assert not form.is_valid()
        assert 'demasiado lejos' in form.errors['date'][0]

    def test_a_saved_row_keeps_its_day_even_when_that_day_has_passed(self, prof, madrid):
        ayer = datetime.datetime.now(madrid).date() - timedelta(days=1)
        extra = _extend(prof, ayer, time(20), time(21))
        form = ProfessionalExtraHoursForm(
            {'date': ayer.isoformat(), 'start_time': '20:00', 'end_time': '21:30', 'note': 'Se alargó'},
            instance=extra, clinic_tz=madrid,
        )

        # Cambiar la nota o la hora de una ampliación ya guardada no vuelve a juzgar el día.
        assert 'date' not in form.errors

    def test_the_removal_summary_reads_in_local_terms(self, prof, madrid):
        extra = _extend(prof, datetime.date(2031, 1, 8), time(20), time(21))
        form = ProfessionalExtraHoursForm(instance=extra, clinic_tz=madrid)

        assert form.removal_summary == '08/01/2031 · 20:00 – 21:00'


# ---------------------------------------------------------------------------
# La pantalla «Mi cuenta → Horario»
# ---------------------------------------------------------------------------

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


@pytest.fixture
def mine(staff_user):
    return staff_user.professional_profile


@pytest.mark.django_db
class TestScheduleScreen:
    def test_the_section_is_on_the_page_with_a_row_template(self, client, staff_user):
        client.force_login(staff_user)

        html = client.get(SCHEDULE_URL).content.decode()

        assert 'Ampliar un día' in html
        assert 'data-formset="extra"' in html
        assert 'name="extra-__prefix__-date"' in html
        assert 'el agente de WhatsApp no ofrece estas horas' in html

    def test_a_new_extension_is_saved_for_my_own_professional(self, client, staff_user, mine, lunes):
        client.force_login(staff_user)

        response = client.post(SCHEDULE_URL, _management(**{
            'extra-TOTAL_FORMS': '1',
            'extra-0-date': lunes.isoformat(), 'extra-0-start_time': '20:00',
            'extra-0-end_time': '21:00', 'extra-0-note': 'Campaña de verano',
        }))

        assert response.status_code == 302
        extra = ProfessionalExtraHours.objects.get()
        assert (extra.professional, extra.date, extra.start_time, extra.end_time) == (
            mine, lunes, time(20), time(21),
        )

    def test_a_past_day_is_rejected_and_nothing_is_saved(self, client, staff_user):
        ayer = timezone.localdate() - timedelta(days=1)
        client.force_login(staff_user)

        response = client.post(SCHEDULE_URL, _management(**{
            'extra-TOTAL_FORMS': '1',
            'extra-0-date': ayer.isoformat(), 'extra-0-start_time': '20:00', 'extra-0-end_time': '21:00',
        }))

        assert response.status_code == 200
        assert 'Ese día ya ha pasado.' in response.content.decode()
        assert not ProfessionalExtraHours.objects.exists()

    def test_end_before_start_is_rejected(self, client, staff_user, lunes):
        client.force_login(staff_user)

        response = client.post(SCHEDULE_URL, _management(**{
            'extra-TOTAL_FORMS': '1',
            'extra-0-date': lunes.isoformat(), 'extra-0-start_time': '21:00', 'extra-0-end_time': '20:00',
        }))

        assert response.status_code == 200
        assert 'posterior' in response.content.decode()
        assert not ProfessionalExtraHours.objects.exists()

    def test_two_rows_of_the_same_post_that_overlap_are_rejected(self, client, staff_user, lunes):
        client.force_login(staff_user)

        response = client.post(SCHEDULE_URL, _management(**{
            'extra-TOTAL_FORMS': '2',
            'extra-0-date': lunes.isoformat(), 'extra-0-start_time': '19:00', 'extra-0-end_time': '21:00',
            'extra-1-date': lunes.isoformat(), 'extra-1-start_time': '20:00', 'extra-1-end_time': '22:00',
        }))

        assert response.status_code == 200
        assert 'se solapan' in response.content.decode()
        assert not ProfessionalExtraHours.objects.exists()

    def test_a_saved_extension_can_be_removed(self, client, staff_user, mine, lunes):
        extra = _extend(mine, lunes, time(20), time(21))
        client.force_login(staff_user)

        response = client.post(SCHEDULE_URL, _management(**{
            'extra-TOTAL_FORMS': '1', 'extra-INITIAL_FORMS': '1',
            'extra-0-id': str(extra.pk), 'extra-0-professional': str(mine.pk),
            'extra-0-date': lunes.isoformat(), 'extra-0-start_time': '20:00',
            'extra-0-end_time': '21:00', 'extra-0-DELETE': 'on',
        }))

        assert response.status_code == 302
        assert not ProfessionalExtraHours.objects.filter(pk=extra.pk).exists()

    def test_a_removed_extension_comes_back_dimmed_after_a_rejected_save(
        self, client, staff_user, mine, lunes,
    ):
        extra = _extend(mine, lunes, time(20), time(21))
        client.force_login(staff_user)

        response = client.post(SCHEDULE_URL, _management(**{
            'extra-TOTAL_FORMS': '1', 'extra-INITIAL_FORMS': '1',
            'extra-0-id': str(extra.pk), 'extra-0-professional': str(mine.pk),
            'extra-0-date': lunes.isoformat(), 'extra-0-start_time': '20:00',
            'extra-0-end_time': '21:00', 'extra-0-DELETE': 'on',
            # Otra fila, inválida: el guardado entero se rechaza y la quitada no debe perderse.
            'schedules-TOTAL_FORMS': '1',
            'schedules-0-day_of_week': '0', 'schedules-0-start_time': '15:00',
            'schedules-0-end_time': '09:00', 'schedules-0-is_active': 'on',
        }))

        html = response.content.decode()
        assert response.status_code == 200
        assert f'{lunes:%d/%m/%Y} · 20:00 – 21:00' in html
        assert 'Se eliminará al guardar' in html
        assert ProfessionalExtraHours.objects.filter(pk=extra.pk).exists()

    def test_past_extensions_are_not_listed(self, client, staff_user, mine, lunes):
        ayer = timezone.localdate() - timedelta(days=1)
        _extend(mine, ayer, time(20), time(21))
        futura = _extend(mine, lunes, time(20), time(21))
        client.force_login(staff_user)

        response = client.get(SCHEDULE_URL)

        listed = [form.instance.pk for form in response.context['extra_formset'].forms]
        assert listed == [futura.pk]

    def test_another_professionals_extension_is_not_listed(self, client, staff_user, admin_user, lunes):
        _extend(admin_user.professional_profile, lunes, time(20), time(21))
        client.force_login(staff_user)

        response = client.get(SCHEDULE_URL)

        assert response.context['extra_formset'].forms == []

    def test_a_post_from_a_page_older_than_the_feature_still_saves_the_schedule(
        self, client, staff_user, mine, lunes,
    ):
        """Sin `extra-TOTAL_FORMS` el formset no participa: no invalida el guardado ni toca nada."""
        extra = _extend(mine, lunes, time(20), time(21))
        client.force_login(staff_user)
        data = _management(**{
            'schedules-TOTAL_FORMS': '1',
            'schedules-0-day_of_week': '2', 'schedules-0-start_time': '09:00',
            'schedules-0-end_time': '14:00', 'schedules-0-is_active': 'on',
        })
        for key in [key for key in data if key.startswith('extra-')]:
            del data[key]

        response = client.post(SCHEDULE_URL, data)

        assert response.status_code == 302
        assert ProfessionalSchedule.objects.filter(professional=mine, day_of_week=2).exists()
        assert ProfessionalExtraHours.objects.filter(pk=extra.pk).exists()

    def test_the_builder_leaves_the_formset_out_only_for_a_bound_post_without_it(self, mine):
        assert 'extra_formset' in build_schedule_formsets(mine)
        assert 'extra_formset' in build_schedule_formsets(mine, _management())
        sin = {k: v for k, v in _management().items() if not k.startswith('extra-')}
        assert 'extra_formset' not in build_schedule_formsets(mine, sin)

    def test_an_admin_manages_it_from_the_professionals_edit_page(
        self, client, admin_user, staff_user, lunes,
    ):
        colega = staff_user.professional_profile
        client.force_login(admin_user)
        url = reverse('professionals:edit', args=[colega.pk])

        html = client.get(url).content.decode()

        assert 'data-formset="extra"' in html


# ---------------------------------------------------------------------------
# La agenda
# ---------------------------------------------------------------------------

MONDAY = datetime.date(2030, 1, 7)  # lunes
TUESDAY = MONDAY + timedelta(days=1)
NEW_APPT_BUTTON = 'aria-label="Nueva cita el'


def _week(client, user, week_start=MONDAY):
    client.force_login(user)
    return client.get(reverse('appointments:calendar'), {'week': week_start.isoformat()})


def _column(response, day):
    info = next(d for d in response.context['visible_days_info'] if d['date'] == day)
    return info, {cell['time']: cell for cell in info['cells']}


@pytest.fixture
def lunes_9_13(professional_a):
    """Solo los lunes, de 9:00 a 13:00: la rejilla va de 9:00 a 12:30 (8 casillas)."""
    ProfessionalSchedule.objects.filter(professional=professional_a).delete()
    ProfessionalSchedule.objects.create(
        professional=professional_a, day_of_week=0, start_time=time(9), end_time=time(13),
    )
    return professional_a


@pytest.mark.django_db
class TestCalendar:
    def test_an_extension_widens_the_grid_and_its_cells_are_clickable(
        self, client, admin_user, lunes_9_13,
    ):
        _extend(lunes_9_13, MONDAY, time(13), time(14))

        response = _week(client, admin_user)
        day, cells = _column(response, MONDAY)

        assert day['schedule_label'] == '09:00–14:00'
        assert [cells[t]['state'] for t in ('12:30', '13:00', '13:30')] == ['work', 'work', 'work']
        assert [cells[t]['extended'] for t in ('12:30', '13:00', '13:30')] == [False, True, True]
        assert day['extended_label'] == 'Ampliado 13:00–14:00'
        html = response.content.decode()
        assert html.count(NEW_APPT_BUTTON) == 10          # 8 de la jornada + 2 ampliadas
        assert 'Ampliado 13:00–14:00' in html

    def test_a_day_off_with_an_extension_gets_its_column(self, client, admin_user, lunes_9_13):
        # Sin la ampliación el martes no es laborable y no ocupa columna.
        sin = _week(client, admin_user)
        assert TUESDAY not in [d['date'] for d in sin.context['visible_days_info']]

        _extend(lunes_9_13, TUESDAY, time(10), time(12))
        response = _week(client, admin_user)
        day, cells = _column(response, TUESDAY)

        assert day['is_working'] is True
        assert [cells[t]['state'] for t in ('09:30', '10:00', '11:30', '12:00')] == [
            'off', 'work', 'work', 'off',
        ]
        assert day['extended_label'] == 'Ampliado 10:00–12:00'

    def test_an_extension_inside_the_schedule_adds_nothing_to_see(
        self, client, admin_user, lunes_9_13,
    ):
        _extend(lunes_9_13, MONDAY, time(10), time(11))

        day, cells = _column(_week(client, admin_user), MONDAY)

        assert day['extended_label'] == ''
        assert not any(cell['extended'] for cell in cells.values())

    def test_a_closure_still_paints_over_the_extension(
        self, client, admin_user, clinic_a, lunes_9_13, madrid,
    ):
        _extend(lunes_9_13, MONDAY, time(13), time(14))
        ClinicClosure.objects.create(
            clinic=clinic_a, starts_at=_at(MONDAY, 0, 0, madrid),
            ends_at=_at(MONDAY + timedelta(days=1), 0, 0, madrid), reason=ClinicClosure.Reason.HOLIDAY,
        )

        day, cells = _column(_week(client, admin_user), MONDAY)

        assert {cell['state'] for cell in cells.values()} == {'closed'}
        assert day['closed_label'] == 'Cerrado · Festivo'

    def test_a_colleagues_extension_is_not_in_my_personal_agenda(
        self, client, admin_user, staff_user, lunes_9_13,
    ):
        _extend(staff_user.professional_profile, MONDAY, time(13), time(14))

        day, cells = _column(_week(client, admin_user), MONDAY)

        assert day['extended_label'] == ''
        assert '13:00' not in cells

    def test_nothing_is_marked_when_there_are_no_weekly_schedules_at_all(
        self, client, admin_user, professional_a,
    ):
        ProfessionalSchedule.objects.filter(professional=professional_a).delete()

        _, cells = _column(_week(client, admin_user), MONDAY)

        assert cells and not any(cell['extended'] for cell in cells.values())


class TestHelpers:
    def test_uncovered_cuts_out_what_the_schedule_already_covers(self):
        # Ampliar 17:00–21:00 sobre una jornada 9:00–18:00 solo añade 18:00–21:00.
        assert _uncovered((17 * 60, 21 * 60), [(9 * 60, 18 * 60)]) == [(18 * 60, 21 * 60)]
        # Una ampliación en medio de un parón de jornada partida lo conserva entero.
        assert _uncovered((14 * 60, 16 * 60), [(9 * 60, 14 * 60), (16 * 60, 20 * 60)]) == [(14 * 60, 16 * 60)]
        # Cubierta del todo: nada.
        assert _uncovered((10 * 60, 11 * 60), [(9 * 60, 14 * 60)]) == []
        # Sin horario: entera.
        assert _uncovered((10 * 60, 11 * 60), []) == [(10 * 60, 11 * 60)]

    def test_the_label_merges_equal_extensions_of_several_professionals(self):
        label = _extended_label([(18 * 60, 20 * 60), (19 * 60, 21 * 60), (18 * 60, 20 * 60)], [(9 * 60, 18 * 60)])

        assert label == 'Ampliado 18:00–21:00'

    def test_no_extension_gives_no_label(self):
        assert _extended_label([], [(9 * 60, 18 * 60)]) == ''


# ---------------------------------------------------------------------------
# Panel de control
# ---------------------------------------------------------------------------

@pytest.mark.django_db
class TestOccupancy:
    @pytest.fixture
    def semana(self):
        hoy = timezone.localdate()
        return hoy, hoy - timedelta(days=hoy.weekday())

    def _offered(self, prof, hoy):
        return dashboard.week_occupancy([prof], Appointment.objects.all(), hoy)['offered_h']

    def test_the_extension_adds_offered_hours(self, prof, semana):
        hoy, lunes = semana
        assert self._offered(prof, hoy) == 9.0

        _extend(prof, lunes, time(18), time(20))

        assert self._offered(prof, hoy) == 11.0

    def test_an_extension_over_the_schedule_only_adds_what_was_not_there(self, prof, semana):
        hoy, lunes = semana
        _extend(prof, lunes, time(17), time(19))

        assert self._offered(prof, hoy) == 10.0   # 9 h + la hora de 18:00 a 19:00, no 2 más

    def test_a_closure_over_the_extension_takes_those_hours_away(self, clinic_a, prof, semana, madrid):
        hoy, lunes = semana
        _extend(prof, lunes, time(18), time(20))
        ClinicClosure.objects.create(
            clinic=clinic_a, starts_at=_at(lunes, 19, 0, madrid), ends_at=_at(lunes, 20, 0, madrid),
            reason=ClinicClosure.Reason.TEAM_MEETING,
        )

        assert self._offered(prof, hoy) == 10.0

    def test_an_extension_of_another_week_does_not_count(self, prof, semana):
        hoy, lunes = semana
        _extend(prof, lunes + timedelta(days=7), time(18), time(20))

        assert self._offered(prof, hoy) == 9.0

    def test_a_booking_inside_the_extension_does_not_push_occupancy_over_the_offer(
        self, clinic_a, patient_a, service_a, prof, semana, madrid,
    ):
        hoy, lunes = semana
        _extend(prof, lunes, time(18), time(19))
        # Una cita de media hora a las 18:30 solo cabe porque la hora está ampliada.
        Appointment.objects.create(
            clinic=clinic_a, patient=patient_a, service=service_a, professional=prof,
            scheduled_at=_at(lunes, 18, 30, madrid), end_at=_at(lunes, 19, 0, madrid),
            status=Appointment.Status.CONFIRMED,
        )

        data = dashboard.week_occupancy([prof], Appointment.objects.all(), hoy)

        assert data['offered_h'] == 10.0
        assert data['booked_h'] == 0.5
        assert data['pct'] == 5
