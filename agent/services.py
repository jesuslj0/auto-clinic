"""Lógica de escritura del historial de chat.

Vive aquí —y no en el serializer— porque tanto la API que alimenta n8n como
cualquier vista futura del panel deben pasar por el mismo sitio para mantener
coherentes la sesión, sus contadores denormalizados y el hilo de mensajes.
"""

import logging
import os

from django.core.cache import cache
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from agent.models import ChatAttachment, ChatMessage, ConversationSession, WhatsAppTemplate
from agent.realtime import broadcast_message, broadcast_session
from agent.conversation_starts import is_opt_out_reply, set_opted_out
from agent.files import is_chat_audio
from agent.handoff import clear_handoff_fields
from agent.replies import register_reply
from agent.whatsapp import WhatsAppError, send_media, send_template, send_text, send_typing, upload_media
from patients.models import Guardian, Patient
from patients.services import normalize_phone_safe

logger = logging.getLogger(__name__)

PREVIEW_MAX_LENGTH = 280

# Texto que se muestra en la lista de chats cuando el mensaje no es texto.
_NON_TEXT_PREVIEW = {
    ChatMessage.MessageType.IMAGE: '📷 Imagen',
    ChatMessage.MessageType.AUDIO: '🎤 Audio',
    ChatMessage.MessageType.VIDEO: '🎬 Vídeo',
    ChatMessage.MessageType.DOCUMENT: '📄 Documento',
    ChatMessage.MessageType.LOCATION: '📍 Ubicación',
}


def build_preview(message: ChatMessage) -> str:
    """Resumen de una línea del mensaje para la lista de conversaciones."""
    if message.display_body:
        return message.display_body[:PREVIEW_MAX_LENGTH]
    return _NON_TEXT_PREVIEW.get(message.message_type, '')


def patient_chat_access(patient) -> tuple[ConversationSession | None, str]:
    """Qué puede hacer el staff con el chat de un paciente, para la ficha.

    Devuelve `(sesión, estado)`:

    - `no_phone`: la ficha no tiene teléfono; no hay a quién escribir.
    - `never_wrote`: el paciente nunca ha escrito. WhatsApp no deja iniciar la
      conversación con texto libre y no hay nada que leer.
    - `closed`: hay hilo con historial pero la ventana de 24 h está cerrada;
      solo se puede leer.
    - `open`: hay hilo y se puede responder con texto libre.

    Es de solo lectura: no crea conversaciones. El hilo de pruebas del agente
    queda fuera, igual que en la bandeja.
    """
    if not patient.phone:
        return None, 'no_phone'
    session = (
        ConversationSession.objects.filter(
            clinic=patient.clinic, patient=patient, is_test=False, last_message_at__isnull=False
        )
        .order_by(F('last_message_at').desc(), '-updated_at')
        .first()
    )
    if session is None:
        return None, 'never_wrote'
    return session, 'open' if session.can_send_free_text else 'closed'


def get_or_create_session(clinic, phone: str, *, is_test: bool = False) -> ConversationSession:
    """Devuelve la conversación de ese número en esa clínica, creándola si hace falta.

    El teléfono se normaliza a E.164 con las mismas reglas que los pacientes,
    para que `+34600111222`, `600 111 222` y `0034600111222` caigan en el mismo
    hilo en vez de abrir tres.

    `is_test` marca el hilo como banco de pruebas del panel. La marca solo se
    pone, nunca se quita: si el número de prueba escribe luego por WhatsApp de
    verdad, el hilo sigue siendo el de pruebas y no aparece en la bandeja.
    """
    normalized = normalize_phone_safe(phone) or phone.strip()

    session, created = ConversationSession.objects.get_or_create(
        clinic=clinic,
        phone=normalized,
        defaults={'is_test': is_test},
    )
    # Marca no persistida: quien lo necesita (`record_message`, para avisar de una
    # conversación nueva) la lee; el resto de llamadores no cambia.
    session.just_created = created
    if is_test and not session.is_test:
        session.is_test = True
        session.save(update_fields=['is_test'])

    # Vinculamos con la ficha del paciente cuando el número coincide. Se
    # reintenta mientras no haya vínculo: el paciente puede darse de alta
    # después de la primera conversación.
    if session.patient_id is None:
        patient = Patient.objects.filter(clinic=clinic, phone=normalized).first()
        if patient is not None:
            session.patient = patient
            fields = ['patient']
            if session.templates_opted_out_at is not None:
                # Dijo que no antes de tener ficha: desde ahora manda la ficha.
                session.templates_opted_out_at = None
                fields.append('templates_opted_out_at')
                if patient.whatsapp_messages_enabled:
                    patient.whatsapp_messages_enabled = False
                    patient.save(update_fields=['whatsapp_messages_enabled', 'updated_at'])
            session.save(update_fields=fields)
        elif session.guardian_id is None:
            # Sin ficha con ese teléfono: puede ser el de un contacto responsable.
            guardian = Guardian.objects.filter(clinic=clinic, phone=normalized).first()
            if guardian is not None:
                session.guardian = guardian
                session.save(update_fields=['guardian'])

    return session


