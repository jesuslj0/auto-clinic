"""Validación determinista de un documento de compra.

Se usa dos veces, con las mismas reglas:
  - sobre lo que acaba de leer el OCR (`facts_from_extraction`): si hay errores que
    otro modelo podría leer mejor, el runner prueba con el respaldo (Sonnet);
  - sobre lo que ha dejado una persona en la pantalla de revisión
    (`facts_from_document`), para que las incidencias reflejen lo que se guarda.

Gravedad:
  ERROR   → algo no cuadra; hay que mirarlo antes de confirmar.
  WARNING → sospechoso; conviene mirarlo.
  INFO    → solo informativo.
`model_fixable`: otro modelo podría leerlo mejor (un dígito mal leído). Solo esas
incidencias disparan el respaldo; un duplicado o la falta de NIF de la clínica no.

Basado en facturia (`documents/services/validation.py`), sin la política de
auto-aprobación: aquí nada se confirma solo.
"""
from dataclasses import asdict, dataclass, field
from datetime import date, timedelta
from decimal import Decimal

from django.utils import timezone

from purchases.extraction.normalize import (
    FLOW_ISSUED,
    FLOW_UNKNOWN,
    compute_flow,
)
from purchases.tax_id import check_tax_id, clean_tax_id

ERROR, WARNING, INFO = 'error', 'warning', 'info'

TOTAL_TOLERANCE = Decimal('0.02')
LINE_TOLERANCE = Decimal('0.05')
MIN_PLAUSIBLE_DATE = date(2000, 1, 1)
OLD_AFTER_DAYS = 5 * 366

VAT_RATES = {Decimal(x) for x in ('0', '2', '3', '4', '5', '7', '7.5', '9.5', '10', '15', '20', '21')}
WITHHOLDING_RATES = {Decimal(x) for x in ('1', '2', '7', '15', '19', '21', '24', '35')}
SURCHARGE_RATES = {Decimal(x) for x in ('0.5', '0.62', '1.4', '1.75', '5.2')}

INVOICE_KINDS = {'invoice', 'credit_note'}
EXPENSE_KINDS = {'invoice', 'credit_note', 'receipt'}
_KIND_ES = {'vat': 'IVA', 'withholding': 'Retención', 'surcharge': 'Recargo'}


@dataclass(frozen=True)
class Issue:
    code: str
    severity: str
    message: str
    field: str = ''
    model_fixable: bool = False


def issues_to_json(issues) -> list[dict]:
    return [asdict(i) for i in issues]


@dataclass
class TaxFact:
    kind: str
    rate: Decimal | None
    base: Decimal | None
    amount: Decimal | None


@dataclass
class DocumentFacts:
    """Lo que se valida, venga del OCR o del formulario."""

    kind: str
    supplier_tax_id: str | None
    recipient_tax_id: str | None
    document_number: str | None
    issue_date: date | None
    due_date: date | None
    currency: str
    base_amount: Decimal | None
    vat_amount: Decimal | None
    surcharge_amount: Decimal | None
    withholding_amount: Decimal | None
    total_amount: Decimal | None
    tax_lines: list[TaxFact] = field(default_factory=list)
    line_amounts: list[Decimal] = field(default_factory=list)
    # Factura: suma de las bases de sus albaranes (None si no hay o alguno no está valorado).
    delivery_notes_base: Decimal | None = None


def facts_from_extraction(n) -> DocumentFacts:
    return DocumentFacts(
        kind=n.kind,
        supplier_tax_id=n.issuer_tax_id,
        recipient_tax_id=n.recipient_tax_id,
        document_number=n.document_number,
        issue_date=n.issue_date,
        due_date=n.due_date,
        currency=n.currency,
        base_amount=n.base_amount,
        vat_amount=n.tax_total('vat'),
        surcharge_amount=n.tax_total('surcharge'),
        withholding_amount=n.tax_total('withholding'),
        total_amount=n.total_amount,
        tax_lines=[TaxFact(t.kind, t.rate, t.base, t.amount) for t in n.tax_lines],
        line_amounts=[line.amount for line in n.lines if line.amount is not None],
    )


def _decimal(value) -> Decimal | None:
    if value in (None, ''):
        return None
    try:
        return Decimal(str(value))
    except ArithmeticError:
        return None


def facts_from_document(doc) -> DocumentFacts:
    return DocumentFacts(
        kind=doc.kind,
        supplier_tax_id=doc.supplier.tax_id if doc.supplier_id and doc.supplier.tax_id else doc.supplier_tax_id,
        recipient_tax_id=doc.recipient_tax_id,
        document_number=doc.document_number,
        issue_date=doc.issue_date,
        due_date=doc.due_date,
        currency=doc.currency or 'EUR',
        base_amount=doc.base_amount,
        vat_amount=doc.vat_amount,
        surcharge_amount=doc.surcharge_amount,
        withholding_amount=doc.withholding_amount,
        total_amount=doc.total_amount,
        tax_lines=[
            TaxFact(t.get('kind', ''), _decimal(t.get('rate')), _decimal(t.get('base')), _decimal(t.get('amount')))
            for t in (doc.tax_lines or [])
        ],
        line_amounts=[a for a in (_decimal(line.get('amount')) for line in (doc.lines or [])) if a is not None],
        delivery_notes_base=_delivery_notes_base(doc),
    )


