"""Pedidos a proveedores y los enlaces pedido → albarán → factura.

- Un pedido nace borrador con su número (`PED-AAAA-NNNN`), se envía (desde el
  navegador: imprimir o correo; el servidor no manda nada) y se va recibiendo con
  albaranes.
- Un albarán, o una factura sin albarán, apunta a su pedido (`order`).
- Una factura cubre uno o varios albaranes (`invoice` del albarán).

El OCR propone los enlaces (`order_reference`, `referenced_delivery_notes`) y una
persona los confirma en la revisión: aquí solo se calculan candidatos y propuestas,
y se aplican los que ella elige. Todo cambio va con `save()` uno a uno (auditado).
"""
import re
from dataclasses import dataclass, field
from decimal import Decimal

from django.db import models, transaction
from django.db.models import Q
from django.utils import timezone

from purchases.extraction.normalize import reference_key
from purchases.models import PurchaseDocument, PurchaseOrder, PurchaseOrderSequence
from purchases.tax_id import clean_tax_id


class LinkError(Exception):
    pass


# ---------------------------------------------------------------------------
# Pedidos
# ---------------------------------------------------------------------------

def next_order_number(clinic, today=None) -> str:
    """`PED-{año}-{correlativo}` por clínica, con bloqueo de fila contra duplicados."""
    from billing.managers import series_year

    year = series_year(clinic, today)
    with transaction.atomic():
        sequence, _ = PurchaseOrderSequence.objects.select_for_update().get_or_create(clinic=clinic, year=year)
        sequence.last_value = models.F('last_value') + 1
        sequence.save(update_fields=['last_value'])
        sequence.refresh_from_db(fields=['last_value'])
    return f'PED-{year}-{sequence.last_value:04d}'


def save_order(order, lines_formset, *, user=None) -> PurchaseOrder:
    """Guarda un pedido en borrador y sus líneas. Las nuevas van al final."""
    if order.pk and not order.is_editable:
        raise LinkError('Un pedido enviado no se edita: cancélalo y haz otro.')
    with transaction.atomic():
        if not order.pk:
            order.number = next_order_number(order.clinic)
            order.created_by = user if getattr(user, 'pk', None) else None
        order.save()
        lines_formset.instance = order
        lines = lines_formset.save(commit=False)
        for obj in lines_formset.deleted_objects:
            obj.delete()
        for offset, line in enumerate(lines, start=1):
            line.order = order
            if not line.pk:
                line.position = 10_000 + offset
            line.save()
        _renumber(order)
    return order


def _renumber(order):
    for position, line in enumerate(order.lines.order_by('position', 'pk'), start=1):
        if line.position != position:
            line.position = position
            line.save(update_fields=['position', 'updated_at'])


def mark_sent(order) -> PurchaseOrder:
    with transaction.atomic():
        order = PurchaseOrder.objects.select_for_update().get(pk=order.pk)
        if order.status != PurchaseOrder.Status.DRAFT:
            raise LinkError('Solo se marca como enviado un pedido en borrador.')
        if not order.lines.exists():
            raise LinkError('Añade al menos una línea antes de enviar el pedido.')
        order.status = PurchaseOrder.Status.SENT
        order.sent_at = timezone.now()
        order.save(update_fields=['status', 'sent_at', 'updated_at'])
    return order


def mark_received(order) -> PurchaseOrder:
    """«Recibido completo» a mano: vale aunque las líneas digan que falta algo."""
    with transaction.atomic():
        order = PurchaseOrder.objects.select_for_update().get(pk=order.pk)
        if not order.is_open:
            raise LinkError('Solo se da por recibido un pedido enviado.')
        order.status = PurchaseOrder.Status.RECEIVED
        order.received_at = timezone.now()
        order.received_manually = True
        order.save(update_fields=['status', 'received_at', 'received_manually', 'updated_at'])
    return order


