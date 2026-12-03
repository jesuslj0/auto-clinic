"""Comando `seed_billing`: facturación y compras de ejemplo para desarrollo.

No se prueba el texto de relleno, sino que el sembrado pase por las reglas de
verdad (emisión, rectificación, devoluciones, confirmación de compras) y deje cada
pantalla con algo que enseñar.
"""
import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from billing import verifactu
from billing.models import (
    FiscalIssuer,
    InvoiceShareLink,
    PatientInvoice,
    Product,
    Refund,
)
from patients.models import Patient
from purchases.models import ExtractionRun, PurchaseDocument, PurchaseOrder, Supplier
from purchases.tax_id import check_tax_id


@pytest.fixture
def patients(clinic_a):
    return [
        Patient.objects.create(
            clinic=clinic_a, first_name=f'Paciente{i}', last_name='Prueba', phone=f'+3460000{i:04d}',
        )
        for i in range(8)
    ]


@pytest.mark.django_db
class TestSeedBilling:

    @pytest.fixture(autouse=True)
    def development_mode(self, settings):
        settings.DEBUG = True

    def test_refuses_without_debug(self, settings, clinic_a, patients):
        settings.DEBUG = False
        with pytest.raises(CommandError):
            call_command('seed_billing', clinic=clinic_a.clinic_id)

    def test_seeds_every_invoice_state(self, clinic_a, admin_user, staff_user, patients):
        call_command('seed_billing', clinic=clinic_a.clinic_id)

        invoices = PatientInvoice.objects.filter(clinic=clinic_a)
        types = set(invoices.values_list('invoice_type', flat=True))
        assert {'F1', 'F2', 'R4', 'R5'} <= types
        assert invoices.filter(status=PatientInvoice.Status.DRAFT).exists()
        assert invoices.filter(status=PatientInvoice.Status.VOID).exists()
        assert invoices.filter(invoice_type='F1', total__gt=PatientInvoice.SIMPLIFIED_LIMIT).exists()
        assert Refund.objects.filter(clinic=clinic_a).exists()
        assert Product.objects.filter(clinic=clinic_a, is_active=False).exists()

        # Un segundo emisor con sus propias series, y las cadenas de registros intactas.
        issuers = FiscalIssuer.objects.filter(clinic=clinic_a)
        assert issuers.count() == 2
        for issuer in issuers:
            assert verifactu.verify_chain(issuer) == []

        links = InvoiceShareLink.objects.filter(clinic=clinic_a)
        assert links.filter(revoked_at__isnull=False).exists()
        assert links.filter(downloads__gt=0).exists()

    def test_seeds_purchases_through_the_review_flow(self, clinic_a, admin_user, patients):
        call_command('seed_billing', clinic=clinic_a.clinic_id)

        for supplier in Supplier.objects.filter(clinic=clinic_a).exclude(tax_id=''):
            assert check_tax_id(supplier.tax_id).valid, supplier.tax_id

        statuses = set(PurchaseOrder.objects.filter(clinic=clinic_a).values_list('status', flat=True))
        assert statuses == {'draft', 'sent', 'partial', 'received', 'cancelled'}

        docs = PurchaseDocument.objects.filter(clinic=clinic_a)
        assert docs.filter(status=PurchaseDocument.Status.REVIEW).exists()
        assert docs.filter(status=PurchaseDocument.Status.FAILED).exists()
        assert docs.filter(kind=PurchaseDocument.Kind.DELIVERY_NOTE, invoice__isnull=False).exists()
        # Lo confirmado pasa la validación sin errores.
        for doc in docs.filter(status=PurchaseDocument.Status.CONFIRMED):
            assert not doc.has_errors, (doc, doc.issues)
        assert ExtractionRun.objects.filter(clinic=clinic_a, is_fallback=True).exists()

    def test_refuses_to_seed_twice(self, clinic_a, admin_user, patients):
        call_command('seed_billing', clinic=clinic_a.clinic_id, skip_purchases=True)
        with pytest.raises(CommandError):
            call_command('seed_billing', clinic=clinic_a.clinic_id, skip_purchases=True)
