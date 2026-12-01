"""Pedidos y enlaces pedido → albarán → factura (fase C2)."""
import itertools
from datetime import date
from decimal import Decimal

import pytest
from django.urls import reverse

from purchases.extraction.schemas import Party
from purchases.models import PurchaseDocument, PurchaseOrder, PurchaseOrderLine
from purchases.orders import (
    LinkError,
    Links,
    cancel_order,
    mark_received,
    mark_sent,
    next_order_number,
    order_mail_body,
    reopen_reception,
)
from purchases.services import confirm_document, create_document, process_document
from tests.purchases.fakes import make_result, pdf_bytes

pytestmark = pytest.mark.django_db

_tags = itertools.count()


@pytest.fixture
def web(client, admin_user):
    client.force_login(admin_user)
    return client


@pytest.fixture
def read_as(clinic_with_nif, admin_user, fake_extractors):
    """Sube un documento y lo «lee» con el resultado indicado. Devuelve el documento por revisar."""
    primary, _ = fake_extractors

    def _read(**result):
        primary.responses = [make_result(**result)]
        doc = create_document(clinic=clinic_with_nif, user=admin_user, content=pdf_bytes(tag=next(_tags)))
        return process_document(doc.pk)

    return _read


@pytest.fixture
def order(clinic_with_nif, supplier_a, admin_user):
    order = PurchaseOrder.objects.create(
        clinic=clinic_with_nif, supplier=supplier_a, number=next_order_number(clinic_with_nif),
        order_date=date(2026, 3, 1), created_by=admin_user,
    )
    PurchaseOrderLine.objects.create(order=order, description='Fieltro adhesivo', quantity=Decimal('2'), unit_price=Decimal('30'))
    PurchaseOrderLine.objects.create(order=order, description='Bisturí desechable', quantity=Decimal('4'), unit_price=Decimal('10'))
    return order


@pytest.fixture
def sent_order(order):
    return mark_sent(order)


def _delivery_note(read_as, number, base='60.00', **over):
    return read_as(
        document_type='delivery_note', document_number=number, base_amount=base,
        tax_lines=[], total_amount=base, **over,
    )


@pytest.mark.parametrize('a, b', [
    ('PED-2026-0003', 'ped 2026/0003'),
    ('PED-2026-0003', 'PED20260003'),
    ('PED-2026-0003', 'Su pedido: PED-2026-0003'),
    ('A-2', 'Alb. A-2'),
    ('A-2', 'Albarán nº A-2'),
    ('1234', 'Albaran: 1234'),
])
def test_reference_keys_match(a, b):
    from purchases.extraction.normalize import reference_key

    assert reference_key(a) == reference_key(b)


def test_reference_keys_do_not_match_partially():
    from purchases.extraction.normalize import reference_key

    assert reference_key('12') != reference_key('112')


class TestOrderLifecycle:
    def test_numbers_are_per_clinic_and_year(self, clinic_a, clinic_b):
        assert next_order_number(clinic_a).endswith('-0001')
        assert next_order_number(clinic_a).endswith('-0002')
        assert next_order_number(clinic_b).endswith('-0001')
        assert next_order_number(clinic_a).startswith('PED-')

    def test_estimated_total(self, order):
        assert order.estimated_total == Decimal('100.00')

    def test_send_needs_lines(self, clinic_a, supplier_a):
        empty = PurchaseOrder.objects.create(clinic=clinic_a, supplier=supplier_a, number='X', order_date=date.today())
        with pytest.raises(LinkError):
            mark_sent(empty)

    def test_send_receive_reopen(self, sent_order):
        assert sent_order.status == PurchaseOrder.Status.SENT and sent_order.sent_at
        received = mark_received(sent_order)
        assert received.status == PurchaseOrder.Status.RECEIVED
        assert reopen_reception(received).status == PurchaseOrder.Status.SENT   # sin albaranes: enviado

    def test_cancel_only_before_anything_arrives(self, sent_order, read_as, admin_user):
        note = _delivery_note(read_as, 'A-1')
        confirm_document(note, admin_user, Links(order=sent_order))
        with pytest.raises(LinkError):
            cancel_order(sent_order)

    def test_sent_order_is_not_deleted(self, sent_order):
        assert not sent_order.can_be_deleted()

    def test_mail_body_has_no_prices_and_asks_for_the_number(self, order):
        body = order_mail_body(order)
        assert '2 × Fieltro adhesivo' in body and '30' not in body
        assert order.number in body