def reopen_reception(order) -> PurchaseOrder:
    """«Falta algo»: vuelve a esperar entregas (recibido en parte si ya llegó algo)."""
    with transaction.atomic():
        order = PurchaseOrder.objects.select_for_update().get(pk=order.pk)
        if order.status != PurchaseOrder.Status.RECEIVED:
            raise LinkError('El pedido no está recibido.')
        delivered = order.documents.filter(
            kind=PurchaseDocument.Kind.DELIVERY_NOTE, status=PurchaseDocument.Status.CONFIRMED,
        ).exists()
        order.status = PurchaseOrder.Status.PARTIAL if delivered else PurchaseOrder.Status.SENT
        order.received_at = None
        order.received_manually = False
        order.save(update_fields=['status', 'received_at', 'received_manually', 'updated_at'])
    return order


def cancel_order(order) -> PurchaseOrder:
    with transaction.atomic():
        order = PurchaseOrder.objects.select_for_update().get(pk=order.pk)
        if order.status not in (PurchaseOrder.Status.DRAFT, PurchaseOrder.Status.SENT):
            raise LinkError('Un pedido que ya ha recibido mercancía no se cancela.')
        order.status = PurchaseOrder.Status.CANCELLED
        order.cancelled_at = timezone.now()
        order.save(update_fields=['status', 'cancelled_at', 'updated_at'])
    return order


def register_delivery(order, *, complete: bool) -> PurchaseOrder:
    """Se ha confirmado (o reabierto, o borrado) un albarán de este pedido.

    Con `complete` la persona lo da por recibido aunque falte algo; si no, el estado
    sale de lo recibido por líneas.
    """
    order = PurchaseOrder.objects.select_for_update().get(pk=order.pk)
    if complete and order.is_open:
        order.status = PurchaseOrder.Status.RECEIVED
        order.received_at = timezone.now()
        order.received_manually = True
        order.save(update_fields=['status', 'received_at', 'received_manually', 'updated_at'])
        return order
    return refresh_order_status(order)


def order_mail_body(order) -> str:
    """Texto plano del pedido para un `mailto:`. Sin precios: es lo que se pide."""
    clinic = order.clinic
    rows = [f'Hola, os enviamos el pedido {order.number} de {clinic.name}:', '']
    for line in order.lines.all():
        ref = f' (ref. {line.reference})' if line.reference else ''
        rows.append(f'- {line.quantity.normalize():f} × {line.description}{ref}')
    if order.expected_date:
        rows += ['', f'Lo necesitaríamos para el {order.expected_date:%d/%m/%Y}.']
    if order.notes:
        rows += ['', order.notes]
    rows += ['', f'Por favor, indicad el número de pedido {order.number} en el albarán y en la factura.', '', 'Gracias.']
    return '\n'.join(rows)


# ---------------------------------------------------------------------------
# Enlaces desde un documento
# ---------------------------------------------------------------------------

def _supplier_q(doc, *, for_documents=True):
    """Filas del mismo proveedor que `doc` (por FK o por NIF). Vacío si no se sabe.

    Los documentos sin proveedor elegido todavía se reconocen por el NIF leído; los
    pedidos siempre tienen proveedor.
    """
    tax_id = clean_tax_id(doc.supplier.tax_id if doc.supplier_id else doc.supplier_tax_id)
    conds = Q()
    if doc.supplier_id:
        conds |= Q(supplier_id=doc.supplier_id)
    if tax_id:
        conds |= Q(supplier__tax_id=tax_id)
        if for_documents:
            conds |= Q(supplier__isnull=True, supplier_tax_id=tax_id)
    return conds


def order_candidates(doc):
    """Pedidos a los que puede apuntar `doc`: abiertos y del mismo proveedor (si se sabe)."""
    if not doc.links_to_order:
        return PurchaseOrder.objects.none()
    qs = PurchaseOrder.objects.filter(clinic_id=doc.clinic_id).select_related('supplier')
    open_q = Q(status__in=PurchaseOrder.OPEN_STATUSES)
    if doc.order_id:
        open_q |= Q(pk=doc.order_id)
    qs = qs.filter(open_q)
    supplier_q = _supplier_q(doc, for_documents=False)
    if supplier_q:
        qs = qs.filter(supplier_q | Q(pk=doc.order_id or 0))
    return qs.order_by('-order_date', '-pk')


def suggested_order(doc):
    """El pedido que cita el documento, si es uno de sus candidatos."""
    key = reference_key(doc.order_reference)
    if not key:
        return None
    for order in order_candidates(doc):
        if reference_key(order.number) == key:
            return order
    return None