def _delivery_notes_base(doc):
    from purchases.orders import delivery_notes_base

    return delivery_notes_base(doc) if doc.is_invoice_like else None


def validate(facts: DocumentFacts, *, clinic, exclude_pk=None, today: date | None = None) -> list[Issue]:
    today = today or timezone.localdate()
    out: list[Issue] = []
    expense = facts.kind in EXPENSE_KINDS

    # --- importes -----------------------------------------------------------
    if facts.total_amount is None:
        out.append(Issue(
            'missing_total', ERROR if expense else WARNING,
            'No se ha podido leer el importe total.', 'total_amount', True,
        ))
    if facts.currency != 'EUR':
        out.append(Issue('non_eur_currency', WARNING, f'Moneda {facts.currency}: la aplicación trabaja en euros.', 'currency'))
    _check_amounts(facts, out)
    _check_rates(facts, out)

    # --- fechas -------------------------------------------------------------
    if facts.issue_date is None:
        out.append(Issue(
            'missing_date', ERROR if expense else WARNING,
            'No se ha podido leer la fecha del documento.', 'issue_date', True,
        ))
    elif facts.issue_date > today + timedelta(days=1):
        out.append(Issue('future_date', ERROR, f'La fecha ({facts.issue_date:%d/%m/%Y}) es futura.', 'issue_date', True))
    elif facts.issue_date < MIN_PLAUSIBLE_DATE:
        out.append(Issue('implausible_date', ERROR, f'La fecha ({facts.issue_date:%d/%m/%Y}) no es plausible.', 'issue_date', True))
    elif (today - facts.issue_date).days > OLD_AFTER_DAYS:
        out.append(Issue('old_date', WARNING, f'La fecha ({facts.issue_date:%d/%m/%Y}) tiene más de 5 años.', 'issue_date'))
    if facts.issue_date and facts.due_date and facts.due_date < facts.issue_date:
        out.append(Issue('due_before_issue', WARNING, 'El vencimiento es anterior a la fecha del documento.', 'due_date'))

    # --- número -------------------------------------------------------------
    if not facts.document_number and facts.kind in INVOICE_KINDS:
        out.append(Issue('missing_document_number', WARNING, 'No se ha podido leer el número de factura.', 'document_number'))

    # --- NIF y dirección ----------------------------------------------------
    _check_tax_id(facts, out)
    _check_flow(facts, clinic, out)

    # --- duplicados ---------------------------------------------------------
    dup = find_duplicate_by_number(
        clinic, supplier_tax_id=facts.supplier_tax_id, document_number=facts.document_number,
        exclude_pk=exclude_pk,
    )
    if dup is not None:
        out.append(Issue(
            'duplicate_document', ERROR,
            f'Ya hay un documento de este proveedor con el número «{facts.document_number}» (#{dup.pk}).',
            'document_number',
        ))
    return out


def _check_amounts(facts: DocumentFacts, out):
    base, total = facts.base_amount, facts.total_amount
    if base is not None and total is not None:
        # En un abono todo va en negativo: se compara en magnitudes.
        expected = (
            abs(base)
            + abs(facts.vat_amount or 0)
            + abs(facts.surcharge_amount or 0)
            - abs(facts.withholding_amount or 0)
        )
        if abs(abs(total) - expected) > TOTAL_TOLERANCE:
            out.append(Issue(
                'totals_mismatch', ERROR,
                f'El total ({total}) no cuadra con base + impuestos − retenciones ({expected:.2f}).',
                'total_amount', True,
            ))
    for t in facts.tax_lines:
        if t.base is None or t.rate is None or t.amount is None:
            continue
        expected_amount = (abs(t.base) * t.rate / 100).quantize(Decimal('0.01'))
        if abs(abs(t.amount) - expected_amount) > LINE_TOLERANCE:
            out.append(Issue(
                'tax_line_mismatch', ERROR,
                f'{_KIND_ES.get(t.kind, t.kind)} {t.rate}%: {t.amount} no corresponde al {t.rate}% de {t.base} ({expected_amount}).',
                'tax_lines', True,
            ))
    _check_lines_sum(facts, out)
    if facts.delivery_notes_base is not None and base is not None:
        if abs(abs(base) - abs(facts.delivery_notes_base)) > LINE_TOLERANCE:
            out.append(Issue(
                'delivery_notes_mismatch', WARNING,
                f'Los albaranes enlazados suman {facts.delivery_notes_base} de base y la factura {base}: '
                f'puede faltar o sobrar algún albarán.',
                'delivery_notes',
            ))
    if facts.kind != 'credit_note' and any(x is not None and x < 0 for x in (base, total)):
        out.append(Issue('negative_amount', WARNING, 'Importe negativo en un documento que no es un abono.', 'total_amount'))