class TestDeliveryAgainstOrder:
    def test_ocr_reference_suggests_the_order(self, web, sent_order, read_as):
        note = _delivery_note(read_as, 'A-1', order_reference=sent_order.number.lower().replace('-', ' '))
        html = web.get(reverse('purchases:document-detail', args=[note.pk])).content.decode()
        assert f'cita el pedido {sent_order.number}' in html
        assert f'<option value="{sent_order.pk}" selected>' in html

    def test_partial_then_complete_by_lines(self, sent_order, read_as, admin_user):
        fieltro, bisturi = sent_order.lines.order_by('position')
        first = _delivery_note(read_as, 'A-1')
        confirm_document(first, admin_user, Links(order=sent_order), received={fieltro.pk: Decimal('2')})
        sent_order.refresh_from_db()
        assert sent_order.status == PurchaseOrder.Status.PARTIAL
        assert first.order == sent_order
        assert fieltro.received_quantity == 2 and bisturi.pending_quantity == 4

        second = _delivery_note(read_as, 'A-2', base='40.00')
        confirm_document(second, admin_user, Links(order=sent_order), received={bisturi.pk: Decimal('4')})
        sent_order.refresh_from_db()
        assert sent_order.status == PurchaseOrder.Status.RECEIVED   # sin marcar nada: llegó todo
        assert not sent_order.received_manually
        assert reopen_reception(sent_order).status == PurchaseOrder.Status.PARTIAL   # ya llegó algo

    def test_delivery_without_quantities_still_counts_as_partial(self, sent_order, read_as, admin_user):
        note = _delivery_note(read_as, 'A-1')
        confirm_document(note, admin_user, Links(order=sent_order))
        sent_order.refresh_from_db()
        assert sent_order.status == PurchaseOrder.Status.PARTIAL

    def test_manual_complete_is_kept_although_lines_are_missing(self, sent_order, read_as, admin_user):
        fieltro = sent_order.lines.order_by('position').first()
        note = _delivery_note(read_as, 'A-1')
        confirm_document(note, admin_user, Links(order=sent_order), received={fieltro.pk: 2}, order_complete=True)
        sent_order.refresh_from_db()
        assert sent_order.status == PurchaseOrder.Status.RECEIVED and sent_order.received_manually

    def test_reopening_the_note_takes_its_goods_back(self, sent_order, read_as, admin_user):
        from purchases.services import reopen_document

        fieltro, bisturi = sent_order.lines.order_by('position')
        note = _delivery_note(read_as, 'A-1')
        confirm_document(note, admin_user, Links(order=sent_order), received={fieltro.pk: 2, bisturi.pk: 4})
        sent_order.refresh_from_db()
        assert sent_order.status == PurchaseOrder.Status.RECEIVED
        reopen_document(note)
        sent_order.refresh_from_db()
        assert sent_order.status == PurchaseOrder.Status.SENT
        assert fieltro.received_quantity == 0   # en revisión no cuenta

    def test_quantities_for_lines_of_another_order_are_ignored(self, sent_order, read_as, admin_user, clinic_with_nif, supplier_a):
        other = PurchaseOrder.objects.create(clinic=clinic_with_nif, supplier=supplier_a, number='PED-OTRO', order_date=date.today())
        foreign_line = PurchaseOrderLine.objects.create(order=other, description='Otra cosa', quantity=1)
        note = _delivery_note(read_as, 'A-1')
        confirm_document(note, admin_user, Links(order=sent_order), received={foreign_line.pk: 1})
        assert not note.received_lines.exists()

    def test_suggestion_matches_read_lines_by_description(self, sent_order, read_as):
        from purchases.extraction.schemas import Line
        from purchases.orders import suggest_received

        fieltro, bisturi = sent_order.lines.order_by('position')
        note = _delivery_note(read_as, 'A-1', lines=[
            Line(description='FIELTRO ADHESIVO 5MM', quantity='1', unit_price=None, tax_rate=None, amount=None),
            Line(description='Gasas estériles', quantity='9', unit_price=None, tax_rate=None, amount=None),
        ])
        assert suggest_received(note, sent_order) == {fieltro.pk: Decimal('1'), bisturi.pk: Decimal('0')}

    def test_suggestion_without_read_lines_is_what_is_pending(self, sent_order, read_as):
        from purchases.orders import suggest_received

        note = _delivery_note(read_as, 'A-1', lines=[])
        fieltro, bisturi = sent_order.lines.order_by('position')
        assert suggest_received(note, sent_order) == {fieltro.pk: Decimal('2'), bisturi.pk: Decimal('4')}

    def test_draft_and_other_suppliers_orders_are_not_offered(self, web, order, read_as, clinic_with_nif):
        from purchases.models import Supplier

        other = Supplier.objects.create(clinic=clinic_with_nif, name='Otro', tax_id='12345678Z')
        foreign = PurchaseOrder.objects.create(
            clinic=clinic_with_nif, supplier=other, number='PED-X', order_date=date.today(),
            status=PurchaseOrder.Status.SENT,
        )
        note = _delivery_note(read_as, 'A-1')
        html = web.get(reverse('purchases:document-detail', args=[note.pk])).content.decode()
        assert order.number not in html       # borrador: aún no se ha pedido
        assert 'PED-X' not in html            # de otro proveedor

    def test_review_post_links_and_confirms(self, web, sent_order, read_as):
        note = _delivery_note(read_as, 'A-1')
        response = web.post(reverse('purchases:document-detail', args=[note.pk]), {
            'kind': 'delivery_note', 'supplier': '', 'supplier_name': note.supplier_name,
            'supplier_tax_id': note.supplier_tax_id, 'document_number': 'A-1',
            'issue_date': '2026-03-15', 'due_date': '', 'base_amount': '60.00', 'vat_amount': '',
            'surcharge_amount': '', 'withholding_amount': '', 'total_amount': '60.00', 'paid_on': '',
            'notes': '', 'order': sent_order.pk, 'order_complete': 'on', 'action': 'confirm',
        })
        assert response.status_code == 302
        note.refresh_from_db()
        sent_order.refresh_from_db()
        assert note.order == sent_order and note.is_confirmed
        assert sent_order.status == PurchaseOrder.Status.RECEIVED and sent_order.received_manually


