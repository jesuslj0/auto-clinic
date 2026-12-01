"""Motor de lectura: normalización, cliente de Claude y política de respaldo (Haiku → Sonnet)."""
from decimal import Decimal

import pytest

from purchases.extraction import (
    ConfigurationError,
    ExtractionInput,
    InvalidResponseError,
    RateLimitedError,
    RefusedError,
    run_extraction,
)
from purchases.extraction.claude import ClaudeExtractor
from purchases.extraction.normalize import (
    FLOW_ISSUED,
    FLOW_RECEIVED,
    FLOW_UNKNOWN,
    compute_flow,
    normalize,
    parse_amount,
    parse_date,
)
from purchases.extraction.prompts import SYSTEM_PROMPT
from purchases.models import ExtractionRun
from tests.purchases.fakes import (
    CLINIC_TAX_ID,
    FakeAnthropic,
    FakeExtractor,
    confidence,
    fake_response,
    make_result,
)

INPUT = ExtractionInput(content=b'%PDF-1.4 fake', mime_type='application/pdf', clinic_name='Clinic Alpha', clinic_tax_id=CLINIC_TAX_ID)


class TestNormalize:
    @pytest.mark.parametrize('raw, expected', [
        ('1234.50', Decimal('1234.50')),
        ('1.234,56', Decimal('1234.56')),
        ('1,234.56', Decimal('1234.56')),
        ('€ 12,5', Decimal('12.5')),
        ('(12.00)', Decimal('-12.00')),
        ('1.234', Decimal('1234')),
        ('abc', None),
        (None, None),
    ])
    def test_parse_amount(self, raw, expected):
        assert parse_amount(raw) == expected

    def test_parse_date_only_iso(self):
        assert str(parse_date('2026-03-15')) == '2026-03-15'
        assert parse_date('15/03/2026') is None
        assert parse_date('2026-02-31') is None

    def test_flow_compares_tax_ids_not_names(self):
        assert compute_flow('B12345674', CLINIC_TAX_ID, [CLINIC_TAX_ID]) == FLOW_RECEIVED
        assert compute_flow(CLINIC_TAX_ID, 'B12345674', [CLINIC_TAX_ID]) == FLOW_ISSUED
        assert compute_flow('B12345674', 'X0000000T', [CLINIC_TAX_ID]) == FLOW_UNKNOWN
        assert compute_flow('B12345674', CLINIC_TAX_ID, []) == FLOW_UNKNOWN

    def test_normalize_cleans_prefix_and_sums_taxes(self):
        n = normalize(make_result(), own_tax_ids=[CLINIC_TAX_ID])
        assert n.issuer_tax_id == 'B12345674'    # sin «ES»
        assert n.flow == FLOW_RECEIVED
        assert n.tax_total('vat') == Decimal('21.00')
        assert n.tax_total('withholding') is None
        assert str(n.due_date) == '2026-04-15'
        assert [line.position for line in n.lines] == [1, 2]


