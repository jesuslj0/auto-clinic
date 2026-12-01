"""Operaciones sobre documentos de compra. Las vistas y la tarea solo llaman a esto.

- `create_document`: valida el archivo por contenido, lo guarda en el bucket privado
  y deja el documento en cola. La lectura se encola al confirmar la transacción.
- `process_document`: lo que hace la tarea de Celery. Lee con Claude (Haiku y, si
  hace falta, Sonnet), valida y deja el documento **por revisar**. Nunca confirma.
- `save_review` / `confirm_document` / `reopen_document`: lo que hace una persona.
"""
import hashlib
import logging
from decimal import Decimal, InvalidOperation

from django.core.files.base import ContentFile
from django.db import transaction
from django.utils import timezone

from purchases.extraction import ExtractionError, ExtractionInput, run_extraction
from purchases.extraction.preprocess import EXTENSIONS, preprocess
from purchases.models import PurchaseDocument, Supplier
from purchases.tax_id import clean_tax_id
from purchases.validation import (
    facts_from_document,
    facts_from_extraction,
    fallback_problems,
    find_duplicate_by_number,
    issues_to_json,
    own_tax_ids,
    validate,
)

logger = logging.getLogger(__name__)

MAX_MONEY = Decimal('9999999999.99')   # cabe en DecimalField(max_digits=12, decimal_places=2)

#: Lo que ve la persona cuando la lectura falla. Genérico a propósito: el detalle
#: técnico queda en `ExtractionRun`.
FAILURE_MESSAGES = {
    'configuration': 'La lectura automática no está configurada. Rellena los datos a mano.',
    'unsupported_input': 'Este archivo no se puede leer automáticamente. Rellena los datos a mano.',
    'invalid_request': 'Este archivo no se puede leer automáticamente. Rellena los datos a mano.',
    'invalid_response': 'No se ha podido leer el documento. Vuelve a intentarlo o rellena los datos a mano.',
    'refused': 'No se ha podido leer el documento. Vuelve a intentarlo o rellena los datos a mano.',
    'rate_limited': 'El servicio de lectura está saturado. Vuelve a intentarlo dentro de un rato.',
    'timeout': 'El servicio de lectura no responde. Vuelve a intentarlo dentro de un rato.',
    'provider_unavailable': 'El servicio de lectura no responde. Vuelve a intentarlo dentro de un rato.',
    'storage': 'No se ha podido abrir el archivo guardado.',
}
DEFAULT_FAILURE = 'No se ha podido leer el documento. Rellena los datos a mano.'


class DuplicateUpload(Exception):
    """El mismo archivo ya está subido en esta clínica."""

    def __init__(self, existing):
        super().__init__(f'Este archivo ya está subido (documento #{existing.pk}).')
        self.existing = existing


class DuplicateDocument(Exception):
    """Ya hay un documento del mismo proveedor con el mismo número."""

    def __init__(self, existing):
        super().__init__(
            f'Ya hay un documento de este proveedor con el número «{existing.document_number}» '
            f'(#{existing.pk}).'
        )
        self.existing = existing


class InvalidState(Exception):
    pass


# ---------------------------------------------------------------------------
# Subida
# ---------------------------------------------------------------------------

def create_document(*, clinic, user, content: bytes) -> PurchaseDocument:
    """Guarda un archivo nuevo y encola su lectura.

    Lanza `PreprocessError` (tipo, tamaño, páginas, archivo dañado) o
    `DuplicateUpload`. Se guarda el archivo ya preparado: una foto sin metadatos
    (GPS, modelo de teléfono), un PDF tal cual.
    """
    pre = preprocess(content)
    checksum = hashlib.sha256(pre.content).hexdigest()
    existing = PurchaseDocument.objects.filter(clinic=clinic, checksum=checksum).order_by('pk').first()
    if existing is not None:
        raise DuplicateUpload(existing)

    with transaction.atomic():
        doc = PurchaseDocument(
            clinic=clinic,
            uploaded_by=user if getattr(user, 'pk', None) else None,
            mime_type=pre.mime_type,
            size_bytes=len(pre.content),
            page_count=pre.page_count,
            checksum=checksum,
            status=PurchaseDocument.Status.UPLOADED,
        )
        # El nombre se ignora (`purchase_document_upload_to` pone un UUID); la
        # extensión sale del tipo real.
        doc.file.save(f'documento{EXTENSIONS[pre.mime_type]}', ContentFile(pre.content), save=False)
        doc.save()
        queue_extraction(doc)
    return doc


