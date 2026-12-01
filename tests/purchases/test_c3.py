"""C3: recepción por líneas desde la revisión, líneas editables y libro registro."""
import itertools
from datetime import date
from decimal import Decimal

import pytest
from django.urls import reverse

from purchases.extraction.schemas import Party, TaxLine
from purchases.ledger import Period, documents_for, rows_for, summarize, to_csv
from purchases.models import PurchaseDocument, PurchaseOrder, PurchaseOrderLine
from purchases.orders import Links, mark_sent, next_order_number
from purchases.services import confirm_document, create_document, process_document
from tests.purchases.fakes import make_result, pdf_bytes

pytestmark = pytest.mark.django_db

_tags = itertools.count(1000)


@pytest.fixture
def web(client, admin_user):
    client.force_login(admin_user)
    return client


@pytest.fixture
def read_as(clinic_with_nif, admin_user, fake_extractors):
    primary, _ = fake_extractors

    def _read(**result):
        primary.responses = [make_result(**result)]
        doc = create_document(clinic=clinic_with_nif, user=admin_user, content=pdf_bytes(tag=next(_tags)))
        return process_document(doc.pk)

    return _read


@pytest.fixture
def sent_order(clinic_with_nif, supplier_a):
    order = PurchaseOrder.objects.create(
        clinic=clinic_with_nif, supplier=supplier_a, number=next_order_number(clinic_with_nif),
        order_date=date(2026, 3, 1),
    )
    PurchaseOrderLine.objects.create(order=order, position=1, description='Fieltro adhesivo', quantity=2, unit_price=30)
    PurchaseOrderLine.objects.create(order=order, position=2, description='Bisturí desechable', quantity=4, unit_price=10)
    return mark_sent(order)


def _post_data(doc, **over):
    data = {
        'kind': doc.kind, 'supplier': '', 'supplier_name': doc.supplier_name,
        'supplier_tax_id': doc.supplier_tax_id, 'document_number': doc.document_number,
        'issue_date': doc.issue_date.isoformat() if doc.issue_date else '', 'due_date': '',
        'base_amount': doc.base_amount if doc.base_amount is not None else '', 'vat_amount': doc.vat_amount or '',
        'surcharge_amount': '', 'withholding_amount': '',
        'total_amount': doc.total_amount if doc.total_amount is not None else '',
        'paid_on': '', 'notes': '',
    }
    data.update(over)
    return data


def _lines_data(lines):
    data = {'lines-TOTAL_FORMS': str(len(lines)), 'lines-INITIAL_FORMS': str(len(lines)),
            'lines-MIN_NUM_FORMS': '0', 'lines-MAX_NUM_FORMS': '1000'}
    for i, line in enumerate(lines):
        for key, value in line.items():
            data[f'lines-{i}-{key}'] = value
    return data


class TestReceptionInTheReview:
    def test_reception_table_is_proposed_from_read_lines(self, web, sent_order, read_as):
        note = read_as(document_type='delivery_note', document_number='A-1', order_reference=sent_order.number,
                       tax_lines=[], total_amount='100.00')
        html = web.get(reverse('purchases:document-detail', args=[note.pk])).content.decode()
        assert 'Qué llega con este albarán' in html
        fieltro, bisturi = sent_order.lines.order_by('position')
        assert f'name="recv_{fieltro.pk}"' in html and f'name="recv_{bisturi.pk}"' in html

    def test_confirming_records_quantities_and_moves_the_order(self, web, sent_order, read_as):
        note = read_as(document_type='delivery_note', document_number='A-1', order_reference=sent_order.number,
                       tax_lines=[], total_amount='100.00')
        fieltro, bisturi = sent_order.lines.order_by('position')
        response = web.post(reverse('purchases:document-detail', args=[note.pk]), _post_data(
            note, order=sent_order.pk, action='confirm',
            **{f'recv_{fieltro.pk}': '2', f'recv_{bisturi.pk}': '1'},
        ))
        assert response.status_code == 302
        sent_order.refresh_from_db()
        assert sent_order.status == PurchaseOrder.Status.PARTIAL
        assert {r.order_line_id: r.quantity for r in note.received_lines.all()} == {fieltro.pk: 2, bisturi.pk: 1}

        html = web.get(reverse('purchases:order-detail', args=[sent_order.pk])).content.decode()
        assert 'Pendiente' in html and '>3<' in html     # faltan 3 bisturís

    def test_saving_without_confirming_does_not_count(self, web, sent_order, read_as):
        note = read_as(document_type='delivery_note', document_number='A-1', order_reference=sent_order.number,
                       tax_lines=[], total_amount='100.00')
        fieltro = sent_order.lines.order_by('position').first()
        web.post(reverse('purchases:document-detail', args=[note.pk]), _post_data(
            note, order=sent_order.pk, action='save', **{f'recv_{fieltro.pk}': '2'},
        ))
        assert note.received_lines.count() == 1
        sent_order.refresh_from_db()
        fieltro.refresh_from_db()
        assert sent_order.status == PurchaseOrder.Status.SENT and fieltro.received_quantity == 0

    def test_negative_quantity_is_refused(self, web, sent_order, read_as):
        note = read_as(document_type='delivery_note', document_number='A-1', order_reference=sent_order.number,
                       tax_lines=[], total_amount='100.00')
        fieltro = sent_order.lines.order_by('position').first()
        response = web.post(reverse('purchases:document-detail', args=[note.pk]), _post_data(
            note, order=sent_order.pk, action='save', **{f'recv_{fieltro.pk}': '-1'},
        ))
        assert response.status_code == 400