class TestClaudeExtractor:
    def test_sends_cached_system_document_and_effort(self):
        client = FakeAnthropic(fake_response(parsed=make_result()))
        out = ClaudeExtractor('claude-haiku-5-5', effort='low', client=client).extract(INPUT)

        call = client.calls[0]
        assert call['model'] == 'claude-haiku-5-5'
        assert call['system'][0]['text'] == SYSTEM_PROMPT
        assert call['system'][0]['cache_control'] == {'type': 'ephemeral'}
        assert call['output_config'] == {'effort': 'low'}
        block = call['messages'][0]['content'][0]
        assert block['type'] == 'document' and block['source']['media_type'] == 'application/pdf'
        # El contexto de la clínica va en el mensaje del usuario, no en el sistema (caché).
        assert CLINIC_TAX_ID in call['messages'][0]['content'][1]['text']
        assert out.usage.input_tokens == 1200 and out.request_id == 'req_1'

    def test_image_goes_as_image_block(self):
        client = FakeAnthropic(fake_response(parsed=make_result()))
        inp = ExtractionInput(content=b'\xff\xd8\xff', mime_type='image/jpeg')
        ClaudeExtractor('m', client=client).extract(inp)
        assert client.calls[0]['messages'][0]['content'][0]['type'] == 'image'

    def test_refusal_is_fallback_eligible(self):
        client = FakeAnthropic(fake_response(parsed=None, stop_reason='refusal'))
        with pytest.raises(RefusedError) as exc:
            ClaudeExtractor('m', client=client).extract(INPUT)
        assert exc.value.fallback_eligible and exc.value.usage.input_tokens == 1200

    def test_truncated_response_is_invalid(self):
        client = FakeAnthropic(fake_response(parsed=make_result(), stop_reason='max_tokens'))
        with pytest.raises(InvalidResponseError):
            ClaudeExtractor('m', client=client).extract(INPUT)

    def test_without_api_key_is_a_configuration_error(self):
        with pytest.raises(ConfigurationError):
            ClaudeExtractor('m', api_key='').extract(INPUT)


@pytest.mark.django_db
class TestRunner:
    def test_primary_good_enough_skips_fallback(self, review_document):
        runs = list(review_document.extraction_runs.all())
        assert len(runs) == 1
        assert runs[0].model == 'claude-haiku-5-5' and not runs[0].is_fallback
        assert runs[0].status == ExtractionRun.Status.SUCCEEDED
        assert runs[0].cost_usd is not None and runs[0].cost_usd > 0
        assert not review_document.used_fallback

    def test_low_confidence_goes_to_sonnet(self, queued_document):
        primary = FakeExtractor('claude-haiku-5-5', [make_result(confidence=confidence(0.4))])
        fallback = FakeExtractor('claude-sonnet-5-5')
        outcome = run_extraction(queued_document, INPUT, own_tax_ids=[CLINIC_TAX_ID], extractor=primary, fallback=fallback)
        assert outcome.used_fallback and outcome.run.model == 'claude-sonnet-5-5'
        assert queued_document.extraction_runs.count() == 2

    def test_validator_problems_go_to_sonnet(self, queued_document):
        primary = FakeExtractor('claude-haiku-5-5', [make_result(total_amount='999.00')])
        fallback = FakeExtractor('claude-sonnet-5-5')
        outcome = run_extraction(
            queued_document, INPUT, extractor=primary, fallback=fallback,
            validator=lambda n: ['total'] if n.total_amount == Decimal('999.00') else [],
        )
        assert outcome.used_fallback and outcome.normalized.total_amount == Decimal('121.00')

    def test_invalid_primary_response_goes_to_sonnet(self, queued_document):
        primary = FakeExtractor('claude-haiku-5-5', [InvalidResponseError('mal')])
        fallback = FakeExtractor('claude-sonnet-5-5')
        outcome = run_extraction(queued_document, INPUT, extractor=primary, fallback=fallback)
        assert outcome.used_fallback
        statuses = list(queued_document.extraction_runs.order_by('pk').values_list('status', flat=True))
        assert statuses == ['failed', 'succeeded']

    def test_retryable_error_is_raised_without_fallback(self, queued_document):
        primary = FakeExtractor('claude-haiku-5-5', [RateLimitedError('slow down')])
        fallback = FakeExtractor('claude-sonnet-5-5')
        with pytest.raises(RateLimitedError):
            run_extraction(queued_document, INPUT, extractor=primary, fallback=fallback)
        assert fallback.calls == []

    def test_failed_fallback_keeps_the_primary_reading(self, queued_document):
        primary = FakeExtractor('claude-haiku-5-5', [make_result(confidence=confidence(0.5))])
        fallback = FakeExtractor('claude-sonnet-5-5', [InvalidResponseError('mal')])
        outcome = run_extraction(queued_document, INPUT, extractor=primary, fallback=fallback)
        assert not outcome.used_fallback and outcome.run.model == 'claude-haiku-5-5'
