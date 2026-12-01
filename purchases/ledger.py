"""Libro registro de facturas recibidas, para la gestoría.

Lo que entra: documentos **confirmados** que son gasto (factura, abono, ticket) con
fecha de expedición dentro del periodo. Los albaranes y presupuestos no son
facturas y no van. Lo que no se ha confirmado tampoco: es lo que la clínica no ha
dado por bueno.

Una fila por factura y tipo de IVA, como el libro registro del art. 64 del
Reglamento del IVA: la gestoría lo necesita así para el 303. El desglose sale de
`tax_lines` (lo leído) solo si cuadra con los totales guardados (que son lo que la
persona confirmó); si no cuadra, una fila con los totales y el tipo deducido.

El CSV es para Excel en español: separador `;`, coma decimal y BOM UTF-8.
"""
import csv
import io
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation

from purchases.models import PurchaseDocument

TOLERANCE = Decimal('0.02')
ZERO = Decimal('0.00')

COLUMNS = [
    'Nº registro', 'Fecha expedición', 'Número factura', 'Tipo', 'NIF proveedor', 'Proveedor',
    'Base imponible', 'Tipo IVA %', 'Cuota IVA', 'Tipo recargo %', 'Cuota recargo',
    'Retención IRPF', 'Total factura', 'Fecha de pago',
]


@dataclass(frozen=True)
class Period:
    start: date
    end: date      # exclusivo
    label: str     # «2026-T1», «2026-03», «2026»
    title: str     # «1.er trimestre de 2026»

    @classmethod
    def parse(cls, year, part='') -> 'Period':
        """`part`: '' (año), 'T1'…'T4' (trimestre) o '1'…'12' (mes)."""
        year = int(year)
        if not 2000 <= year <= 2100:
            raise ValueError('Año fuera de rango.')
        part = (part or '').upper()
        if not part:
            return cls(date(year, 1, 1), date(year + 1, 1, 1), f'{year}', f'Año {year}')
        if part in ('T1', 'T2', 'T3', 'T4'):
            q = int(part[1])
            start = date(year, 3 * q - 2, 1)
            end = date(year + 1, 1, 1) if q == 4 else date(year, 3 * q + 1, 1)
            return cls(start, end, f'{year}-{part}', f'{q}.º trimestre de {year}')
        month = int(part)
        if not 1 <= month <= 12:
            raise ValueError('Mes fuera de rango.')
        end = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
        names = ['enero', 'febrero', 'marzo', 'abril', 'mayo', 'junio', 'julio', 'agosto',
                 'septiembre', 'octubre', 'noviembre', 'diciembre']
        return cls(date(year, month, 1), end, f'{year}-{month:02d}', f'{names[month - 1].capitalize()} de {year}')


@dataclass
class LedgerRow:
    document: PurchaseDocument
    base: Decimal
    vat_rate: Decimal | None
    vat: Decimal
    surcharge_rate: Decimal | None
    surcharge: Decimal
    withholding: Decimal    # solo en la primera fila de cada factura
    total: Decimal | None   # solo en la primera fila de cada factura
    first: bool


def documents_for(clinic, period: Period):
    return (
        PurchaseDocument.objects.filter(
            clinic=clinic, status=PurchaseDocument.Status.CONFIRMED,
            kind__in=PurchaseDocument.EXPENSE_KINDS,
            issue_date__gte=period.start, issue_date__lt=period.end,
        )
        .select_related('supplier')
        .order_by('issue_date', 'pk')
    )


def _dec(value) -> Decimal | None:
    if value in (None, ''):
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def _q(value) -> Decimal:
    return (value or ZERO).quantize(Decimal('0.01'))


def _rate(amount, base) -> Decimal | None:
    if not base or amount is None:
        return None
    return (abs(amount) / abs(base) * 100).quantize(Decimal('0.1')).normalize()