class TestEditableLines:
    def test_lines_are_edited_added_and_removed(self, web, read_as):
        doc = read_as()
        response = web.post(reverse('purchases:document-detail', args=[doc.pk]), {
            **_post_data(doc, action='save'),
            **_lines_data([
                {'description': 'Fieltro adhesivo 5 mm', 'quantity': '2', 'unit_price': '30', 'amount': '60', 'page': '1', 'tax_rate': '21'},
                {'description': 'Bisturí desechable', 'quantity': '4', 'unit_price': '10', 'amount': '40', 'page': '1', 'tax_rate': '21', 'DELETE': 'on'},
                {'description': 'Gasas', 'quantity': '1', 'unit_price': '', 'amount': '40', 'page': '', 'tax_rate': ''},
            ]),
        })
        assert response.status_code == 302
        doc.refresh_from_db()
        assert [line['description'] for line in doc.lines] == ['Fieltro adhesivo 5 mm', 'Gasas']
        assert doc.lines[0]['tax_rate'] == '21' and doc.lines[0]['page'] == 1
        assert [line['position'] for line in doc.lines] == [1, 2]

    def test_without_the_formset_the_lines_are_kept(self, web, read_as):
        doc = read_as()
        web.post(reverse('purchases:document-detail', args=[doc.pk]), _post_data(doc, action='save'))
        doc.refresh_from_db()
        assert len(doc.lines) == 2

    def test_review_renders_the_formset(self, web, read_as):
        doc = read_as()
        html = web.get(reverse('purchases:document-detail', args=[doc.pk])).content.decode()
        assert 'name="lines-TOTAL_FORMS"' in html and 'value="Fieltro adhesivo"' in html


