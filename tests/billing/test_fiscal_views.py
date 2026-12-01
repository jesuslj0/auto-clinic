"""Panel de la base fiscal: datos fiscales, productos, borradores con líneas libres,
rectificar y devolver."""
import re
from decimal import Decimal

import pytest
from django.contrib.messages import get_messages
from django.urls import reverse

from billing.models import FiscalIssuer, InvoiceItem, InvoiceSeries, PatientInvoice, Payment, Product

pytestmark = pytest.mark.django_db


@pytest.fixture
def web(client, admin_user):
    client.force_login(admin_user)
    return client


@pytest.fixture
def staff_web(client, staff_user):
    client.force_login(staff_user)
    return client


def _messages(response):
    return [str(m) for m in get_messages(response.wsgi_request)]


class TestFiscalSettings:
    def test_admin_sees_the_default_issuer(self, web):
        html = web.get(reverse('billing:fiscal-settings')).content.decode()
        assert 'Clinic Alpha' in html and 'B11111119' in html and 'Por defecto' in html
        assert 'F-AAAA-00001' in html and 'R-AAAA-00001' in html

    def test_staff_cannot(self, staff_web):
        assert staff_web.get(reverse('billing:fiscal-settings')).status_code == 403

    def _data(self, **over):
        data = {
            'legal_name': 'Ana Pérez García', 'tax_id': '12345678Z', 'address': 'C/ Luna 5',
            'postal_code': '28002', 'city': 'Madrid', 'province': '', 'professional': '',
            'invoice_note': 'Col. nº 1234', 'ordinary_prefix': 'AP', 'rectifying_prefix': 'APR',
        }
        data.update(over)
        return data

    def test_create_second_issuer_with_its_series(self, web, clinic_a):
        FiscalIssuer.default_for(clinic_a)
        response = web.post(reverse('billing:fiscal-issuer-create'), self._data())
        assert response.status_code == 302
        issuer = FiscalIssuer.objects.get(tax_id='12345678Z')
        assert not issuer.is_default
        assert sorted(issuer.series.values_list('prefix', flat=True)) == ['AP', 'APR']

    def test_invalid_or_repeated_data(self, web, clinic_a):
        FiscalIssuer.default_for(clinic_a)
        assert web.post(reverse('billing:fiscal-issuer-create'), self._data(tax_id='12345678A')).status_code == 400
        assert web.post(reverse('billing:fiscal-issuer-create'), self._data(ordinary_prefix='F')).status_code == 400
        assert web.post(reverse('billing:fiscal-issuer-create'), self._data(rectifying_prefix='AP')).status_code == 400

    def test_used_prefix_cannot_change(self, web, issued_invoice_a):
        issuer = issued_invoice_a.issuer
        web.post(reverse('billing:fiscal-issuer-update', args=[issuer.pk]), self._data(
            legal_name='Clinic Alpha SL', tax_id='B11111119', ordinary_prefix='X', rectifying_prefix='RX',
        ))
        assert issuer.series.get(kind=InvoiceSeries.Kind.ORDINARY).prefix == 'F'      # ya numeró
        assert issuer.series.get(kind=InvoiceSeries.Kind.RECTIFYING).prefix == 'RX'   # aún no
        issued_invoice_a.refresh_from_db()
        assert issued_invoice_a.issuer_snapshot['legal_name'] == 'Clinic Alpha'        # copia congelada

    def test_make_default(self, web, clinic_a):
        first = FiscalIssuer.default_for(clinic_a)
        web.post(reverse('billing:fiscal-issuer-create'), self._data())
        second = FiscalIssuer.objects.get(tax_id='12345678Z')
        web.post(reverse('billing:fiscal-issuer-default', args=[second.pk]))
        first.refresh_from_db()
        second.refresh_from_db()
        assert second.is_default and not first.is_default

    def test_other_clinic_is_404(self, client, admin_user_b, clinic_a):
        issuer = FiscalIssuer.default_for(clinic_a)
        client.force_login(admin_user_b)
        assert client.get(reverse('billing:fiscal-issuer-update', args=[issuer.pk])).status_code == 404


class TestProducts:
    def test_admin_manages(self, web, clinic_a):
        response = web.post(reverse('billing:product-create'), {
            'name': 'Plantillas', 'price': '121,00', 'vat_rate': '21', 'vat_exemption': '', 'is_active': 'on',
        })
        assert response.status_code == 302
        product = Product.objects.get()
        assert product.price == Decimal('121.00') and product.vat_rate == 21

    def test_zero_needs_exemption(self, web):
        response = web.post(reverse('billing:product-create'), {
            'name': 'Crema', 'price': '10', 'vat_rate': '0', 'vat_exemption': '', 'is_active': 'on',
        })
        assert response.status_code == 400

    def test_staff_cannot_create(self, staff_web):
        assert staff_web.get(reverse('billing:product-create')).status_code == 403
        assert staff_web.get(reverse('billing:product-list')).status_code == 200


