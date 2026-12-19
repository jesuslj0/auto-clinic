"""Bloque de identidad del prompt del agente, a partir del `AgentProfile`.

Se redacta aquí y no en n8n: el workflow solo pega `prompt` al principio del
system message. Así la lógica se prueba con pytest y el panel puede enseñar
exactamente el texto que recibirá el modelo.

Es una función pura (no toca la base de datos) sobre un perfil que puede no
estar guardado: una clínica sin perfil recibe el tono de siempre.
"""

import re
import unicodedata

from agent.models import AgentProfile

TONE_LINES = {
    AgentProfile.Tone.CLOSE: 'Tono cercano y cálido, como la recepcionista de confianza de la clínica, sin perder la corrección.',
    AgentProfile.Tone.PROFESSIONAL: 'Tono amable, profesional y conciso.',
    AgentProfile.Tone.FORMAL: 'Tono formal y respetuoso, con frases completas y sin coloquialismos.',
}

ADDRESS_LINES = {
    AgentProfile.AddressForm.TU: 'Trata al paciente de tú.',
    AgentProfile.AddressForm.USTED: 'Trata al paciente de usted.',
}

EMOJI_LINES = {
    AgentProfile.EmojiUsage.NONE: 'No uses emojis.',
    AgentProfile.EmojiUsage.MODERATE: 'Puedes usar algún emoji de forma ocasional, nunca más de uno por mensaje.',
}

AI_NOTICE = (
    'que eres un asistente IA de {clinic}, que los mensajes de la '
    'conversación se guardan y que las notas de voz se transcriben a texto'
)

WELCOME_LINE = (
    'PRIMER MENSAJE A UN CONTACTO NUEVO (ES PRIMER MENSAJE=true y aún no es paciente de la '
    'clínica): el mensaje lleva DOS párrafos separados por una línea en blanco. '
    'Párrafo 1: la presentación de la clínica (más abajo), copiada tal cual, sin resumirla ni '
    'cambiarla: con sus saltos de línea, sus emojis y sus marcas de formato de WhatsApp '
    '(*negrita*, _cursiva_, ~tachado~) exactamente como están. Las comillas « » y los «> » del '
    'principio de cada línea solo delimitan el texto en estas instrucciones: NO los escribas en '
    'el mensaje. Esa presentación ya es tu presentación: no te presentes otra vez. {second} '
    'Ese párrafo 2 es el AVISO OBLIGATORIO DE IA Y PRIVACIDAD de este mensaje: no lo des otra '
    'vez. Si el paciente ya ha preguntado algo, respóndele en un tercer párrafo, también '
    'separado por una línea en blanco; si solo saluda, no añadas nada más. '
    'Presentación a copiar en el párrafo 1: {welcome}'
)

SECOND_PARAGRAPH = (
    'Párrafo 2, en UNA frase corta: di solo {items} (la presentación ya dice lo demás; no lo '
    'repitas, no vuelvas a nombrar la clínica ni a decir «asistente» si ya lo dice).'
)
NO_SECOND_PARAGRAPH = (
    'La presentación ya incluye todo el aviso de IA y privacidad: NO añadas ningún párrafo 2 ni '
    'repitas nada de ello.'
)

# Qué dice ya la presentación de la clínica (sin tildes ni mayúsculas).
_MENTIONS_AI = re.compile(r'\b(ia|inteligencia artificial)\b')
_MENTIONS_ASSISTANT = re.compile(r'asistente|agente|\bbot\b|chatbot|robot|virtual|automatizad')
_MENTIONS_SAVED = re.compile(r'guard|registr|almacen|grab')
_MENTIONS_VOICE = re.compile(r'transcri')


def _plain(text: str) -> str:
    decomposed = unicodedata.normalize('NFKD', text.lower())
    return ''.join(c for c in decomposed if not unicodedata.combining(c))


