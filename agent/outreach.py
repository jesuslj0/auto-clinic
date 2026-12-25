"""Envíos del personal con plantilla que no cuelgan de una cita: abrir conversación, factura y cuestionario.

Fuera de las 24 h desde el último mensaje del paciente (o si nunca ha escrito) WhatsApp solo
deja mandar una plantilla aprobada. La clínica marca en Agente → Plantillas cuál usar para
cada cosa (`WhatsAppTemplate.purpose`): **sin plantilla marcada, ese envío no existe** y el
panel lo dice. Los datos de cada variable salen de `agent.template_fields`: nada clínico.

Los manda una persona (remitente `staff`, como cualquier plantilla enviada desde el chat), no
el sistema: por eso, cuando el paciente contesta, el agente respeta la pausa de los mensajes
del personal en vez de contestar encima.
"""
import logging

from types import SimpleNamespace

from agent.conversation_starts import deliver_start, needs_quota, start_problem
from agent.models import ChatMessage, ConversationSession, ConversationStart, WhatsAppTemplate
from agent.services import (
    CONTACT_OPTED_OUT,
    TEMPLATES_OPTED_OUT,
    get_or_create_session,
    send_staff_template,
)
from agent.template_fields import Context, MissingTemplateField, resolve_values

logger = logging.getLogger(__name__)

Purpose = WhatsAppTemplate.Purpose


def active_template(clinic, purpose):
    """La plantilla de la clínica para `purpose` si puede enviarse, o `None`."""
    template = clinic.whatsapp_templates.filter(purpose=purpose).first()
    if template is None or template.why_not_automatic() or template.reminder_map_problem():
        return None
    return template


def has_whatsapp(clinic) -> bool:
    return bool(clinic.whatsapp_phone_number_id and clinic.whatsapp_token)


def conversation_start_blocker(patient) -> str:
    """Por qué NO se puede abrir conversación con este paciente (una frase), o '' si se puede."""
    clinic = patient.clinic
    if not patient.phone:
        return 'Este paciente no tiene teléfono.'
    if not patient.whatsapp_messages_enabled:
        return TEMPLATES_OPTED_OUT
    return clinic_start_blocker(clinic)


def clinic_start_blocker(clinic) -> str:
    """Lo que impide a la clínica iniciar cualquier conversación (conexión, plantilla, cupo), o ''."""
    if not has_whatsapp(clinic):
        return 'La clínica no tiene WhatsApp conectado.'
    if active_template(clinic, Purpose.CONVERSATION_START) is None:
        return (
            'La clínica no tiene activa una plantilla de «inicio de conversación» '
            '(Agente → Plantillas → «Usar como inicio de conversación»).'
        )
    return start_problem(clinic)


def _start_values(clinic, template, person) -> list:
    try:
        return resolve_values(
            Purpose.CONVERSATION_START, Context(patient=person, clinic=clinic),
            template.variable_map, template.variables,
        )
    except MissingTemplateField as exc:
        raise ValueError(f'No se envía con un hueco vacío. {exc}') from exc


def start_preview(clinic) -> str:
    """El mensaje que recibiría un contacto, con un nombre de muestra. '' si no hay plantilla o dato."""
    template = active_template(clinic, Purpose.CONVERSATION_START)
    if template is None:
        return ''
    try:
        return template.full_text(
            _start_values(clinic, template, SimpleNamespace(first_name='Ana', last_name='Pérez'))
        )
    except ValueError:
        return ''


def start_conversation(patient, *, user=None) -> tuple:
    """Manda la plantilla de inicio de conversación al paciente. Devuelve `(sesión, mensaje)`.

    Lanza `ValueError` con una frase para el personal si no se puede, o `WhatsAppError`
    si Meta lo rechaza (el mensaje `failed` queda en el hilo).
    """
    problem = conversation_start_blocker(patient)
    if problem:
        raise ValueError(problem)
    clinic = patient.clinic
    template = active_template(clinic, Purpose.CONVERSATION_START)
    values = _start_values(clinic, template, patient)

    session = get_or_create_session(clinic, patient.phone)
    if session.patient_id is None:
        session.patient = patient
        session.save(update_fields=['patient', 'updated_at'])
    message = deliver_start(
        session=session, template=template, params=values,
        origin=ConversationStart.Origin.PATIENT, user=user,
    )
    return session, message


