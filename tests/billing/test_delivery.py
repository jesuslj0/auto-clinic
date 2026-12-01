"""Parte B: facturar desde la visita o la cita, PDF, enlace del paciente y libro de emitidas."""
import csv
import io
from datetime import timedelta
from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone
from pypdf import PdfReader

from audit.models import AccessLog
from billing import ledger, pdf, share, verifactu
from billing.models import InvoiceShareLink, PatientInvoice
from clinical.models import PerformedProcedure
from purchases.ledger import Period

pytestmark = pytest.mark.django_db


@pytest.fixture
def web(client, admin_user):
    client.force_login(admin_user)
    return client


def _pdf_text(content: bytes) -> str:
    return ' '.join(page.extract_text() for page in PdfReader(io.BytesIO(content)).pages)


class TestInvoiceFromVisitAndAppointment:
    def test_from_visit_creates_a_draft_with_what_is_pending(self, web, visit_a, service_a, procedure_a):
        other = PerformedProcedure.objects.create(visit=visit_a, service=service_a)
        response = web.post(reverse('billing:invoice-from-visit', args=[visit_a.pk]))
        invoice = PatientInvoice.objects.get()
        assert response['Location'] == reverse('billing:invoice-detail', args=[invoice.pk])
        assert invoice.is_draft and set(invoice.procedures.all()) == {procedure_a, other}

    def test_nothing_pending_is_explained(self, web, visit_a, issued_invoice_a):
        response = web.post(reverse('billing:invoice-from-visit', args=[visit_a.pk]),
                            {'next': 'https://evil.example/'})
        assert PatientInvoice.objects.count() == 1
        assert 'evil' not in response['Location']          # `next` externo no se sigue

    def test_from_appointment(self, web, appointment_a, visit_a, procedure_a):
        visit_a.appointment = appointment_a
        visit_a.save()
        response = web.post(reverse('billing:invoice-from-appointment', args=[appointment_a.pk]))
        invoice = PatientInvoice.objects.get()
        assert response.status_code == 302 and list(invoice.procedures.all()) == [procedure_a]

    def test_buttons_appear_with_pending_work(self, web, appointment_a, visit_a, procedure_a):
        visit_a.appointment = appointment_a
        visit_a.save()
        html = web.get(reverse('clinical:visit-detail', args=[visit_a.pk])).content.decode()
        assert reverse('billing:invoice-from-visit', args=[visit_a.pk]) in html and 'Facturar (1)' in html

    def test_other_clinic_visit_is_404(self, client, admin_user_b, visit_a, procedure_a):
        client.force_login(admin_user_b)
        assert client.post(reverse('billing:invoice-from-visit', args=[visit_a.pk])).status_code == 404


class TestPdf:
    def test_issued_invoice_pdf(self, web, issued_invoice_a, admin_user):
        response = web.get(reverse('billing:invoice-pdf', args=[issued_invoice_a.pk]))
        assert response['Content-Type'] == 'application/pdf'
        text = _pdf_text(response.content)
        assert issued_invoice_a.number in text and 'B11111119' in text
        assert 'Factura simplificada' in text and 'exenta de IVA' in text
        assert 'BORRADOR' not in text
        assert AccessLog.objects.filter(user=admin_user, action=AccessLog.Action.PRINT,
                                        object_id=str(issued_invoice_a.pk)).exists()

    def test_draft_is_marked(self, web, draft_invoice_a, procedure_a):
        draft_invoice_a.add_procedure(procedure_a)
        text = _pdf_text(web.get(reverse('billing:invoice-pdf', args=[draft_invoice_a.pk])).content)
        assert 'BORRADOR' in text

    def test_rectifying_says_what_it_rectifies(self, web, issued_invoice_a):
        rect = issued_invoice_a.rectify('Error en el servicio')
        text = _pdf_text(web.get(reverse('billing:invoice-pdf', args=[rect.pk])).content)
        assert 'rectificativa' in text.lower() and issued_invoice_a.number in text

    def test_other_clinic_is_404(self, client, admin_user_b, issued_invoice_a):
        client.force_login(admin_user_b)
        assert client.get(reverse('billing:invoice-pdf', args=[issued_invoice_a.pk])).status_code == 404

    def test_qr_is_off_by_default_and_well_formed_when_on(self, issued_invoice_a, settings):
        assert pdf.context_for(issued_invoice_a)['qr_svg'] is None
        url = verifactu.qr_url(issued_invoice_a)
        assert 'nif=B11111119' in url and f'numserie={issued_invoice_a.number}' in url and 'importe=50.00' in url
        settings.VERIFACTU_QR_ENABLED = True
        assert pdf.context_for(issued_invoice_a)['qr_svg'].startswith('data:image/svg+xml')
        assert pdf.render_invoice_pdf(issued_invoice_a).startswith(b'%PDF')