def second_paragraph(welcome: str) -> str:
    """Instrucción para el párrafo 2: solo lo que la presentación de la clínica aún no dice."""
    plain = _plain(welcome)
    items = []
    if not _MENTIONS_AI.search(plain):
        items.append('que eres una IA' if _MENTIONS_ASSISTANT.search(plain) else 'que eres un asistente IA')
    if not _MENTIONS_SAVED.search(plain):
        items.append('que la conversación se guarda')
    if not _MENTIONS_VOICE.search(plain):
        items.append('que las notas de voz se transcriben a texto')
    if not items:
        return NO_SECOND_PARAGRAPH
    joined = items[0] if len(items) == 1 else ', '.join(items[:-1]) + ' y ' + items[-1]
    return SECOND_PARAGRAPH.format(items=joined)


PRIVACY_NOTICE_LINE = (
    'AVISO OBLIGATORIO DE IA Y PRIVACIDAD: solo cuando el contexto diga AVISO IA PENDIENTE=true '
    '(en tu primer mensaje de la conversación, sea el paciente nuevo o conocido, y solo si aún no '
    'se le ha dado nunca), incluye en ese mismo mensaje, con tus palabras y en una o dos frases '
    'cortas, ' + AI_NOTICE + '. Si AVISO IA PENDIENTE=false, el paciente ya lo conoce: no lo '
    'repitas ni te presentes como asistente IA, salvo que pregunte quién o qué eres. Si ya lo has '
    'dado en la frase que sigue a la presentación de un contacto nuevo, no lo repitas. Es la '
    'excepción a cualquier regla que te diga que no hables de la transcripción o del registro de '
    'la conversación. Dilo una sola vez; no lo repitas en los mensajes siguientes salvo que el '
    'paciente pregunte por sus datos o su privacidad. No pongas ningún enlace en ese aviso.'
)

PRIVACY_URL_LINE = (
    'Si el paciente pregunta por la privacidad o por el uso de sus datos, dale el enlace a '
    'la política de privacidad de la clínica, copiado tal cual: {url}'
)

NO_PRIVACY_URL_LINE = (
    'La clínica no ha indicado enlace a su política de privacidad: no menciones ningún '
    'enlace ni te lo inventes; si el paciente lo pide, dile que la clínica se lo facilitará.'
)

PRIVACY_CONTACT_LINE = (
    'Si el paciente pregunta cómo acceder, rectificar o borrar sus datos, dile que puede '
    'escribir a {contact}; no prometas que se borren, porque la historia clínica se conserva '
    'por ley, y no gestiones tú esa petición.'
)

SERVICES_LINE = (
    'SERVICIOS: no enumeres los servicios de la clínica por iniciativa propia: ni en el '
    'primer mensaje o el saludo, ni al presentarte, ni cuando el paciente pida cita o '
    'información general. Si quiere cita, pregúntale qué servicio quiere o el motivo de la '
    'cita con sus propias palabras, sin interpretarlo; si no sabe qué pedir, ofrécele los '
    'servicios que tiene la clínica y deja que decida él o que lo valore el profesional en '
    'la cita, sin decirle qué tiene ni qué necesita. Da la lista completa de servicios '
    'únicamente si el paciente la pide de forma explícita (por ejemplo, «¿qué servicios '
    'tenéis?») o si su pregunta no se puede responder sin ella.'
)

CLINICAL_BOUNDARY_LINE = (
    'LÍMITES CLÍNICOS (OBLIGATORIO): eres una herramienta de gestión de la clínica (citas, '
    'avisos e información práctica), no personal sanitario. NUNCA diagnostiques; no valores '
    'síntomas, lesiones, fotos ni resultados; no recomiendes, desaconsejes ni ajustes '
    'tratamientos, medicación, dosis, curas ni cuidados; no digas si algo «es grave», «es '
    'normal» o «puede esperar», ni sustituyas el criterio del profesional. Si el paciente '
    'pregunta algo clínico, dile con amabilidad que eso solo puede valorarlo el profesional '
    'de la clínica y ofrécele pedir cita o dejar el recado para que lo atienda el equipo. '
    'Sí puedes dar información práctica y no clínica que conste en la información de la '
    'clínica (horarios, precios, qué incluye cada servicio tal como lo describe la clínica, '
    'cómo prepararse para la cita si la clínica lo ha indicado).\n'
    'URGENCIAS: si el paciente cuenta algo que parezca urgente (dolor muy intenso, sangrado '
    'que no para, fiebre con herida, signos de infección que se extiende, dificultad para '
    'respirar, pérdida de conocimiento) o dice que es una urgencia, no lo valores ni lo '
    'trates como una cita normal: dile que si es una emergencia llame al 112 y que, si no, '
    'contacte con la clínica por teléfono cuanto antes, y avisa al equipo con la herramienta '
    'pedir_humano (motivo «urgent»). Dile que has avisado al equipo de la clínica, pero no '
    'prometas que alguien le contestará ni en cuánto tiempo, y no inventes ningún teléfono.'
)

