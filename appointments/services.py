from dataclasses import dataclass
from datetime import date as date_cls
from datetime import datetime, time, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

from django.db import transaction
from django.db.models import Count, Q
from django.utils import timezone
from rest_framework import status as http_status
from rest_framework.exceptions import APIException

from appointments.models import (
    BLOCKING_STATUSES,
    DEFAULT_DURATION_MINUTES,
    LIVE_STATUSES,
    Appointment,
    AppointmentStatusHistory,
    ClinicClosure,
    Professional,
    ProfessionalExtraHours,
    ProfessionalSchedule,
    ProfessionalTimeOff,
)

# `BLOCKING_STATUSES` (qué estados ocupan un hueco) y `LIVE_STATUSES` (en cuáles
# la cita sigue viva) se definen en models.py, que es de donde las lee
# `find_overlap()`. Se reexportan aquí por comodidad: son las mismas, no copias.
# Nunca las redefinas.
__all__ = [
    'BLOCKING_STATUSES',
    'LIVE_STATUSES',
    'AppointmentDomainError',
    'NoProfessionalAvailable',
    'ProfessionalUnavailable',
    'InvalidTransition',
    'SlotUnavailable',
    'BookingTooSoon',
    'create_appointment',
    'link_patient_by_contact',
    'link_orphan_appointments',
    'create_patient_from_appointment',
    'lock_agenda',
    'validate_appointment_update',
    'select_professional_for_appointment',
    'register_patient_confirmation',
    'confirm_by_clinic',
    'cancel_appointment',
    'reschedule_appointment',
    'update_appointment',
    'get_professional_availability',
    'get_clinic_available_slots',
    'live_appointments_between',
    'appointments_inside_time_off',
    'time_off_warning',
]


# ---------------------------------------------------------------------------
# Errores de dominio
# ---------------------------------------------------------------------------

class AppointmentDomainError(APIException):
    """Error de negocio con cuerpo estable: {code, message, details}.

    `message` está redactado para que un cliente (el agente de WhatsApp) pueda
    mostrarlo tal cual: sin IDs internos ni detalles técnicos. Lo accionable va
    en `details`.
    """

    status_code = http_status.HTTP_400_BAD_REQUEST
    default_code = 'appointment_error'
    default_message = 'No se ha podido procesar la cita.'

    def __init__(self, message=None, details=None):
        super().__init__({
            'code': self.default_code,
            'message': message or self.default_message,
            'details': details or {},
        })


class NoProfessionalAvailable(AppointmentDomainError):
    default_code = 'no_professional_available'
    default_message = 'No hay ningún profesional disponible para ese servicio a esa hora.'


class ProfessionalUnavailable(AppointmentDomainError):
    default_code = 'professional_unavailable'
    default_message = 'El profesional indicado no está disponible para esa cita.'


class InvalidTransition(AppointmentDomainError):
    default_code = 'invalid_transition'
    default_message = 'La cita no admite ese cambio de estado.'


class SlotUnavailable(AppointmentDomainError):
    default_code = 'slot_unavailable'
    default_message = 'Ese hueco ya no está disponible. Elige otra hora, por favor.'


class PatientArchived(AppointmentDomainError):
    default_code = 'patient_archived'
    default_message = 'La ficha de este paciente está archivada: no admite citas nuevas.'


class BookingTooSoon(AppointmentDomainError):
    default_code = 'booking_too_soon'
    default_message = (
        'Esa hora queda demasiado cerca: hace falta algo más de antelación para reservarla. '
        'Elige un hueco posterior, por favor.'
    )


def booking_cutoff(clinic):
    """Primer instante reservable por la vía online: ahora + antelación mínima."""
    return timezone.now() + timedelta(minutes=clinic.min_booking_notice_minutes)


def _ensure_enough_notice(clinic, scheduled_at):
    cutoff = booking_cutoff(clinic)
    if scheduled_at < cutoff:
        raise BookingTooSoon(details={
            'scheduled_at': scheduled_at.isoformat(),
            'min_notice_minutes': clinic.min_booking_notice_minutes,
            'earliest': cutoff.isoformat(),
        })


# ---------------------------------------------------------------------------
# Elegibilidad y selección de profesional
# ---------------------------------------------------------------------------

def _has_time_off(professional, scheduled_at, end_at) -> bool:
    return ProfessionalTimeOff.objects.filter(
        professional=professional,
        starts_at__lt=end_at,
        ends_at__gt=scheduled_at,
    ).exists()


def _closure_overlapping(clinic, scheduled_at, end_at):
    """El cierre de la clínica que pisa ese tramo, o None.

    Devuelve el cierre y no un booleano para que el mensaje pueda decir por qué
    («Festivo»): a quien intenta dar una cita a mano le sirve más que un «no».
    """
    return ClinicClosure.objects.filter(
        clinic=clinic,
        starts_at__lt=end_at,
        ends_at__gt=scheduled_at,
    ).first()


def _merge_windows(windows):
    """Junta los tramos `(inicio, fin)` que se pisan o se tocan: 16–20 y 20–21 son 16–21.

    Hace falta para que una cita que cruza de la jornada a la ampliación (19:30–20:30)
    quepa entera: `ineligibility_reason` pide que UN tramo la cubra.
    """
    merged = []
    for start, end in sorted(windows):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _extra_windows(professional, local_date):
    """Tramos que el profesional ha ampliado ese día (hora local), sin ordenar."""
    return list(
        ProfessionalExtraHours.objects.filter(
            professional=professional, date=local_date,
        ).values_list('start_time', 'end_time')
    )


DAY_NAMES = ['lunes', 'martes', 'miércoles', 'jueves', 'viernes', 'sábado', 'domingo']


