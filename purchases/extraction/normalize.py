"""Convierte la salida del modelo (texto) en valores tipados y deterministas.

No valida cuadres ni plausibilidad (eso es `purchases/validation.py`); solo parsea y
calcula la dirección del documento comparando NIF, sin fiarse del modelo para eso.
"""
import re
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation

from purchases.tax_id import clean_tax_id

from .schemas import ExtractionResult


def normalize_tax_id(value: str | None) -> str | None:
    return clean_tax_id(value) or None


def parse_amount(value: str | None) -> Decimal | None:
    """'1.234,56' | '1,234.56' | '€ 12,5' | '(12.00)' -> Decimal; None si no es un importe."""
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    negative = (s.startswith('(') and s.endswith(')')) or s.startswith('-')
    s = re.sub(r'[^\d.,]', '', s)
    if not s or not re.search(r'\d', s):
        return None
    last_dot, last_comma = s.rfind('.'), s.rfind(',')
    if last_dot != -1 and last_comma != -1:
        # El último separador es el decimal.
        dec, thou = ('.', ',') if last_dot > last_comma else (',', '.')
        s = s.replace(thou, '').replace(dec, '.')
    elif last_comma != -1:
        s = _single_separator(s, ',')
    elif last_dot != -1:
        s = _single_separator(s, '.')
    try:
        amount = Decimal(s)
    except InvalidOperation:
        return None
    return -amount if negative else amount


def _single_separator(s: str, sep: str) -> str:
    """Un solo tipo de separador: decimal si hay uno y le siguen 1-2 dígitos; si no, miles."""
    parts = s.split(sep)
    if len(parts) == 2 and len(parts[1]) != 3:
        return parts[0] + '.' + parts[1]
    return ''.join(parts)  # 1.234 | 1.234.567 -> miles


def parse_date(value: str | None) -> date | None:
    if not value:
        return None
    m = re.fullmatch(r'\s*(\d{4})-(\d{2})-(\d{2})\s*', value)
    if not m:
        return None
    try:
        return date(int(m[1]), int(m[2]), int(m[3]))
    except ValueError:
        return None


def clamp01(x) -> float:
    try:
        return max(0.0, min(1.0, float(x)))
    except (TypeError, ValueError):
        return 0.0


@dataclass
class NormalizedTaxLine:
    kind: str
    rate: Decimal | None
    base: Decimal | None
    amount: Decimal | None


@dataclass
class NormalizedLine:
    position: int
    description: str
    quantity: Decimal | None
    unit_price: Decimal | None
    tax_rate: Decimal | None
    amount: Decimal | None
    page: int | None = None


#: Dirección del documento respecto a la clínica.
#: `received`: la clínica es la destinataria (lo normal aquí: una compra).
#: `issued`: la clínica es la emisora (alguien ha subido una factura propia).
#: `unknown`: el NIF de la clínica no figura en ninguna de las dos partes.
FLOW_RECEIVED, FLOW_ISSUED, FLOW_UNKNOWN = 'received', 'issued', 'unknown'


@dataclass
class NormalizedExtraction:
    kind: str                       # tipo según el modelo (invoice, receipt, ...)
    flow: str
    issuer_name: str | None
    issuer_tax_id: str | None
    recipient_name: str | None
    recipient_tax_id: str | None
    document_number: str | None
    issue_date: date | None
    due_date: date | None
    currency: str
    base_amount: Decimal | None
    total_amount: Decimal | None
    tax_lines: list[NormalizedTaxLine] = field(default_factory=list)
    lines: list[NormalizedLine] = field(default_factory=list)
    iban: str = ''
    confidence: dict = field(default_factory=dict)
    confidence_global: float = 0.0
    notes: str = ''

    def tax_total(self, kind: str) -> Decimal | None:
        """Suma de las cuotas de un tipo (`vat`, `surcharge`, `withholding`), en positivo."""
        amounts = [abs(t.amount) for t in self.tax_lines if t.kind == kind and t.amount is not None]
        if not amounts:
            return None
        return sum(amounts, Decimal('0')).quantize(Decimal('0.01'))


def compute_flow(issuer_tax_id, recipient_tax_id, own_tax_ids) -> str:
    own = {normalize_tax_id(t) for t in own_tax_ids if normalize_tax_id(t)}
    if not own:
        return FLOW_UNKNOWN
    if normalize_tax_id(recipient_tax_id) in own:
        return FLOW_RECEIVED
    if normalize_tax_id(issuer_tax_id) in own:
        return FLOW_ISSUED
    return FLOW_UNKNOWN


def normalize(result: ExtractionResult, *, own_tax_ids=()) -> NormalizedExtraction:
    issuer_tax = normalize_tax_id(result.issuer.tax_id)
    recipient_tax = normalize_tax_id(result.recipient.tax_id)
    currency = (result.currency or 'EUR').strip().upper()[:3] or 'EUR'
    conf = {k: clamp01(v) for k, v in result.confidence.model_dump().items()}
    return NormalizedExtraction(
        kind=result.document_type,
        flow=compute_flow(issuer_tax, recipient_tax, own_tax_ids),
        issuer_name=(result.issuer.name or '').strip()[:255] or None,
        issuer_tax_id=issuer_tax,
        recipient_name=(result.recipient.name or '').strip()[:255] or None,
        recipient_tax_id=recipient_tax,
        document_number=(result.document_number or '').strip()[:60] or None,
        issue_date=parse_date(result.issue_date),
        due_date=parse_date(result.due_date),
        currency=currency,
        base_amount=parse_amount(result.base_amount),
        total_amount=parse_amount(result.total_amount),
        tax_lines=[
            NormalizedTaxLine(t.kind, parse_amount(t.rate), parse_amount(t.base), parse_amount(t.amount))
            for t in result.tax_lines
        ],
        lines=[
            NormalizedLine(
                i, (line.description or '').strip()[:500], parse_amount(line.quantity),
                parse_amount(line.unit_price), parse_amount(line.tax_rate), parse_amount(line.amount),
                line.page if isinstance(line.page, int) and 1 <= line.page <= 9999 else None,
            )
            for i, line in enumerate(result.lines, start=1)
        ],
        iban=re.sub(r'\s', '', result.iban or '').upper()[:34],
        confidence=conf,
        confidence_global=conf.get('overall', 0.0),
        notes=(result.notes or '').strip()[:1000],
    )