def queue_extraction(doc):
    """Encola la lectura al confirmar la transacción. Si el broker no está, queda en cola
    y se puede relanzar con «Volver a leer»: subir no falla por eso."""
    from purchases.tasks import extract_purchase_document

    doc_id = doc.pk

    def _send():
        try:
            extract_purchase_document.delay(doc_id)
        except Exception:  # noqa: BLE001 — el broker caído no debe tumbar la subida
            logger.exception('No se pudo encolar la lectura del documento de compra %s', doc_id)

    transaction.on_commit(_send)


def request_reprocess(doc) -> PurchaseDocument:
    """«Volver a leer»: sustituye lo que haya con una lectura nueva."""
    with transaction.atomic():
        doc = PurchaseDocument.objects.select_for_update().get(pk=doc.pk)
        if doc.is_confirmed:
            raise InvalidState('Un documento confirmado no se vuelve a leer: primero reábrelo.')
        doc.status = PurchaseDocument.Status.UPLOADED
        doc.error_code = ''
        doc.error_message = ''
        doc.save(update_fields=['status', 'error_code', 'error_message', 'updated_at'])
        queue_extraction(doc)
    return doc


# ---------------------------------------------------------------------------
# Lectura automática (la tarea)
# ---------------------------------------------------------------------------

def process_document(document_id, *, extractor=None, fallback=None) -> PurchaseDocument | None:
    """Lee un documento en cola. Relanza los errores reintentables para que la tarea
    reintente; el resto deja el documento en `failed` con un mensaje para la persona."""
    with transaction.atomic():
        doc = (
            PurchaseDocument.objects.select_for_update()
            .select_related('clinic')
            .filter(pk=document_id)
            .first()
        )
        if doc is None or doc.status not in PurchaseDocument.PENDING_STATUSES:
            return doc   # borrado, ya leído o confirmado entretanto
        doc.status = PurchaseDocument.Status.PROCESSING
        doc.save(update_fields=['status', 'updated_at'])

    clinic = doc.clinic
    try:
        with doc.file.open('rb') as fh:
            content = fh.read()
    except Exception:  # noqa: BLE001 — cualquier fallo del almacenamiento
        logger.exception('No se pudo leer del bucket el documento de compra %s', doc.pk)
        return mark_failed(doc.pk, 'storage')

    inp = ExtractionInput(
        content=content, mime_type=doc.mime_type,
        clinic_name=clinic.name or '', clinic_tax_id=clinic.nif or '',
    )

    def validator(normalized):
        return fallback_problems(validate(facts_from_extraction(normalized), clinic=clinic, exclude_pk=doc.pk))

    try:
        outcome = run_extraction(
            doc, inp, own_tax_ids=own_tax_ids(clinic),
            extractor=extractor, fallback=fallback, validator=validator,
        )
    except ExtractionError as exc:
        if exc.retryable:
            raise
        return mark_failed(doc.pk, exc.code)

    return apply_extraction(doc.pk, outcome.normalized, used_fallback=outcome.used_fallback)


def mark_failed(document_id, code: str) -> PurchaseDocument | None:
    with transaction.atomic():
        doc = PurchaseDocument.objects.select_for_update().filter(pk=document_id).first()
        if doc is None or doc.status not in PurchaseDocument.PENDING_STATUSES:
            return doc
        doc.status = PurchaseDocument.Status.FAILED
        doc.error_code = code[:40]
        doc.error_message = FAILURE_MESSAGES.get(code, DEFAULT_FAILURE)
        doc.save(update_fields=['status', 'error_code', 'error_message', 'updated_at'])
    return doc