def ineligibility_reason(
    *, professional, clinic, service, scheduled_at, end_at,
    require_online_booking: bool, exclude_pk=None, ignore_overlap: bool = False,
):
    """Motivo por el que un profesional NO puede atender esa cita, o None si sí puede.

    Fuente ÚNICA de la regla de elegibilidad: la leen tanto la auto-asignación
    como la validación del profesional que llega explícito en el payload. No
    dupliques estas comprobaciones en serializers, forms ni views.

    Un profesional es elegible si cumple TODO esto:
      1. Pertenece a la clínica de la cita.
      2. Presta el servicio pedido.
      3. Está activo (`is_active`).
      4. Acepta reservas online (`accepts_online_booking`) — SOLO si
         `require_online_booking`.
      5. Su horario cubre el tramo entero de la cita. Por la vía del personal
         (`require_online_booking=False`) cuenta también lo que haya ampliado ese
         día (`ProfessionalExtraHours`); por la online, solo el horario semanal.
      6. La clínica no está cerrada (`ClinicClosure`) en ese tramo. Cierra a todos
         por igual, también al staff: es la clínica la que no abre, no una vía.
      7. No tiene una ausencia (`ProfessionalTimeOff`) que la pise.
      8. No tiene ya una cita solapada en un estado bloqueante
         (`BLOCKING_STATUSES`, vía `find_overlap()`), contando su `buffer_minutes`.

    `require_online_booking` lo fija QUIEN LLAMA, según de dónde venga la cita, y
    nunca según si el profesional venía explícito en el payload:
      - True  → API/agente (toda vía no autenticada por staff).
      - False → panel y admin. El staff sí puede asignar citas a un profesional
        que no acepta reservas online: el flag significa "el agente no puede
        ofrecerlo", no "está de baja" (para eso está `is_active`).

    Es lo ÚNICO que se relaja para el staff (dejar de exigir `accepts_online_booking`
    y sumar al horario la ampliación de un día): todos los demás criterios, cierres y
    ausencias incluidos, se aplican igual por ambas vías. `services.py` no sabe nada
    de HTTP: recibe un booleano, no un `request`.

    `ignore_overlap` NO relaja nada de cara al usuario: sirve para preguntar "¿este
    profesional podría atenderla si el hueco estuviera libre?", y así distinguir
    "no hay nadie que preste ese servicio a esa hora" de "el hueco está pillado".
    Son dos mensajes distintos para el paciente. No lo uses para crear citas.
    """
    if professional.clinic_id != clinic.pk:
        return 'El profesional no pertenece a esta clínica.'

    if service is None or not professional.services.filter(pk=service.pk).exists():
        return 'El profesional seleccionado no ofrece el servicio indicado.'

    if not professional.is_active:
        return 'El profesional ya no está activo en la clínica.'

    if require_online_booking and not professional.accepts_online_booking:
        return 'El profesional no acepta reservas online.'

    tz = ZoneInfo(professional.clinic.timezone)
    local_start = scheduled_at.astimezone(tz)
    local_end = end_at.astimezone(tz)

    tramos = [
        (t.start_time, t.end_time)
        for t in ProfessionalSchedule.objects.filter(
            professional=professional,
            day_of_week=local_start.weekday(),
            is_active=True,
        ).order_by('start_time')
    ]
    # La ampliación de un día (`ProfessionalExtraHours`) solo vale para el personal del
    # panel: lo que ve el agente es el horario semanal, así que por la vía online no se
    # mira. Se une a los tramos de la semana (pegada a la jornada, forma un solo tramo).
    if not require_online_booking:
        extras = _extra_windows(professional, local_start.date())
        if extras:
            tramos = _merge_windows(tramos + extras)
    if not tramos:
        return f'El profesional no trabaja los {DAY_NAMES[local_start.weekday()]}.'

    # Una cita que cruza la medianoche no cabe entera en ningún tramo del día.
    # Con jornada partida basta con que UN tramo la cubra: no puede pisar el parón.
    cabe = local_end.date() == local_start.date() and any(
        inicio <= local_start.time() and local_end.time() <= fin
        for inicio, fin in tramos
    )
    if not cabe:
        rangos = ', '.join(f'{inicio:%H:%M}–{fin:%H:%M}' for inicio, fin in tramos)
        return f'La cita debe estar dentro del horario del profesional ({rangos}).'

    cierre = _closure_overlapping(clinic, scheduled_at, end_at)
    if cierre is not None:
        return f'La clínica está cerrada a esa hora ({cierre.get_reason_display()}).'

    if _has_time_off(professional, scheduled_at, end_at):
        return 'El profesional no está disponible a esa hora.'

    if ignore_overlap:
        return None

    conflicto = _overlapping_appointment(
        professional, scheduled_at, end_at, exclude_pk=exclude_pk
    )
    if conflicto:
        return (
            f'El profesional ya tiene una cita que se solapa: '
            f'{conflicto.scheduled_at:%H:%M}–{conflicto.get_end_datetime():%H:%M}.'
        )

    return None


def _overlapping_appointment(professional, scheduled_at, end_at, exclude_pk=None):
    """Cita que le pisa el tramo a este profesional, o None.

    El buffer se respeta alargando el hueco que ocupa la cita nueva, igual que
    hace el motor de disponibilidad.
    """
    margen = timedelta(minutes=professional.buffer_minutes)
    return Appointment.find_overlap(
        professional, scheduled_at, end_at + margen, exclude_pk=exclude_pk
    )


def _eligible_professionals(
    *, clinic, service, scheduled_at, end_at, require_online_booking: bool,
    ignore_overlap: bool = False,
) -> list:
    """Profesionales que pueden atender la cita, del más libre al más cargado.

    Orden: primero el que menos citas bloqueantes tiene ESE día (reparto de
    carga simple); a igualdad de carga, el de menor `id`, para que la elección
    sea determinista.
    """
    if service is None:
        return []

    day_start = scheduled_at.replace(hour=0, minute=0, second=0, microsecond=0)
    day_end = day_start + timedelta(days=1)

    candidatos = (
        Professional.objects
        .filter(clinic=clinic, services=service)
        .select_related('clinic')
        .annotate(
            carga=Count(
                'appointments',
                filter=Q(
                    appointments__status__in=BLOCKING_STATUSES,
                    appointments__scheduled_at__gte=day_start,
                    appointments__scheduled_at__lt=day_end,
                ),
            )
        )
        .order_by('carga', 'id')
    )

    return [
        professional
        for professional in candidatos
        if ineligibility_reason(
            professional=professional, clinic=clinic, service=service,
            scheduled_at=scheduled_at, end_at=end_at,
            require_online_booking=require_online_booking,
            ignore_overlap=ignore_overlap,
        ) is None
    ]


def _slot_is_taken(
    *, clinic, service, scheduled_at, end_at, require_online_booking: bool, exclude_pk=None,
) -> bool:
    """¿El hueco está ocupado, teniendo la clínica quien pudiera atenderlo?

    Distingue los dos "no" que el paciente puede recibir, que no son el mismo:

      - "Ningún profesional presta ese servicio a esa hora" (nadie trabaja, nadie
        lo ofrece…) → `no_professional_available`.
      - "Alguien podría, pero ese hueco ya está cogido" → `slot_unavailable`, que
        invita a elegir otra hora.
    """
    candidatos = _eligible_professionals(
        clinic=clinic, service=service, scheduled_at=scheduled_at, end_at=end_at,
        require_online_booking=require_online_booking, ignore_overlap=True,
    )
    return any(
        _overlapping_appointment(professional, scheduled_at, end_at, exclude_pk=exclude_pk)
        for professional in candidatos
    )


def lock_agenda(*, clinic, service, professional=None):
    """Serializa las altas que compiten por el mismo hueco. Llamar dentro de atomic().

    OJO, esto no es lo que parece a primera vista: NO basta con bloquear las citas
    que ya existen en el tramo. Dos transacciones que insertan a la vez no ven la
    fila de la otra (aún no está commiteada) y no hay nada que bloquear, así que
    ambas pasarían la validación y ambas insertarían. Es un phantom read de manual.

    Lo que se bloquea es el RECURSO por el que compiten: la fila del profesional.
    Quien llega segundo espera, y cuando entra ya ve la cita del primero y la
    revalidación la rechaza con `slot_unavailable`.

    Con auto-asignación no sabemos aún el profesional, así que se bloquean todos
    los que prestan el servicio, ordenados por `pk` (orden estable = sin deadlocks).
    """
    candidatos = Professional.objects.select_for_update().filter(clinic=clinic)
    if professional is not None:
        candidatos = candidatos.filter(pk=professional.pk)
    elif service is not None:
        candidatos = candidatos.filter(services=service)

    list(candidatos.order_by('pk').values_list('pk', flat=True))


def select_professional_for_appointment(
    *, clinic, service, scheduled_at, end_at, require_online_booking: bool,
):
    """Elige el profesional que debe atender la cita.

    Devuelve el menos cargado ese día de entre los elegibles (ver
    `ineligibility_reason`). Lanza `NoProfessionalAvailable` si no hay ninguno.
    """
    elegibles = _eligible_professionals(
        clinic=clinic, service=service, scheduled_at=scheduled_at, end_at=end_at,
        require_online_booking=require_online_booking,
    )
    if not elegibles:
        raise NoProfessionalAvailable(details={
            'service': service.name if service else None,
            'scheduled_at': scheduled_at.isoformat(),
        })
    return elegibles[0]