def start_contact_conversation(*, clinic, phone, first_name, last_name='', origin, user=None) -> tuple:
    """Abre conversación con alguien **sin ficha**. Devuelve `(sesión, mensaje)`.

    `phone` va normalizado y quien llama ya ha descartado que sea de un paciente. No crea
    ficha: solo el hilo, con el nombre que apuntó el personal. Mismos errores que
    `start_conversation`.
    """
    if origin not in ConversationStart.CONTACT_ORIGINS:
        raise ValueError('Indica de qué conoce a la clínica.')
    problem = clinic_start_blocker(clinic)
    if problem:
        raise ValueError(problem)
    existing = ConversationSession.objects.filter(clinic=clinic, phone=phone).first()
    if existing is not None:
        if existing.is_test:
            raise ValueError('Ese teléfono es el del chat de pruebas del agente.')
        if existing.templates_opted_out:
            raise ValueError(CONTACT_OPTED_OUT)
        problem = start_problem(clinic, existing)
        if problem:
            raise ValueError(problem)

    template = active_template(clinic, Purpose.CONVERSATION_START)
    values = _start_values(clinic, template, SimpleNamespace(first_name=first_name, last_name=last_name))
    session = get_or_create_session(clinic, phone)
    session.contact_name = f'{first_name} {last_name}'.strip()
    session.save(update_fields=['contact_name', 'updated_at'])
    message = deliver_start(
        session=session, template=template, params=values, origin=origin, user=user,
    )
    return session, message


def thread_start_blocker(session) -> str:
    """Por qué el selector de plantillas de este hilo no puede enviar ahora, o ''.

    Solo si la persona nunca ha escrito: entonces cualquier plantilla elegida a mano abre
    conversación y va contra el cupo. Si ya escribió alguna vez, es seguir un hilo.
    """
    if session is None or session.clinic is None or not needs_quota(session):
        return ''
    return start_problem(session.clinic, session)


def send_thread_template(*, session, template, params, user=None) -> ChatMessage:
    """La plantilla que el personal elige en el chat, contra el cupo cuando abre conversación."""
    if needs_quota(session) and session.clinic_id:
        return deliver_start(
            session=session, template=template, params=params,
            origin=ConversationStart.Origin.THREAD, user=user,
        )
    return send_staff_template(session=session, template=template, params=params)


def send_invoice_template(*, invoice, link, url) -> ChatMessage:
    """Manda la factura con la plantilla de «envío de factura» (ventana cerrada o sin conversación).

    Mismas reglas que el texto libre del enlace (`billing.share.whatsapp_text`): nombre de pila,
    clínica, número y enlace, nunca servicios ni importe. Lanza `ValueError` o `WhatsAppError`.
    """
    clinic = invoice.clinic
    patient = invoice.patient
    if patient is None or not patient.phone:
        raise ValueError('El paciente no tiene teléfono.')
    if not patient.whatsapp_messages_enabled:
        raise ValueError(TEMPLATES_OPTED_OUT)
    if not has_whatsapp(clinic):
        raise ValueError('La clínica no tiene WhatsApp conectado.')
    template = active_template(clinic, Purpose.INVOICE_SHARE)
    if template is None:
        raise ValueError('La clínica no tiene activa una plantilla de «envío de factura».')
    try:
        values = resolve_values(
            Purpose.INVOICE_SHARE,
            Context(patient=patient, clinic=clinic, invoice=invoice, link=link, url=url),
            template.variable_map, template.variables,
        )
    except MissingTemplateField as exc:
        raise ValueError(f'No se envía con un hueco vacío. {exc}') from exc
    session = get_or_create_session(clinic, patient.phone)
    if session.patient_id is None:
        session.patient = patient
        session.save(update_fields=['patient', 'updated_at'])
    return send_staff_template(session=session, template=template, params=values)



def form_template_blocker(patient) -> str:
    """Por qué NO se puede mandar el enlace de la ficha con plantilla (una frase), o '' si se puede."""
    if not patient.phone:
        return 'Este paciente no tiene teléfono.'
    if not patient.whatsapp_messages_enabled:
        return TEMPLATES_OPTED_OUT
    clinic = patient.clinic
    if not has_whatsapp(clinic):
        return 'La clínica no tiene WhatsApp conectado.'
    if active_template(clinic, Purpose.FORM_SHARE) is None:
        return 'La clínica no tiene activa una plantilla de «envío de cuestionario».'
    return ''


def send_form_template(*, link, url) -> ChatMessage:
    """Manda el enlace de la ficha con la plantilla de «envío de cuestionario».

    Para la ventana cerrada o sin conversación. Ni qué cuestionario ni qué se firma:
    solo lo que diga la plantilla y el enlace. Lanza `ValueError` o `WhatsAppError`.
    """
    patient = link.patient
    problem = form_template_blocker(patient)
    if problem:
        raise ValueError(problem)
    clinic = patient.clinic
    template = active_template(clinic, Purpose.FORM_SHARE)
    try:
        values = resolve_values(
            Purpose.FORM_SHARE, Context(patient=patient, clinic=clinic, link=link, url=url),
            template.variable_map, template.variables,
        )
    except MissingTemplateField as exc:
        raise ValueError(f'No se envía con un hueco vacío. {exc}') from exc
    session = get_or_create_session(clinic, patient.phone)
    if session.patient_id is None:
        session.patient = patient
        session.save(update_fields=['patient', 'updated_at'])
    return send_staff_template(session=session, template=template, params=values)