@transaction.atomic
def record_message(
    *,
    clinic,
    phone: str = '',
    session: ConversationSession | None = None,
    direction: str,
    sender: str,
    body: str = '',
    message_type: str = ChatMessage.MessageType.TEXT,
    media_url: str = '',
    media_mime: str = '',
    wa_message_id: str | None = None,
    status: str = '',
    error_message: str = '',
    raw=None,
    sent_at=None,
) -> ChatMessage:
    """Registra un mensaje en el hilo y actualiza la cabecera de la conversación.

    Idempotente: si `wa_message_id` ya está registrado devuelve el mensaje
    existente sin duplicarlo ni volver a tocar los contadores. Meta reintenta
    la entrega de sus webhooks, así que sin esto el hilo se llena de repetidos.
    """
    session_is_new = False
    if session is None:
        if not phone:
            raise ValueError('Hace falta `phone` o `session` para registrar el mensaje.')
        session = get_or_create_session(clinic, phone)
        session_is_new = bool(getattr(session, 'just_created', False))

    if wa_message_id:
        existing = ChatMessage.objects.filter(wa_message_id=wa_message_id).first()
        if existing is not None:
            return existing

    message = ChatMessage.objects.create(
        clinic=clinic,
        session=session,
        direction=direction,
        sender=sender,
        body=body,
        message_type=message_type,
        media_url=media_url,
        media_mime=media_mime,
        wa_message_id=wa_message_id or None,
        status=status,
        error_message=error_message,
        raw=raw,
        sent_at=sent_at,
    )

    now = timezone.now()
    session.last_message_at = message.sent_at or message.created_at or now
    session.last_message_preview = build_preview(message)

    fields = ['last_message_at', 'last_message_preview']
    if direction == ChatMessage.Direction.INBOUND:
        # F() en vez de sumar en Python: el webhook puede entregar dos mensajes
        # a la vez y la suma tiene que resolverse en la base de datos.
        session.unread_count = F('unread_count') + 1
        if not session.can_send_free_text:
            # La ventana de 24 h estaba cerrada (o nunca se abrió): este mensaje abre
            # una conversación nueva, ya sea porque el paciente escribe de cero o
            # porque contesta a una plantilla. Se olvida lo que dijo el agente la
            # vez anterior; n8n da por «primer mensaje» (aviso de IA y privacidad,
            # bienvenida) el hilo sin `last_response`. Se mira ANTES de actualizar
            # `last_interaction`, así solo el primero de una ráfaga abre sesión.
            data = dict(session.session_data or {})
            data.pop('last_response', None)
            data.pop('last_message', None)
            session.session_data = data
            fields.append('session_data')
        session.last_interaction = now
        fields += ['unread_count', 'last_interaction']
    elif sender == ChatMessage.Sender.STAFF:
        # Abre la pausa temporal del agente: si contesta una persona, el bot se
        # aparta hasta que pase el plazo de inactividad de la clínica.
        session.last_staff_message_at = now
        fields += ['last_staff_message_at']
        # Una persona ha contestado: la petición de atención humana, si había, queda atendida.
        fields += clear_handoff_fields(session)

    session.save(update_fields=fields + ['updated_at'])
    # Tras un F(), el atributo guarda la expresión y no el número: lo recargamos
    # para que quien reciba el mensaje pueda leer el contador.
    session.refresh_from_db(fields=['unread_count'])

    broadcast_message(message)
    broadcast_session(session)
    if direction == ChatMessage.Direction.INBOUND and not session.is_test:
        if is_opt_out_reply(session, message):
            set_opted_out(session, True)
        else:
            register_reply(session, message)
    if direction == ChatMessage.Direction.INBOUND and not session.is_test:
        _notify_inbound(clinic, session, new=session_is_new)
    return message