class TestInvoiceCoversDeliveryNotes:
    def test_invoice_suggests_cited_notes_and_links_them(self, web, read_as, admin_user):
        a1 = _delivery_note(read_as, 'A-1', base='60.00')
        a2 = _delivery_note(read_as, 'A-2', base='40.00')
        confirm_document(a1, admin_user)
        invoice = read_as(document_number='F-100', delivery_note_references=['A1', 'Alb. A-2'])
        html = web.get(reverse('purchases:document-detail', args=[invoice.pk])).content.decode()
        assert html.count('Citado en la factura') == 2

        confirm_document(invoice, admin_user, Links(delivery_notes=[a1, a2]))
        a1.refresh_from_db()
        a2.refresh_from_db()
        assert a1.invoice == invoice and a2.invoice == invoice
        assert not any(i['code'] == 'delivery_notes_mismatch' for i in invoice.issues)

    def test_amount_mismatch_is_warned(self, read_as, admin_user):
        a1 = _delivery_note(read_as, 'A-1', base='60.00')
        invoice = read_as(document_number='F-100')
        confirm_document(invoice, admin_user, Links(delivery_notes=[a1]))
        issue = next(i for i in invoice.issues if i['code'] == 'delivery_notes_mismatch')
        assert issue['severity'] == 'warning'

    def test_a_note_is_in_one_invoice_only(self, read_as, admin_user):
        a1 = _delivery_note(read_as, 'A-1', base='100.00')
        first = read_as(document_number='F-100')
        confirm_document(first, admin_user, Links(delivery_notes=[a1]))
        second = read_as(document_number='F-101')
        with pytest.raises(LinkError):
            confirm_document(second, admin_user, Links(delivery_notes=[a1]))
        second.refresh_from_db()
        assert second.status == PurchaseDocument.Status.REVIEW   # nada a medias

    def test_other_suppliers_notes_are_not_candidates(self, read_as):
        from purchases.orders import delivery_note_candidates

        other = _delivery_note(read_as, 'Z-1', issuer=Party(name='Otro', tax_id='12345678Z', address=None))
        invoice = read_as(document_number='F-100')
        assert other not in delivery_note_candidates(invoice)

    def test_unticking_unlinks(self, read_as, admin_user):
        from purchases.services import save_review

        a1 = _delivery_note(read_as, 'A-1', base='100.00')
        invoice = read_as(document_number='F-100')
        save_review(invoice, Links(delivery_notes=[a1]))
        save_review(invoice, Links(delivery_notes=[]))
        a1.refresh_from_db()
        assert a1.invoice is None

    def test_deleting_the_invoice_frees_its_notes(self, read_as):
        from purchases.services import save_review

        a1 = _delivery_note(read_as, 'A-1', base='100.00')
        invoice = read_as(document_number='F-100')
        save_review(invoice, Links(delivery_notes=[a1]))
        invoice.delete()
        a1.refresh_from_db()
        assert a1.invoice is None

    def test_uninvoiced_banner_and_filter(self, web, read_as, admin_user):
        a1 = _delivery_note(read_as, 'A-1')
        confirm_document(a1, admin_user)
        html = web.get(reverse('purchases:document-list')).content.decode()
        assert 'sin factura todavía' in html
        listed = web.get(reverse('purchases:document-list') + '?tab=confirmed&uninvoiced=1').content.decode()
        assert 'A-1' in listed


