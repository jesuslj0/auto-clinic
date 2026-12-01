"""Enlace personal para que el paciente descargue su factura (`/factura/<token>/`).

Copia las reglas del enlace de la ficha (`clinical/intake.py`):

- El token **no se guarda**: solo su SHA-256. El claro existe en el valor de retorno
  de `issue_link()` y se enseña o se envía en ese momento.
- Caduca (`INVOICE_LINK_TTL_DAYS`, 14 por defecto) y se puede anular. Crear uno nuevo
  anula los vivos de la misma factura: una llave a vigilar, no varias.
- La página pública no enseña nada clínico: el nombre de la clínica, el número, la
  fecha y el importe, y un botón para el PDF (que sí lleva los servicios, como toda
  factura). Cada descarga deja `AccessLog`.
- Un enlace que no vale (desconocido, caducado, anulado, factura anulada) da siempre
  la misma página; los tokens desconocidos se cuentan por IP.
- El mensaje de WhatsApp solo dice el nombre de pila, la clínica y el número de
  factura: nunca qué servicio se hizo (pasa por Meta).
"""
import hashlib
import secrets
from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from billing.models import InvoiceShareLink

UNKNOWN_TOKEN_LIMIT = 20
UNKNOWN_TOKEN_WINDOW = 15 * 60


def ttl_days() -> int:
    return getattr(settings, 'INVOICE_LINK_TTL_DAYS', 14)


def hash_token(token: str) -> str:
    return hashlib.sha256((token or '').encode()).hexdigest()


def issue_link(invoice, *, created_by=None, now=None) -> tuple[InvoiceShareLink, str]:
    """Crea el enlace y devuelve `(enlace, token en claro)`. Anula los vivos de esa factura."""
    if invoice.is_draft:
        raise ValueError('Un borrador no se comparte: emítelo antes.')
    now = now or timezone.now()
    token = secrets.token_urlsafe(32)
    with transaction.atomic():
        for old in invoice.share_links.filter(revoked_at__isnull=True, expires_at__gt=now):
            old.revoke()
        link = InvoiceShareLink.objects.create(
            clinic_id=invoice.clinic_id,
            invoice=invoice,
            token_hash=hash_token(token),
            created_by=created_by if getattr(created_by, 'pk', None) else None,
            expires_at=now + timedelta(days=ttl_days()),
        )
    return link, token


def find_link(token: str) -> InvoiceShareLink | None:
    if not token or len(token) > 100:
        return None
    return (
        InvoiceShareLink.objects.select_related('invoice', 'invoice__clinic', 'invoice__patient')
        .filter(token_hash=hash_token(token))
        .first()
    )


def link_is_openable(link) -> bool:
    """Usable, y con la factura emitida (una anulada ya no se entrega)."""
    return link is not None and link.is_usable() and link.invoice.is_issued and not link.invoice.is_deleted


def link_url(request, token: str) -> str:
    return request.build_absolute_uri(reverse('invoice_public:view', kwargs={'token': token}))


def whatsapp_text(link: InvoiceShareLink, url: str) -> str:
    """El mensaje al paciente. Sin servicios ni importes: solo de qué factura se trata."""
    invoice = link.invoice
    patient = invoice.patient
    first_name = getattr(patient, 'first_name', '') or ''
    local = timezone.localtime(link.expires_at)
    greeting = f'Hola, {first_name}.' if first_name else 'Hola.'
    return (
        f'{greeting} Aquí tienes tu factura {invoice.number} de {invoice.clinic.name}:\n\n{url}\n\n'
        f'El enlace es personal y caduca el {local:%d/%m/%Y}. Si no lo esperabas, ignora este mensaje.'
    )


def mark_sent(link: InvoiceShareLink, channel: str) -> None:
    link.channel = channel
    link.sent_at = timezone.now()
    link.save(update_fields=['channel', 'sent_at', 'updated_at'])


def register_download(link: InvoiceShareLink) -> None:
    with transaction.atomic():
        locked = InvoiceShareLink.objects.select_for_update().get(pk=link.pk)
        locked.downloads += 1
        locked.last_downloaded_at = timezone.now()
        locked.save(update_fields=['downloads', 'last_downloaded_at', 'updated_at'])


def _throttle_key(ip: str) -> str:
    return f'invoice-unknown-token:{ip or "?"}'


def throttled(ip: str) -> bool:
    return (cache.get(_throttle_key(ip)) or 0) >= UNKNOWN_TOKEN_LIMIT


def register_unknown_token(ip: str) -> None:
    key = _throttle_key(ip)
    cache.add(key, 0, timeout=UNKNOWN_TOKEN_WINDOW)
    try:
        cache.incr(key)
    except ValueError:
        cache.set(key, 1, timeout=UNKNOWN_TOKEN_WINDOW)