def _notify_inbound(clinic, session, *, new):
    """Aviso al personal de un mensaje entrante.

    Título/cuerpo genéricos (los del push); el nombre va solo en `detail`, para el
    panel. Nunca el contenido del mensaje.
    """
    from django.urls import reverse

    from notifications.inbox import notify

    who = session_display_name(session)
    notify(
        clinic,
        'chat_new' if new else 'chat_message',
        url=reverse('agent:chat-thread', args=[session.pk]),
        object_id=session.pk,
        detail=f'{who} ha escrito por primera vez' if new else f'{who} te ha enviado un mensaje',
    )


def session_display_name(session) -> str:
    """Nombre con el que el panel conoce el hilo: ficha, contacto o, si no, el teléfono."""
    if session.patient_id:
        return str(session.patient)
    if session.guardian_id:
        return f'{session.guardian.first_name} {session.guardian.last_name}'.strip() or session.phone
    if session.contact_name:
        return session.contact_name
    # Sin ficha ni contacto: el número es lo único que identifica el hilo; sin el «+34».
    from patients.templatetags.patient_extras import local_phone
    return local_phone(session.phone) or 'Un contacto'


def resolve_test_phone(clinic) -> str:
    """Teléfono con el que el panel simula ser el paciente de prueba.

    Se usa el del paciente de prueba para que el agente lo reconozca; sin uno
    configurado queda un literal que no colisiona con ningún número real.
    """
    test_patient = clinic.test_patient
    return (test_patient.phone if test_patient and test_patient.phone else '') or 'panel-test'


def get_test_session(clinic) -> ConversationSession | None:
    """Hilo de pruebas de la clínica, si ya se ha usado el chat del panel."""
    phone = resolve_test_phone(clinic)
    normalized = normalize_phone_safe(phone) or phone.strip()
    return ConversationSession.objects.filter(
        clinic=clinic, phone=normalized, is_test=True
    ).first()


def mark_session_read(session: ConversationSession) -> None:
    """Pone a cero los no leídos y sella los mensajes entrantes pendientes."""
    now = timezone.now()
    # En bloque a propósito: `read_at` está excluido de la auditoría (ver
    # `AgentConfig.ready`), así que este `update()` no se salta nada.
    session.messages.filter(
        direction=ChatMessage.Direction.INBOUND, read_at__isnull=True
    ).update(read_at=now)
    ConversationSession.objects.filter(pk=session.pk).update(unread_count=0)
    session.unread_count = 0
    broadcast_session(session)


def send_staff_message(*, session: ConversationSession, body: str) -> ChatMessage:
    """Envía por WhatsApp un mensaje escrito por una persona y lo deja en el hilo.

    Va directo a la Cloud API en lugar de pasar por n8n: si el bot está caído,
    la clínica tiene que poder seguir hablando con sus pacientes.

    El mensaje se registra siempre, salga o no. Si Meta lo rechaza queda como
    `failed` con el motivo, para que en el panel se vea que no llegó en vez de
    aparentar que sí.
    """
    return _send_free_text(session=session, body=body, sender=ChatMessage.Sender.STAFF)


def send_system_text(*, session: ConversationSession, body: str, raw=None) -> ChatMessage:
    """Como `send_staff_message`, pero lo manda el sistema (sender `agent`), no una persona.

    Un mensaje de `staff` abre la pausa del agente y da por atendida la petición de atención
    humana; uno automático no puede hacer ninguna de las dos cosas. Es lo que usan los mensajes
    fijos al paciente (`agent.handoff`). Solo texto libre: exige la ventana de 24 h abierta.
    """
    return _send_free_text(session=session, body=body, sender=ChatMessage.Sender.AGENT, raw=raw)


