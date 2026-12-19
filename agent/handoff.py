"""Petición de atención humana: el paciente pide hablar con una persona, o parece una urgencia.

Quien lo dispara es el agente (herramienta `pedir_humano` de n8n) o la detección
determinista del orquestador, siempre por `POST /api/agent/sessions/handoff/`. Aquí
vive la regla; la vista solo traduce HTTP.

Qué hace, todo en una transacción:

1. **Pausa el agente** en ese hilo (`agent_paused`, la pausa explícita: solo el staff
   la quita). No se devuelve sola al agente: si el paciente pidió a una persona, o
   parecía una urgencia, que el bot retome como si nada es peor que esperar.
2. **Deja el motivo** (`handoff_reason`, `handoff_requested_at`) para pintarlo en la
   lista y en la cabecera del hilo.
3. **Avisa**: a la persona nombrada si el paciente pidió hablar con alguien concreto
   (y la reconocemos sin ambigüedad); a todo el personal en cualquier otro caso. El
   push es genérico; el nombre y el motivo solo van en el panel (`Notification.detail`).

Si pasa el plazo (`settings.HANDOFF_ESCALATION_MINUTES`) y nadie ha escrito en el hilo ni
lo ha devuelto al agente, `escalate_unanswered_handoffs()` (tarea de Celery) avisa a
**todo** el personal, una sola vez: cubre que la persona pedida no esté. Seguir en modo
humano no es contestar, y abrir el hilo tampoco.

**Fuera de horario.** Si la petición entra cuando nadie atiende (noche, festivo, el profesional
de vacaciones), `agent.attention` calcula la próxima apertura: el plazo de escalada y los mensajes
al paciente cuentan desde ahí (`handoff_attend_from`), y a quien debe atenderla se le recuerda
con un aviso a primera hora (`handoff_remind_at`). El aviso del momento sale igualmente.

**Mensaje fijo al paciente.** Si pasado el plazo nadie la ha atendido y la ventana de 24 h sigue
abierta, el sistema le dice (una vez, sin prometer cuándo): en una urgencia, que siga el 112 si es
una emergencia; en una petición, que su mensaje sigue pendiente y el equipo está avisado.

Se limpia con `clear_handoff_fields()` cuando el staff escribe en el hilo
(`record_message`) o devuelve el hilo al agente (interruptor del panel o PATCH de la API).
"""

import logging
import unicodedata
from dataclasses import dataclass
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models.functions import Coalesce
from django.urls import reverse
from django.utils import timezone

from agent.attention import next_attention_start
from agent.models import AgentProfile, ConversationSession
from agent.realtime import broadcast_session

logger = logging.getLogger(__name__)

Reason = ConversationSession.HandoffReason

#: Palabras que acompañan a un nombre («la doctora Pérez», «con el Dr. López») y no lo identifican.
_NAME_NOISE = frozenset({
    'el', 'la', 'con', 'de', 'del', 'don', 'dona', 'dna', 'dr', 'dra', 'doctor', 'doctora',
    'd', 'sr', 'sra', 'senor', 'senora', 'profesional',
})

#: Mismo nivel de importancia, de menor a mayor: pedir hablar con alguien < urgencia.
_SEVERITY = {Reason.REQUESTED_HUMAN: 1, Reason.URGENT: 2}


@dataclass
class HandoffResult:
    session: ConversationSession
    reason: str
    #: Profesional reconocido a partir de lo que dijo el paciente, o None.
    professional: object = None
    #: Ya había una petición pendiente igual o más grave: no se ha vuelto a avisar.
    already_pending: bool = False


def _tokens(text) -> set[str]:
    folded = unicodedata.normalize('NFKD', str(text or '')).encode('ascii', 'ignore').decode().lower()
    cleaned = ''.join(ch if ch.isalnum() else ' ' for ch in folded)
    return {t for t in cleaned.split() if t and t not in _NAME_NOISE}