def delivery_note_candidates(doc):
    """Albaranes que puede cubrir una factura: del mismo proveedor, sin facturar (o ya suyos)."""
    if not doc.is_invoice_like or not doc.pk:
        return PurchaseDocument.objects.none()
    supplier_q = _supplier_q(doc)
    if not supplier_q:
        return PurchaseDocument.objects.filter(clinic_id=doc.clinic_id, invoice_id=doc.pk)
    return (
        PurchaseDocument.objects.filter(
            clinic_id=doc.clinic_id, kind=PurchaseDocument.Kind.DELIVERY_NOTE,
            status__in=[PurchaseDocument.Status.REVIEW, PurchaseDocument.Status.CONFIRMED],
        )
        .filter(Q(invoice__isnull=True) | Q(invoice_id=doc.pk))
        .filter(supplier_q)
        .exclude(pk=doc.pk)
        .order_by('issue_date', 'pk')
    )


def suggested_delivery_notes(doc) -> list:
    """Los candidatos ya enlazados, más los que la factura cita por número."""
    keys = {reference_key(ref) for ref in doc.referenced_delivery_notes or []} - {''}
    return [
        note for note in delivery_note_candidates(doc)
        if note.invoice_id == doc.pk or reference_key(note.document_number) in keys
    ]


@dataclass
class Links:
    order: PurchaseOrder | None = None
    delivery_notes: list = field(default_factory=list)


def apply_links(doc, links: Links) -> None:
    """Aplica los enlaces que la persona ha elegido. Debe ir dentro de una transacción."""
    if links.order is not None:
        if not doc.links_to_order:
            raise LinkError('Este tipo de documento no se enlaza a un pedido.')
        if links.order.clinic_id != doc.clinic_id:
            raise LinkError('El pedido es de otra clínica.')
    if doc.order_id != (links.order.pk if links.order else None):
        doc.order = links.order
        doc.save(update_fields=['order', 'updated_at'])

    if not doc.is_invoice_like:
        if doc.delivery_notes.exists():
            links = Links(order=links.order, delivery_notes=[])   # cambió de tipo: suelta los albaranes
        elif not links.delivery_notes:
            return
        else:
            raise LinkError('Solo una factura cubre albaranes.')
    chosen = {note.pk: note for note in links.delivery_notes}
    for note in chosen.values():
        if note.clinic_id != doc.clinic_id or not note.is_delivery_note:
            raise LinkError('Uno de los albaranes elegidos no es válido.')
        if note.invoice_id not in (None, doc.pk):
            raise LinkError(f'El albarán {note.document_number or note.pk} ya está en otra factura.')
    for note in doc.delivery_notes.all():
        if note.pk not in chosen:
            note.invoice = None
            note.save(update_fields=['invoice', 'updated_at'])
    for note in chosen.values():
        if note.invoice_id != doc.pk:
            note.invoice = doc
            note.save(update_fields=['invoice', 'updated_at'])


def delivery_notes_base(doc) -> Decimal | None:
    """Suma de las bases de los albaranes de una factura; None si alguno no la tiene
    (albarán sin valorar) o no hay ninguno."""
    if not doc.pk:
        return None
    notes = list(doc.delivery_notes.all())
    if not notes or any(n.base_amount is None for n in notes):
        return None
    return sum((n.base_amount for n in notes), Decimal('0.00'))


# ---------------------------------------------------------------------------
# Recepción por líneas (C3)
# ---------------------------------------------------------------------------

def _words(text: str) -> str:
    import unicodedata

    text = unicodedata.normalize('NFKD', text or '').encode('ascii', 'ignore').decode().lower()
    return ' '.join(re.findall(r'[a-z0-9]+', text))


def _similar(a: str, b: str) -> float:
    from difflib import SequenceMatcher

    a, b = _words(a), _words(b)
    if not a or not b:
        return 0.0
    if len(a) >= 4 and len(b) >= 4 and (a in b or b in a):
        return 1.0
    return SequenceMatcher(None, a, b).ratio()


MATCH_THRESHOLD = 0.6


