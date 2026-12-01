"""Orquesta el extractor principal (Haiku) y el de respaldo (Sonnet).

Cada intento queda en `ExtractionRun` (modelo, tokens, coste, error). No toca el
documento: devuelve el resultado normalizado y la capa de servicio decide qué hacer.

Cuándo entra el respaldo:
  - el principal devuelve una respuesta inválida o la rechaza;
  - la confianza global baja de `EXTRACTION_FALLBACK_CONFIDENCE`;
  - el `validator` devuelve problemas que otro modelo podría leer mejor
    (un total que no cuadra, un NIF con el dígito mal…).
Los errores reintentables (límite de peticiones, timeout, caída) NO pasan al
respaldo: se registran y se relanzan para que la tarea reintente más tarde.

Viene de facturia (`documents/services/extraction/runner.py`).
"""
import logging
from dataclasses import dataclass
from typing import Callable

from django.conf import settings
from django.utils import timezone

from .base import ExtractionError, ExtractionInput, ExtractionOutput, Extractor
from .normalize import NormalizedExtraction, normalize
from .pricing import estimate_cost

logger = logging.getLogger(__name__)

Validator = Callable[[NormalizedExtraction], list]


@dataclass
class ExtractionOutcome:
    run: object                     # ExtractionRun elegido
    normalized: NormalizedExtraction
    output: ExtractionOutput
    used_fallback: bool


def build_extractors() -> tuple[Extractor, Extractor | None]:
    """(principal, respaldo) desde settings. Importa aquí para no exigir `anthropic` al cargar el módulo."""
    from .claude import ClaudeExtractor

    common = dict(
        max_tokens=settings.EXTRACTION_MAX_TOKENS,
        timeout=settings.EXTRACTION_TIMEOUT_SECONDS,
        api_key=settings.ANTHROPIC_API_KEY,
    )
    primary = ClaudeExtractor(settings.EXTRACTION_MODEL, effort=settings.EXTRACTION_EFFORT, **common)
    fb_model = settings.EXTRACTION_FALLBACK_MODEL
    fallback = (
        ClaudeExtractor(fb_model, effort=settings.EXTRACTION_FALLBACK_EFFORT, **common)
        if fb_model and fb_model != settings.EXTRACTION_MODEL else None
    )
    return primary, fallback


def run_extraction(
    document,
    inp: ExtractionInput,
    *,
    own_tax_ids=(),
    extractor: Extractor | None = None,
    fallback: Extractor | None = None,
    validator: Validator | None = None,
) -> ExtractionOutcome:
    if extractor is None:
        extractor, built_fb = build_extractors()
        fallback = fallback if fallback is not None else built_fb

    primary_run, primary_out, primary_norm = _attempt(
        document, extractor, inp, own_tax_ids, is_fallback=False,
    )
    # `primary_norm` None => el principal falló pero es elegible para respaldo
    # (`primary_run` es entonces la excepción guardada).
    problems: list = []
    if primary_norm is not None and validator is not None:
        problems = list(validator(primary_norm))
    low_conf = (
        primary_norm is not None
        and primary_norm.confidence_global < settings.EXTRACTION_FALLBACK_CONFIDENCE
    )
    need_fallback = fallback is not None and (primary_norm is None or low_conf or bool(problems))

    if not need_fallback:
        if primary_norm is None:
            raise primary_run
        return ExtractionOutcome(primary_run, primary_norm, primary_out, used_fallback=False)

    try:
        fb_run, fb_out, fb_norm = _attempt(document, fallback, inp, own_tax_ids, is_fallback=True)
    except ExtractionError:
        if primary_norm is not None:  # el respaldo falló pero el principal sirve
            return ExtractionOutcome(primary_run, primary_norm, primary_out, used_fallback=False)
        raise
    return ExtractionOutcome(fb_run, fb_norm, fb_out, used_fallback=True)


def _attempt(document, extractor: Extractor, inp: ExtractionInput, own_tax_ids, *, is_fallback: bool):
    """Ejecuta un intento y lo registra.

    Devuelve (run, output, normalized). Si el intento falla:
      - reintentable → se relanza siempre;
      - elegible para respaldo y no es el respaldo → devuelve (excepción, None, None);
      - resto → se relanza.
    """
    from purchases.models import ExtractionRun

    run = ExtractionRun.objects.create(
        clinic_id=document.clinic_id,
        document=document,
        status=ExtractionRun.Status.RUNNING,
        model=extractor.model,
        is_fallback=is_fallback,
        attempt=document.extraction_runs.count() + 1,
        started_at=timezone.now(),
    )
    try:
        out = extractor.extract(inp)
    except ExtractionError as exc:
        _finish_failed(run, exc, extractor.model)
        if exc.retryable or is_fallback or not exc.fallback_eligible:
            raise
        return exc, None, None

    norm = normalize(out.result, own_tax_ids=own_tax_ids)
    run.status = ExtractionRun.Status.SUCCEEDED
    run.model = out.model
    run.prompt_version = out.prompt_version
    run.request_id = out.request_id or ''
    run.confidence = round(norm.confidence_global, 4)
    _set_usage(run, out.usage, out.model)
    run.finished_at = timezone.now()
    run.save()
    return run, out, norm


def _set_usage(run, usage, model):
    run.input_tokens = usage.input_tokens
    run.output_tokens = usage.output_tokens
    run.cache_read_tokens = usage.cache_read_tokens
    run.cache_creation_tokens = usage.cache_creation_tokens
    run.cost_usd = estimate_cost(model, usage)


def _finish_failed(run, exc: ExtractionError, model: str) -> None:
    from purchases.models import ExtractionRun

    run.status = ExtractionRun.Status.FAILED
    run.error_code = exc.code
    run.error_message = str(exc)[:500]   # sin contenido del documento
    run.request_id = exc.request_id or ''
    _set_usage(run, exc.usage, model)
    run.finished_at = timezone.now()
    run.save()
    logger.warning('purchase extraction failed run=%s code=%s retryable=%s', run.pk, exc.code, exc.retryable)