def resolve_professional(clinic, name):
    """Profesional activo de la clínica al que se refiere `name`, o None si no hay uno solo.

    Todas las palabras del nombre dicho han de estar en el nombre del profesional
    (sin tildes ni tratamiento): «Pérez» sirve si solo hay una Pérez; si hay dos, o
    ninguna, devuelve None y el aviso va a todo el personal en vez de a una persona
    equivocada. Nunca se adivina.
    """
    wanted = _tokens(name)
    if not wanted or clinic is None:
        return None
    from appointments.models import Professional

    candidates = Professional.objects.filter(
        clinic=clinic, is_active=True, user__is_active=True
    ).select_related('user')
    matches = [
        p for p in candidates
        if wanted <= _tokens(f'{p.user.first_name} {p.user.last_name}')
    ]
    return matches[0] if len(matches) == 1 else None


def _who(session) -> str:
    from agent.services import session_display_name

    return session_display_name(session)


def _request_detail(session, reason, professional) -> str:
    who = _who(session)
    if professional is not None:
        text = f'{who} pide hablar con {professional.display_name}'
    else:
        text = f'{who} necesita hablar contigo'
    if reason == Reason.URGENT:
        return f'Posible urgencia: {text}'
    return text


def _thread_url(session) -> str:
    return reverse('agent:chat-thread', args=[session.pk])


def attention_times(clinic, professional, now):
    """`(desde cuándo hay alguien, cuándo recordárselo a quien debe atenderla)`.

    Sin horarios cargados no se inventa nada: se trata como «en horario» (ahora, sin recordatorio).
    El recordatorio solo existe si quien debe atenderla (el profesional pedido, o todo el personal)
    no está ya en horario.
    """
    anyone = next_attention_start(clinic, None, now)
    if anyone is None:
        return now, None
    target = anyone if professional is None else (next_attention_start(clinic, professional, now) or anyone)
    return anyone, (target if target > now + timedelta(minutes=1) else None)


@transaction.atomic
def request_human_handoff(session, reason, professional_name='') -> HandoffResult:
    """Pasa el hilo a modo humano y avisa al personal. Idempotente.

    Una segunda petición mientras la primera sigue sin atender no vuelve a avisar,
    salvo que suba de gravedad (de «pide hablar con alguien» a «urgencia»).
    """
    from notifications.inbox import notify

    if reason not in Reason.values:
        raise ValueError(f'Motivo no válido: {reason!r}')

    # Fila bloqueada: dos mensajes seguidos del paciente no avisan dos veces.
    locked = ConversationSession.objects.select_for_update(of=('self',)).select_related(
        'clinic', 'patient', 'guardian'
    ).get(pk=session.pk)

    if locked.has_pending_handoff and _SEVERITY[reason] <= _SEVERITY.get(locked.handoff_reason, 0):
        return HandoffResult(
            session=locked, reason=locked.handoff_reason,
            professional=locked.handoff_professional, already_pending=True,
        )

    professional = resolve_professional(locked.clinic, professional_name)
    if professional is None and locked.has_pending_handoff:
        # Sube de gravedad sin nombrar a nadie: se mantiene a quien pidió antes.
        professional = locked.handoff_professional

    now = timezone.now()
    attend_from, remind_at = attention_times(locked.clinic, professional, now)
    locked.agent_paused = True
    # Una pausa explícita no caduca por inactividad (mismo criterio que el interruptor).
    locked.last_staff_message_at = None
    locked.handoff_reason = reason
    locked.handoff_requested_at = now
    locked.handoff_escalated_at = None
    locked.handoff_attend_from = attend_from
    locked.handoff_remind_at = remind_at
    locked.handoff_patient_notified_at = None
    locked.handoff_professional = professional
    locked.save(update_fields=[
        'agent_paused', 'last_staff_message_at', 'handoff_reason', 'handoff_requested_at',
        'handoff_escalated_at', 'handoff_attend_from', 'handoff_remind_at',
        'handoff_patient_notified_at', 'handoff_professional', 'updated_at',
    ])
    broadcast_session(locked)

    if not locked.is_test and locked.clinic is not None:
        notify(
            locked.clinic,
            'handoff_requested',
            url=_thread_url(locked),
            object_id=locked.pk,
            detail=_request_detail(locked, reason, professional),
            only_user=professional.user if professional is not None else None,
            urgent=reason == Reason.URGENT,
        )
    return HandoffResult(session=locked, reason=reason, professional=professional)