def validate_professional_for_appointment(
    *, professional, clinic, service, scheduled_at, end_at,
    require_online_booking: bool, exclude_pk=None,
):
    """Comprueba que un profesional explícito puede atender la cita.

    Aplica exactamente los mismos criterios que la auto-asignación: `message`
    dice cuál ha fallado.
    """
    motivo = ineligibility_reason(
        professional=professional, clinic=clinic, service=service,
        scheduled_at=scheduled_at, end_at=end_at,
        require_online_booking=require_online_booking, exclude_pk=exclude_pk,
    )
    if motivo:
        raise ProfessionalUnavailable(motivo, details={
            'professional': str(professional),
            'scheduled_at': scheduled_at.isoformat(),
        })
    return professional


# ---------------------------------------------------------------------------
# Alta de citas
# ---------------------------------------------------------------------------

def create_appointment(
    *,
    clinic,
    scheduled_at,
    require_online_booking: bool,
    source: str,
    service=None,
    end_at=None,
    status=None,
    professional=None,
    actor=AppointmentStatusHistory.Actor.STAFF,
    actor_label='',
    **extra_fields,
):
    """
    Crea una cita y registra su estado inicial en el historial.

    Punto de entrada ÚNICO para dar de alta citas: lo comparten el
    AppointmentSerializer (API REST) y el AppointmentForm (panel web).

    - `scheduled_at` debe llegar ya en UTC (aware). La conversión desde el
      timezone de la clínica es responsabilidad de la capa que llama
      (serializer / form).
    - Si no se indica `end_at`, se calcula a partir de
      `service.booking_duration_minutes` (30 min por defecto si no hay servicio).
      Ojo: en un servicio de duración variable esa propiedad devuelve el máximo
      del rango, que es lo que la cita bloquea en la agenda.
    - Si no se indica `professional`, se auto-asigna el menos cargado que pueda
      atenderla. Si se indica, se valida con esos mismos criterios. En ninguno de
      los dos casos se crea una cita sin profesional: si no hay ninguno válido,
      la cita NO se crea y se lanza un error de dominio.
    - `require_online_booking` va atado al llamante, no al camino interno: la API
      y el agente pasan True (con o sin `professional` explícito), el
      panel y el admin pasan False. Ver `ineligibility_reason`.

    `source` es OBLIGATORIO y explícito, igual que `require_online_booking`: lo
    fija quien llama, porque solo esa capa sabe de dónde viene la cita. Decide
    dos cosas, y por eso no puede tener un default silencioso:

      - En qué estado NACE. Una cita del staff nace `confirmed`: el staff ES la
        clínica, no hay nada que validar después. Las demás nacen `pending`, a la
        espera de que alguien de la clínica las valide.
      - Si lleva HOLD. Solo las que nacen pendientes de validación
        (`agent`, `booking`) caducan, y solo si la clínica configuró un TTL
        (`clinic.hold_ttl_minutes`; 0 = sin caducidad).
    """
    patient = extra_fields.get('patient')
    if patient is not None and patient.archived_at is not None:
        raise PatientArchived()

    if end_at is None:
        duration = service.booking_duration_minutes if service is not None else DEFAULT_DURATION_MINUTES
        end_at = scheduled_at + timedelta(minutes=duration)

    if status is None:
        status = (
            Appointment.Status.CONFIRMED
            if source == Appointment.Source.STAFF
            else Appointment.Status.PENDING
        )

    hold_expires_at = None
    ttl = clinic.hold_ttl_minutes
    if source != Appointment.Source.STAFF and status == Appointment.Status.PENDING and ttl:
        hold_expires_at = timezone.now() + timedelta(minutes=ttl)

    # Entre que `available-slots` ofreció el hueco y llega este POST han pasado
    # varios mensajes de WhatsApp: minutos. La disponibilidad de entonces no vale,
    # hay que revalidarla AHORA y con el recurso bloqueado. Sin esto, dos
    # conversaciones se cuelan por el mismo hueco y las dos reciben un "hecho".
    # La antelación mínima es una regla de la vía online; el staff encaja citas
    # cuando quiere (`require_online_booking=False`).
    if require_online_booking:
        _ensure_enough_notice(clinic, scheduled_at)

    with transaction.atomic():
        lock_agenda(clinic=clinic, service=service, professional=professional)

        if professional is None:
            try:
                professional = select_professional_for_appointment(
                    clinic=clinic, service=service, scheduled_at=scheduled_at, end_at=end_at,
                    require_online_booking=require_online_booking,
                )
            except NoProfessionalAvailable:
                # Puede que sí hubiera quien la atendiera y lo único que falle sea
                # que el hueco ya está cogido: son dos mensajes distintos.
                if _slot_is_taken(
                    clinic=clinic, service=service, scheduled_at=scheduled_at, end_at=end_at,
                    require_online_booking=require_online_booking,
                ):
                    raise SlotUnavailable(details={'scheduled_at': scheduled_at.isoformat()})
                raise
        else:
            if _overlapping_appointment(professional, scheduled_at, end_at):
                raise SlotUnavailable(details={'scheduled_at': scheduled_at.isoformat()})
            validate_professional_for_appointment(
                professional=professional, clinic=clinic, service=service,
                scheduled_at=scheduled_at, end_at=end_at,
                require_online_booking=require_online_booking,
            )

        if extra_fields.get('patient') is None:
            extra_fields = _resolve_contact(clinic, extra_fields)

        appointment = Appointment.objects.create(
            clinic=clinic,
            scheduled_at=scheduled_at,
            service=service,
            end_at=end_at,
            status=status,
            professional=professional,
            source=source,
            hold_expires_at=hold_expires_at,
            **extra_fields,
        )

        AppointmentStatusHistory.objects.create(
            appointment=appointment,
            from_status=None,
            to_status=status,
            actor=actor,
            actor_label=actor_label,
        )

        # Una cita que da de alta la propia clínica nace en firme y el paciente no ha
        # visto nada todavía: se le avisa. La del agente o la web nace `pending` y la
        # confirmación llega después, con `confirm_by_clinic`. Se mira `source` y no
        # `actor`, porque `actor` es solo una etiqueta del historial (el serializer
        # no lo pasa y vale STAFF por defecto).
        if source == Appointment.Source.STAFF and status == Appointment.Status.CONFIRMED:
            _queue_notice(appointment, 'booking_confirmed')

        # Lo que el agente reserva queda pendiente de validar: el personal debe verlo.
        if source == Appointment.Source.AGENT:
            notify_staff(appointment, 'appointment_pending')

    return appointment


# ---------------------------------------------------------------------------
# Citas sin ficha de paciente
# ---------------------------------------------------------------------------
#
# Una cita puede existir antes que el paciente: primera visita dada de alta por
# el staff o reservada por el agente sin onboarding. Lleva entonces su contacto
# (`patient_name`, `patient_phone`, `contact_email`) y `patient` vacío. La ficha
# nace cuando la clínica decide que esa persona es paciente suyo, y el teléfono es
# lo que une ambas cosas: es lo único que el agente tiene seguro por WhatsApp.


def _resolve_contact(clinic, fields):
    """Normaliza el teléfono de una cita sin ficha y la enlaza si ya existe una.

    Devuelve los `fields` con `patient_phone` normalizado (E.164, o tal cual si no
    se puede) y, si la clínica ya tiene un paciente con ese número, `patient`
    puesto: así el agente no deja una cita «huérfana» de alguien ya registrado.
    """
    from patients.models import Patient
    from patients.services import normalize_phone_safe

    fields = dict(fields)
    raw = (fields.get('patient_phone') or '').strip()
    if not raw:
        return fields
    normalized = normalize_phone_safe(raw) or raw
    fields['patient_phone'] = normalized
    if fields.get('booked_for_other'):
        # El teléfono es el de quien la pide, no el del paciente: no se enlaza.
        if not (fields.get('contact_name') or '').strip():
            fields['contact_name'] = contact_name_for_phone(clinic, normalized)
        return fields
    patient = Patient.objects.filter(clinic=clinic, phone=normalized).first()
    if patient is not None:
        fields['patient'] = patient
    return fields