class TestLedger:
    @pytest.mark.parametrize('year, part, start, end, label', [
        (2026, 'T1', date(2026, 1, 1), date(2026, 4, 1), '2026-T1'),
        (2026, 'T4', date(2026, 10, 1), date(2027, 1, 1), '2026-T4'),
        (2026, '12', date(2026, 12, 1), date(2027, 1, 1), '2026-12'),
        (2026, '', date(2026, 1, 1), date(2027, 1, 1), '2026'),
    ])
    def test_periods(self, year, part, start, end, label):
        period = Period.parse(year, part)
        assert (period.start, period.end, period.label) == (start, end, label)

    @pytest.mark.parametrize('part', ['T5', '13', '0'])
    def test_bad_period(self, part):
        with pytest.raises(ValueError):
            Period.parse(2026, part)

    def _confirm(self, doc, user):
        return confirm_document(doc, user)

    def test_only_confirmed_expenses_in_the_period(self, read_as, admin_user, clinic_with_nif):
        invoice = self._confirm(read_as(document_number='F-1'), admin_user)
        read_as(document_number='F-2')   # por revisar: fuera
        self._confirm(read_as(document_type='delivery_note', document_number='A-1', tax_lines=[],
                              base_amount='5.00', total_amount='5.00'), admin_user)
        self._confirm(read_as(document_number='F-3', issue_date='2026-05-02'), admin_user)   # otro trimestre
        docs = list(documents_for(clinic_with_nif, Period.parse(2026, 'T1')))
        assert docs == [invoice]

    def test_one_row_per_vat_rate(self, read_as, admin_user, clinic_with_nif):
        self._confirm(read_as(
            document_number='F-1', base_amount='150.00', total_amount='176.00',
            tax_lines=[
                TaxLine(kind='vat', rate='21', base='100.00', amount='21.00'),
                TaxLine(kind='vat', rate='10', base='50.00', amount='5.00'),
            ],
        ), admin_user)
        docs = list(documents_for(clinic_with_nif, Period.parse(2026, 'T1')))
        rows = rows_for(docs)
        assert [(r.base, r.vat_rate, r.vat, r.total) for r in rows] == [
            (Decimal('100.00'), Decimal('21'), Decimal('21.00'), Decimal('176.00')),
            (Decimal('50.00'), Decimal('10'), Decimal('5.00'), None),
        ]
        summary = summarize(docs, rows)
        assert summary.count == 1 and summary.base == Decimal('150.00') and summary.vat == Decimal('26.00')
        assert [r[0] for r in summary.by_rate] == [Decimal('10'), Decimal('21')]

    def test_edited_totals_win_over_the_read_breakdown(self, read_as, admin_user, clinic_with_nif):
        doc = read_as(document_number='F-1')
        doc.base_amount, doc.vat_amount, doc.total_amount = Decimal('200.00'), Decimal('42.00'), Decimal('242.00')
        self._confirm(doc, admin_user)
        rows = rows_for(documents_for(clinic_with_nif, Period.parse(2026, 'T1')))
        assert [(r.base, r.vat_rate, r.vat) for r in rows] == [(Decimal('200.00'), Decimal('21'), Decimal('42.00'))]

    def test_withholding_only_once(self, read_as, admin_user, clinic_with_nif):
        self._confirm(read_as(
            document_number='F-1', base_amount='150.00', total_amount='153.50',
            tax_lines=[
                TaxLine(kind='vat', rate='21', base='100.00', amount='21.00'),
                TaxLine(kind='vat', rate='10', base='50.00', amount='5.00'),
                TaxLine(kind='withholding', rate='15', base='150.00', amount='22.50'),
            ],
        ), admin_user)
        rows = rows_for(documents_for(clinic_with_nif, Period.parse(2026, 'T1')))
        assert [r.withholding for r in rows] == [Decimal('22.50'), Decimal('0.00')]

    def test_csv_is_for_spanish_excel_and_safe(self, read_as, admin_user, clinic_with_nif):
        self._confirm(read_as(
            document_number='=HYPERLINK("x")',
            issuer=Party(name='@Proveedor raro', tax_id='B12345674', address=None),
        ), admin_user)
        data = to_csv(rows_for(documents_for(clinic_with_nif, Period.parse(2026, 'T1'))))
        assert data.startswith('﻿'.encode('utf-8'))
        import csv
        import io

        header, cells = list(csv.reader(io.StringIO(data.decode('utf-8-sig')), delimiter=';'))
        assert header[0] == 'Nº registro'
        assert cells[1] == '15/03/2026' and cells[4] == 'B12345674'
        assert cells[6] == '100,00' and cells[7] == '21' and cells[8] == '21,00' and cells[12] == '121,00'
        assert cells[2].startswith("'=") and cells[5].startswith("'@")   # sin fórmulas al abrir en Excel

    def test_page_and_download(self, web, read_as, admin_user):
        self._confirm(read_as(document_number='F-1'), admin_user)
        read_as(document_number='F-2')
        html = web.get(reverse('purchases:ledger') + '?year=2026&part=T1').content.decode()
        assert 'F-1' in html and 'F-2' not in html
        assert '1 documento de este periodo sin confirmar' in html
        response = web.get(reverse('purchases:ledger-csv') + '?year=2026&part=T1')
        assert response['Content-Disposition'] == 'attachment; filename="facturas-recibidas-2026-T1.csv"'
        assert b'F-1' in response.content

    def test_bad_period_is_404(self, web):
        assert web.get(reverse('purchases:ledger') + '?year=2026&part=T9').status_code == 404
        assert web.get(reverse('purchases:ledger-csv') + '?year=abc').status_code == 404

    def test_another_clinic_sees_its_own_only(self, client, admin_user_b, read_as, admin_user):
        self._confirm(read_as(document_number='F-1'), admin_user)
        client.force_login(admin_user_b)
        response = client.get(reverse('purchases:ledger-csv') + '?year=2026&part=T1')
        assert b'F-1' not in response.content

    def test_sidebar_has_the_ledger(self, web):
        html = web.get(reverse('purchases:ledger')).content.decode()
        assert 'title="Libro de compras" class="sidebar-link group flex items-center gap-3 rounded-xl border px-4 py-2.5 transition border-brand-line bg-brand-soft"' in html