def clear_handoff_fields(session) -> list[str]:
    """Borra la petición pendiente en memoria y devuelve los campos a guardar (vacío = no había).

    No guarda: quien la llama ya está guardando la sesión (`record_message`, el
    interruptor del panel). Marca como leídos los avisos de esa petición: ya está
    atendida y no tiene sentido que la campana siga reclamándola.
    """
    if not session.has_pending_handoff:
        return []
    session.handoff_reason = ''
    session.handoff_requested_at = None
    session.handoff_escalated_at = None
    session.handoff_attend_from = None
    session.handoff_remind_at = None
    session.handoff_patient_notified_at = None
    session.handoff_professional = None
    _mark_notifications_read(session)
    return [
        'handoff_reason', 'handoff_requested_at', 'handoff_escalated_at', 'handoff_attend_from',
        'handoff_remind_at', 'handoff_patient_notified_at', 'handoff_professional',
    ]


def _mark_notifications_read(session) -> None:
    from notifications.models import Notification

    try:
        Notification.objects.filter(
            kind=Notification.Kind.HANDOFF_REQUESTED, object_id=str(session.pk),
            read_at__isnull=True,
        ).update(read_at=timezone.now())
    except Exception:  # un aviso es un extra: nunca tumba quien contesta al paciente
        logger.exception('No se pudieron marcar como leídos los avisos del hilo %s', session.pk)


def _ago(minutes) -> str:
    return f'{minutes} min' if minutes < 120 else f'{minutes // 60} h'