class TestShareLink:
    def test_link_is_hashed_and_replaces_the_previous(self, issued_invoice_a):
        first, token1 = share.issue_link(issued_invoice_a)
        second, token2 = share.issue_link(issued_invoice_a)
        first.refresh_from_db()
        assert first.revoked_at is not None and second.is_usable()
        assert token2 not in second.token_hash and second.token_hash == share.hash_token(token2)

    def test_drafts_are_not_shared(self, draft_invoice_a):
        with pytest.raises(ValueError):
            share.issue_link(draft_invoice_a)

    def test_public_page_and_download(self, client, issued_invoice_a):
        link, token = share.issue_link(issued_invoice_a)
        response = client.get(reverse('invoice_public:view', args=[token]))
        html = response.content.decode()
        assert response.status_code == 200 and issued_invoice_a.number in html
        assert 'Consultation' not in html               # nada clínico en la página
        assert "default-src 'none'" in response['Content-Security-Policy']
        assert 'fonts.googleapis' not in html and 'cdn' not in html.lower()

        response = client.get(reverse('invoice_public:pdf', args=[token]))
        assert response['Content-Type'] == 'application/pdf'
        link.refresh_from_db()
        assert link.downloads == 1
        assert AccessLog.objects.filter(action=AccessLog.Action.PRINT, object_id=str(issued_invoice_a.pk)).exists()

    @pytest.mark.parametrize('state', ['unknown', 'revoked', 'expired', 'void'])
    def test_dead_links_all_look_the_same(self, client, issued_invoice_a, state):
        link, token = share.issue_link(issued_invoice_a)
        if state == 'unknown':
            token = 'x' * 43
        elif state == 'revoked':
            link.revoke()
        elif state == 'expired':
            InvoiceShareLink.objects.filter(pk=link.pk).update(expires_at=timezone.now() - timedelta(minutes=1))
        elif state == 'void':
            issued_invoice_a.void('Duplicada')
        for name in ('view', 'pdf'):
            response = client.get(reverse(f'invoice_public:{name}', args=[token]))
            assert response.status_code == 404 and 'ya no está disponible' in response.content.decode()

    def test_unknown_tokens_are_throttled(self, client):
        for _ in range(share.UNKNOWN_TOKEN_LIMIT):
            client.get(reverse('invoice_public:view', args=['nope']))
        assert client.get(reverse('invoice_public:view', args=['nope'])).status_code == 429

    def test_share_from_panel_without_chat_shows_the_link(self, web, issued_invoice_a):
        response = web.post(reverse('billing:invoice-share', args=[issued_invoice_a.pk]), {'send': 'copy'})
        html = response.content.decode()
        link = InvoiceShareLink.objects.get()
        assert '/factura/' in html and link.sent_at is None

    def test_share_by_whatsapp_when_the_chat_is_open(self, web, issued_invoice_a, monkeypatch):
        sent = []
        monkeypatch.setattr('agent.services.patient_chat_access', lambda patient: ('session', 'open'))
        monkeypatch.setattr('agent.services.send_staff_message', lambda session, body: sent.append(body))
        web.post(reverse('billing:invoice-share', args=[issued_invoice_a.pk]), {'send': 'whatsapp'})
        link = InvoiceShareLink.objects.get()
        assert link.channel == 'whatsapp' and link.sent_at is not None
        assert issued_invoice_a.number in sent[0] and '/factura/' in sent[0]
        assert 'Consultation' not in sent[0] and '50' not in sent[0]   # ni servicio ni importe por Meta

    def test_revoke_from_panel(self, web, issued_invoice_a):
        link, _ = share.issue_link(issued_invoice_a)
        web.post(reverse('billing:invoice-share-revoke', args=[issued_invoice_a.pk, link.pk]))
        link.refresh_from_db()
        assert link.revoked_at is not None


