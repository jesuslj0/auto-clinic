"""Base fiscal de las facturas a pacientes: emisor, series, IVA, tipos, rectificativas,
devoluciones y la cadena de registros."""
import re
from decimal import Decimal

import pytest
from django.db import connection, transaction
from django.db.utils import DatabaseError

from billing import taxes, verifactu
from billing.exceptions import (
    EmptyInvoice,
    FiscalDataMissing,
    InvoiceHasPayments,
    InvoiceNotDraft,
    InvoiceNotPayable,
    InvoiceNotRectifiable,
    RecipientDataRequired,
    RefundTooLarge,
)
from billing.models import (
    FiscalIssuer,
    InvoiceItem,
    InvoiceRecord,
    InvoiceSeries,
    PatientInvoice,
    Payment,
    Product,
)
from clinical.models import PerformedProcedure

pytestmark = pytest.mark.django_db


def _draft(clinic, patient, *procedures):
    invoice = PatientInvoice.objects.create(clinic=clinic, patient=patient)
    for procedure in procedures:
        invoice.add_procedure(procedure)
    return invoice


@pytest.fixture
def product_a(clinic_a):
    return Product.objects.create(
        clinic=clinic_a, name='Plantillas a medida', price=Decimal('121.00'),
        vat_rate=Decimal('21'), vat_exemption='',
    )


class TestTaxes:
    @pytest.mark.parametrize('gross, rate, base, vat', [
        ('121.00', '21', '100.00', '21.00'),
        ('50.00', '0', '50.00', '0.00'),
        ('10.00', '21', '8.26', '1.74'),
        ('110.00', '10', '100.00', '10.00'),
    ])
    def test_split_gross_always_adds_up(self, gross, rate, base, vat):
        b, v = taxes.split_gross(Decimal(gross), Decimal(rate))
        assert (b, v) == (Decimal(base), Decimal(vat))
        assert b + v == Decimal(gross)

    def test_rate_and_exemption_must_agree(self):
        assert taxes.validate_tax(0, '') is not None
        assert taxes.validate_tax(21, 'E1') is not None
        assert taxes.validate_tax(0, 'E1') is None
        assert taxes.validate_tax(21, '') is None


class TestIssuerAndSeries:
    def test_default_issuer_comes_from_the_clinic(self, clinic_a):
        issuer = FiscalIssuer.default_for(clinic_a)
        assert (issuer.legal_name, issuer.tax_id, issuer.city) == ('Clinic Alpha', 'B11111119', 'Madrid')
        assert FiscalIssuer.default_for(clinic_a) == issuer   # no duplica
        assert issuer.series_for(InvoiceSeries.Kind.ORDINARY).prefix == 'F'
        assert issuer.series_for(InvoiceSeries.Kind.RECTIFYING).prefix == 'R'

    def test_second_issuer_gets_its_own_prefixes(self, clinic_a):
        FiscalIssuer.default_for(clinic_a).series_for(InvoiceSeries.Kind.ORDINARY)
        other = FiscalIssuer.objects.create(clinic=clinic_a, legal_name='Ana Pérez', tax_id='12345678Z')
        assert other.series_for(InvoiceSeries.Kind.ORDINARY).prefix == 'F2'

    def test_missing_fiscal_data_blocks_issuing(self, clinic_a, patient_a, procedure_a):
        clinic_a.address = ''
        clinic_a.save()
        invoice = _draft(clinic_a, patient_a, procedure_a)
        with pytest.raises(FiscalDataMissing, match='dirección'):
            invoice.issue()

    def test_existing_counter_continues(self, clinic_a, patient_a, procedure_a):
        """La migración pasa el contador de `InvoiceSequence` a la serie F: sin saltos."""
        import importlib

        from django.apps import apps

        from billing.models import InvoiceSequence

        migration = importlib.import_module('billing.migrations.0007_emisor_por_defecto_y_cadena')
        invoice = _draft(clinic_a, patient_a, procedure_a)
        year = __import__('django.utils.timezone', fromlist=['now']).now().year
        InvoiceSequence.objects.create(clinic=clinic_a, year=year, last_value=7)
        migration.create_default_issuers(apps, None)
        issued = invoice.issue()
        assert issued.number == f'F-{year}-00008'


