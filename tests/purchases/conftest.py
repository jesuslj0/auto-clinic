import pytest

from purchases.models import PurchaseDocument, Supplier
from tests.purchases.fakes import CLINIC_TAX_ID, FakeExtractor, pdf_bytes


@pytest.fixture
def clinic_with_nif(clinic_a):
    clinic_a.nif = CLINIC_TAX_ID
    clinic_a.save(update_fields=['nif'])
    return clinic_a


@pytest.fixture
def fake_extractors(monkeypatch):
    """Sustituye Haiku/Sonnet por dobles. Devuelve (principal, respaldo) para inspeccionarlos."""
    primary = FakeExtractor('claude-haiku-5-5')
    fallback = FakeExtractor('claude-sonnet-5-5')
    monkeypatch.setattr('purchases.extraction.runner.build_extractors', lambda: (primary, fallback))
    return primary, fallback


@pytest.fixture
def queued_document(clinic_with_nif, admin_user):
    """Documento subido y en cola, sin lanzar la lectura (no se ejecuta el on_commit)."""
    from purchases.services import create_document

    return create_document(clinic=clinic_with_nif, user=admin_user, content=pdf_bytes())


@pytest.fixture
def supplier_a(clinic_a):
    return Supplier.objects.create(clinic=clinic_a, name='Ortopedia Ejemplo SL', tax_id='B12345674')


@pytest.fixture
def review_document(queued_document, fake_extractors):
    from purchases.services import process_document

    doc = process_document(queued_document.pk)
    assert doc.status == PurchaseDocument.Status.REVIEW
    return doc
