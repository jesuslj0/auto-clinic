"""Panel de compras: acceso, aislamiento entre clínicas, subida, revisión y archivo."""
import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from audit.models import AccessLog
from purchases.models import PurchaseDocument, Supplier
from tests.purchases.fakes import pdf_bytes

pytestmark = pytest.mark.django_db


@pytest.fixture
def web(client, admin_user):
    client.force_login(admin_user)
    return client


@pytest.fixture
def staff_web(client, staff_user):
    client.force_login(staff_user)
    return client


@pytest.fixture
def other_web(client, admin_user_b):
    client.force_login(admin_user_b)
    return client


class TestAccess:
    def test_anonymous_goes_to_login(self, client):
        response = client.get(reverse('purchases:document-list'))
        assert response.status_code == 302 and '/login/' in response['Location']

    def test_staff_can_work_with_purchases(self, staff_web, review_document):
        assert staff_web.get(reverse('purchases:document-list')).status_code == 200
        assert staff_web.get(reverse('purchases:document-detail', args=[review_document.pk])).status_code == 200

    def test_superuser_without_clinic_is_refused(self, client, superuser):
        client.force_login(superuser)
        assert client.get(reverse('purchases:document-list')).status_code == 403

    def test_another_clinic_sees_nothing(self, other_web, review_document, supplier_a):
        assert review_document.document_number not in other_web.get(
            reverse('purchases:document-list') + '?tab=all').content.decode()
        for name in ('document-detail', 'document-file'):
            assert other_web.get(reverse(f'purchases:{name}', args=[review_document.pk])).status_code == 404
        for name in ('document-reprocess', 'document-delete', 'document-reopen'):
            assert other_web.post(reverse(f'purchases:{name}', args=[review_document.pk])).status_code == 404
        assert other_web.get(reverse('purchases:supplier-update', args=[supplier_a.pk])).status_code == 404

    def test_the_agent_api_key_does_not_reach_it(self, client, clinic_a):
        response = client.get(
            reverse('purchases:document-list'), HTTP_AUTHORIZATION=f'Api-Key {clinic_a.agent_api_key}',
        )
        assert response.status_code == 302   # sin sesión: al login


class TestUpload:
    def test_upload_one_goes_to_its_review(self, web, fake_extractors, django_capture_on_commit_callbacks):
        upload = SimpleUploadedFile('albaran_maria_garcia.pdf', pdf_bytes(), content_type='application/pdf')
        with django_capture_on_commit_callbacks(execute=True):
            response = web.post(reverse('purchases:document-upload'), {'files': [upload]})
        doc = PurchaseDocument.objects.get()
        assert response.status_code == 302
        assert response['Location'] == reverse('purchases:document-detail', args=[doc.pk])
        assert doc.status == PurchaseDocument.Status.REVIEW
        # El nombre original no se guarda en ningún sitio.
        assert 'maria' not in doc.file.name.lower()

    def test_upload_several(self, web, django_capture_on_commit_callbacks, fake_extractors):
        files = [
            SimpleUploadedFile('a.pdf', pdf_bytes(1), content_type='application/pdf'),
            SimpleUploadedFile('b.pdf', pdf_bytes(2), content_type='application/pdf'),
        ]
        with django_capture_on_commit_callbacks(execute=True):
            response = web.post(reverse('purchases:document-upload'), {'files': files})
        assert response.status_code == 302 and response['Location'] == reverse('purchases:document-list')
        assert PurchaseDocument.objects.count() == 2

    def test_a_bad_file_is_explained_and_the_good_one_kept(self, web):
        files = [
            SimpleUploadedFile('bueno.pdf', pdf_bytes(), content_type='application/pdf'),
            SimpleUploadedFile('malo.pdf', b'esto no es un pdf', content_type='application/pdf'),
        ]
        response = web.post(reverse('purchases:document-upload'), {'files': files})
        assert response.status_code == 200
        assert 'malo.pdf' in response.content.decode()
        assert PurchaseDocument.objects.count() == 1

    def test_duplicate_file_links_to_the_existing_one(self, web, queued_document):
        upload = SimpleUploadedFile('otra_vez.pdf', pdf_bytes(), content_type='application/pdf')
        response = web.post(reverse('purchases:document-upload'), {'files': [upload]})
        assert response.status_code == 400
        assert reverse('purchases:document-detail', args=[queued_document.pk]) in response.content.decode()

    def test_too_many_files(self, web, settings):
        settings.PURCHASE_UPLOAD_MAX_FILES = 1
        files = [SimpleUploadedFile(f'{i}.pdf', pdf_bytes(i + 1), content_type='application/pdf') for i in range(2)]
        assert web.post(reverse('purchases:document-upload'), {'files': files}).status_code == 400


