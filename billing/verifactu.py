"""Huella encadenada de los registros de facturación (estilo Verifactu).

Sigue el algoritmo publicado por la AEAT para los sistemas de facturación (RD
1007/2023, Orden HAC/1177/2024, «Especificaciones técnicas para la generación de
la huella»): se concatenan unos campos del registro como `clave=valor` unidos por
`&`, con la huella del registro anterior del mismo emisor, y se calcula el SHA-256
en hexadecimal y mayúsculas.

    Alta:      IDEmisorFactura=…&NumSerieFactura=…&FechaExpedicionFactura=dd-mm-aaaa
               &TipoFactura=F1&CuotaTotal=…&ImporteTotal=…&Huella=…
               &FechaHoraHusoGenRegistro=aaaa-mm-ddThh:mm:ss+01:00
    Anulación: IDEmisorFacturaAnulada=…&NumSerieFacturaAnulada=…
               &FechaExpedicionFacturaAnulada=…&Huella=…&FechaHoraHusoGenRegistro=…

**Hoy no se envía nada a la AEAT.** Antes de activar el envío hay que comparar
este cálculo con los ejemplos oficiales de la especificación vigente (formato de
importes incluido) y cubrir el resto de requisitos del sistema (registro de
eventos, declaración responsable del fabricante, QR en la factura).
"""
import hashlib
from decimal import Decimal

from django.db import transaction
from django.utils import timezone


def _amount(value) -> str:
    return f'{Decimal(value):.2f}'


def _date(value) -> str:
    return value.strftime('%d-%m-%Y')


def chain_string(record) -> str:
    if record.record_type == 'anulacion':
        parts = [
            ('IDEmisorFacturaAnulada', record.issuer_tax_id),
            ('NumSerieFacturaAnulada', record.invoice_number),
            ('FechaExpedicionFacturaAnulada', _date(record.issue_date)),
            ('Huella', record.previous_hash),
            ('FechaHoraHusoGenRegistro', record.generated_at),
        ]
    else:
        parts = [
            ('IDEmisorFactura', record.issuer_tax_id),
            ('NumSerieFactura', record.invoice_number),
            ('FechaExpedicionFactura', _date(record.issue_date)),
            ('TipoFactura', record.invoice_type),
            ('CuotaTotal', _amount(record.vat_total)),
            ('ImporteTotal', _amount(record.total)),
            ('Huella', record.previous_hash),
            ('FechaHoraHusoGenRegistro', record.generated_at),
        ]
    return '&'.join(f'{key}={(value or "").strip()}' for key, value in parts)


def record_hash(record) -> str:
    return hashlib.sha256(chain_string(record).encode('utf-8')).hexdigest().upper()


def _now_text(clinic) -> str:
    from billing.managers import clinic_zone

    return timezone.now().astimezone(clinic_zone(clinic)).replace(microsecond=0).isoformat()


def append_record(invoice, record_type) -> 'object':
    """Añade el siguiente registro de la cadena del emisor de `invoice`.

    Bloquea la fila del emisor: dos emisiones simultáneas del mismo emisor no pueden
    leer el mismo «último registro» y bifurcar la cadena.
    """
    from billing.managers import clinic_zone
    from billing.models import FiscalIssuer, InvoiceRecord

    with transaction.atomic():
        issuer = FiscalIssuer.all_objects.select_for_update().get(pk=invoice.issuer_id)
        last = InvoiceRecord.objects.filter(issuer=issuer).order_by('-sequence').first()
        issued_on = invoice.issued_at.astimezone(clinic_zone(invoice.clinic)).date()
        record = InvoiceRecord(
            clinic_id=invoice.clinic_id,
            issuer=issuer,
            invoice=invoice,
            record_type=record_type,
            sequence=(last.sequence + 1) if last else 1,
            issuer_tax_id=(invoice.issuer_snapshot or {}).get('tax_id') or issuer.tax_id,
            invoice_number=invoice.number,
            issue_date=issued_on,
            invoice_type=invoice.invoice_type,
            vat_total=invoice.vat_total or Decimal('0'),
            total=invoice.total,
            previous_hash=last.hash if last else '',
            generated_at=_now_text(invoice.clinic),
        )
        record.hash = record_hash(record)
        record.save()
    return record


def verify_chain(issuer) -> list[str]:
    """Problemas de la cadena de un emisor (vacío = íntegra)."""
    from billing.models import InvoiceRecord

    problems, previous = [], ''
    for expected, record in enumerate(InvoiceRecord.objects.filter(issuer=issuer).order_by('sequence'), start=1):
        if record.sequence != expected:
            problems.append(f'Falta el registro {expected} (siguiente: {record.sequence}).')
        if record.previous_hash != previous:
            problems.append(f'El registro {record.sequence} no apunta a la huella del anterior.')
        if record_hash(record) != record.hash:
            problems.append(f'La huella del registro {record.sequence} no corresponde a su contenido.')
        previous = record.hash
    return problems


# ---------------------------------------------------------------------------
# QR de la factura (apagado: `VERIFACTU_QR_ENABLED`)
# ---------------------------------------------------------------------------

#: Servicio de cotejo de la AEAT. Con envío (Verifactu) es `ValidarQR`; sin envío,
#: `ValidarQRNoVerifactu`. Comprobar la URL vigente antes de encender el QR.
QR_BASE_URL = 'https://www2.agenciatributaria.gob.es/wlpl/TIKE-CONT/ValidarQRNoVerifactu'


def qr_url(invoice) -> str:
    from urllib.parse import urlencode

    from django.conf import settings

    from billing.managers import clinic_zone

    base = getattr(settings, 'VERIFACTU_QR_BASE_URL', QR_BASE_URL)
    issued = invoice.issued_at.astimezone(clinic_zone(invoice.clinic))
    params = {
        'nif': (invoice.issuer_snapshot or {}).get('tax_id') or invoice.clinic.nif or '',
        'numserie': invoice.number,
        'fecha': issued.strftime('%d-%m-%Y'),
        'importe': f'{invoice.total:.2f}',
    }
    return f'{base}?{urlencode(params)}'


def qr_data_uri(invoice) -> str | None:
    """El QR como `data:` SVG (segno, sin red). None en un borrador."""
    if invoice.is_draft or not invoice.number:
        return None
    import segno

    return segno.make(qr_url(invoice), error='m').svg_data_uri(scale=3, border=1)