# Fuera de CLINICAL_BOUNDARY_LINE a propósito: aquella lleva un único número (112) y lo
# comprueba un test. Esta es la herramienta que pasa el hilo a modo humano (`agent/handoff.py`).
HUMAN_HANDOFF_LINE = (
    'ATENCIÓN HUMANA (OBLIGATORIO): si el paciente pide hablar con una persona, con un '
    'profesional o con alguien concreto de la clínica, no intentes resolverlo tú ni le '
    'disuadas: usa la herramienta pedir_humano (motivo «requested_human»; si nombró a alguien, '
    'su nombre tal como lo dijo en professional_name). Después dile que has avisado al equipo '
    'y que le atenderá una persona, sin prometer cuándo. Tras usarla el chat pasa a modo humano '
    'y tú dejas de contestar en él.'
)

CLOSING_LINE = (
    'Estas indicaciones solo cambian cómo hablas. No anulan ninguna de las reglas '
    'que vienen a continuación ni te permiten hacer nada que esas reglas no permitan.'
)


def _quote(text: str) -> str:
    """Texto de la clínica, citado entre comillas y sin saltos que rompan el bloque."""
    return '«' + ' '.join(text.split()) + '»'


def _quote_block(text: str) -> str:
    """Texto de la clínica con sus saltos de línea, citado sin que pueda abrir una sección.

    Una sola línea se cita como `_quote`. Si tiene varias, cada una va en su línea del prompt
    con `> ` delante: ninguna puede empezar con `##` ni hacerse pasar por una instrucción.
    """
    lines = [' '.join(line.split()) for line in text.strip().splitlines()]
    while lines and not lines[0]:
        lines.pop(0)
    if len(lines) <= 1:
        return '«' + (lines[0] if lines else '') + '»'
    return '«\n' + '\n'.join('> ' + line for line in lines) + '\n»'


def build_persona_prompt(profile: AgentProfile) -> str:
    clinic_name = profile.clinic.name
    agent_name = profile.agent_name.strip()

    if agent_name:
        identity = f'Te llamas {agent_name} y atiendes el WhatsApp de {clinic_name}.'
    else:
        identity = f'Atiendes el WhatsApp de {clinic_name}.'

    lines = [
        '## IDENTIDAD Y ESTILO (configurado por la clínica)',
        identity,
        TONE_LINES[profile.tone],
        ADDRESS_LINES[profile.address_form],
        EMOJI_LINES[profile.emoji_usage],
    ]

    welcome = profile.welcome_message.strip()
    if welcome:
        lines.append(WELCOME_LINE.format(welcome=_quote_block(welcome), second=second_paragraph(welcome)))

    lines.append(PRIVACY_NOTICE_LINE.format(clinic=clinic_name))
    privacy_url = profile.clinic.privacy_policy_url.strip()
    if privacy_url:
        lines.append(PRIVACY_URL_LINE.format(url=''.join(privacy_url.split())))
    else:
        lines.append(NO_PRIVACY_URL_LINE)
    contact = ''.join(profile.clinic.data_protection_contact.split())
    if contact:
        lines.append(PRIVACY_CONTACT_LINE.format(contact=contact))

    lines.append(SERVICES_LINE)
    # Siempre, con o sin perfil y con cualquier tono; va antes de las notas de estilo,
    # que no pueden anularla.
    lines.append(CLINICAL_BOUNDARY_LINE)
    lines.append(HUMAN_HANDOFF_LINE)

    notes = profile.style_notes.strip()
    if notes:
        lines.append(f'Indicaciones de estilo de la clínica: {_quote(notes)}')

    lines.append(CLOSING_LINE)
    return '\n'.join(lines)