class TestOrderViews:
    def _post_order(self, web, supplier, lines, url=None):
        data = {
            'supplier': supplier.pk, 'order_date': '2026-03-01', 'expected_date': '', 'notes': '',
            'lines-TOTAL_FORMS': str(len(lines)), 'lines-INITIAL_FORMS': '0',
            'lines-MIN_NUM_FORMS': '0', 'lines-MAX_NUM_FORMS': '100',
        }
        for i, (desc, qty, price) in enumerate(lines):
            data.update({f'lines-{i}-description': desc, f'lines-{i}-reference': '',
                         f'lines-{i}-quantity': qty, f'lines-{i}-unit_price': price})
        return web.post(url or reverse('purchases:order-create'), data)

    def test_create_with_lines(self, web, supplier_a):
        response = self._post_order(web, supplier_a, [('Fieltro', '2', '30'), ('Gasas', '10', '')])
        order = PurchaseOrder.objects.get()
        assert response.status_code == 302 and response['Location'] == reverse('purchases:order-detail', args=[order.pk])
        assert order.number.startswith('PED-') and order.status == PurchaseOrder.Status.DRAFT
        assert [(line.position, line.description) for line in order.lines.all()] == [(1, 'Fieltro'), (2, 'Gasas')]

    def test_needs_a_line_and_a_positive_quantity(self, web, supplier_a):
        assert self._post_order(web, supplier_a, []).status_code == 400
        assert self._post_order(web, supplier_a, [('Fieltro', '0', '')]).status_code == 400
        assert not PurchaseOrder.objects.exists()

    def test_another_clinics_supplier_cannot_be_used(self, web, clinic_b):
        from purchases.models import Supplier

        foreign = Supplier.objects.create(clinic=clinic_b, name='Ajeno')
        assert self._post_order(web, foreign, [('Fieltro', '1', '')]).status_code == 400

    def test_sent_order_is_not_editable(self, web, sent_order):
        url = reverse('purchases:order-update', args=[sent_order.pk])
        assert web.get(url).status_code == 302
        self._post_order(web, sent_order.supplier, [('Otra cosa', '1', '')], url=url)
        assert sent_order.lines.count() == 2

    def test_detail_print_and_actions(self, web, order, supplier_a):
        supplier_a.email = 'pedidos@ortopedia.test'
        supplier_a.save()
        html = web.get(reverse('purchases:order-detail', args=[order.pk])).content.decode()
        assert 'mailto:pedidos@ortopedia.test' in html and '100,00' in html

        printed = web.get(reverse('purchases:order-print', args=[order.pk])).content.decode()
        assert order.number in printed and 'Fieltro adhesivo' in printed
        assert 'src="http' not in printed and '<link' not in printed   # nada de terceros

        web.post(reverse('purchases:order-action', args=[order.pk, 'enviado']))
        order.refresh_from_db()
        assert order.status == PurchaseOrder.Status.SENT
        web.post(reverse('purchases:order-action', args=[order.pk, 'eliminar']))
        assert PurchaseOrder.objects.filter(pk=order.pk).exists()   # enviado: no se borra
        assert web.post(reverse('purchases:order-action', args=[order.pk, 'inventada'])).status_code == 404

    def test_draft_is_discarded_logically(self, web, order):
        web.post(reverse('purchases:order-action', args=[order.pk, 'eliminar']))
        assert not PurchaseOrder.objects.filter(pk=order.pk).exists()
        assert PurchaseOrder.all_objects.get(pk=order.pk).deleted_at is not None

    def test_other_clinic_gets_404(self, client, admin_user_b, order):
        client.force_login(admin_user_b)
        for name in ('order-detail', 'order-update', 'order-print'):
            assert client.get(reverse(f'purchases:{name}', args=[order.pk])).status_code == 404
        assert client.post(reverse('purchases:order-action', args=[order.pk, 'enviado'])).status_code == 404

    def test_list_tabs(self, web, order, sent_order):
        html = web.get(reverse('purchases:order-list')).content.decode()
        assert order.number in html