class TestDraftLines:
    def test_add_free_and_product_lines_then_issue(self, staff_web, web, draft_invoice_a, procedure_a, clinic_a):
        draft_invoice_a.add_procedure(procedure_a)
        product = Product.objects.create(clinic=clinic_a, name='Crema', price=Decimal('12.10'),
                                         vat_rate=Decimal('21'), vat_exemption='')
        url = reverse('billing:invoice-item-add', args=[draft_invoice_a.pk])
        staff_web.post(url, {'product': product.pk, 'quantity': '2'})
        staff_web.post(url, {'description': 'Material de cura', 'quantity': '1', 'unit_price': '5',
                             'vat_rate': '0', 'vat_exemption': 'E1'})
        draft_invoice_a.refresh_from_db()
        assert draft_invoice_a.items.count() == 2
        assert draft_invoice_a.total == Decimal('79.20')      # 50 + 2×12,10 + 5

        html = web.get(reverse('billing:invoice-detail', args=[draft_invoice_a.pk])).content.decode()
        assert 'Crema' in html and 'Se emitirá a nombre de' in html

        web.post(reverse('billing:invoice-issue', args=[draft_invoice_a.pk]))
        draft_invoice_a.refresh_from_db()
        assert draft_invoice_a.is_issued and draft_invoice_a.vat_total == Decimal('4.20')

    def test_free_line_needs_description_and_valid_tax(self, staff_web, draft_invoice_a):
        url = reverse('billing:invoice-item-add', args=[draft_invoice_a.pk])
        staff_web.post(url, {'description': '', 'quantity': '1', 'unit_price': '5', 'vat_rate': '0', 'vat_exemption': 'E1'})
        staff_web.post(url, {'description': 'X', 'quantity': '1', 'unit_price': '5', 'vat_rate': '0', 'vat_exemption': ''})
        assert not InvoiceItem.objects.exists()

    def test_remove_line(self, staff_web, draft_invoice_a):
        item = InvoiceItem.objects.create(invoice=draft_invoice_a, description='X', unit_price=5,
                                          vat_rate=0, vat_exemption='E1')
        staff_web.post(reverse('billing:invoice-item-remove', args=[draft_invoice_a.pk, item.pk]))
        assert not InvoiceItem.objects.exists()

    def test_change_issuer_of_a_draft(self, web, draft_invoice_a, clinic_a):
        other = FiscalIssuer.objects.create(clinic=clinic_a, legal_name='Ana', tax_id='12345678Z')
        web.post(reverse('billing:invoice-issuer', args=[draft_invoice_a.pk]), {'issuer': other.pk})
        draft_invoice_a.refresh_from_db()
        assert draft_invoice_a.issuer == other

    def test_simplified_limit_is_explained(self, web, draft_invoice_a):
        InvoiceItem.objects.create(invoice=draft_invoice_a, description='Cirugía', unit_price=Decimal('500'),
                                   vat_rate=0, vat_exemption='E1')
        response = web.post(reverse('billing:invoice-issue', args=[draft_invoice_a.pk]))
        assert any('NIF' in m for m in _messages(response))
        draft_invoice_a.refresh_from_db()
        assert draft_invoice_a.is_draft

    def test_other_clinic_cannot_touch_lines(self, client, admin_user_b, draft_invoice_a):
        client.force_login(admin_user_b)
        response = client.post(reverse('billing:invoice-item-add', args=[draft_invoice_a.pk]),
                               {'description': 'X', 'quantity': '1', 'unit_price': '5', 'vat_rate': '0', 'vat_exemption': 'E1'})
        assert response.status_code == 404


class TestIssuedPage:
    def test_shows_type_snapshots_and_exemption(self, web, issued_invoice_a):
        html = web.get(reverse('billing:invoice-detail', args=[issued_invoice_a.pk])).content.decode()
        assert 'Factura simplificada' in html and 'B11111119' in html
        assert 'art. 20.Uno.3º' in html and 'Base exenta' in html