def suggest_received(doc, order) -> dict:
    """{id de línea del pedido: cantidad} que propone la revisión de un albarán.

    - Si ya se anotó algo para este albarán, eso.
    - Si el OCR leyó líneas, cada línea del pedido toma la cantidad de la línea del
      albarán que más se le parece (por descripción o referencia); las que no
      aparecen, 0. Una línea del albarán no se usa dos veces.
    - Si no se leyó ninguna línea, lo pendiente: lo normal es que llegue lo pedido.
    """
    saved = {r.order_line_id: r.quantity for r in doc.received_lines.all()}
    if saved:
        return saved
    order_lines = list(order.lines.all())
    read = [line for line in (doc.lines or []) if (line.get('description') or '').strip()]
    if not read:
        return {line.pk: line.pending_quantity for line in order_lines}
    out, used = {}, set()
    for line in order_lines:
        label = f'{line.reference} {line.description}' if line.reference else line.description
        best, best_score = None, 0.0
        for i, candidate in enumerate(read):
            if i in used:
                continue
            score = max(_similar(line.description, candidate['description']),
                        _similar(label, candidate['description']))
            if score > best_score:
                best, best_score = i, score
        quantity = Decimal('0')
        if best is not None and best_score >= MATCH_THRESHOLD:
            used.add(best)
            try:
                quantity = Decimal(str(read[best].get('quantity') or '0'))
            except ArithmeticError:
                quantity = Decimal('0')
        out[line.pk] = max(quantity, Decimal('0'))
    return out


def set_received_lines(doc, quantities: dict) -> None:
    """Rehace lo recibido con este albarán. `quantities`: {id de línea: cantidad}.

    Solo líneas del pedido del albarán; 0 o vacío = no llegó. Fila a fila (auditado).
    """
    from purchases.models import ReceivedLine

    order_line_ids = set(doc.order.lines.values_list('pk', flat=True)) if doc.order_id else set()
    wanted = {
        int(pk): Decimal(qty) for pk, qty in quantities.items()
        if qty and Decimal(qty) > 0 and int(pk) in order_line_ids
    }
    for row in doc.received_lines.all():
        if row.order_line_id not in wanted:
            row.delete()
        elif row.quantity != wanted[row.order_line_id]:
            row.quantity = wanted.pop(row.order_line_id)
            row.save(update_fields=['quantity', 'updated_at'])
        else:
            wanted.pop(row.order_line_id)
    for pk, qty in wanted.items():
        ReceivedLine.objects.create(document=doc, order_line_id=pk, quantity=qty)


def refresh_order_status(order) -> PurchaseOrder:
    """Recalcula el estado de un pedido enviado a partir de lo recibido.

    Todo recibido → `received`; algo → `partial`; nada → `sent`. Un borrador o un
    cancelado no se tocan, y un «recibido» marcado a mano (aunque falte algo) se
    respeta mientras no baje lo recibido: `force_received` lo distingue.
    """
    order = PurchaseOrder.objects.select_for_update().get(pk=order.pk)
    if order.status not in (PurchaseOrder.Status.SENT, PurchaseOrder.Status.PARTIAL,
                            PurchaseOrder.Status.RECEIVED):
        return order
    lines = list(order.lines.all())
    received = [line.received_quantity for line in lines]
    # Un albarán confirmado sin cantidades anotadas también es «ha llegado algo».
    delivered = order.documents.filter(
        kind=PurchaseDocument.Kind.DELIVERY_NOTE, status=PurchaseDocument.Status.CONFIRMED,
    ).exists()
    if lines and all(r >= line.quantity for r, line in zip(received, lines)):
        status = PurchaseOrder.Status.RECEIVED
    elif delivered or any(r > 0 for r in received):
        status = PurchaseOrder.Status.PARTIAL
    else:
        status = PurchaseOrder.Status.SENT
    if order.status == PurchaseOrder.Status.RECEIVED and order.received_manually and status != PurchaseOrder.Status.SENT:
        return order
    if status != order.status:
        order.status = status
        order.received_at = timezone.now() if status == PurchaseOrder.Status.RECEIVED else None
        if status != PurchaseOrder.Status.RECEIVED:
            order.received_manually = False
        order.save(update_fields=['status', 'received_at', 'received_manually', 'updated_at'])
    return order