def contact_name_for_phone(clinic, phone):
    """Nombre de quien escribe desde `phone`, si la clínica ya lo conoce ('' si no).

    Sale de su ficha de paciente o de su contacto responsable.
    """
    from patients.models import Guardian, Patient

    patient = Patient.objects.filter(clinic=clinic, phone=phone).first()
    if patient is not None:
        return f'{patient.first_name} {patient.last_name}'.strip()
    guardian = Guardian.objects.filter(clinic=clinic, phone=phone).first()
    return str(guardian) if guardian is not None else ''


def link_patient_by_contact(appointment):
    """Enlaza una cita sin ficha con el paciente de su clínica que tenga su teléfono.

    Devuelve el paciente enlazado o `None`. Escribe con `save()`, no con
    `queryset.update()`: las operaciones masivas se saltan las señales.
    """
    from patients.models import Patient
    from patients.services import normalize_phone_safe

    if appointment.patient_id or not appointment.patient_phone or appointment.booked_for_other:
        return None
    normalized = normalize_phone_safe(appointment.patient_phone) or appointment.patient_phone
    patient = Patient.objects.filter(clinic_id=appointment.clinic_id, phone=normalized).first()
    if patient is None:
        return None
    appointment.patient = patient
    appointment.save(update_fields=['patient', 'updated_at'])
    return patient


def link_orphan_appointments(patient):
    """Enlaza al paciente recién creado las citas sin ficha de su mismo teléfono.

    Una a una con `save()` (ver `link_patient_by_contact`). Devuelve cuántas enlazó.
    """
    if not patient.phone:
        return 0
    orphans = Appointment.objects.filter(
        clinic_id=patient.clinic_id,
        patient__isnull=True,
        patient_phone=patient.phone,
        # Las citas para otra persona llevan el teléfono de quien las pide: no son suyas.
        booked_for_other=False,
    )
    linked = 0
    for appointment in orphans:
        appointment.patient = patient
        appointment.save(update_fields=['patient', 'updated_at'])
        linked += 1
    return linked


def create_patient_from_appointment(appointment):
    """Da de alta la ficha del contacto de una cita sin ficha y la enlaza.

    Si ya existe un paciente de la clínica con ese teléfono se vincula en vez de
    duplicar. El nombre se parte en nombre y apellidos por la primera palabra; el
    staff puede corregirlo luego desde la ficha.

    Devuelve `(paciente, creado)`. Lanza `ValueError` si el contacto no basta
    (sin nombre, sin teléfono o con un teléfono inválido).
    """
    from patients.models import Patient
    from patients.services import create_patient, normalize_phone

    if appointment.patient_id:
        return appointment.patient, False

    if appointment.booked_for_other:
        return _create_dependent_from_appointment(appointment)

    existing = link_patient_by_contact(appointment)
    if existing is not None:
        return existing, False

    name = (appointment.patient_name or '').strip()
    if not name:
        raise ValueError('La cita no tiene nombre de contacto para crear la ficha.')
    if not appointment.patient_phone:
        raise ValueError('La cita no tiene teléfono de contacto para crear la ficha.')
    phone = normalize_phone(appointment.patient_phone)

    email = appointment.contact_email
    if email and Patient.objects.filter(clinic_id=appointment.clinic_id, email=email, phone=phone).exists():
        email = ''
    first, _, last = name.partition(' ')
    with transaction.atomic():
        patient = create_patient(
            clinic=appointment.clinic,
            phone=phone,
            first_name=first,
            last_name=last.strip(),
            email=email,
        )
        # `create_patient()` ya enlaza las citas huérfanas de ese teléfono, esta
        # incluida; se comprueba por si el formato no coincidía.
        appointment.refresh_from_db(fields=['patient'])
        if appointment.patient_id is None:
            appointment.patient = patient
            appointment.save(update_fields=['patient', 'updated_at'])
    return patient, True


def _create_dependent_from_appointment(appointment):
    """Ficha de la persona para la que se pidió una cita ajena. Siempre nueva.

    Va SIN teléfono (el de la cita es el de quien la pidió) y quien la pidió queda
    como su contacto responsable, con la relación que dijo. Así, la próxima vez que
    escriba, el agente le preguntará «¿para quién?» y podrá reservar para ella.
    """
    from patients.services import add_guardian, create_patient

    name = (appointment.patient_name or '').strip()
    if not name:
        raise ValueError('La cita no tiene el nombre de la persona para crear la ficha.')
    first, _, last = name.partition(' ')
    contact_first, _, contact_last = (appointment.contact_name or 'Contacto').strip().partition(' ')
    with transaction.atomic():
        patient = create_patient(
            clinic=appointment.clinic,
            phone='',
            first_name=first,
            last_name=last.strip(),
            email=appointment.contact_email,
        )
        add_guardian(
            patient,
            first_name=contact_first,
            last_name=contact_last.strip(),
            phone=appointment.patient_phone,
            relationship=appointment.contact_relationship or 'other',
        )
        appointment.patient = patient
        appointment.save(update_fields=['patient', 'updated_at'])
    return patient, True


# ---------------------------------------------------------------------------
# Transiciones de estado
# ---------------------------------------------------------------------------
#
# TODA escritura de `status` pasa por aquí, con su guardia explícita y su entrada
# en el historial. Nunca `.update()`, nunca un `appointment.status = ...` suelto
# en una view: eso es cómo se pierde la trazabilidad y cómo una cita acaba
# saltándose una regla que sí aplica el resto del código.


def _queue_notice(appointment, kind, **kwargs):
    """Avisa al paciente por WhatsApp de lo que la clínica ha hecho con su cita.

    Import local: `notifications` depende de `appointments`, no al revés.
    """
    from notifications.whatsapp_notices import queue_notice

    queue_notice(appointment, kind, **kwargs)


def _staff_notice_detail(appointment, kind, actor):
    """Frase con el nombre para el panel («María ha cancelado su cita por el agente»).

    Solo se pinta dentro del panel: el push lleva el texto genérico de la categoría.
    """
    name = (str(appointment.patient) if appointment.patient_id else appointment.patient_name) or 'Un paciente'
    via = {
        AppointmentStatusHistory.Actor.AGENT: ' por el agente',
        AppointmentStatusHistory.Actor.PATIENT: ' al responder al recordatorio',
    }.get(actor, '')
    phrase = {
        'appointment_pending': 'ha pedido una cita',
        'appointment_rescheduled': 'ha movido su cita',
        'appointment_cancelled': 'ha cancelado su cita',
    }.get(kind)
    return f'{name} {phrase}{via}' if phrase else ''


def notify_staff(appointment, kind, actor=AppointmentStatusHistory.Actor.AGENT):
    """Aviso in-app al personal de la clínica sobre una cita.

    El título/cuerpo son genéricos (son los del push); el nombre va solo en `detail`.
    Import local: `notifications` depende de `appointments`, no al revés.
    """
    from django.urls import reverse

    from notifications.inbox import notify

    notify(
        appointment.clinic,
        kind,
        url=reverse('core:dashboard-manage-appointment', args=[appointment.pk]),
        object_id=appointment.pk,
        detail=_staff_notice_detail(appointment, kind, actor),
    )


#: Quién, al mover o cancelar, deja algo que el personal no sabe todavía.
_ACTORS_TO_ANNOUNCE = (
    AppointmentStatusHistory.Actor.AGENT,
    AppointmentStatusHistory.Actor.PATIENT,
)