def _split(doc):
    """[(base, tipo IVA, cuota IVA, tipo recargo, cuota recargo)] para un documento."""
    vat_lines = [t for t in doc.tax_lines or [] if t.get('kind') == 'vat']
    sur_lines = [t for t in doc.tax_lines or [] if t.get('kind') == 'surcharge']
    if vat_lines and doc.base_amount is not None:
        bases = [_dec(t.get('base')) for t in vat_lines]
        amounts = [_dec(t.get('amount')) for t in vat_lines]
        rates = [_dec(t.get('rate')) for t in vat_lines]
        complete = all(x is not None for x in bases + amounts + rates)
        if complete:
            sign = Decimal(-1) if doc.base_amount < 0 else Decimal(1)
            base_sum = sum((abs(b) for b in bases), ZERO)
            vat_sum = sum((abs(a) for a in amounts), ZERO)
            if (abs(base_sum - abs(doc.base_amount)) <= TOLERANCE
                    and abs(vat_sum - abs(doc.vat_amount or ZERO)) <= TOLERANCE):
                sur_by_rate = {}
                for t in sur_lines:
                    b, a = _dec(t.get('base')), _dec(t.get('amount'))
                    if b is not None and a is not None:
                        sur_by_rate[abs(b)] = (_dec(t.get('rate')), abs(a))
                rows = []
                for b, a, r in zip(bases, amounts, rates):
                    sur_rate, sur = sur_by_rate.get(abs(b), (None, ZERO))
                    rows.append((sign * abs(b), r.normalize(), sign * abs(a), sur_rate, sign * sur))
                # Si el recargo no se pudo repartir por base, va entero en la primera fila.
                assigned = sum((abs(row[4]) for row in rows), ZERO)
                missing = abs(doc.surcharge_amount or ZERO) - assigned
                if missing > TOLERANCE:
                    first = rows[0]
                    rows[0] = (first[0], first[1], first[2], first[3], first[4] + sign * missing)
                return rows
    base = doc.base_amount
    if base is None and doc.total_amount is not None:
        # Ticket sin desglose: todo a la base, que es lo único que se sabe.
        base = doc.total_amount - (doc.vat_amount or ZERO) - (doc.surcharge_amount or ZERO) + (doc.withholding_amount or ZERO)
    return [(
        base or ZERO, _rate(doc.vat_amount, base), doc.vat_amount or ZERO,
        _rate(doc.surcharge_amount, base), doc.surcharge_amount or ZERO,
    )]


def rows_for(documents) -> list[LedgerRow]:
    out = []
    for doc in documents:
        for i, (base, vat_rate, vat, sur_rate, sur) in enumerate(_split(doc)):
            out.append(LedgerRow(
                document=doc, base=_q(base), vat_rate=vat_rate, vat=_q(vat),
                surcharge_rate=sur_rate, surcharge=_q(sur),
                withholding=_q(doc.withholding_amount) if i == 0 else ZERO,
                total=doc.total_amount if i == 0 else None, first=i == 0,
            ))
    return out


@dataclass
class Summary:
    count: int
    base: Decimal
    vat: Decimal
    surcharge: Decimal
    withholding: Decimal
    total: Decimal
    by_rate: list   # [(tipo, base, cuota)]
    unpaid: int


def summarize(documents, rows) -> Summary:
    by_rate = {}
    for row in rows:
        key = row.vat_rate if row.vat_rate is not None else None
        base, vat = by_rate.get(key, (ZERO, ZERO))
        by_rate[key] = (base + row.base, vat + row.vat)
    docs = list(documents)
    return Summary(
        count=len(docs),
        base=sum((r.base for r in rows), ZERO),
        vat=sum((r.vat for r in rows), ZERO),
        surcharge=sum((r.surcharge for r in rows), ZERO),
        withholding=sum((r.withholding for r in rows), ZERO),
        total=sum((d.total_amount or ZERO for d in docs), ZERO),
        by_rate=sorted(
            ((rate, b, v) for rate, (b, v) in by_rate.items()),
            key=lambda item: (item[0] is None, item[0] or 0),
        ),
        unpaid=sum(1 for d in docs if not d.paid_on),
    )


def _num(value) -> str:
    if value is None:
        return ''
    return f'{value:.2f}'.replace('.', ',')


def _pct(value) -> str:
    if value is None:
        return ''
    return f'{value:f}'.replace('.', ',')


def to_csv(rows) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf, delimiter=';', lineterminator='\r\n')
    writer.writerow(COLUMNS)
    for row in rows:
        doc = row.document
        supplier = doc.supplier
        writer.writerow([
            doc.pk,
            doc.issue_date.strftime('%d/%m/%Y'),
            _safe(doc.document_number),
            doc.get_kind_display(),
            (supplier.tax_id if supplier and supplier.tax_id else doc.supplier_tax_id),
            _safe(supplier.name if supplier else doc.supplier_name),
            _num(row.base), _pct(row.vat_rate), _num(row.vat),
            _pct(row.surcharge_rate) if row.surcharge else '', _num(row.surcharge) if row.surcharge else '',
            _num(row.withholding) if row.first and row.withholding else '',
            _num(row.total) if row.first else '',
            doc.paid_on.strftime('%d/%m/%Y') if row.first and doc.paid_on else '',
        ])
    return ('﻿' + buf.getvalue()).encode('utf-8')


def _safe(text: str) -> str:
    """Evita la inyección de fórmulas al abrir el CSV en Excel (=, +, -, @ al principio)."""
    text = text or ''
    return "'" + text if text[:1] in ('=', '+', '-', '@', '\t', '\r') else text