def _check_lines_sum(facts: DocumentFacts, out):
    """Aviso si las líneas no suman ni la base ni el total (pueden faltar líneas por leer).

    Se admite que los importes de línea sean netos (suman la base) o con IVA (suman el total).
    """
    amounts = facts.line_amounts
    base, total = facts.base_amount, facts.total_amount
    if len(amounts) < 2 or (base is None and total is None):
        return
    s = sum(amounts, Decimal(0))
    tol = max(LINE_TOLERANCE, Decimal('0.01') * len(amounts))   # redondeos línea a línea
    if any(ref is not None and abs(s - ref) <= tol for ref in (base, total)):
        return
    ref = base if base is not None else total
    out.append(Issue(
        'lines_sum_mismatch', WARNING,
        f'Las líneas suman {s} y no coinciden con {"la base" if base is not None else "el total"} ({ref}): '
        f'puede que falten líneas por leer.',
        'lines',
    ))


def _check_rates(facts: DocumentFacts, out):
    allowed = {
        'vat': (VAT_RATES, 'IVA/IGIC'),
        'withholding': (WITHHOLDING_RATES, 'retención'),
        'surcharge': (SURCHARGE_RATES, 'recargo de equivalencia'),
    }
    for t in facts.tax_lines:
        if t.rate is None or t.kind not in allowed:
            continue
        rates, label = allowed[t.kind]
        if t.rate.normalize() not in {r.normalize() for r in rates}:
            out.append(Issue('unusual_rate', WARNING, f'Tipo de {label} poco habitual: {t.rate}%.', 'tax_lines'))


def _check_tax_id(facts: DocumentFacts, out):
    value = facts.supplier_tax_id
    chk = check_tax_id(value)
    if chk is None:
        if facts.kind in INVOICE_KINDS:
            out.append(Issue(
                'missing_supplier_tax_id', ERROR,
                'No se ha podido leer el NIF/CIF del proveedor (una factura completa debe llevarlo).',
                'supplier_tax_id', True,
            ))
        return
    if chk.valid is False:
        out.append(Issue(
            'invalid_tax_id', ERROR,
            f'El NIF/CIF del proveedor ({value}) no es válido: revisa el dígito de control.',
            'supplier_tax_id', True,
        ))
    elif chk.kind == 'foreign':
        out.append(Issue(
            'foreign_tax_id', INFO,
            f'El proveedor tiene un identificador fiscal extranjero ({value}); no se puede comprobar.',
            'supplier_tax_id',
        ))


def _check_flow(facts: DocumentFacts, clinic, out):
    own = own_tax_ids(clinic)
    if not own:
        out.append(Issue(
            'clinic_without_tax_id', INFO,
            'La clínica no tiene NIF configurado en «Mi clínica»: no se puede comprobar que el documento vaya a su nombre.',
            'recipient_tax_id',
        ))
        return
    flow = compute_flow(facts.supplier_tax_id, facts.recipient_tax_id, own)
    if flow == FLOW_ISSUED:
        out.append(Issue(
            'issued_by_clinic', ERROR,
            'El emisor es la propia clínica: parece una factura emitida, no una compra.',
            'supplier_tax_id',
        ))
    elif flow == FLOW_UNKNOWN and facts.recipient_tax_id:
        # Habitual cuando un profesional autónomo compra a su nombre: se avisa, no se bloquea.
        out.append(Issue(
            'recipient_not_clinic', WARNING,
            f'El documento va a nombre de otro NIF ({facts.recipient_tax_id}), no del de la clínica.',
            'recipient_tax_id',
        ))


def own_tax_ids(clinic) -> list[str]:
    """NIF propios de la clínica. Hoy solo `Clinic.nif`; mañana, sus emisores fiscales."""
    nif = clean_tax_id(getattr(clinic, 'nif', '') or '')
    return [nif] if nif else []


def find_duplicate_by_number(clinic, *, supplier_tax_id, document_number, exclude_pk=None):
    """Otro documento vivo de la clínica con el mismo NIF de proveedor y número, o None."""
    from purchases.models import PurchaseDocument

    number = (document_number or '').strip()
    tax_id = clean_tax_id(supplier_tax_id or '')
    if not number or not tax_id:
        return None   # sin NIF de emisor no hay forma fiable de comparar
    qs = PurchaseDocument.objects.filter(
        clinic=clinic, document_number__iexact=number,
    ).filter(_q_supplier_tax_id(tax_id))
    if exclude_pk:
        qs = qs.exclude(pk=exclude_pk)
    return qs.order_by('pk').first()


def _q_supplier_tax_id(tax_id):
    from django.db.models import Q

    return Q(supplier__tax_id=tax_id) | Q(supplier__isnull=True, supplier_tax_id=tax_id)


def fallback_problems(issues) -> list[Issue]:
    """Incidencias que justifican reintentar con el modelo de respaldo."""
    return [i for i in issues if i.severity == ERROR and i.model_fixable]