class TestIssuing:
    def test_exempt_procedure_simplified_invoice(self, clinic_a, patient_a, procedure_a):
        invoice = _draft(clinic_a, patient_a, procedure_a).issue()
        assert invoice.invoice_type == 'F2'
        line = invoice.lines[0]
        assert (line['vat_rate'], line['vat_exemption'], line['base'], line['vat']) == ('0', 'E1', '50.00', '0.00')
        assert invoice.base_total == Decimal('50.00') and invoice.vat_total == Decimal('0.00')
        assert invoice.tax_breakdown == [{'rate': '0', 'exemption': 'E1', 'base': '50.00', 'vat': '0.00'}]
        assert invoice.issuer_snapshot['tax_id'] == 'B11111119'
        assert invoice.recipient_snapshot['name'] == str(patient_a)

    def test_patient_with_tax_id_gets_a_complete_invoice(self, clinic_a, patient_a, procedure_a):
        patient_a.tax_id, patient_a.address, patient_a.city = '12345678Z', 'C/ Sol 3', 'Madrid'
        patient_a.save()
        invoice = _draft(clinic_a, patient_a, procedure_a).issue()
        assert invoice.invoice_type == 'F1'
        assert invoice.recipient_snapshot['tax_id'] == '12345678Z'

    def test_simplified_cannot_pass_400(self, clinic_a, patient_a, procedure_a, product_a):
        invoice = _draft(clinic_a, patient_a, procedure_a)
        InvoiceItem.objects.create(invoice=invoice, product=product_a, description=product_a.name,
                                   quantity=Decimal('3'), unit_price=product_a.price,
                                   vat_rate=product_a.vat_rate, vat_exemption='')
        with pytest.raises(RecipientDataRequired, match='NIF'):
            invoice.issue()
        invoice.refresh_from_db()
        assert invoice.is_draft and invoice.number is None

    def test_product_line_with_vat(self, clinic_a, patient_a, procedure_a, product_a):
        invoice = _draft(clinic_a, patient_a, procedure_a)
        InvoiceItem.objects.create(invoice=invoice, product=product_a, description=product_a.name,
                                   quantity=Decimal('1'), unit_price=product_a.price,
                                   vat_rate=Decimal('21'), vat_exemption='')
        invoice.refresh_total()
        assert invoice.total == Decimal('171.00')
        issued = invoice.issue()
        assert issued.total == Decimal('171.00')
        assert issued.base_total == Decimal('150.00') and issued.vat_total == Decimal('21.00')
        assert [(b['rate'], b['base'], b['vat']) for b in issued.tax_breakdown] == [
            ('0', '50.00', '0.00'), ('21', '100.00', '21.00'),
        ]

    def test_service_vat_is_read_when_issuing(self, clinic_a, patient_a, visit_a, service_a):
        service_a.vat_rate, service_a.vat_exemption = Decimal('21'), ''
        service_a.save()
        procedure = PerformedProcedure.objects.create(visit=visit_a, service=service_a)
        invoice = _draft(clinic_a, patient_a, procedure).issue()
        assert invoice.lines[0]['vat'] == '8.68'      # 50 con IVA incluido

    def test_items_are_frozen_after_issuing(self, issued_invoice_a):
        with pytest.raises(InvoiceNotDraft):
            InvoiceItem.objects.create(invoice=issued_invoice_a, description='x', unit_price=1,
                                       vat_rate=0, vat_exemption='E1')

    def test_only_free_lines_is_fine_and_empty_is_not(self, clinic_a, patient_a):
        invoice = PatientInvoice.objects.create(clinic=clinic_a, patient=patient_a)
        with pytest.raises(EmptyInvoice):
            invoice.issue()
        InvoiceItem.objects.create(invoice=invoice, description='Crema hidratante', unit_price=Decimal('12.10'),
                                   vat_rate=Decimal('21'), vat_exemption='')
        assert invoice.issue().total == Decimal('12.10')

    def test_item_tax_rules(self, draft_invoice_a):
        from django.core.exceptions import ValidationError

        with pytest.raises(ValidationError):
            InvoiceItem.objects.create(invoice=draft_invoice_a, description='x', unit_price=1, vat_rate=0, vat_exemption='')