def _send_free_text(*, session, body, sender, raw=None) -> ChatMessage:
    body = (body or '').strip()
    if not body:
        raise ValueError('El mensaje no puede estar vacío.')

    if session.clinic is None:
        raise WhatsAppError('Esta conversación no está asociada a ninguna clínica.')

    # Se comprueba antes de registrar nada: fuera de la ventana el envío es
    # imposible, así que no tiene sentido dejar una burbuja fallida en el hilo.
    if not session.can_send_free_text:
        raise WhatsAppError(
            'Han pasado más de 24 horas desde el último mensaje del paciente. '
            'WhatsApp ya no permite responder con texto libre en esta conversación: '
            'envía una plantilla aprobada.'
        )

    message = record_message(
        clinic=session.clinic,
        session=session,
        direction=ChatMessage.Direction.OUTBOUND,
        sender=sender,
        body=body,
        status=ChatMessage.Status.QUEUED,
        raw=raw,
    )

    # La llamada HTTP va fuera de la transacción de `record_message`: mantener
    # abierta una transacción mientras se espera a un tercero es pedir bloqueos.
    try:
        wa_message_id = send_text(session.clinic, session.phone, body)
    except WhatsAppError as exc:
        # `save()` y no `queryset.update()`: el mensaje está en la auditoría y un
        # `update()` se saltaría las señales que la alimentan.
        message.status = ChatMessage.Status.FAILED
        message.error_message = str(exc)
        message.save(update_fields=['status', 'error_message'])
        broadcast_message(message)
        raise

    message.status = ChatMessage.Status.SENT
    message.wa_message_id = wa_message_id or None
    message.sent_at = timezone.now()
    message.save(update_fields=['status', 'wa_message_id', 'sent_at'])
    broadcast_message(message)
    return message


#: Meta rechaza valores de variable con saltos de línea, tabuladores o 4+ espacios
#: seguidos, y con textos larguísimos.
TEMPLATE_PARAM_MAX_LENGTH = 200

#: El personal lo lee al intentar mandar una plantilla a quien dijo que no.
TEMPLATES_OPTED_OUT = (
    'El paciente no quiere recibir mensajes por plantilla de WhatsApp (se cambia en su ficha).'
)
CONTACT_OPTED_OUT = (
    'Esta persona no quiere recibir mensajes por plantilla de WhatsApp (se cambia en su chat).'
)


def _send_template(*, session, template, params, sender, extra_raw=None) -> ChatMessage:
    """Núcleo común del envío de una plantilla: valida, registra, envía y sella el resultado.

    Se comprueba antes de registrar nada, para no dejar burbujas fallidas por
    cosas que se sabían de antemano: que sea de la clínica del hilo, que esté
    aprobada y que lleve un valor por cada variable.
    """
    if session.clinic is None:
        raise WhatsAppError('Esta conversación no está asociada a ninguna clínica.')
    if template.clinic_id != session.clinic_id:
        raise ValueError('Esa plantilla no pertenece a esta clínica.')
    if not template.is_sendable:
        raise ValueError('Solo se pueden enviar plantillas aprobadas por Meta.')

    values = [' '.join(str(value).split()) for value in params]
    if len(values) != len(template.variables) or not all(values):
        raise ValueError('Rellena todos los campos de la plantilla antes de enviarla.')
    if any(len(value) > TEMPLATE_PARAM_MAX_LENGTH for value in values):
        raise ValueError(f'Cada campo admite como máximo {TEMPLATE_PARAM_MAX_LENGTH} caracteres.')

    message = record_message(
        clinic=session.clinic,
        session=session,
        direction=ChatMessage.Direction.OUTBOUND,
        sender=sender,
        body=template.full_text(values),
        message_type=ChatMessage.MessageType.TEMPLATE,
        status=ChatMessage.Status.QUEUED,
        raw={
            'template': template.name, 'language': template.language, 'params': values,
            **(extra_raw or {}),
        },
    )

    try:
        wa_message_id = send_template(
            session.clinic, session.phone, template.name, template.language, values
        )
    except WhatsAppError as exc:
        message.status = ChatMessage.Status.FAILED
        message.error_message = str(exc)
        message.save(update_fields=['status', 'error_message'])
        broadcast_message(message)
        raise

    message.status = ChatMessage.Status.SENT
    message.wa_message_id = wa_message_id or None
    message.sent_at = timezone.now()
    message.save(update_fields=['status', 'wa_message_id', 'sent_at'])
    broadcast_message(message)
    return message


