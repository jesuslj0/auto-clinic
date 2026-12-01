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

Se limpia con `clear_handoff_fields()` cuando el staff escribe en el hilo
(`record_message`) o devuelve el hilo al agente (interruptor del panel o PATCH de la API).
"""

import logging
import unicodedata
from dataclasses import dataclass
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from agent.models import ConversationSession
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
    locked.agent_paused = True
    # Una pausa explícita no caduca por inactividad (mismo criterio que el interruptor).
    locked.last_staff_message_at = None
    locked.handoff_reason = reason
    locked.handoff_requested_at = now
    locked.handoff_escalated_at = None
    locked.handoff_professional = professional
    locked.save(update_fields=[
        'agent_paused', 'last_staff_message_at', 'handoff_reason', 'handoff_requested_at',
        'handoff_escalated_at', 'handoff_professional', 'updated_at',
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
    session.handoff_professional = None
    _mark_notifications_read(session)
    return ['handoff_reason', 'handoff_requested_at', 'handoff_escalated_at', 'handoff_professional']


def _mark_notifications_read(session) -> None:
    from notifications.models import Notification

    try:
        Notification.objects.filter(
            kind=Notification.Kind.HANDOFF_REQUESTED, object_id=str(session.pk),
            read_at__isnull=True,
        ).update(read_at=timezone.now())
    except Exception:  # un aviso es un extra: nunca tumba quien contesta al paciente
        logger.exception('No se pudieron marcar como leídos los avisos del hilo %s', session.pk)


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
            detail=f'{prefix} desde hace {minutes} min: {text}',
        )
    return True


def escalate_unanswered_handoffs(now=None) -> int:
    """Avisa a todo el personal de las peticiones que llevan demasiado sin atender. Devuelve cuántas."""
    now = now or timezone.now()
    escalated = 0
    for reason, minutes in settings.HANDOFF_ESCALATION_MINUTES.items():
        pks = list(
            ConversationSession.objects.filter(
                is_test=False,
                clinic__isnull=False,
                handoff_reason=reason,
                handoff_requested_at__lte=now - timedelta(minutes=minutes),
                handoff_escalated_at__isnull=True,
            ).values_list('pk', flat=True)
        )
        for pk in pks:
            try:
                escalated += _escalate_one(pk, now)
            except Exception:
                logger.exception('No se pudo escalar la petición del hilo %s', pk)
    return escalated
