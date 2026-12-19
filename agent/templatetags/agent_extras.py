import re

from django import template
from django.utils.html import escape
from django.utils.safestring import mark_safe

register = template.Library()


@register.filter
def duration_label(seconds):
    """Segundos en lenguaje de persona: «5 minutos», «1 minuto», «1,5 minutos».

    Por debajo del minuto se queda en segundos; un valor no numérico sale tal cual.
    """
    try:
        seconds = int(seconds)
    except (TypeError, ValueError):
        return seconds
    if seconds < 60:
        return f'{seconds} segundo' + ('' if seconds == 1 else 's')
    minutes = seconds / 60
    if minutes == int(minutes):
        minutes = int(minutes)
        text = str(minutes)
    else:
        text = f'{minutes:.1f}'.replace('.', ',')
    return f'{text} minuto' + ('' if minutes == 1 else 's')


# --- Formato de WhatsApp -------------------------------------------------------------
# *negrita*, _cursiva_, ~tachado~, `código`, ```bloque``` y enlaces, como los pinta WhatsApp.
# Se escapa TODO antes de añadir etiquetas: el texto del paciente nunca llega como HTML.

_TOKEN = re.compile(
    r'```(?P<block>.+?)```|`(?P<inline>[^`\n]+)`|(?P<url>https?://[^\s<>"]+)', re.DOTALL
)
# La marca abre pegada a una palabra y cierra pegada a otra, y no cruza líneas; con `\w`
# delante o detrás no cuenta (así `snake_case_name` y `2*3*4` se quedan como están).
_STYLES = (
    (re.compile(r'(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])'), 'strong'),
    (re.compile(r'(?<![\w_])_(?!\s)(.+?)(?<!\s)_(?![\w_])'), 'em'),
    (re.compile(r'(?<![\w~])~(?!\s)(.+?)(?<!\s)~(?![\w~])'), 's'),
)
_URL_TRAILING = '.,;:!?)\'»'


def _inline(segment):
    html = str(escape(segment))
    for pattern, tag in _STYLES:
        html = pattern.sub(rf'<{tag}>\1</{tag}>', html)
    return html


@register.filter
def whatsapp_format(value):
    """Texto de un mensaje con el formato que le daría WhatsApp, listo para la burbuja.

    Los saltos de línea los respeta el CSS (`whitespace-pre-line`) y los emojis son texto.
    Solo se enlazan URL http(s); el código no lleva formato dentro.
    """
    return _render(value, rich=True)


@register.filter
def whatsapp_format_preview(value):
    """Como `whatsapp_format` para una línea de lista: solo negrita, cursiva y tachado.

    Sin enlaces (la fila de la lista ya es un enlace y no se anidan) ni cajas de código;
    el código y las URL se quedan como texto, sin formato dentro.
    """
    return _render(value, rich=False)


def _render(value, rich):
    text = str(value or '')
    out = []
    position = 0
    for match in _TOKEN.finditer(text):
        out.append(_inline(text[position:match.start()]))
        position = match.end()
        if not rich:
            out.append(str(escape(match.group(0))))
        elif match.group('block') is not None:
            out.append(
                '<span class="block whitespace-pre-wrap rounded-md bg-black/20 px-2 py-1 font-mono text-[13px]">'
                f'{escape(match.group("block").strip(chr(10)))}</span>'
            )
        elif match.group('inline') is not None:
            out.append(f'<span class="rounded bg-black/20 px-1 font-mono text-[13px]">{escape(match.group("inline"))}</span>')
        else:
            url = match.group('url')
            trimmed = url.rstrip(_URL_TRAILING)
            if len(trimmed) > len('https://'):
                out.append(
                    f'<a href="{escape(trimmed)}" target="_blank" rel="noopener noreferrer nofollow" '
                    f'class="underline break-all">{escape(trimmed)}</a>'
                )
                out.append(_inline(url[len(trimmed):]))
            else:
                out.append(_inline(url))
    out.append(_inline(text[position:]))
    return mark_safe(''.join(out))
