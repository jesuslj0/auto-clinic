"""Ciclo de vida: subir → leer → revisar → confirmar, y los fallos por el camino."""
from decimal import Decimal

import pytest

from audit.models import ChangeLog
from purchases.extraction import InvalidRequestError, RateLimitedError
from purchases.models import PurchaseDocument, Supplier
from purchases.services import (
    DuplicateDocument,
    DuplicateUpload,
    InvalidState,
    confirm_document,
    create_document,
    process_document,
    reopen_document,
    request_reprocess,
    save_review,
)
from tests.purchases.fakes import FakeExtractor, jpeg_with_exif, make_result, pdf_bytes

pytestmark = pytest.mark.django_db


class TestUpload:
    def test_file_goes_to_private_bucket_under_a_uuid_key(self, queued_document):
        doc = queued_document
        assert doc.status == PurchaseDocument.Status.UPLOADED
        assert doc.file.name.startswith('purchase-docs/') and doc.file.name.endswith('.pdf')
        assert doc.file.storage.__class__.__name__ == 'ClinicalMediaStorage'
        assert len(doc.checksum) == 64 and doc.page_count == 1

    def test_same_file_twice_is_rejected(self, queued_document, admin_user):
        with pytest.raises(DuplicateUpload) as exc:
            create_document(clinic=queued_document.clinic, user=admin_user, content=pdf_bytes())
        assert exc.value.existing == queued_document

    def test_same_file_in_another_clinic_is_fine(self, queued_document, clinic_b):
        create_document(clinic=clinic_b, user=None, content=pdf_bytes())

    def test_photo_is_stored_without_metadata(self, clinic_a, admin_user):
        doc = create_document(clinic=clinic_a, user=admin_user, content=jpeg_with_exif())
        assert doc.mime_type == 'image/jpeg' and doc.file.name.endswith('.jpg')
        with doc.file.open('rb') as fh:
            assert b'PhoneMaker' not in fh.read()

    def test_reading_is_queued_on_commit(self, clinic_a, admin_user, fake_extractors, django_capture_on_commit_callbacks):
        with django_capture_on_commit_callbacks(execute=True):
            doc = create_document(clinic=clinic_a, user=admin_user, content=pdf_bytes())
        doc.refresh_from_db()
        assert doc.status == PurchaseDocument.Status.REVIEW


class TestProcessing:
    def test_reading_fills_the_document_for_review(self, review_document, clinic_with_nif):
        doc = review_document
        assert doc.supplier_name == 'Ortopedia Ejemplo SL'
        assert doc.supplier_tax_id == 'B12345674'
        assert doc.recipient_tax_id == clinic_with_nif.nif
        assert doc.document_number == 'F-001'
        assert str(doc.issue_date) == '2026-03-15' and str(doc.due_date) == '2026-04-15'
        assert (doc.base_amount, doc.vat_amount, doc.total_amount) == (Decimal('100.00'), Decimal('21.00'), Decimal('121.00'))
        assert len(doc.lines) == 2 and doc.lines[0]['description'] == 'Fieltro adhesivo'
        assert doc.confidence_global == 0.95
        assert doc.supplier is None   # todavía no hay proveedor con ese NIF
        assert doc.issues == [] or all(i['severity'] != 'error' for i in doc.issues)

    def test_existing_supplier_is_matched_by_tax_id(self, queued_document, supplier_a, fake_extractors):
        doc = process_document(queued_document.pk)
        assert doc.supplier == supplier_a

    def test_non_retryable_error_leaves_it_failed_with_a_human_message(self, queued_document, monkeypatch):
        primary = FakeExtractor('claude-haiku-5-5', [InvalidRequestError('400 algo')])
        monkeypatch.setattr('purchases.extraction.runner.build_extractors', lambda: (primary, None))
        doc = process_document(queued_document.pk)
        assert doc.status == PurchaseDocument.Status.FAILED
        assert doc.error_code == 'invalid_request'
        assert 'a mano' in doc.error_message and '400' not in doc.error_message

    def test_without_api_key_it_fails_and_can_be_filled_by_hand(self, queued_document, settings):
        settings.ANTHROPIC_API_KEY = ''
        doc = process_document(queued_document.pk)
        assert doc.status == PurchaseDocument.Status.FAILED and doc.error_code == 'configuration'
        doc.supplier_name, doc.total_amount = 'Farmacia', Decimal('12.00')
        save_review(doc)
        assert doc.status == PurchaseDocument.Status.REVIEW

    def test_already_read_document_is_not_read_again(self, review_document, fake_extractors):
        primary, _ = fake_extractors
        calls = len(primary.calls)
        process_document(review_document.pk)
        assert len(primary.calls) == calls

    def test_task_retries_then_gives_up(self, queued_document, monkeypatch):
        """Errores pasajeros: la tarea reintenta (en tests, al momento) y al final lo da por fallido."""
        from purchases.tasks import MAX_RETRIES, extract_purchase_document

        primary = FakeExtractor('claude-haiku-5-5', [RateLimitedError('slow')])
        monkeypatch.setattr('purchases.extraction.runner.build_extractors', lambda: (primary, None))
        extract_purchase_document.delay(queued_document.pk)
        queued_document.refresh_from_db()
        assert queued_document.status == PurchaseDocument.Status.FAILED
        assert queued_document.error_code == 'rate_limited'
        assert len(primary.calls) == MAX_RETRIES + 1


