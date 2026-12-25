"""Cupo y registro de las plantillas que abren conversación con quien nunca ha escrito.

Vale igual para un paciente con ficha que para un contacto sin ella: cuestan lo mismo y
arriesgan lo mismo ante Meta, así que comparten contador. No cuentan los recordatorios y
avisos de cita, la factura ni el cuestionario: responden a algo que el paciente ya tiene en
marcha y un cupo agotado no puede dejarlos sin salir.

Reglas:

- **Cupo por clínica**, al mes y al día (`Clinic.conversation_start_*_limit`, en la zona
  horaria de la clínica; 0 = no se puede). Solo lo cambia la plataforma, en el admin. El
  diario existe porque Meta limita los destinatarios cada 24 h: gastarlo aquí dejaría sin
  salir los recordatorios.
- **Una vez por persona**: si no contesta, no se le repite hasta `RETRY_AFTER`.
- **Lo que Meta rechaza no gasta cupo** (mensaje `failed`, también si falla después).
- Todo envío deja un `ConversationStart` con quién lo mandó y de dónde salió el contacto.
"""
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from django.db import transaction
from django.utils import timezone

from agent.models import ChatMessage, ConversationStart
from core.models import Clinic

#: Cuánto se espera para volver a escribir a quien no contestó.
RETRY_AFTER = timedelta(days=90)

#: Respuestas que, tal cual y como contestación a la plantilla, son una baja.
OPT_OUT_REPLIES = {
    'no', 'no gracias', 'no quiero', 'no me interesa', 'no me escribais', 'no me escriban',
    'no me escribas', 'no me escribais mas', 'no me escriban mas', 'baja', 'stop',
}


class ConversationStartBlocked(ValueError):
    """No se puede abrir la conversación; el texto es una frase para el personal."""


@dataclass(frozen=True)
class Quota:
    monthly_limit: int
    daily_limit: int
    used_month: int
    used_today: int

    @property
    def remaining_month(self) -> int:
        return max(0, self.monthly_limit - self.used_month)

    @property
    def remaining_today(self) -> int:
        return min(self.remaining_month, max(0, self.daily_limit - self.used_today))

    @property
    def problem(self) -> str:
        if not self.monthly_limit or not self.daily_limit:
            return 'La clínica no tiene activado el inicio de conversaciones.'
        if not self.remaining_month:
            return (
                f'Se ha agotado el cupo de este mes ({self.monthly_limit} conversaciones iniciadas). '
                'Se renueva el día 1.'
            )
        if not self.remaining_today:
            return f'Se ha alcanzado el máximo de hoy ({self.daily_limit} conversaciones iniciadas). Sigue mañana.'
        return ''


def _counted(queryset):
    """Los que gastan cupo: todos menos los que no llegaron a salir."""
    return queryset.exclude(message__status=ChatMessage.Status.FAILED)


def quota_for(clinic, *, now=None) -> Quota:
    local = timezone.localtime(now or timezone.now(), ZoneInfo(clinic.timezone))
    # Con `datetime(...)` y no restando horas: el día del cambio de hora no dura 24.
    today = datetime(local.year, local.month, local.day, tzinfo=local.tzinfo)
    starts = _counted(ConversationStart.objects.filter(clinic=clinic))
    return Quota(
        monthly_limit=clinic.conversation_start_monthly_limit,
        daily_limit=clinic.conversation_start_daily_limit,
        used_month=starts.filter(created_at__gte=today.replace(day=1)).count(),
        used_today=starts.filter(created_at__gte=today).count(),
    )


def retry_problem(session, *, now=None) -> str:
    """Por qué no se puede volver a escribir a esta persona todavía, o ''."""
    last = _counted(ConversationStart.objects.filter(session=session)).order_by('-created_at').first()
    if last is None or (session.last_interaction and session.last_interaction > last.created_at):
        return ''
    retry_at = last.created_at + RETRY_AFTER
    if (now or timezone.now()) >= retry_at:
        return ''
    zone = ZoneInfo(session.clinic.timezone)
    return (
        f'Ya se le escribió el {timezone.localtime(last.created_at, zone):%d/%m/%Y} y no ha contestado. '
        f'No se le puede repetir hasta el {timezone.localtime(retry_at, zone):%d/%m/%Y}.'
    )


def start_problem(clinic, session=None) -> str:
    """Primera razón (persona, luego cupo) por la que no se puede abrir conversación, o ''."""
    return (retry_problem(session) if session is not None else '') or quota_for(clinic).problem


def needs_quota(session) -> bool:
    """Si una plantilla elegida a mano en este hilo abre conversación: nunca ha escrito."""
    return session.last_interaction is None


def deliver_start(*, session, template, params, origin, user=None) -> ChatMessage:
    """Reserva el cupo, manda la plantilla y deja constancia.

    La reserva va con la clínica bloqueada, para que dos personas a la vez no se salten el
    límite; el envío, fuera de esa transacción (no se espera a Meta con filas bloqueadas).
    Lanza `ConversationStartBlocked`, `ValueError` o `WhatsAppError`.
    """
    from agent.services import send_staff_template

    with transaction.atomic():
        # `no_key`: no estorba a quien inserta filas que apuntan a la clínica.
        clinic = Clinic.objects.select_for_update(no_key=True).get(pk=session.clinic_id)
        problem = start_problem(clinic, session)
        if problem:
            raise ConversationStartBlocked(problem)
        start = ConversationStart.objects.create(
            clinic=clinic, session=session, origin=origin, sent_by=user,
        )
    try:
        message = send_staff_template(
            session=session, template=template, params=params,
            extra_raw={'conversation_start': start.pk},
        )
    except Exception:
        # Si llegó a registrarse, queda enlazado (y `failed` no cuenta); si no, no hubo envío.
        failed = ChatMessage.objects.filter(
            session=session, raw__conversation_start=start.pk
        ).first()
        if failed is None:
            start.delete()
        else:
            start.message = failed
            start.save(update_fields=['message'])
        raise
    start.message = message
    start.save(update_fields=['message'])
    return message


def normalize_reply(text) -> str:
    plain = unicodedata.normalize('NFKD', text or '').encode('ascii', 'ignore').decode().lower()
    return ' '.join(re.sub(r'[^a-z ]', ' ', plain).split())


def is_opt_out_reply(session, message) -> bool:
    """Si `message` es un «NO» que contesta a la plantilla de inicio.

    Solo si lo último del hilo antes de él es esa plantilla: un «no» a un recordatorio de
    cita o a una pregunta del agente no es una baja.
    """
    if normalize_reply(message.body) not in OPT_OUT_REPLIES:
        return False
    previous = session.messages.exclude(pk=message.pk).order_by('-created_at', '-id').first()
    return previous is not None and ConversationStart.objects.filter(message=previous).exists()


def set_opted_out(session, opted_out: bool) -> None:
    """Apunta si la persona del hilo quiere plantillas: en su ficha o, sin ella, en el hilo."""
    if session.patient_id:
        patient = session.patient
        if patient.whatsapp_messages_enabled == opted_out:
            patient.whatsapp_messages_enabled = not opted_out
            patient.save(update_fields=['whatsapp_messages_enabled', 'updated_at'])
        return
    session.templates_opted_out_at = timezone.now() if opted_out else None
    session.save(update_fields=['templates_opted_out_at', 'updated_at'])
