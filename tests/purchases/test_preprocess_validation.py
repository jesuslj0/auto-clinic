"""Archivo de entrada (tipo por contenido, límites, metadatos) y validación determinista."""
import io
from datetime import date, timedelta
from decimal import Decimal

import pytest
from PIL import Image

from purchases.extraction.normalize import normalize
from purchases.extraction.preprocess import (
    CorruptFile,
    FileTooLarge,
    TooManyPages,
    UnsupportedFileType,
    preprocess,
)
from purchases.extraction.schemas import Party, TaxLine
from purchases.models import PurchaseDocument
from purchases.tax_id import check_tax_id, clean_tax_id
from purchases.validation import ERROR, WARNING, facts_from_extraction, fallback_problems, validate
from tests.purchases.fakes import CLINIC_TAX_ID, jpeg_with_exif, make_result, pdf_bytes


class TestPreprocess:
    def test_pdf_passes_untouched_with_page_count(self):
        content = pdf_bytes(pages=3)
        pre = preprocess(content)
        assert pre.mime_type == 'application/pdf' and pre.page_count == 3 and pre.content == content

    def test_type_comes_from_content_not_name(self):
        with pytest.raises(UnsupportedFileType):
            preprocess(b'<svg xmlns="http://www.w3.org/2000/svg"></svg>')

    def test_too_many_pages(self, settings):
        settings.EXTRACTION_MAX_PAGES = 2
        with pytest.raises(TooManyPages):
            preprocess(pdf_bytes(pages=3))

    def test_broken_pdf(self):
        with pytest.raises(CorruptFile):
            preprocess(b'%PDF-1.4 esto no es un pdf')

    def test_too_large(self, settings):
        settings.PURCHASE_UPLOAD_MAX_MB = 0
        with pytest.raises(FileTooLarge):
            preprocess(pdf_bytes())

    def test_photo_metadata_is_stripped(self):
        pre = preprocess(jpeg_with_exif())
        assert pre.converted and pre.mime_type == 'image/jpeg'
        assert not Image.open(io.BytesIO(pre.content)).getexif()


class TestTaxId:
    def test_clean_and_check(self):
        assert clean_tax_id('NIF: ES B-12.345.674') == 'B12345674'
        assert check_tax_id('B12345674').valid is True
        assert check_tax_id('B12345675').valid is False
        assert check_tax_id('12345678Z').valid is True
        assert check_tax_id('') is None


def _codes(issues):
    return {i.code: i for i in issues}


@pytest.mark.django_db
class TestValidation:
    def _validate(self, clinic, **over):
        n = normalize(make_result(**over), own_tax_ids=[CLINIC_TAX_ID])
        return validate(facts_from_extraction(n), clinic=clinic)

    def test_clean_invoice_has_no_errors(self, clinic_with_nif):
        issues = self._validate(clinic_with_nif)
        assert not [i for i in issues if i.severity == ERROR], issues

    def test_total_that_does_not_add_up(self, clinic_with_nif):
        issues = _codes(self._validate(clinic_with_nif, total_amount='130.00'))
        assert issues['totals_mismatch'].severity == ERROR
        assert fallback_problems(issues.values())   # otro modelo podría leerlo mejor

    def test_withholding_subtracts(self, clinic_with_nif):
        issues = _codes(self._validate(
            clinic_with_nif,
            tax_lines=[
                TaxLine(kind='vat', rate='21', base='100.00', amount='21.00'),
                TaxLine(kind='withholding', rate='15', base='100.00', amount='15.00'),
            ],
            total_amount='106.00',
        ))
        assert 'totals_mismatch' not in issues

    def test_tax_line_that_is_not_its_rate(self, clinic_with_nif):
        issues = _codes(self._validate(
            clinic_with_nif,
            tax_lines=[TaxLine(kind='vat', rate='21', base='100.00', amount='12.00')],
            total_amount='112.00',
        ))
        assert issues['tax_line_mismatch'].severity == ERROR

    def test_bad_control_digit(self, clinic_with_nif):
        issues = _codes(self._validate(clinic_with_nif, issuer=Party(name='X', tax_id='B12345675', address=None)))
        assert issues['invalid_tax_id'].model_fixable

    def test_invoice_issued_by_the_clinic_itself(self, clinic_with_nif):
        issues = _codes(self._validate(
            clinic_with_nif,
            issuer=Party(name='Clinic Alpha', tax_id=CLINIC_TAX_ID, address=None),
            recipient=Party(name='Paciente', tax_id='12345678Z', address=None),
        ))
        assert issues['issued_by_clinic'].severity == ERROR
        assert not issues['issued_by_clinic'].model_fixable

    def test_bought_in_someone_elses_name_is_a_warning(self, clinic_with_nif):
        issues = _codes(self._validate(clinic_with_nif, recipient=Party(name='Pedro', tax_id='12345678Z', address=None)))
        assert issues['recipient_not_clinic'].severity == WARNING

    def test_future_date(self, clinic_with_nif):
        tomorrow2 = (date.today() + timedelta(days=5)).isoformat()
        assert _codes(self._validate(clinic_with_nif, issue_date=tomorrow2))['future_date'].severity == ERROR

    def test_duplicate_number_of_same_supplier(self, clinic_with_nif, review_document):
        issues = _codes(self._validate(clinic_with_nif))   # mismo NIF y número que review_document
        assert issues['duplicate_document'].severity == ERROR
        # No es culpa de la lectura: no lanza el respaldo.
        assert not issues['duplicate_document'].model_fixable

    def test_same_number_from_another_clinic_is_not_a_duplicate(self, clinic_b, review_document):
        assert 'duplicate_document' not in _codes(self._validate(clinic_b))

    def test_delivery_note_without_total_is_only_a_warning(self, clinic_with_nif):
        issues = _codes(self._validate(clinic_with_nif, document_type='delivery_note', total_amount=None, base_amount=None))
        assert issues['missing_total'].severity == WARNING


def test_review_document_amounts(review_document):
    assert review_document.total_amount == Decimal('121.00')
    assert review_document.kind == PurchaseDocument.Kind.INVOICE