def _review_data(doc, **over):
    data = {
        'kind': doc.kind, 'supplier': '', 'supplier_name': doc.supplier_name,
        'supplier_tax_id': doc.supplier_tax_id, 'document_number': doc.document_number,
        'issue_date': doc.issue_date.isoformat() if doc.issue_date else '',
        'due_date': doc.due_date.isoformat() if doc.due_date else '',
        'base_amount': doc.base_amount or '', 'vat_amount': doc.vat_amount or '',
        'surcharge_amount': '', 'withholding_amount': '', 'total_amount': doc.total_amount or '',
        'paid_on': '', 'notes': '',
    }
    data.update(over)
    return data


class TestReview:
    def test_detail_shows_the_reading(self, web, review_document):
        html = web.get(reverse('purchases:document-detail', args=[review_document.pk])).content.decode()
        assert 'Ortopedia Ejemplo SL' in html and 'Fieltro adhesivo' in html
        assert reverse('purchases:document-file', args=[review_document.pk]) in html

    def test_save_keeps_it_in_review(self, web, review_document):
        url = reverse('purchases:document-detail', args=[review_document.pk])
        response = web.post(url, _review_data(review_document, notes='Revisado', action='save'))
        assert response.status_code == 302
        review_document.refresh_from_db()
        assert review_document.status == PurchaseDocument.Status.REVIEW and review_document.notes == 'Revisado'

    def test_confirm(self, web, review_document, admin_user):
        url = reverse('purchases:document-detail', args=[review_document.pk])
        response = web.post(url, _review_data(review_document, action='confirm'))
        assert response.status_code == 302
        review_document.refresh_from_db()
        assert review_document.status == PurchaseDocument.Status.CONFIRMED
        assert review_document.confirmed_by == admin_user
        assert Supplier.objects.filter(tax_id='B12345674').exists()

    def test_confirm_needs_total_and_supplier(self, web, review_document):
        url = reverse('purchases:document-detail', args=[review_document.pk])
        response = web.post(url, _review_data(
            review_document, action='confirm', total_amount='', supplier_name='', supplier_tax_id='',
        ))
        assert response.status_code == 400
        review_document.refresh_from_db()
        assert review_document.status == PurchaseDocument.Status.REVIEW

    def test_supplier_of_another_clinic_cannot_be_chosen(self, web, review_document, clinic_b):
        foreign = Supplier.objects.create(clinic=clinic_b, name='Ajeno')
        url = reverse('purchases:document-detail', args=[review_document.pk])
        response = web.post(url, _review_data(review_document, supplier=foreign.pk, action='save'))
        assert response.status_code == 400

    def test_confirmed_cannot_be_posted_until_reopened(self, web, review_document, admin_user):
        from purchases.services import confirm_document

        confirm_document(review_document, admin_user)
        url = reverse('purchases:document-detail', args=[review_document.pk])
        web.post(url, _review_data(review_document, notes='cambio', action='save'))
        review_document.refresh_from_db()
        assert review_document.notes == ''
        assert web.post(reverse('purchases:document-delete', args=[review_document.pk])).status_code == 302
        assert PurchaseDocument.objects.filter(pk=review_document.pk).exists()   # no se borró
        web.post(reverse('purchases:document-reopen', args=[review_document.pk]))
        review_document.refresh_from_db()
        assert review_document.status == PurchaseDocument.Status.REVIEW

    def test_delete_is_logical(self, web, review_document):
        web.post(reverse('purchases:document-delete', args=[review_document.pk]))
        assert not PurchaseDocument.objects.filter(pk=review_document.pk).exists()
        assert PurchaseDocument.all_objects.get(pk=review_document.pk).deleted_at is not None

    def test_list_fragment_polls_while_reading(self, web, queued_document):
        html = web.get(reverse('purchases:document-list')).content.decode()
        assert 'hx-trigger="every 4s"' in html
        fragment = web.get(reverse('purchases:document-list') + '?tab=pending&fragment=1')
        assert fragment.status_code == 200
        body = fragment.content.decode()
        assert '<html' not in body and body.count('fragment=1') == 1