def _money(value) -> Decimal | None:
    if value is None:
        return None
    try:
        value = Decimal(value).quantize(Decimal('0.01'))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return value if abs(value) <= MAX_MONEY else None


def _text(value) -> str | None:
    return None if value is None else str(value)


def apply_extraction(document_id, n, *, used_fallback=False) -> PurchaseDocument | None:
    """Copia lo leído al documento y lo deja por revisar."""
    with transaction.atomic():
        doc = (
            PurchaseDocument.objects.select_for_update()
            .select_related('clinic')
            .filter(pk=document_id)
            .first()
        )
        if doc is None or doc.status not in PurchaseDocument.PENDING_STATUSES:
            return doc

        kinds = set(PurchaseDocument.Kind.values)
        doc.kind = n.kind if n.kind in kinds else PurchaseDocument.Kind.OTHER
        doc.supplier_name = n.issuer_name or ''
        doc.supplier_tax_id = n.issuer_tax_id or ''
        doc.recipient_tax_id = n.recipient_tax_id or ''
        doc.document_number = n.document_number or ''
        doc.issue_date = n.issue_date
        doc.due_date = n.due_date
        doc.currency = n.currency
        doc.base_amount = _money(n.base_amount)
        doc.vat_amount = _money(n.tax_total('vat'))
        doc.surcharge_amount = _money(n.tax_total('surcharge'))
        doc.withholding_amount = _money(n.tax_total('withholding'))
        doc.total_amount = _money(n.total_amount)
        doc.tax_lines = [
            {'kind': t.kind, 'rate': _text(t.rate), 'base': _text(t.base), 'amount': _text(t.amount)}
            for t in n.tax_lines
        ]
        doc.lines = [
            {
                'position': line.position,
                'description': line.description,
                'quantity': _text(line.quantity),
                'unit_price': _text(line.unit_price),
                'tax_rate': _text(line.tax_rate),
                'amount': _text(line.amount),
                'page': line.page,
            }
            for line in n.lines
        ]
        doc.iban = n.iban
        doc.order_reference = n.order_reference
        doc.referenced_delivery_notes = n.delivery_note_references
        doc.extraction_notes = n.notes
        doc.confidence = n.confidence
        doc.confidence_global = round(n.confidence_global, 4)
        doc.used_fallback = used_fallback
        doc.extracted_at = timezone.now()
        doc.error_code = ''
        doc.error_message = ''
        if doc.supplier_id is None:
            doc.supplier = match_supplier(doc.clinic, doc.supplier_tax_id)
        doc.issues = issues_to_json(validate(facts_from_document(doc), clinic=doc.clinic, exclude_pk=doc.pk))
        doc.status = PurchaseDocument.Status.REVIEW
        doc.save()
    return doc


def match_supplier(clinic, tax_id) -> Supplier | None:
    tax_id = clean_tax_id(tax_id or '')
    if not tax_id:
        return None
    return Supplier.objects.filter(clinic=clinic, tax_id=tax_id).first()


# ---------------------------------------------------------------------------
# Revisión (una persona)
# ---------------------------------------------------------------------------

def revalidate(doc) -> None:
    doc.issues = issues_to_json(validate(facts_from_document(doc), clinic=doc.clinic, exclude_pk=doc.pk))


def _apply_links_and_reception(doc, links, received):
    from purchases.orders import apply_links, set_received_lines

    if links is not None:
        apply_links(doc, links)
    if received is not None and doc.is_delivery_note:
        set_received_lines(doc, received)
    elif not doc.is_delivery_note and doc.received_lines.exists():
        set_received_lines(doc, {})   # dejó de ser albarán: no recibe nada