def _record_transition(appointment, from_status, *, actor, actor_label=''):
    AppointmentStatusHistory.objects.create(
        appointment=appointment,
        from_status=from_status,
        to_status=appointment.status,
        actor=actor,
        actor_label=actor_label,
    )


def register_patient_confirmation(appointment, *, at=None):
    """El paciente respondió "SÍ" al recordatorio.

    Registra el HECHO y NO toca `status`. El hueco ya estaba bloqueado antes de
    que contestara y sigue bloqueado después: no hay recurso que se libere ni que
    se ocupe, así que no hay transición. Ver el comentario del campo
    `patient_confirmed_at` en models.py: la asimetría con el "NO" (que sí cancela)
    es intencionada. Alguien va a querer "arreglarla" poniendo aquí un
    `status = CONFIRMED`. No lo hagas: `confirmed` significa "la clínica la tiene
    en firme", y el paciente no es la clínica.

    Idempotente: si ya había confirmado, se respeta la primera vez que lo hizo.
    """
    if appointment.status == Appointment.Status.CANCELLED:
        raise InvalidTransition('Esta cita fue cancelada y ya no puede confirmarse.')

    if appointment.patient_confirmed_at is None:
        appointment.patient_confirmed_at = at or timezone.now()

    # El flag lo escribía n8n a mano; lo mantenemos coherente desde aquí para no
    # dejar dos versiones de la misma verdad.
    appointment.reminder_responded = True
    appointment.save(
        update_fields=['patient_confirmed_at', 'reminder_responded', 'updated_at']
    )
    return appointment


def confirm_by_clinic(appointment, *, user=None):
    """La clínica valida la cita: `pending`/`rescheduled` → `confirmed`. Y el hold desaparece.

    Es la ÚNICA vía por la que una cita pasa a `confirmed`. Que el paciente diga
    que vendrá no la confirma (ver `register_patient_confirmation`).

    `rescheduled` entra aquí porque no es un estado terminal: es "el agente la
    movió y falta que la clínica la mire". Validarla es precisamente el gesto de
    mirarla, y sin esta puerta una cita movida se quedaría marcada para siempre.

    Una cita en firme no caduca, así que se le quita `hold_expires_at`.
    """
    if appointment.status == Appointment.Status.CONFIRMED:
        return appointment  # idempotente: validar dos veces no es un error

    if appointment.status not in {Appointment.Status.PENDING, Appointment.Status.RESCHEDULED}:
        raise InvalidTransition(
            f'Una cita en estado "{appointment.get_status_display()}" no puede confirmarse.'
        )

    # No se puede poner en firme un hueco que ya está ocupado por otra cita en
    # firme. La regla la decide `BLOCKING_STATUSES`, como en todo lo demás.
    if appointment.professional_id:
        conflicto = Appointment.find_overlap(
            appointment.professional,
            appointment.scheduled_at,
            appointment.get_end_datetime(),
            exclude_pk=appointment.pk,
        )
        if conflicto:
            raise ProfessionalUnavailable(
                f'{appointment.professional} ya tiene otra cita en ese tramo '
                f'({conflicto.scheduled_at:%H:%M}–{conflicto.get_end_datetime():%H:%M}).',
                details={'appointment': str(appointment.pk)},
            )

    previo = appointment.status
    appointment.status = Appointment.Status.CONFIRMED
    appointment.hold_expires_at = None
    appointment.save(update_fields=['status', 'hold_expires_at', 'updated_at'])

    _record_transition(
        appointment,
        previo,
        actor=AppointmentStatusHistory.Actor.STAFF,
        actor_label=(user.get_full_name() or user.email) if user else '',
    )
    # También la que el agente movió y la clínica valida ahora: el paciente la pidió
    # y todavía no sabe que la clínica la tiene en firme.
    _queue_notice(appointment, 'booking_confirmed')
    return appointment


def cancel_appointment(
    appointment,
    *,
    actor=AppointmentStatusHistory.Actor.SYSTEM,
    actor_label='',
    cancelled_by=None,
    notify=None,
):
    """Cancela la cita y libera el hueco. Idempotente.

    Avisa al paciente por WhatsApp solo si la cancela la clínica (`actor=STAFF`):
    el paciente que cancela ya sabe que lo ha hecho, y una cita que caduca sin que
    nadie la hubiera confirmado (`SYSTEM`) nunca llegó a ser suya. `notify` fuerza
    una u otra cosa; el archivado de una ficha lo apaga, porque cancelar sus citas
    es un efecto de ordenar la agenda y no un mensaje que el staff pretenda mandar.
    """
    if appointment.status == Appointment.Status.CANCELLED:
        return appointment

    previo = appointment.status
    appointment.status = Appointment.Status.CANCELLED
    appointment.cancelled_by = cancelled_by
    appointment.save(update_fields=['status', 'cancelled_by', 'updated_at'])

    _record_transition(appointment, previo, actor=actor, actor_label=actor_label)
    if notify is None:
        notify = actor == AppointmentStatusHistory.Actor.STAFF
    if notify:
        _queue_notice(appointment, 'booking_cancelled')
    # Al personal se le avisa de lo que hacen el agente o el paciente, no de
    # lo que hace la propia clínica ni de la caducidad de un hold (SYSTEM).
    if actor in _ACTORS_TO_ANNOUNCE:
        notify_staff(appointment, 'appointment_cancelled', actor)
    return appointment


#: Campos que dependen de la hora de la cita y dejan de valer cuando se mueve.
_TIME_BOUND_FIELDS = (
    'reminder_24h_sent', 'reminder_24h_sent_at', 'reminder_3h_sent', 'reminder_3h_sent_at',
    'reminder_responded', 'patient_confirmed_at',
)


def _forget_what_was_known_about_the_old_time(appointment):
    """Todo lo que se sabía de la hora VIEJA deja de valer. Devuelve los campos tocados.

    Sin esto, una cita que ya tenía el recordatorio de 24h enviado y se mueve a la
    semana que viene se queda con el flag puesto y NUNCA vuelve a avisar al paciente
    (`pending-reminders` filtra por `reminder_24h_sent=False`). Y el "sí" que dio el
    paciente lo dio para otro día: mantenerlo sería apuntarle una confirmación que
    nunca hizo.
    """
    appointment.reminder_24h_sent = False
    appointment.reminder_24h_sent_at = None
    appointment.reminder_3h_sent = False
    appointment.reminder_3h_sent_at = None
    appointment.reminder_responded = False
    appointment.patient_confirmed_at = None
    return list(_TIME_BOUND_FIELDS)