def _escalate_one(pk, now) -> bool:
    from notifications.inbox import notify

    with transaction.atomic():
        session = ConversationSession.objects.select_for_update(of=('self',)).select_related(
            'clinic', 'patient', 'guardian', 'handoff_professional__user'
        ).filter(pk=pk).first()
        # Releído con la fila bloqueada: si el staff contestó mientras tanto, no se avisa.
        if (
            session is None or not session.has_pending_handoff
            or session.handoff_escalated_at is not None or session.clinic is None
        ):
            return False
        session.handoff_escalated_at = now
        session.save(update_fields=['handoff_escalated_at', 'updated_at'])

        minutes = max(1, int((now - session.handoff_requested_at).total_seconds() // 60))
        who = _who(session)
        professional = session.handoff_professional
        if professional is not None:
            text = f'{who} pidió hablar con {professional.display_name}'
        else:
            text = f'{who} necesita hablar con una persona'
        prefix = 'Posible urgencia sin atender' if session.handoff_reason == Reason.URGENT else 'Sin atender'
        notify(
            session.clinic,
            'handoff_requested',
            url=_thread_url(session),
            object_id=session.pk,
            detail=f'{prefix} desde hace {_ago(minutes)}: {text}',
            urgent=session.handoff_reason == Reason.URGENT,
        )
    return True


def _due(minutes_by_reason, now, **extra):
    """Peticiones pendientes cuyo plazo (contado desde que hay alguien) ya pasó, por motivo."""
    for reason, minutes in minutes_by_reason.items():
        qs = ConversationSession.objects.annotate(
            attend=Coalesce('handoff_attend_from', 'handoff_requested_at')
        ).filter(
            is_test=False, clinic__isnull=False, handoff_reason=reason,
            attend__lte=now - timedelta(minutes=minutes), **extra,
        )
        yield reason, list(qs.values_list('pk', flat=True))


def escalate_unanswered_handoffs(now=None) -> int:
    """Avisa a todo el personal de las peticiones que llevan demasiado sin atender. Devuelve cuántas."""
    now = now or timezone.now()
    escalated = 0
    for _reason, pks in _due(settings.HANDOFF_ESCALATION_MINUTES, now, handoff_escalated_at__isnull=True):
        for pk in pks:
            try:
                escalated += _escalate_one(pk, now)
            except Exception:
                logger.exception('No se pudo escalar la petición del hilo %s', pk)
    return escalated


def send_deferred_reminders(now=None) -> int:
    """Recuerda a primera hora las peticiones que entraron fuera de horario. Devuelve cuántas."""
    from notifications.inbox import notify

    now = now or timezone.now()
    pks = list(
        ConversationSession.objects.filter(
            is_test=False, clinic__isnull=False, handoff_requested_at__isnull=False,
            handoff_remind_at__lte=now,
        ).values_list('pk', flat=True)
    )
    sent = 0
    for pk in pks:
        try:
            with transaction.atomic():
                session = ConversationSession.objects.select_for_update(of=('self',)).select_related(
                    'clinic', 'patient', 'guardian', 'handoff_professional__user'
                ).filter(pk=pk).first()
                if session is None or not session.has_pending_handoff or session.handoff_remind_at is None:
                    continue
                session.handoff_remind_at = None
                session.save(update_fields=['handoff_remind_at', 'updated_at'])
                professional = session.handoff_professional
                notify(
                    session.clinic,
                    'handoff_requested',
                    url=_thread_url(session),
                    object_id=session.pk,
                    detail=f'Recordatorio: {_request_detail(session, session.handoff_reason, professional)}',
                    only_user=professional.user if professional is not None else None,
                    urgent=session.handoff_reason == Reason.URGENT,
                )
                sent += 1
        except Exception:
            logger.exception('No se pudo recordar la petición del hilo %s', pk)
    return sent


# Mensajes fijos al paciente. Sin servicios, importes ni datos clínicos, sin prometer cuándo y sin
# ningún teléfono: el 112 es el único número que el agente puede dar.
PATIENT_NOTICES = {
    (Reason.URGENT, AgentProfile.AddressForm.TU): (
        'Sigo avisando al equipo de la clínica de tu mensaje. Si es una emergencia, llama al 112 ahora mismo.'
    ),
    (Reason.URGENT, AgentProfile.AddressForm.USTED): (
        'Sigo avisando al equipo de la clínica de su mensaje. Si es una emergencia, llame al 112 ahora mismo.'
    ),
    (Reason.REQUESTED_HUMAN, AgentProfile.AddressForm.TU): (
        'Tu mensaje sigue pendiente de que lo vea una persona del equipo de la clínica, que ya está avisada.'
    ),
    (Reason.REQUESTED_HUMAN, AgentProfile.AddressForm.USTED): (
        'Su mensaje sigue pendiente de que lo vea una persona del equipo de la clínica, que ya está avisada.'
    ),
}


def patient_notice_text(session) -> str:
    form = AgentProfile.for_clinic(session.clinic).address_form
    return PATIENT_NOTICES[(session.handoff_reason, form)]


def _notify_patient_one(pk) -> bool:
    from agent.services import send_system_text

    with transaction.atomic():
        session = ConversationSession.objects.select_for_update(of=('self',)).select_related(
            'clinic', 'patient'
        ).filter(pk=pk).first()
        # Releído con la fila bloqueada: si ya la atendieron, o ya se le avisó, no se manda.
        if (
            session is None or not session.has_pending_handoff or session.clinic is None
            or session.handoff_patient_notified_at is not None
            or not session.can_send_free_text
        ):
            return False
        # Una petición de persona que alguien ya ha leído no necesita este mensaje: ya hay ojos
        # puestos (el aviso a todo el personal sí sigue su curso). Una urgencia lo lleva siempre.
        if session.handoff_reason == Reason.REQUESTED_HUMAN and session.unread_count == 0:
            return False
        text = patient_notice_text(session)
        # Se marca antes de enviar: la llamada a Meta va fuera de la transacción y, si algo
        # falla, el mensaje `failed` queda visible en el hilo; no se reintenta en bucle.
        session.handoff_patient_notified_at = timezone.now()
        session.save(update_fields=['handoff_patient_notified_at', 'updated_at'])
    try:
        send_system_text(session=session, body=text, raw={'handoff_notice': True})
    except Exception:
        logger.exception('No se pudo enviar el mensaje de espera al paciente del hilo %s', pk)
    return True


def send_patient_notices(now=None) -> int:
    """Dice al paciente que su petición sigue pendiente, si nadie la ha atendido. Devuelve cuántos."""
    now = now or timezone.now()
    sent = 0
    for _reason, pks in _due(
        settings.HANDOFF_PATIENT_MESSAGE_MINUTES, now, handoff_patient_notified_at__isnull=True
    ):
        for pk in pks:
            try:
                sent += _notify_patient_one(pk)
            except Exception:
                logger.exception('No se pudo avisar al paciente del hilo %s', pk)
    return sent


def process_pending_handoffs(now=None) -> dict:
    """Todo lo periódico de las peticiones pendientes (lo llama la tarea de Celery)."""
    now = now or timezone.now()
    return {
        'reminded': send_deferred_reminders(now),
        'escalated': escalate_unanswered_handoffs(now),
        'patients_told': send_patient_notices(now),
    }