def save_review(doc, links=None, received=None) -> PurchaseDocument:
    """Guarda los cambios de la revisión (el formulario ya los ha puesto en `doc`).

    `links` (`purchases.orders.Links`): el pedido y, en una factura, los albaranes
    que cubre, tal y como los ha dejado la persona. None = no tocar los enlaces.
    `received`: en un albarán de un pedido, {id de línea del pedido: cantidad}.
    Mientras no se confirma no cuenta para el pedido.
    """

    if not doc.is_editable:
        raise InvalidState('Este documento no se puede editar en su estado actual.')
    with transaction.atomic():
        if doc.status == PurchaseDocument.Status.FAILED:
            # Rellenado a mano: pasa a revisión como cualquier otro.
            doc.status = PurchaseDocument.Status.REVIEW
        doc.save()
        _apply_links_and_reception(doc, links, received)
        revalidate(doc)
        doc.save(update_fields=['issues', 'updated_at'])
    return doc


def ensure_supplier(doc) -> Supplier | None:
    """El proveedor del documento: el elegido, el que ya tiene ese NIF, o uno nuevo."""
    if doc.supplier_id:
        return doc.supplier
    tax_id = clean_tax_id(doc.supplier_tax_id)
    name = (doc.supplier_name or '').strip()
    if tax_id:
        existing = match_supplier(doc.clinic, tax_id)
        if existing is not None:
            return existing
        return Supplier.objects.create(clinic=doc.clinic, name=name or tax_id, tax_id=tax_id, iban=doc.iban)
    if name:
        existing = Supplier.objects.filter(clinic=doc.clinic, tax_id='', name__iexact=name).first()
        return existing or Supplier.objects.create(clinic=doc.clinic, name=name)
    return None


def confirm_document(doc, user, links=None, *, order_complete=False, received=None) -> PurchaseDocument:
    """Da el documento por bueno: cuenta como gasto (si es factura, abono o ticket).

    Si es un albarán de un pedido, lo recibido por líneas (`received`) pasa a contar y
    el pedido se recalcula: recibido en parte o recibido. `order_complete` lo da por
    recibido aunque falte algo (solo la persona sabe si el resto va a llegar).
    """
    from purchases.orders import register_delivery

    with transaction.atomic():
        locked = PurchaseDocument.objects.select_for_update().get(pk=doc.pk)
        if not locked.is_editable:
            raise InvalidState('Este documento ya no está pendiente de revisar.')
        doc.supplier = ensure_supplier(doc)
        if doc.supplier is None:
            raise InvalidState('Indica el proveedor antes de confirmar.')
        dup = find_duplicate_by_number(
            doc.clinic, supplier_tax_id=doc.supplier.tax_id or doc.supplier_tax_id,
            document_number=doc.document_number, exclude_pk=doc.pk,
        )
        if dup is not None:
            raise DuplicateDocument(dup)
        doc.status = PurchaseDocument.Status.CONFIRMED
        doc.confirmed_by = user if getattr(user, 'pk', None) else None
        doc.confirmed_at = timezone.now()
        doc.save()
        _apply_links_and_reception(doc, links, received)
        revalidate(doc)
        doc.save(update_fields=['issues', 'updated_at'])
        if doc.is_delivery_note and doc.order_id:
            register_delivery(doc.order, complete=order_complete)
    return doc


def reopen_document(doc) -> PurchaseDocument:
    with transaction.atomic():
        doc = PurchaseDocument.objects.select_for_update().get(pk=doc.pk)
        if not doc.is_confirmed:
            raise InvalidState('Solo se reabre un documento confirmado.')
        doc.status = PurchaseDocument.Status.REVIEW
        doc.confirmed_by = None
        doc.confirmed_at = None
        doc.save(update_fields=['status', 'confirmed_by', 'confirmed_at', 'updated_at'])
        if doc.is_delivery_note and doc.order_id:
            # Lo que trajo deja de contar hasta que se vuelva a confirmar.
            from purchases.orders import refresh_order_status

            refresh_order_status(doc.order)
    return doc