def record_unsent_template(
    *, session, template, reason, extra_raw=None, label='Recordatorio de cita'
) -> ChatMessage:
    """Deja en el hilo, como «No enviado», una plantilla que ni se intentó mandar.

    Para cuando el fallo se sabe antes de llamar a Meta (falta un dato de la
    cita): así el staff lo ve en el chat con el motivo, en vez de que el
    recordatorio o el aviso no salga sin que nadie se entere. `label` dice de
    qué se trataba («Aviso de cita cancelada»…).
    """
    return record_message(
        clinic=session.clinic,
        session=session,
        direction=ChatMessage.Direction.OUTBOUND,
        sender=ChatMessage.Sender.AGENT,
        body=f'{label} ({template.name})',
        message_type=ChatMessage.MessageType.TEMPLATE,
        status=ChatMessage.Status.FAILED,
        error_message=reason,
        raw={'template': template.name, 'language': template.language, **(extra_raw or {})},
    )


def send_staff_template(
    *, session: ConversationSession, template: WhatsAppTemplate, params=(), extra_raw=None
) -> ChatMessage:
    """Envía una plantilla aprobada al paciente y la deja en el hilo.

    Es la única vía con la ventana de 24 h cerrada. Mismo criterio que el texto:
    directo a la Cloud API, sin n8n, y el mensaje queda registrado salga o no
    (`failed` con el motivo). En el hilo se guarda el texto ya rellenado, tal
    como lo lee el paciente, y en `raw` qué plantilla y qué valores fueron.
    Si el paciente del hilo no quiere mensajes por plantilla, no se manda nada.
    """
    if session.templates_opted_out:
        raise ValueError(TEMPLATES_OPTED_OUT if session.patient_id else CONTACT_OPTED_OUT)
    return _send_template(
        session=session, template=template, params=params, sender=ChatMessage.Sender.STAFF,
        extra_raw=extra_raw,
    )


def send_automatic_template(
    *, session: ConversationSession, template: WhatsAppTemplate, params, extra_raw=None
) -> ChatMessage:
    """Como `send_staff_template`, pero lo manda el sistema (recordatorios), no una persona.

    Sale con remitente `agent`, no `staff`: un mensaje de staff abre la pausa
    temporal del agente (`last_staff_message_at`), y el paciente que contesta al
    recordatorio se quedaría sin respuesta durante ese plazo.
    """
    return _send_template(
        session=session, template=template, params=params,
        sender=ChatMessage.Sender.AGENT, extra_raw=extra_raw,
    )


def sendable_templates(session: ConversationSession | None) -> list[dict]:
    """Plantillas que el staff puede mandar en este hilo, listas para el selector.

    Solo hacen falta con la ventana cerrada (dentro de ella se escribe libre y
    una plantilla gasta un envío de pago), así que con la ventana abierta no se
    consulta nada.
    """
    if session is None or session.clinic_id is None or session.can_send_free_text:
        return []
    if session.templates_opted_out:
        return []
    templates = session.clinic.whatsapp_templates.filter(status=WhatsAppTemplate.Status.APPROVED)
    return [
        {
            'id': template.pk,
            'name': template.name,
            'category': template.get_category_display(),
            'marketing': template.category == WhatsAppTemplate.Category.MARKETING,
            'header': template.header_text,
            'body': template.body,
            'footer': template.footer,
            'variables': template.variables,
            'examples': template.body_examples,
        }
        for template in templates
        if template.is_sendable
    ]


#: Lo que WhatsApp acepta como imagen (el WebP solo vale como sticker).
_WHATSAPP_IMAGE_TYPES = {'image/jpeg', 'image/png'}

#: Tope de Meta para el pie de una imagen.
MEDIA_CAPTION_MAX_LENGTH = 1024


