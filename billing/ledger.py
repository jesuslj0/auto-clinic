"""Libro registro de facturas emitidas, para la gestoría.

Mismo formato que el de recibidas (`purchases/ledger.py`, de donde salen el periodo y
el CSV para Excel en español): una fila por factura y tipo de IVA, por fecha de
expedición en el calendario de la clínica.

- Entran las emitidas (también las rectificativas, en negativo) y las **anuladas**,
  estas con importes a cero y marcadas: así la numeración del libro no tiene huecos.
- El desglose sale de `tax_breakdown`, congelado al emitir. Una factura anterior a la
  base fiscal (sin desglose) va en una fila, exenta, con la base igual al total.
"""
import csv
import io
from dataclasses import dataclass
from datetime import datetime, time
from decimal import Decimal

from billing.managers import clinic_zone
from billing.models import PatientInvoice
from billing.taxes import Exemption
from purchases.ledger import Period, _num, _pct, _safe

ZERO = Decimal('0.00')

COLUMNS = [
    'Fecha expedición', 'Fecha operación', 'Número', 'Tipo', 'Rectifica a', 'NIF emisor',
    'NIF destinatario', 'Destinatario', 'Base imponible', 'Tipo IVA %', 'Cuota IVA', 'Exención',
    'Total factura', 'Estado',
]

TYPE_LABELS = {
    'F1': 'F1 Completa', 'F2': 'F2 Simplificada', 'R4': 'R4 Rectificativa', 'R5': 'R5 Rectificativa simplificada',
    '': 'Anterior a la base fiscal',
}


@dataclass
class IssuedRow:
    invoice: PatientInvoice
    base: Decimal
    rate: Decimal | None
    vat: Decimal
    exemption: str
    total: Decimal | None
    first: bool
    void: bool


def invoices_for(clinic, period: Period):
    zone = clinic_zone(clinic)
    start = datetime.combine(period.start, time.min, tzinfo=zone)
    end = datetime.combine(period.end, time.min, tzinfo=zone)
    return (
        PatientInvoice.objects.filter(
            clinic=clinic, status__in=[PatientInvoice.Status.ISSUED, PatientInvoice.Status.VOID],
            issued_at__gte=start, issued_at__lt=end,
        )
        .select_related('rectifies', 'clinic')
        .with_collection()      # trae «rectificada» en la misma consulta
        .order_by('issued_at', 'number')
    )


def rows_for(invoices) -> list[IssuedRow]:
    out = []
    for invoice in invoices:
        void = invoice.is_void
        if void:
            out.append(IssuedRow(invoice, ZERO, None, ZERO, '', ZERO, True, True))
            continue
        breakdown = invoice.tax_breakdown or [
            {'rate': '0', 'exemption': Exemption.ART_20, 'base': str(invoice.total), 'vat': '0'},
        ]
        for i, row in enumerate(breakdown):
            out.append(IssuedRow(
                invoice=invoice,
                base=Decimal(row['base']).quantize(Decimal('0.01')),
                rate=Decimal(row['rate']).normalize(),
                vat=Decimal(row['vat']).quantize(Decimal('0.01')),
                exemption=row.get('exemption') or '',
                total=invoice.total if i == 0 else None,
                first=i == 0,
                void=False,
            ))
    return out


@dataclass
class Summary:
    count: int
    voided: int
    base: Decimal
    vat: Decimal
    total: Decimal
    by_rate: list


def summarize(invoices, rows) -> Summary:
    by_rate = {}
    for row in rows:
        if row.void:
            continue
        key = (row.rate, row.exemption)
        base, vat = by_rate.get(key, (ZERO, ZERO))
        by_rate[key] = (base + row.base, vat + row.vat)
    invoices = list(invoices)
    live = [i for i in invoices if not i.is_void]
    return Summary(
        count=len(live),
        voided=len(invoices) - len(live),
        base=sum((r.base for r in rows if not r.void), ZERO),
        vat=sum((r.vat for r in rows if not r.void), ZERO),
        total=sum((i.total for i in live), ZERO),
        by_rate=sorted(((rate, ex, b, v) for (rate, ex), (b, v) in by_rate.items()), key=lambda r: (r[0], r[1])),
    )


def to_csv(rows) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf, delimiter=';', lineterminator='\r\n')
    writer.writerow(COLUMNS)
    for row in rows:
        invoice = row.invoice
        zone = clinic_zone(invoice.clinic)
        issuer = invoice.issuer_snapshot or {}
        recipient = invoice.recipient_snapshot or {}
        writer.writerow([
            invoice.issued_at.astimezone(zone).strftime('%d/%m/%Y'),
            invoice.operation_date.strftime('%d/%m/%Y') if invoice.operation_date else '',
            _safe(invoice.number),
            TYPE_LABELS.get(invoice.invoice_type, invoice.invoice_type),
            _safe(invoice.rectifies.number) if invoice.rectifies_id else '',
            issuer.get('tax_id') or invoice.clinic.nif,
            _safe(recipient.get('tax_id') or ''),
            _safe(recipient.get('name') or invoice.frozen_patient_name),
            _num(row.base), _pct(row.rate) if not row.void else '', _num(row.vat),
            row.exemption,
            _num(row.total) if row.first else '',
            'Anulada' if row.void else ('Rectificada' if invoice.is_rectified else 'Emitida'),
        ])
    return ('﻿' + buf.getvalue()).encode('utf-8')