class TestChain:
    def test_each_issue_chains_to_the_previous(self, clinic_a, patient_a, visit_a, service_a):
        first = _draft(clinic_a, patient_a, PerformedProcedure.objects.create(visit=visit_a, service=service_a)).issue()
        second = _draft(clinic_a, patient_a, PerformedProcedure.objects.create(visit=visit_a, service=service_a)).issue()
        r1, r2 = InvoiceRecord.objects.order_by('sequence')
        assert (r1.invoice, r2.invoice) == (first, second)
        assert r1.previous_hash == '' and r2.previous_hash == r1.hash
        assert re.fullmatch(r'[0-9A-F]{64}', r2.hash)
        assert verifactu.verify_chain(first.issuer) == []

    def test_chain_string_format(self, issued_invoice_a):
        record = InvoiceRecord.objects.get()
        text = verifactu.chain_string(record)
        assert text.startswith(f'IDEmisorFactura=B11111119&NumSerieFactura={issued_invoice_a.number}&FechaExpedicionFactura=')
        assert '&TipoFactura=F2&CuotaTotal=0.00&ImporteTotal=50.00&Huella=&FechaHoraHusoGenRegistro=' in text
        assert re.search(r'FechaHoraHusoGenRegistro=\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d\d:\d\d$', text)

    def test_records_cannot_be_changed_even_in_sql(self, issued_invoice_a):
        record = InvoiceRecord.objects.get()
        with pytest.raises(Exception):
            record.save()
        with pytest.raises(DatabaseError), transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("UPDATE billing_invoicerecord SET hash = 'X' WHERE id = %s", [record.pk])
        with pytest.raises(DatabaseError), transaction.atomic(), connection.cursor() as cursor:
            cursor.execute('DELETE FROM billing_invoicerecord WHERE id = %s', [record.pk])

    def test_tampering_is_detected(self, issued_invoice_a):
        record = InvoiceRecord.objects.get()
        record.total = Decimal('1.00')     # en memoria: lo que vería quien manipulara la tabla
        assert verifactu.record_hash(record) != record.hash


class TestRefundsAndCancelling:
    def test_refund_reduces_what_was_collected(self, payment_a):
        refund = payment_a.refund(Decimal('10.00'), Payment.Method.CASH, reason='Error al cobrar')
        assert refund.refund_number.startswith('D-')
        invoice = PatientInvoice.objects.with_collection().get(pk=payment_a.invoice_id)
        assert invoice.amount_collected == payment_a.amount - Decimal('10.00')
        assert payment_a.invoice.amount_collected == invoice.amount_collected
        with pytest.raises(RefundTooLarge):
            payment_a.refund(payment_a.amount, Payment.Method.CASH)

    def test_void_needs_money_back_and_leaves_a_cancel_record(self, payment_a):
        invoice = payment_a.invoice
        with pytest.raises(InvoiceHasPayments):
            invoice.void('Duplicada')
        payment_a.refund(payment_a.amount, Payment.Method.CASH)
        invoice.refresh_from_db()
        invoice.void('Duplicada')
        records = list(InvoiceRecord.objects.order_by('sequence').values_list('record_type', flat=True))
        assert records == ['alta', 'anulacion']
        assert verifactu.verify_chain(invoice.issuer) == []


class TestRectifying:
    def test_rectify_cancels_with_a_negative_invoice(self, issued_invoice_a, procedure_a):
        rect = issued_invoice_a.rectify('Servicio cobrado por error')
        assert rect.number.startswith('R-') and rect.invoice_type == 'R5'
        assert rect.total == -issued_invoice_a.total
        assert rect.rectifies == issued_invoice_a and rect.lines[0]['price'] == '-50.00'
        procedure_a.refresh_from_db()
        assert procedure_a.invoice is None            # se puede volver a facturar
        issued_invoice_a.refresh_from_db()
        assert issued_invoice_a.is_issued and issued_invoice_a.is_rectified
        assert issued_invoice_a.amount_due == 0
        assert [r.record_type for r in InvoiceRecord.objects.order_by('sequence')] == ['alta', 'alta']

    def test_rectified_invoices_net_to_zero_in_the_kpis(self, issued_invoice_a):
        issued_invoice_a.rectify('Error')
        qs = PatientInvoice.objects.with_collection().filter(status='issued')
        assert sum(i.total - i.amount_collected for i in qs) == 0
        assert {i.payment_state for i in qs} == {'paid'}

    def test_cannot_rectify_twice_or_with_money(self, payment_a):
        invoice = payment_a.invoice
        with pytest.raises(InvoiceNotRectifiable, match='cobrados'):
            invoice.rectify('x')
        payment_a.refund(payment_a.amount, Payment.Method.CARD)
        rect = invoice.rectify('x')
        with pytest.raises(InvoiceNotRectifiable):
            invoice.rectify('otra vez')
        with pytest.raises(InvoiceNotRectifiable):
            rect.rectify('rectificar la rectificativa')

    def test_nothing_is_collected_against_them(self, issued_invoice_a):
        rect = issued_invoice_a.rectify('Error')
        for invoice in (issued_invoice_a, rect):
            with pytest.raises(InvoiceNotPayable):
                Payment.objects.create(invoice=invoice, amount=Decimal('1.00'), method=Payment.Method.CASH)

    def test_reason_is_required(self, issued_invoice_a):
        with pytest.raises(InvoiceNotRectifiable):
            issued_invoice_a.rectify('   ')
