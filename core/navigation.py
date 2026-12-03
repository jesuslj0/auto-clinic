"""«Volver»: a qué página regresa un formulario de alta.

A «Nueva cita» y «Nuevo paciente» se llega desde cualquier página (el «+ Nuevo»
de la barra superior, el Panel, la agenda…), así que volver a un sitio fijo
sería volver a donde no se estaba. Se vuelve a la página anterior:

1. la que el propio formulario lleva en el campo oculto `volver` (así sobrevive a
   un envío con errores de validación, que vuelve a pintar el formulario y deja
   como «página anterior» el propio formulario);
2. si no, la cabecera `Referer`;
3. si no hay ninguna válida, `fallback`.

Solo se aceptan direcciones de esta misma app (`url_has_allowed_host_and_scheme`)
y nunca el propio formulario. Se devuelve la ruta relativa, sin el dominio.
"""
from urllib.parse import urlparse

from django.utils.http import url_has_allowed_host_and_scheme

BACK_PARAM = 'volver'


def back_url(request, fallback: str) -> str:
    candidates = (
        request.POST.get(BACK_PARAM),
        request.GET.get(BACK_PARAM),
        request.META.get('HTTP_REFERER'),
    )
    for candidate in candidates:
        if not candidate or not url_has_allowed_host_and_scheme(
            candidate, allowed_hosts={request.get_host()}, require_https=request.is_secure(),
        ):
            continue
        parts = urlparse(candidate)
        if not parts.path.startswith('/') or parts.path == request.path:
            continue
        return parts.path + (f'?{parts.query}' if parts.query else '')
    return fallback
