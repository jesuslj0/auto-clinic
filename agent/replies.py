"""A qué contesta el paciente cuando escribe: la plantilla que tenía delante, no una suposición.

Un «sí» o un «no» sueltos solo significan algo si se sabe qué se le preguntó, y el agente de
n8n no lo sabe: las plantillas las manda Django y no pasan por su memoria. Aquí se resuelve
mirando el hilo, y `should-reply` se lo entrega ya hecho (`reply_context`).

Lo que se decide sin LLM es solo lo inequívoco, un mensaje que es *exactamente* una de esas
palabras y que va *justo detrás* de la plantilla:

- «SÍ» a un recordatorio → queda confirmado (`confirm_from_reply`), aunque el agente esté en
  pausa. No toca el estado de la cita: ver `register_patient_confirmation`.
- «NO» a un recordatorio → **nunca cancela solo**: libera un hueco y el paciente puede querer
  cambiar el día. Se le dice al agente, que pregunta, y se avisa al personal por si el
  paciente no vuelve a contestar (`Kind.REMINDER_DECLINED`).
- «NO» a un inicio de conversación → baja (`agent.conversation_starts`).

Cualquier otra cosa («vale», «puede», un 👍, dos recordatorios seguidos) la aclara el agente.
"""
import logging
from datetime import datetime, timedelta

from django.utils import timezone

from agent.conversation_starts import is_opt_out_reply, normalize_reply
from agent.models import ChatMessage

logger = logging.getLogger(__name__)

REMINDER = 'reminder_24h'
CONVERSATION_START = 'conversation_start'

#: Mensajes seguidos del paciente que se leen como una sola respuesta («sí» y «gracias»). n8n los
#: agrupa igual (espera unos segundos) y pregunta con el último: hay que mirar el primero.
BURST = timedelta(seconds=60)

YES_REPLIES = {
    'si', 'si si', 'si gracias', 'si confirmo', 'si confirmo la cita', 'si confirmada', 'si confirmado',
    'confirmo', 'confirmo la cita', 'confirmada', 'confirmado', 'si alli estare', 'si ahi estare',
}
NO_REPLIES = {
    'no', 'no gracias', 'no puedo', 'no puedo ir', 'no podre', 'no podre ir', 'no voy a poder',
    'no voy a poder ir', 'no ire', 'no confirmo',
}


def _is_reminder(message) -> bool:
    return isinstance(message.raw, dict) and message.raw.get('kind') == REMINDER


def _live_appointment(session, message):
    """La cita de ese recordatorio si sigue en pie y a la misma hora, o `None`."""
    from appointments.models import LIVE_STATUSES, Appointment

    appointment = (
        Appointment.objects.select_related('service', 'patient', 'professional__user', 'clinic')
        .filter(
            pk=message.raw.get('appointment_id'), clinic_id=session.clinic_id,
            status__in=LIVE_STATUSES, scheduled_at__gt=timezone.now(),
        )
        .first()
    )
    if appointment is None:
        return None
    # Movida después del recordatorio: un «sí» a la hora vieja no vale para la nueva.
    if datetime.fromisoformat(message.raw['scheduled_at']) != appointment.scheduled_at:
        return None
    return appointment


def _asked_before(session, inbound) -> list:
    """Los mensajes salientes que van justo delante de `inbound`, sin nada del paciente en medio."""
    asked = []
    earlier = (
        session.messages.filter(created_at__lte=inbound.created_at)
        .exclude(pk=inbound.pk)
        .order_by('-created_at', '-id')[:10]
    )
    for message in earlier:
        if message.direction == ChatMessage.Direction.INBOUND:
            break
        if message.status != ChatMessage.Status.FAILED:
            asked.append(message)
    return asked


def _direct_appointments(session, inbound) -> list:
    """Citas de los recordatorios a los que `inbound` contesta directamente.

    Si lo último que leyó el paciente no es un recordatorio, ninguna. Si le llegaron varios
    seguidos (dos citas, o un familiar que gestiona a dos personas), todas: no se adivina cuál.
    """
    asked = _asked_before(session, inbound)
    if not asked or not _is_reminder(asked[0]):
        return []
    found = {}
    for message in asked:
        if _is_reminder(message):
            appointment = _live_appointment(session, message)
            if appointment is not None:
                found[appointment.pk] = appointment
    return list(found.values())