def reschedule_appointment(
    appointment,
    *,
    scheduled_at,
    actor=AppointmentStatusHistory.Actor.SYSTEM,
    actor_label='',
    require_online_booking: bool = True,
):
    """Mueve una cita viva a otra hora y la deja marcada como `rescheduled`.

    La cita conserva su id y su `confirmation_token`, así que el enlace que el
    paciente ya tenga en el móvil le sigue valiendo: se mueve la cita, no se
    sustituye por otra.

    `rescheduled` NO es terminal ni degrada la cita. Sigue en `LIVE_STATUSES` y en
    `BLOCKING_STATUSES` —ocupa su hueco nuevo, recibe recordatorios y el paciente
    puede cancelarla— y tampoco se le pone hold, así que una cita que ya estaba en
    firme no vuelve a caducar por haberla movido. Lo único que cambia es que queda
    señalada en la agenda hasta que alguien de la clínica la valide
    (`confirm_by_clinic`), que es la forma de que la clínica se entere de que la
    hora no es la que acordó.

    Mover una cita es la misma carrera que crearla: se bloquea el recurso por el
    que se compite (el profesional) y se revalida dentro de la transacción.
    """
    if appointment.status not in LIVE_STATUSES:
        raise InvalidTransition(
            f'Una cita en estado "{appointment.get_status_display()}" ya no puede reprogramarse.'
        )

    hora_anterior = appointment.scheduled_at

    with transaction.atomic():
        lock_agenda(
            clinic=appointment.clinic,
            service=appointment.service,
            professional=appointment.professional,
        )

        cambios = {
            'scheduled_at': scheduled_at,
            'status': Appointment.Status.RESCHEDULED,
        }
        # Recalcula `end_at` desde la duración del servicio y comprueba
        # solapamiento, horario del profesional y ausencias. Arrastrar el `end_at`
        # viejo dejaría un intervalo invertido y la cita ocupando el tramo que no es.
        cambios.update(
            validate_appointment_update(
                appointment, cambios, require_online_booking=require_online_booking
            )
        )

        previo = appointment.status
        for campo, valor in cambios.items():
            setattr(appointment, campo, valor)
        # Una cita movida no vuelve a estar a prueba: si venía en firme, sigue sin
        # caducar; si venía con hold, la reprogramación lo cierra igualmente, que
        # para eso el paciente acaba de hablar con la clínica.
        appointment.hold_expires_at = None

        olvidados = _forget_what_was_known_about_the_old_time(appointment)

        appointment.save(update_fields=[
            'scheduled_at', 'end_at', 'status', 'hold_expires_at', *olvidados, 'updated_at',
        ])

        _record_transition(appointment, previo, actor=actor, actor_label=actor_label)

        # Si lo mueve el paciente (por el agente) ya tiene la respuesta en el chat; si
        # lo mueve la clínica, hay que contárselo, con la hora que tenía.
        if actor == AppointmentStatusHistory.Actor.STAFF:
            _queue_notice(appointment, 'booking_changed', previous_scheduled_at=hora_anterior)
        if actor in _ACTORS_TO_ANNOUNCE:
            notify_staff(appointment, 'appointment_rescheduled', actor)

    return appointment


_UNSET = object()


def update_appointment(
    appointment,
    *,
    notify_patient=True,
    scheduled_at=_UNSET,
    end_at=None,
    professional=_UNSET,
    service=_UNSET,
    notes=_UNSET,
):
    """La clínica modifica una cita viva desde el panel: hora, profesional, servicio y notas.

    Devuelve la cita ya guardada (una instancia releída bajo bloqueo, no la que se
    pasó). Solo cambia lo que se indica; lo que no cambia de verdad se ignora.

    Qué NO hace, a propósito:

    - **No la marca `rescheduled`.** Esa marca avisa a la clínica de lo que el
      *agente* hizo a sus espaldas; quien mueve la cita desde el panel ya lo sabe, y
      una cita en firme no vuelve a estar «por validar» por moverla. El estado se
      conserva (una `pending` sigue `pending`).
    - **No cambia de paciente.** Cuelga historia clínica, consentimientos y
      facturación; es otra operación.
    - **La hora de fin es de la cita, no del servicio.** Con `end_at` explícito manda
      ese. Sin él: si cambia el servicio, el fin se recalcula con su duración; si solo
      se mueve la hora, la cita conserva su duración (una cita alargada a mano no se
      encoge sola); si no cambia ni una cosa ni otra, el fin no se toca.
    - No relaja nada: la misma elegibilidad que el alta (horario, ausencias,
      solapamiento, servicio que presta), con `require_online_booking=False` y sin
      antelación mínima, como el resto de lo que hace el staff.

    Si cambia la hora, lo que se sabía de la vieja deja de valer (recordatorios,
    «sí» del paciente, hold) y, con `notify_patient`, se avisa por WhatsApp
    (`booking_changed`) **solo si la clínica ya se la había confirmado**: a una cita
    `pending` el paciente aún no tiene confirmación de la que avisar de cambio.
    Cambiar solo profesional, servicio o notas no avisa a nadie: el mensaje habla
    de la fecha y la hora.
    """
    with transaction.atomic():
        # Se relee bajo bloqueo: entre que el staff abrió el formulario y lo envió, el
        # paciente puede haberla cancelado, y se escribiría encima de eso.
        appointment = Appointment.objects.select_for_update().get(pk=appointment.pk)
        if appointment.status not in LIVE_STATUSES:
            raise InvalidTransition(
                f'Una cita en estado "{appointment.get_status_display()}" ya no puede modificarse.'
            )

        cambios = {}
        for campo, valor in (
            ('scheduled_at', scheduled_at), ('professional', professional), ('service', service),
        ):
            if valor is not _UNSET and valor != getattr(appointment, campo):
                cambios[campo] = valor
        fin_anterior = appointment.get_end_datetime()
        if end_at is not None and end_at != fin_anterior:
            cambios['end_at'] = end_at
        mueve_la_hora = 'scheduled_at' in cambios
        hora_anterior = appointment.scheduled_at
        notes_cambian = notes is not _UNSET and notes != appointment.notes

        if not cambios and not notes_cambian:
            return appointment

        if cambios:
            lock_agenda(
                clinic=appointment.clinic,
                service=cambios.get('service', appointment.service),
                professional=cambios.get('professional', appointment.professional),
            )
            # Con `scheduled_at` en los cambios, el validador recalcula `end_at`: también
            # hace falta si solo cambia el servicio, porque la duración es otra.
            cambios.setdefault('scheduled_at', appointment.scheduled_at)
            if 'end_at' not in cambios and 'service' not in cambios:
                # Ni fin explícito ni servicio nuevo: se conserva la duración que tenía.
                cambios['end_at'] = cambios['scheduled_at'] + (fin_anterior - appointment.scheduled_at)
            cambios.update(
                validate_appointment_update(appointment, cambios, require_online_booking=False)
            )
            for campo, valor in cambios.items():
                setattr(appointment, campo, valor)
        if notes_cambian:
            appointment.notes = notes

        campos = [*cambios, 'updated_at']
        if notes_cambian:
            campos.append('notes')
        if mueve_la_hora:
            # Mismo criterio que `reschedule_appointment`: la clínica acaba de tocar la cita.
            appointment.hold_expires_at = None
            campos += ['hold_expires_at', *_forget_what_was_known_about_the_old_time(appointment)]
        appointment.save(update_fields=list(dict.fromkeys(campos)))

        if (
            mueve_la_hora
            and notify_patient
            and appointment.status in (Appointment.Status.CONFIRMED, Appointment.Status.RESCHEDULED)
        ):
            _queue_notice(appointment, 'booking_changed', previous_scheduled_at=hora_anterior)

    return appointment