class TestRectifyAndRefund:
    def test_admin_refunds_then_rectifies(self, web, payment_a):
        invoice = payment_a.invoice
        response = web.post(reverse('billing:invoice-rectify', args=[invoice.pk]), {'reason': 'Error'})
        assert any('cobrados' in m for m in _messages(response))
        web.post(reverse('billing:payment-refund', args=[invoice.pk, payment_a.pk]),
                 {'amount': str(payment_a.amount).replace('.', ','), 'method': 'cash', 'reason': 'Devuelto'})
        response = web.post(reverse('billing:invoice-rectify', args=[invoice.pk]), {'reason': 'Error en el servicio'})
        rect = PatientInvoice.objects.get(rectifies=invoice)
        assert response['Location'] == reverse('billing:invoice-detail', args=[rect.pk])
        html = web.get(reverse('billing:invoice-detail', args=[invoice.pk])).content.decode()
        assert f'Rectificada por {rect.number}' in html

    def test_staff_cannot_rectify_or_refund(self, staff_web, payment_a):
        invoice = payment_a.invoice
        assert staff_web.post(reverse('billing:invoice-rectify', args=[invoice.pk]), {'reason': 'x'}).status_code == 403
        assert staff_web.post(reverse('billing:payment-refund', args=[invoice.pk, payment_a.pk]),
                              {'amount': '1', 'method': 'cash'}).status_code == 403

    def test_refund_more_than_paid_is_refused(self, web, payment_a):
        response = web.post(reverse('billing:payment-refund', args=[payment_a.invoice_id, payment_a.pk]),
                            {'amount': '9999', 'method': 'cash'})
        assert any('quedan' in m for m in _messages(response))
        assert not payment_a.refunds.exists()

    def test_payment_of_another_invoice_is_404(self, web, payment_a, clinic_a, patient_a, visit_a, service_a):
        from clinical.models import PerformedProcedure

        other = PatientInvoice.objects.create(clinic=clinic_a, patient=patient_a)
        other.add_procedure(PerformedProcedure.objects.create(visit=visit_a, service=service_a))
        other.issue()
        response = web.post(reverse('billing:payment-refund', args=[other.pk, payment_a.pk]),
                            {'amount': '1', 'method': 'cash'})
        assert response.status_code == 404


class TestServiceVat:
    def test_service_form_saves_vat(self, web, service_a):
        response = web.post(reverse('services:edit', args=[service_a.pk]), {
            'name': service_a.name, 'description': '', 'color': '#7c3aed', 'duration_type': 'fixed',
            'duration_minutes': '30', 'price_type': 'fixed', 'price': '50', 'vat_rate': '21',
            'vat_exemption': '', 'is_active': 'on', 'category_name': '',
        })
        assert response.status_code == 302
        service_a.refresh_from_db()
        assert service_a.vat_rate == 21 and service_a.vat_exemption == ''


class TestSidebar:
    def test_admin_sees_fiscal_links_staff_not_fiscal(self, web, client, staff_user):
        html = web.get(reverse('billing:product-list')).content.decode()
        assert 'title="Datos fiscales"' in html and 'title="Productos"' in html
        client.force_login(staff_user)
        html = client.get(reverse('billing:product-list')).content.decode()
        assert 'title="Datos fiscales"' not in html and 'title="Productos"' in html


def test_payment_model_import():
    assert Payment.Method.CASH == 'cash'


class TestRoundTripOfRenderedValues:
    """Lo que pinta el formulario se tiene que poder enviar tal cual (el fallo de «Introduzca un número»)."""

    def _service_data(self, service, **over):
        data = {
            'name': service.name, 'description': '', 'color': '#7c3aed', 'duration_type': 'fixed',
            'duration_minutes': '30', 'price_type': 'fixed', 'price': '50', 'is_active': 'on',
            'category_name': '',
        }
        data.update(over)
        return data

    def test_exempt_service_saves_with_the_rendered_rate(self, web, service_a):
        html = web.get(reverse('services:edit', args=[service_a.pk])).content.decode()
        rendered = re.search(r'name="vat_rate"[^>]*value="([^"]*)"', html).group(1)
        assert rendered == '0,00'
        response = web.post(reverse('services:edit', args=[service_a.pk]),
                            self._service_data(service_a, vat_rate=rendered, vat_exemption='E1'))
        assert response.status_code == 302
        service_a.refresh_from_db()
        assert service_a.vat_rate == 0 and service_a.vat_exemption == 'E1'

    def test_exempt_ignores_a_leftover_rate(self, web, service_a):
        web.post(reverse('services:edit', args=[service_a.pk]),
                 self._service_data(service_a, vat_rate='21', vat_exemption='E1'))
        service_a.refresh_from_db()
        assert service_a.vat_rate == 0 and service_a.vat_exemption == 'E1'

    def test_new_service_exempt_by_default(self, web):
        response = web.post(reverse('services:create'), {
            'name': 'Quiropodia', 'description': '', 'color': '#7c3aed', 'duration_type': 'fixed',
            'duration_minutes': '30', 'price_type': 'fixed', 'price': '35', 'vat_rate': '0',
            'vat_exemption': 'E1', 'is_active': 'on', 'category_name': '',
        })
        assert response.status_code == 302

    def test_product_edit_keeps_its_rate_selected(self, web, clinic_a):
        product = Product.objects.create(clinic=clinic_a, name='Plantillas', price=Decimal('121'),
                                         vat_rate=Decimal('21'), vat_exemption='')
        html = web.get(reverse('billing:product-update', args=[product.pk])).content.decode()
        assert '<option value="21" selected>' in html


def test_service_price_is_rendered_for_a_number_input(client, admin_user, service_a):
    """Un `<input type="number">` no acepta «50,00»: el navegador lo deja vacío."""
    client.force_login(admin_user)
    html = client.get(reverse('services:edit', args=[service_a.pk])).content.decode()
    assert re.search(r'name="price"[^>]*value="50\.00"', html)
