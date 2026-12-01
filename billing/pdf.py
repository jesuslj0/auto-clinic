"""La factura en PDF (WeasyPrint).

- **Lo que dice la factura sale de lo congelado** al emitir: `lines`, `total`,
  `tax_breakdown`, `issuer_snapshot`, `recipient_snapshot`. Nunca del catálogo ni de
  los datos actuales del paciente o del emisor. Una factura anterior a la base fiscal
  (sin copia del emisor) usa los datos de la clínica y no lleva desglose.
- Un borrador sale con la marca «BORRADOR — sin validez»: sirve para revisarlo, no
  para entregarlo.
- **Nada sale a la red**: plantilla autocontenida y `URLFetcher` que solo admite
  `data:` (mismo criterio que `exports/pdf.py`).
- QR de Verifactu: solo si `VERIFACTU_QR_ENABLED` (hoy apagado: un QR que la AEAT no
  puede validar confunde a quien lo escanea).
"""
from decimal import Decimal

from django.conf import settings
from django.template.loader import render_to_string
from django.utils import timezone

from billing.managers import clinic_zone
from billing.taxes import Exemption

TEMPLATE = 'billing/invoice_pdf.html'


def _offline_fetcher():
    from weasyprint.urls import URLFetcher

    return URLFetcher(allowed_protocols=('data',), fail_on_errors=True)


def _issuer(invoice) -> dict:
    if invoice.issuer_snapshot:
        return invoice.issuer_snapshot
    clinic = invoice.clinic
    return {
        'legal_name': clinic.name, 'tax_id': clinic.nif, 'address': clinic.address,
        'postal_code': clinic.postal_code, 'city': clinic.city, 'invoice_note': '',
    }


def _recipient(invoice) -> dict:
    if invoice.recipient_snapshot:
        return invoice.recipient_snapshot
    patient = invoice.patient if invoice.patient_id else None
    return {'name': invoice.frozen_patient_name or (str(patient) if patient else '')}


def _lines(invoice) -> list[dict]:
    lines = invoice.lines if not invoice.is_draft else invoice.draft_lines()
    out = []
    for line in lines:
        out.append({
            'date': (line.get('performed_at') or '')[:10],
            'description': line.get('description') or line.get('service_name') or '',
            'quantity': line.get('quantity') or '1',
            'vat': ('Exento' if line.get('vat_exemption') else f"{line.get('vat_rate')} %") if 'vat_rate' in line else '',
            'amount': Decimal(line.get('price') or '0'),
        })
    return out


def context_for(invoice) -> dict:
    from billing import taxes, verifactu

    zone = clinic_zone(invoice.clinic)
    issued = invoice.issued_at.astimezone(zone) if invoice.issued_at else None
    if invoice.is_draft:
        breakdown = taxes.breakdown(invoice.draft_lines()) if invoice.draft_lines() else []
    else:
        breakdown = invoice.tax_breakdown or []
    legends = sorted({Exemption.LEGEND[b['exemption']] for b in breakdown if b.get('exemption') in Exemption.LEGEND})
    qr_svg = verifactu.qr_data_uri(invoice) if getattr(settings, 'VERIFACTU_QR_ENABLED', False) else None
    return {
        'invoice': invoice,
        'issuer': _issuer(invoice),
        'recipient': _recipient(invoice),
        'lines': _lines(invoice),
        'breakdown': breakdown,
        'legends': legends,
        'issued': issued,
        'total': invoice.compute_total() if invoice.is_draft else invoice.total,
        'is_draft': invoice.is_draft,
        'qr_svg': qr_svg,
        'generated_at': timezone.now().astimezone(zone),
    }


def render_invoice_pdf(invoice) -> bytes:
    from weasyprint import HTML

    html = render_to_string(TEMPLATE, context_for(invoice))
    return HTML(string=html, url_fetcher=_offline_fetcher()).write_pdf()


def filename_for(invoice) -> str:
    if invoice.number:
        return f'factura-{invoice.number}.pdf'
    return f'borrador-factura-{invoice.pk}.pdf'