def validate_appointment_update(appointment, changes: dict, *, require_online_booking: bool) -> dict:
    """Valida un cambio sobre una cita YA EXISTENTE y devuelve los campos a escribir.

    La invariante es "ninguna cita VIVA existe sin profesional", no solo "ninguna
    nace sin profesional": una cita no puede quedarse huérfana por un PATCH.

    Aplica la MISMA elegibilidad que el alta (`ineligibility_reason`), con
    `exclude_pk` para que la cita no se compare consigo misma. Lo usan el
    serializer (API y bulk-update) y el admin; ninguno de ellos duplica reglas.

    `changes` son los campos que el cliente quiere cambiar. Devuelve un dict con
    los que hay que escribir además de esos (hoy, el `end_at` recalculado).
    """
    if 'professional' in changes and changes['professional'] is None:
        raise ProfessionalUnavailable(
            'Una cita no puede quedarse sin profesional asignado.',
            details={'appointment': str(appointment.pk)},
        )

    # Campos que mueven o reservan el hueco. Un PATCH que no toca NINGUNO no cambia
    # la disponibilidad, así que no hay nada que revalidar: marcar
    # `reminder_24h_sent` (lo que hace n8n en cada recordatorio) o editar `notes`
    # no debe fallar porque el profesional dejara de ser elegible por otra causa
    # entretanto. Sin esto, n8n no podría marcar el recordatorio como enviado y lo
    # reintentaría en bucle.
    CAMPOS_DE_HUECO = {'scheduled_at', 'end_at', 'professional', 'service', 'status'}
    if not (CAMPOS_DE_HUECO & changes.keys()):
        return {}

    def valor(campo):
        return changes[campo] if campo in changes else getattr(appointment, campo)

    professional = valor('professional')
    clinic = valor('clinic')
    service = valor('service')
    scheduled_at = valor('scheduled_at')
    status = valor('status')

    # Una cita cancelada, completada o no_show ya no ocupa agenda: no tiene
    # sentido revalidar su elegibilidad (y bloquearía cerrar citas antiguas).
    if status not in LIVE_STATUSES:
        return {}

    # Solo si de verdad se MUEVE la hora: confirmar o cancelar una cita que ya
    # está a 1 h no es reservar con poca antelación.
    if (
        require_online_booking
        and 'scheduled_at' in changes
        and changes['scheduled_at'] != appointment.scheduled_at
    ):
        _ensure_enough_notice(clinic, scheduled_at)

    # Si se mueve la hora sin decir la nueva duración, `end_at` se recalcula desde
    # el servicio. Arrastrar el `end_at` viejo daría un intervalo invertido y la
    # validación de solapamiento no encontraría nada.
    if 'end_at' in changes and changes['end_at']:
        end_at = changes['end_at']
    elif 'scheduled_at' in changes:
        duracion = service.booking_duration_minutes if service else DEFAULT_DURATION_MINUTES
        end_at = scheduled_at + timedelta(minutes=duracion)
    else:
        end_at = appointment.end_at or appointment.get_end_datetime()

    if professional is None:
        raise ProfessionalUnavailable(
            'Una cita no puede quedarse sin profesional asignado.',
            details={'appointment': str(appointment.pk)},
        )

    # Mover una cita a un hueco ocupado es la misma carrera que crearla ahí: quien
    # llama debe hacerlo dentro de `atomic()` tras `lock_agenda()`. Ver
    # `AppointmentSerializer.update()`.
    if _overlapping_appointment(professional, scheduled_at, end_at, exclude_pk=appointment.pk):
        raise SlotUnavailable(details={'scheduled_at': scheduled_at.isoformat()})

    validate_professional_for_appointment(
        professional=professional, clinic=clinic, service=service,
        scheduled_at=scheduled_at, end_at=end_at,
        require_online_booking=require_online_booking,
        exclude_pk=appointment.pk,
    )

    return {'end_at': end_at}


# ---------------------------------------------------------------------------
# Motor de disponibilidad
# ---------------------------------------------------------------------------
#
# Toda la lógica de generación de huecos vive aquí. Las views solo orquestan
# (validan query params y serializan la respuesta); los serializers no calculan
# nada.
#
# Los `TimeField` de ProfessionalSchedule son hora LOCAL de la clínica. La
# conversión a instantes absolutos ocurre en `_schedule_windows()`, usando el
# timezone de la clínica sobre la fecha concreta que se consulta: es ahí donde
# se resuelve si ese "9:00" cae en +01:00 o en +02:00.


@dataclass
class ProfessionalAvailability:
    """Resultado del motor para un profesional y una fecha concretos."""

    works_this_day: bool
    slots: list  # datetimes aware, en el timezone de la clínica
    schedule_start: Optional[time] = None  # hora local, primer tramo del día
    schedule_end: Optional[time] = None    # hora local, último tramo del día


def _local_datetime(target_date: date_cls, hour: int, tz: ZoneInfo) -> datetime:
    """Instante correspondiente a `hour:00` hora local de `target_date`."""
    if hour >= 24:
        return datetime.combine(target_date + timedelta(days=1), time(0), tzinfo=tz)
    return datetime.combine(target_date, time(hour), tzinfo=tz)


def _schedule_windows(schedules, target_date: date_cls, tz: ZoneInfo) -> list:
    """Materializa tramos horarios locales como instantes absolutos de esa fecha."""
    return [
        (
            datetime.combine(target_date, schedule.start_time, tzinfo=tz),
            datetime.combine(target_date, schedule.end_time, tzinfo=tz),
        )
        for schedule in schedules
    ]


def _merge_windows(windows: list) -> list:
    """Funde tramos solapados o contiguos en tramos disjuntos y ordenados."""
    merged = []
    for start, end in sorted(windows):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _clamp_windows(windows: list, lower: Optional[datetime], upper: Optional[datetime]) -> list:
    """Interseca los tramos con [lower, upper]. Los tramos que quedan vacíos se descartan."""
    clamped = []
    for start, end in windows:
        if lower is not None:
            start = max(start, lower)
        if upper is not None:
            end = min(end, upper)
        if start < end:
            clamped.append((start, end))
    return clamped


def _busy_intervals(appointments, buffer_minutes: Optional[int] = None) -> list:
    """Intervalos ocupados por citas confirmadas, con el buffer del profesional al final.

    `buffer_minutes` fuerza un buffer único (caso de un solo profesional); si no
    se indica, se usa el de cada profesional de cada cita.
    """
    intervals = []
    for appointment in appointments:
        if buffer_minutes is not None:
            buffer_after = buffer_minutes
        elif appointment.professional_id:
            buffer_after = appointment.professional.buffer_minutes
        else:
            buffer_after = 0
        end = appointment.get_end_datetime() + timedelta(minutes=buffer_after)
        intervals.append((appointment.scheduled_at, end))
    return intervals


def _overlaps_any(start: datetime, end: datetime, intervals: list) -> bool:
    return any(start < other_end and end > other_start for other_start, other_end in intervals)


def _generate_slots(
    windows: list, blocked: list, duration: timedelta, step: timedelta,
    not_before: Optional[datetime] = None,
) -> list:
    """Recorre cada tramo a pasos de `step` y devuelve los huecos que caben enteros.

    `not_before` descarta los que empiezan antes (antelación mínima de reserva).
    """
    slots = []
    for window_start, window_end in windows:
        current = window_start
        while current + duration <= window_end:
            if current >= (not_before or current) and not _overlaps_any(
                current, current + duration, blocked
            ):
                slots.append(current)
            current += step
    return sorted(slots)


def _time_off_intervals(professional, day_start: datetime, day_end: datetime) -> list:
    ausencias = ProfessionalTimeOff.objects.filter(
        professional=professional,
        starts_at__lt=day_end,
        ends_at__gt=day_start,
    )
    return [(time_off.starts_at, time_off.ends_at) for time_off in ausencias]


def _closure_intervals(clinic, day_start: datetime, day_end: datetime) -> list:
    """Tramos en los que la clínica entera está cerrada y que tocan [day_start, day_end)."""
    cierres = ClinicClosure.objects.filter(
        clinic=clinic,
        starts_at__lt=day_end,
        ends_at__gt=day_start,
    )
    return [(cierre.starts_at, cierre.ends_at) for cierre in cierres]


def live_appointments_between(clinic, starts_at: datetime, ends_at: datetime, *, professional=None):
    """Citas de la clínica que ocupan agenda (`BLOCKING_STATUSES`) y pisan [starts_at, ends_at).

    La usan los avisos de cierres y de ausencias para decir cuántas citas ya había dentro
    del tramo. Con `professional`, solo las de esa persona (una ausencia es de uno; un
    cierre, de todos). Solo lee: crear un cierre o una ausencia no cancela ni mueve
    ninguna cita.
    """
    appointments = Appointment.objects.filter(
        clinic=clinic,
        status__in=BLOCKING_STATUSES,
        scheduled_at__lt=ends_at,
    ).filter(
        Q(end_at__gt=starts_at) | Q(end_at__isnull=True, scheduled_at__gte=starts_at)
    )
    if professional is not None:
        appointments = appointments.filter(professional=professional)
    return appointments