class TestReview:
    def test_confirm_creates_the_supplier(self, review_document, admin_user):
        doc = confirm_document(review_document, admin_user)
        assert doc.status == PurchaseDocument.Status.CONFIRMED
        assert doc.confirmed_by == admin_user and doc.confirmed_at
        supplier = Supplier.objects.get(clinic=doc.clinic, tax_id='B12345674')
        assert doc.supplier == supplier and supplier.name == 'Ortopedia Ejemplo SL'

    def test_confirm_reuses_existing_supplier(self, review_document, admin_user, supplier_a):
        doc = confirm_document(review_document, admin_user)
        assert doc.supplier == supplier_a
        assert Supplier.objects.filter(clinic=doc.clinic).count() == 1

    def test_confirm_refuses_a_duplicate_number(self, review_document, admin_user, fake_extractors):
        confirm_document(review_document, admin_user)
        other = create_document(clinic=review_document.clinic, user=admin_user, content=pdf_bytes(pages=2))
        other = process_document(other.pk)
        assert any(i['code'] == 'duplicate_document' for i in other.issues)
        with pytest.raises(DuplicateDocument):
            confirm_document(other, admin_user)

    def test_confirmed_is_frozen_until_reopened(self, review_document, admin_user):
        doc = confirm_document(review_document, admin_user)
        with pytest.raises(InvalidState):
            save_review(doc)
        with pytest.raises(InvalidState):
            request_reprocess(doc)
        assert not doc.can_be_deleted()
        doc = reopen_document(doc)
        assert doc.status == PurchaseDocument.Status.REVIEW and doc.confirmed_by is None

    def test_editing_revalidates(self, review_document):
        review_document.total_amount = Decimal('200.00')
        save_review(review_document)
        assert any(i['code'] == 'totals_mismatch' for i in review_document.issues)

    def test_reprocess_replaces_the_reading(self, review_document, fake_extractors):
        primary, _ = fake_extractors
        primary.responses = [make_result(document_number='F-777')]
        request_reprocess(review_document)
        doc = process_document(review_document.pk)
        assert doc.document_number == 'F-777'


class TestAudit:
    def test_lines_and_notes_are_masked_in_the_change_log(self, review_document):
        log = ChangeLog.objects.filter(
            model_label='purchases.PurchaseDocument', object_id=str(review_document.pk),
        ).order_by('pk').last()
        assert log is not None
        assert log.changes.get('lines') == {'changed': True}
        assert 'Fieltro' not in str(log.changes)