class TestFile:
    def test_redirects_to_signed_url_and_logs_access(self, web, review_document, admin_user):
        response = web.get(reverse('purchases:document-file', args=[review_document.pk]))
        assert response.status_code == 302
        assert response['Location'].startswith('/test-clinical-media/purchase-docs/')
        assert 'no-store' in response['Cache-Control']
        assert response['Referrer-Policy'] == 'no-referrer'
        assert response['X-Frame-Options'] == 'SAMEORIGIN'
        assert AccessLog.objects.filter(
            user=admin_user, action=AccessLog.Action.DOWNLOAD_ATTACHMENT, object_id=str(review_document.pk),
        ).exists()


class TestSuppliers:
    def test_create_edit_and_deactivate(self, web, clinic_a):
        response = web.post(reverse('purchases:supplier-create'), {
            'name': 'Laboratorio Plantillas SL', 'tax_id': 'b-12.345.674', 'email': '', 'phone': '',
            'address': '', 'iban': 'ES91 2100 0418 4502 0005 1332', 'notes': '',
        })
        assert response.status_code == 302
        supplier = Supplier.objects.get(clinic=clinic_a)
        assert supplier.tax_id == 'B12345674' and supplier.iban == 'ES9121000418450200051332'

        response = web.post(reverse('purchases:supplier-update', args=[supplier.pk]), {
            'name': 'Laboratorio Plantillas S.L.', 'tax_id': 'B12345674', 'email': '', 'phone': '',
            'address': '', 'iban': '', 'notes': '',
        })
        assert response.status_code == 302

        web.post(reverse('purchases:supplier-delete', args=[supplier.pk]))
        assert not Supplier.objects.filter(pk=supplier.pk).exists()
        assert Supplier.all_objects.get(pk=supplier.pk).deleted_at is not None

    def test_invalid_or_repeated_tax_id(self, web, supplier_a):
        data = {'name': 'Otro', 'email': '', 'phone': '', 'address': '', 'iban': '', 'notes': ''}
        assert web.post(reverse('purchases:supplier-create'), {**data, 'tax_id': 'B12345675'}).status_code == 400
        assert web.post(reverse('purchases:supplier-create'), {**data, 'tax_id': supplier_a.tax_id}).status_code == 400

    def test_list_shows_confirmed_total(self, web, review_document, admin_user):
        from purchases.services import confirm_document

        confirm_document(review_document, admin_user)
        html = web.get(reverse('purchases:supplier-list')).content.decode()
        assert 'Ortopedia Ejemplo SL' in html and '121,00' in html


class TestSidebar:
    """«Facturación» es un grupo desplegable con facturas y compras, como «Configuración»."""

    @pytest.mark.parametrize('url_name, label', [
        ('billing:invoice-list', 'Facturas'),
        ('purchases:document-list', 'Compras'),
        ('purchases:order-list', 'Pedidos'),
        ('purchases:supplier-list', 'Proveedores'),
    ])
    def test_group_opens_on_each_page_and_marks_it(self, web, url_name, label):
        html = web.get(reverse(url_name)).content.decode()
        assert 'aria-controls="sidebar-billing"' in html
        for name in ('billing:invoice-list', 'purchases:document-list', 'purchases:order-list', 'purchases:supplier-list'):
            assert f'href="{reverse(name)}"' in html
        # Abierto (sin x-cloak) y con el apartado actual resaltado.
        assert 'id="sidebar-billing" x-show="open" x-collapse class=' in html
        active = f'title="{label}" class="sidebar-link group flex items-center gap-3 rounded-xl border px-4 py-2.5 transition border-brand-line bg-brand-soft"'
        assert active in html

    def test_group_is_closed_elsewhere(self, web):
        html = web.get(reverse('patients:list')).content.decode()
        assert 'id="sidebar-billing" x-show="open" x-collapse x-cloak' in html