def send_staff_media(*, session: ConversationSession, file, caption: str = '') -> ChatMessage:
    """Envía por WhatsApp una imagen o un audio del staff y lo deja en el hilo.

    Mismo criterio que `send_staff_message`: directo a la Cloud API, sin pasar
    por n8n, y el mensaje queda registrado salga o no. Esto otro es lo que lo
    distingue:

    - El fichero pasa por la misma validación y limpieza que los que manda un
      paciente (contenido, no extensión; imágenes sin metadatos) y se guarda en
      el bucket privado como `ChatAttachment`. A Meta se le sube **lo guardado**,
      así que lo que ve el paciente es lo que queda en el historial.
    - Si el fichero no es válido no queda nada: mensaje y adjunto se crean en
      la misma transacción.
    - Solo las imágenes admiten texto (como pie de foto); un audio con texto se
      rechaza en vez de perder el texto sin avisar.
    - El agente no se entera: este mensaje no toca su memoria ni va a n8n.
    """
    caption = (caption or '').strip()

    if session.clinic is None:
        raise WhatsAppError('Esta conversación no está asociada a ninguna clínica.')
    if not session.can_send_free_text:
        raise WhatsAppError(
            'Han pasado más de 24 horas desde el último mensaje del paciente. '
            'WhatsApp ya no permite responder con texto libre en esta conversación: '
            'envía una plantilla aprobada.'
        )

    is_audio = is_chat_audio(file)
    if is_audio and caption:
        raise ValueError('Los audios no admiten texto. Envía el texto en un mensaje aparte.')
    if len(caption) > MEDIA_CAPTION_MAX_LENGTH:
        raise ValueError(f'El pie de foto admite como máximo {MEDIA_CAPTION_MAX_LENGTH} caracteres.')

    kind = ChatAttachment.Kind.AUDIO if is_audio else ChatAttachment.Kind.IMAGE
    message_type = ChatMessage.MessageType.AUDIO if is_audio else ChatMessage.MessageType.IMAGE

    with transaction.atomic():
        message = record_message(
            clinic=session.clinic,
            session=session,
            direction=ChatMessage.Direction.OUTBOUND,
            sender=ChatMessage.Sender.STAFF,
            body=caption,
            message_type=message_type,
            status=ChatMessage.Status.QUEUED,
        )
        # Si el fichero no vale, `save()` lanza `ValidationError` y se deshace
        # también el mensaje.
        attachment = ChatAttachment(message=message, kind=kind, file=file)
        attachment.save()
        if kind == ChatAttachment.Kind.IMAGE and attachment.mime_type not in _WHATSAPP_IMAGE_TYPES:
            raise ValueError('WhatsApp solo admite imágenes JPEG o PNG.')

    try:
        with attachment.file.open('rb') as stored:
            content = stored.read()
        extension = os.path.splitext(attachment.file.name)[1]
        media_id = upload_media(session.clinic, content, attachment.mime_type, f'{kind}{extension}')
        wa_message_id = send_media(session.clinic, session.phone, kind, media_id, caption)
    except WhatsAppError as exc:
        message.status = ChatMessage.Status.FAILED
        message.error_message = str(exc)
        message.save(update_fields=['status', 'error_message'])
        broadcast_message(message)
        raise

    message.status = ChatMessage.Status.SENT
    message.wa_message_id = wa_message_id or None
    message.sent_at = timezone.now()
    message.save(update_fields=['status', 'wa_message_id', 'sent_at'])
    broadcast_message(message)
    return message


#: Cada cuánto, como mucho, se repite el «escribiendo…» de una conversación.
#: Meta lo mantiene 25 s: repetirlo a los 20 lo deja encendido mientras alguien
#: siga escribiendo, sin una llamada a Meta por tecla ni por pestaña abierta.
STAFF_TYPING_INTERVAL_SECONDS = 20


def signal_staff_typing(session: ConversationSession) -> bool:
    """Enseña «escribiendo…» al paciente mientras el staff redacta. `True` si salió.

    Nunca lanza: es un adorno, y un fallo de Meta no debe molestar a quien
    escribe (se deja en el log y ya). No se envía nada si:

    - la ventana de 24 h está cerrada (tampoco se podría responder);
    - no hay un mensaje del paciente con id de WhatsApp al que engancharlo
      (Meta lo exige);
    - ya se envió hace menos de `STAFF_TYPING_INTERVAL_SECONDS` en este hilo.

    Ojo: la llamada marca como leído ese mensaje del paciente en su WhatsApp.
    Aquí es verdad —quien escribe la respuesta lo ha leído—.
    """
    if session.clinic is None or not session.can_send_free_text:
        return False

    last_inbound = (
        session.messages
        .filter(direction=ChatMessage.Direction.INBOUND, wa_message_id__isnull=False)
        .exclude(wa_message_id='')
        .order_by('-created_at', '-id')
        .values_list('wa_message_id', flat=True)
        .first()
    )
    if not last_inbound:
        return False

    # `add` solo escribe si la clave no existe: es el candado del intervalo, y
    # dos pestañas del mismo hilo no disparan dos llamadas. Con la caché por
    # defecto (memoria del proceso) el candado es por proceso; con varios
    # procesos se colaría alguna llamada de más, sin más consecuencia.
    if not cache.add(f'agent:staff-typing:{session.pk}', 1, STAFF_TYPING_INTERVAL_SECONDS):
        return False

    try:
        send_typing(session.clinic, last_inbound)
    except WhatsAppError as exc:
        logger.info('No se pudo enviar «escribiendo…» (sesión %s): %s', session.pk, exc)
        return False
    return True