class TestIssuedLedger:
    def test_rows_and_csv(self, issued_invoice_a, clinic_a, patient_a, visit_a, service_a):
        second = PatientInvoice.objects.create(clinic=clinic_a, patient=patient_a)
        second.add_procedure(PerformedProcedure.objects.create(visit=visit_a, service=service_a))
        second.issue()
        second.void('Duplicada')
        rect = issued_invoice_a.rectify('Error')
        today = timezone.localdate()
        period = Period.parse(today.year, str(today.month))
        invoices = list(ledger.invoices_for(clinic_a, period))
        rows = ledger.rows_for(invoices)
        summary = ledger.summarize(invoices, rows)
        assert summary.count == 2 and summary.voided == 1 and summary.total == Decimal('0.00')
        header, *data = list(csv.reader(io.StringIO(ledger.to_csv(rows).decode('utf-8-sig')), delimiter=';'))
        assert header[2] == 'Número'
        by_number = {row[2]: row for row in data}
        assert by_number[issued_invoice_a.number][13] == 'Rectificada'
        assert by_number[second.number][13] == 'Anulada' and by_number[second.number][12] == '0,00'
        assert by_number[rect.number][4] == issued_invoice_a.number and by_number[rect.number][12] == '-50,00'

    def test_page_and_download(self, web, issued_invoice_a):
        today = timezone.localdate()
        url = reverse('billing:ledger') + f'?year={today.year}&part={today.month}'
        html = web.get(url).content.decode()
        assert issued_invoice_a.number in html and 'Facturas recibidas' in html
        response = web.get(reverse('billing:ledger-csv') + f'?year={today.year}&part={today.month}')
        assert response['Content-Disposition'].startswith('attachment; filename="facturas-emitidas-')

    def test_sidebar_has_one_ledgers_link(self, web):
        html = web.get(reverse('billing:ledger')).content.decode()
        assert html.count('title="Libros registro"') == 2   # escritorio y móvil


class TestProcedureDetailBilling:
    """El detalle de un procedimiento permite facturarlo según en qué estado esté."""

    def _url(self, procedure):
        return reverse('clinical:procedure-detail', args=[procedure.pk])

    def test_unbilled_offers_its_own_invoice_and_the_whole_visit(self, web, visit_a, service_a, procedure_a):
        PerformedProcedure.objects.create(visit=visit_a, service=service_a)
        html = web.get(self._url(procedure_a)).content.decode()
        assert 'Facturar este procedimiento' in html and 'Facturar toda la visita (2)' in html
        assert 'Otros procedimientos de esta visita' in html

    def test_invoice_just_this_one(self, web, visit_a, service_a, procedure_a):
        other = PerformedProcedure.objects.create(visit=visit_a, service=service_a)
        response = web.post(reverse('billing:invoice-from-procedure', args=[procedure_a.pk]))
        invoice = PatientInvoice.objects.get()
        assert response['Location'] == reverse('billing:invoice-detail', args=[invoice.pk])
        assert list(invoice.procedures.all()) == [procedure_a]
        other.refresh_from_db()
        assert other.invoice is None

    def test_already_invoiced_is_not_invoiced_twice(self, web, procedure_a, issued_invoice_a):
        web.post(reverse('billing:invoice-from-procedure', args=[procedure_a.pk]))
        assert PatientInvoice.objects.count() == 1

    def test_add_to_existing_draft_and_come_back(self, web, procedure_a, draft_invoice_a):
        html = web.get(self._url(procedure_a)).content.decode()
        assert 'Añadir a este borrador' in html
        response = web.post(reverse('billing:invoice-procedure', args=[draft_invoice_a.pk]), {
            'action': 'add', 'procedure': procedure_a.pk, 'next': self._url(procedure_a),
        })
        assert response['Location'] == self._url(procedure_a)
        procedure_a.refresh_from_db()
        assert procedure_a.invoice == draft_invoice_a

    def test_in_a_draft_it_can_be_taken_out(self, web, procedure_a, draft_invoice_a):
        draft_invoice_a.add_procedure(procedure_a)
        html = web.get(self._url(procedure_a)).content.decode()
        assert 'Quitar del borrador' in html and 'Ir al borrador' in html
        web.post(reverse('billing:invoice-procedure', args=[draft_invoice_a.pk]), {
            'action': 'remove', 'procedure': procedure_a.pk, 'next': self._url(procedure_a),
        })
        procedure_a.refresh_from_db()
        assert procedure_a.invoice is None

    def test_issued_shows_invoice_payment_state_and_pdf(self, web, procedure_a, issued_invoice_a):
        html = web.get(self._url(procedure_a)).content.decode()
        assert issued_invoice_a.number in html and 'Impagada' in html
        assert reverse('billing:invoice-pdf', args=[issued_invoice_a.pk]) in html
        assert 'Facturar este procedimiento' not in html

    def test_other_clinic_cannot_invoice_it(self, client, admin_user_b, procedure_a):
        client.force_login(admin_user_b)
        assert client.post(reverse('billing:invoice-from-procedure', args=[procedure_a.pk])).status_code == 404