def _answer(body) -> str:
    text = normalize_reply(body)
    if text in YES_REPLIES:
        return 'yes'
    return 'no' if text in NO_REPLIES else ''


def confirm_from_reply(session, inbound):
    """Apunta la confirmación si `inbound` es un «SÍ» a UN recordatorio. Devuelve la cita o `None`."""
    if _answer(inbound.body) != 'yes':
        return None
    appointments = _direct_appointments(session, inbound)
    if len(appointments) != 1:
        return None
    from appointments.services import register_patient_confirmation

    register_patient_confirmation(appointments[0])
    return appointments[0]


def _announce_decline(session, appointments):
    from django.urls import reverse

    from agent.services import session_display_name
    from appointments.reminder_fields import BY_KEY
    from notifications.inbox import Kind, notify

    which = 'de sus citas'
    if len(appointments) == 1:
        appointment = appointments[0]
        which = f'de la cita del {BY_KEY["date"].resolve(appointment)} a las {BY_KEY["time"].resolve(appointment)}'
    notify(
        session.clinic, Kind.REMINDER_DECLINED,
        url=reverse('agent:chat-thread', args=[session.pk]), object_id=session.pk,
        detail=f'{session_display_name(session)} ha respondido que no al recordatorio {which}',
    )


def register_reply(session, inbound):
    """Lo que se apunta al llegar un mensaje: el «SÍ» confirma, el «NO» solo avisa al personal."""
    if confirm_from_reply(session, inbound) is None and _answer(inbound.body) == 'no':
        appointments = _direct_appointments(session, inbound)
        if appointments:
            _announce_decline(session, appointments)


def _burst_start(session):
    """El primero de los últimos mensajes seguidos del paciente, o `None` si no ha escrito."""
    first = last = None
    for message in session.messages.order_by('-created_at', '-id')[:10]:
        if message.direction != ChatMessage.Direction.INBOUND:
            if last is not None:
                break
            continue
        last = last or message
        if last.created_at - message.created_at > BURST:
            break
        first = message
    return first


def _describe(appointment) -> dict:
    from appointments.reminder_fields import BY_KEY

    return {
        'id': str(appointment.pk),
        'patient_name': str(appointment.patient) if appointment.patient_id else appointment.patient_name,
        'service': appointment.service.name if appointment.service_id else '',
        'date': BY_KEY['date'].resolve(appointment),
        'time': BY_KEY['time'].resolve(appointment),
        'confirmed': appointment.patient_confirmed_at is not None,
    }


def _open_reminder(session):
    """La última cita recordada y aún sin responder, para seguir una charla ya empezada sobre ella."""
    message = (
        session.messages.filter(direction=ChatMessage.Direction.OUTBOUND, raw__kind=REMINDER)
        .exclude(status=ChatMessage.Status.FAILED)
        .order_by('-created_at', '-id')
        .first()
    )
    appointment = _live_appointment(session, message) if message is not None else None
    if appointment is None or appointment.patient_confirmed_at is not None:
        return None
    return appointment


def reply_context(session) -> dict:
    """Qué contesta el último mensaje del paciente, listo para n8n.

    - `kind`: `reminder_24h`, `conversation_start` o vacío (nada pendiente).
    - `direct`: si contesta a la plantilla misma; si no, solo hay una cita recordada sin responder.
    - `answer`: `yes` / `no` cuando es inequívoco; vacío = lo interpreta el agente.
    - `appointments`: citas a las que se refiere (varias = hay que preguntar cuál).
    - `opted_out`: acaba de decir que no quiere mensajes; no hay que insistirle.
    """
    context = {'kind': '', 'direct': False, 'answer': '', 'appointments': [], 'opted_out': False}
    inbound = _burst_start(session)
    if inbound is None:
        return context
    if is_opt_out_reply(session, inbound):
        return {**context, 'kind': CONVERSATION_START, 'direct': True, 'answer': 'no', 'opted_out': True}

    appointments = _direct_appointments(session, inbound)
    if appointments:
        return {
            **context, 'kind': REMINDER, 'direct': True, 'answer': _answer(inbound.body),
            'appointments': [_describe(a) for a in appointments],
        }
    appointment = _open_reminder(session)
    if appointment is not None:
        return {**context, 'kind': REMINDER, 'appointments': [_describe(appointment)]}
    return context