def appointments_inside_time_off(professional) -> int:
    """Cuántas citas vivas de esta persona caen dentro de alguna ausencia que aún no ha acabado.

    Una cita que cae en dos ausencias que se solapan cuenta una vez. Solo lee: es lo que se
    dice al guardar el horario para que la clínica las revise, y no toca ninguna.
    """
    pks = set()
    for absence in ProfessionalTimeOff.objects.filter(professional=professional, ends_at__gt=timezone.now()):
        pks.update(
            live_appointments_between(
                professional.clinic, absence.starts_at, absence.ends_at, professional=professional,
            ).values_list('pk', flat=True)
        )
    return len(pks)


def time_off_warning(count: int) -> str:
    """El aviso que se muestra al guardar una ausencia con citas ya dentro."""
    plural = count != 1
    return (
        f'Ojo: ya hay {count} cita{"s" if plural else ""} dentro de una ausencia. '
        f'No se {"han" if plural else "ha"} cancelado ni movido: revísa{"las" if plural else "la"} '
        f'en la lista de ausencias (aviso en ámbar) y avisa a {"los pacientes" if plural else "el paciente"}.'
    )


def _subtract_intervals(windows: list, cuts: list) -> list:
    """Quita de cada tramo lo que pisan los `cuts`; un corte en medio parte el tramo en dos."""
    result = []
    for start, end in windows:
        pieces = [(start, end)]
        for cut_start, cut_end in cuts:
            remaining = []
            for piece_start, piece_end in pieces:
                if cut_end <= piece_start or cut_start >= piece_end:
                    remaining.append((piece_start, piece_end))
                    continue
                if cut_start > piece_start:
                    remaining.append((piece_start, cut_start))
                if cut_end < piece_end:
                    remaining.append((cut_end, piece_end))
            pieces = remaining
        result.extend(pieces)
    return result


def get_professional_availability(
    professional,
    target_date: date_cls,
    duration_minutes: int,
    start_hour: Optional[int] = None,
    end_hour: Optional[int] = None,
) -> ProfessionalAvailability:
    """Huecos libres de un profesional en una fecha concreta.

    El rango del día lo define SIEMPRE el `ProfessionalSchedule` (todos los
    tramos activos de ese día de la semana, para soportar jornada partida).
    `start_hour` / `end_hour` son un filtro opcional que se interseca con ese
    horario, nunca la fuente de verdad del rango.

    Se descartan los huecos que se solapan con una cita CONFIRMADA (más el
    `buffer_minutes` del profesional), los que caen dentro de un
    `ProfessionalTimeOff` o de un `ClinicClosure`, y los que no caben enteros
    dentro de su tramo. Las citas 'pending' NO bloquean: ver `BLOCKING_STATUSES`.
    """
    if not professional.is_active:
        return ProfessionalAvailability(works_this_day=False, slots=[])

    schedules = list(
        ProfessionalSchedule.objects.filter(
            professional=professional,
            day_of_week=target_date.weekday(),
            is_active=True,
        ).order_by('start_time')
    )
    if not schedules:
        return ProfessionalAvailability(works_this_day=False, slots=[])

    tz = ZoneInfo(professional.clinic.timezone)
    windows = _merge_windows(_schedule_windows(schedules, target_date, tz))

    day_start = windows[0][0]
    day_end = windows[-1][1]

    windows = _clamp_windows(
        windows,
        _local_datetime(target_date, start_hour, tz) if start_hour is not None else None,
        _local_datetime(target_date, end_hour, tz) if end_hour is not None else None,
    )

    appointments = Appointment.objects.filter(
        professional=professional,
        scheduled_at__lt=day_end,
        scheduled_at__gte=day_start - timedelta(days=1),
        status__in=BLOCKING_STATUSES,
    ).select_related('service')

    blocked = _busy_intervals(appointments, buffer_minutes=professional.buffer_minutes)
    blocked += _time_off_intervals(professional, day_start, day_end)
    blocked += _closure_intervals(professional.clinic, day_start, day_end)

    slots = _generate_slots(
        windows,
        blocked,
        duration=timedelta(minutes=duration_minutes),
        step=timedelta(minutes=professional.slot_granularity_minutes),
        not_before=booking_cutoff(professional.clinic),
    )

    return ProfessionalAvailability(
        works_this_day=True,
        slots=slots,
        schedule_start=schedules[0].start_time,
        schedule_end=max(schedule.end_time for schedule in schedules),
    )


def get_clinic_available_slots(
    clinic,
    target_date: date_cls,
    duration_minutes: int,
    start_hour: int,
    end_hour: int,
) -> list:
    """Huecos libres de una clínica entera, sin distinguir profesional.

    El rango del día es la unión de los horarios de los profesionales activos de
    la clínica, intersecada con [start_hour, end_hour]. Si la clínica todavía no
    tiene ningún horario configurado, el rango es directamente [start_hour,
    end_hour] — así una clínica recién dada de alta sigue ofreciendo huecos.

    Una cita bloquea el hueco para toda la clínica (comportamiento previo, este
    endpoint no razona por profesional).

    Un `ClinicClosure` quita el hueco para todos. Una `ProfessionalTimeOff` solo
    quita las horas de ESA persona de la unión: si otro profesional trabaja a esa
    hora, el hueco sigue ahí. Antes las ausencias no se restaban aquí y el
    endpoint ofrecía horas que `create_appointment` rechazaba después.
    """
    tz = ZoneInfo(clinic.timezone)
    lower = _local_datetime(target_date, start_hour, tz)
    upper = _local_datetime(target_date, end_hour, tz)

    schedules = list(
        ProfessionalSchedule.objects.filter(
            professional__clinic=clinic,
            professional__is_active=True,
            day_of_week=target_date.weekday(),
            is_active=True,
        ).order_by('start_time')
    )

    if schedules:
        by_professional = {}
        for schedule in schedules:
            by_professional.setdefault(schedule.professional_id, []).append(schedule)

        absences = {}
        day_start = _local_datetime(target_date, 0, tz)
        day_end = _local_datetime(target_date, 24, tz)
        for absence in ProfessionalTimeOff.objects.filter(
            professional_id__in=list(by_professional),
            starts_at__lt=day_end,
            ends_at__gt=day_start,
        ):
            absences.setdefault(absence.professional_id, []).append(
                (absence.starts_at, absence.ends_at)
            )

        # Cada profesional ofrece su horario menos sus ausencias; la clínica ofrece
        # la unión de lo que ofrecen todos.
        windows = []
        for professional_id, own in by_professional.items():
            own_windows = _merge_windows(_schedule_windows(own, target_date, tz))
            windows += _subtract_intervals(own_windows, absences.get(professional_id, []))
        windows = _clamp_windows(_merge_windows(windows), lower, upper)
    else:
        windows = [(lower, upper)]

    if not windows:
        return []

    appointments = Appointment.objects.filter(
        clinic=clinic,
        scheduled_at__lt=windows[-1][1],
        scheduled_at__gte=windows[0][0] - timedelta(days=1),
        status__in=BLOCKING_STATUSES,
    ).select_related('service', 'professional')

    blocked = _busy_intervals(appointments)
    blocked += _closure_intervals(clinic, windows[0][0], windows[-1][1])

    return _generate_slots(
        windows,
        blocked,
        duration=timedelta(minutes=duration_minutes),
        step=timedelta(minutes=duration_minutes),
        not_before=booking_cutoff(clinic),
    )
