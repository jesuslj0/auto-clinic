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

from agent.models import ChatMessage, WhatsAppTemplate
from agent.services import TEMPLATES_OPTED_OUT, get_or_create_session, send_staff_template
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
    if not has_whatsapp(clinic):
        return 'La clínica no tiene WhatsApp conectado.'
    if active_template(clinic, Purpose.CONVERSATION_START) is None:
        return (
            'La clínica no tiene activa una plantilla de «inicio de conversación» '
            '(Agente → Plantillas → «Usar como inicio de conversación»).'
        )
    return ''


def start_conversation(patient) -> tuple:
    """Manda la plantilla de inicio de conversación al paciente. Devuelve `(sesión, mensaje)`.

    Lanza `ValueError` con una frase para el personal si no se puede, o `WhatsAppError`
    si Meta lo rechaza (el mensaje `failed` queda en el hilo).
    """
    problem = conversation_start_blocker(patient)
    if problem:
        raise ValueError(problem)
    clinic = patient.clinic
    template = active_template(clinic, Purpose.CONVERSATION_START)
    try:
        values = resolve_values(
            Purpose.CONVERSATION_START, Context(patient=patient, clinic=clinic),
            template.variable_map, template.variables,
        )
    except MissingTemplateField as exc:
        raise ValueError(f'No se envía con un hueco vacío. {exc}') from exc

    session = get_or_create_session(clinic, patient.phone)
    if session.patient_id is None:
        session.patient = patient
        session.save(update_fields=['patient', 'updated_at'])
    message = send_staff_template(session=session, template=template, params=values)
    return session, message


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