# ---------------------------------------------------------------------------
# Acuses de entrega (webhook `statuses` de Meta)
# ---------------------------------------------------------------------------

#: Orden de los estados de un saliente. Meta no garantiza el orden de llegada
#: (un «read» puede adelantarse a su «delivered») y reintenta sus webhooks, así
#: que un estado solo se aplica si AVANZA: nunca se vuelve de leído a entregado.
_STATUS_RANK = {
    '': 0,
    ChatMessage.Status.QUEUED: 1,
    ChatMessage.Status.SENT: 2,
    ChatMessage.Status.DELIVERED: 3,
    ChatMessage.Status.READ: 4,
}

DELIVERY_STATUSES = (
    ChatMessage.Status.SENT,
    ChatMessage.Status.DELIVERED,
    ChatMessage.Status.READ,
    ChatMessage.Status.FAILED,
)


def apply_delivery_status(*, clinic, wa_message_id: str, status: str, timestamp=None, error: str = ''):
    """Aplica un acuse de WhatsApp a un mensaje saliente de la clínica.

    Devuelve el mensaje, o `None` si no hay ningún saliente de esa clínica con
    ese `wa_message_id` (un acuse de otra clínica cae aquí: no se distingue de
    uno desconocido). Idempotente: repetir el mismo acuse no cambia nada.

    - Las marcas de tiempo se rellenan una sola vez y con la hora de Meta. Un
      «read» implica también «delivered»: si llega primero, sella las dos.
    - «failed» solo se aplica si el mensaje aún no consta como entregado: un
      mensaje que ya llegó no puede dejar de haber llegado.
    """
    when = timestamp or timezone.now()

    with transaction.atomic():
        message = (
            ChatMessage.objects.select_for_update()
            .filter(clinic=clinic, wa_message_id=wa_message_id, direction=ChatMessage.Direction.OUTBOUND)
            .first()
        )
        if message is None:
            return None

        fields = []
        current_rank = _STATUS_RANK.get(message.status, 0)

        if status == ChatMessage.Status.FAILED:
            if message.status != ChatMessage.Status.FAILED and current_rank < _STATUS_RANK[ChatMessage.Status.DELIVERED]:
                message.status = ChatMessage.Status.FAILED
                message.error_message = (error or 'WhatsApp no pudo entregar el mensaje.')[:1000]
                fields += ['status', 'error_message']
        else:
            if message.status != ChatMessage.Status.FAILED and _STATUS_RANK[status] > current_rank:
                message.status = status
                fields.append('status')
            if status == ChatMessage.Status.SENT and message.sent_at is None:
                message.sent_at = when
                fields.append('sent_at')
            if status in (ChatMessage.Status.DELIVERED, ChatMessage.Status.READ) and message.delivered_at is None:
                message.delivered_at = when
                fields.append('delivered_at')
            if status == ChatMessage.Status.READ and message.seen_at is None:
                message.seen_at = when
                fields.append('seen_at')

        if fields:
            # `save()` y no `update()`: el mensaje está en la auditoría.
            message.save(update_fields=fields)
            broadcast_message(message)
            if 'status' in fields and message.status == ChatMessage.Status.FAILED and not message.session.is_test:
                from django.urls import reverse

                from notifications.inbox import notify

                notify(
                    clinic,
                    'message_failed',
                    url=reverse('agent:chat-thread', args=[message.session_id]),
                    object_id=message.session_id,
                    detail=f'No se entregó un mensaje a {session_display_name(message.session)}',
                )
    return message
