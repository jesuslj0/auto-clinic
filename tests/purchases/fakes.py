"""Dobles de prueba para la lectura automática (sin red ni claves) y archivos de ejemplo."""
import io
from types import SimpleNamespace

from PIL import Image
from pypdf import PdfWriter

from purchases.extraction import ExtractionOutput, ExtractionResult, Usage
from purchases.extraction.prompts import PROMPT_VERSION
from purchases.extraction.schemas import Confidence, Line, Party, TaxLine

SUPPLIER_TAX_ID = 'B12345674'   # CIF válido
CLINIC_TAX_ID = 'A87654323'     # CIF válido


def make_result(**over) -> ExtractionResult:
    base = dict(
        document_type='invoice',
        issuer=Party(name='Ortopedia Ejemplo SL', tax_id=f'ES{SUPPLIER_TAX_ID}', address=None),
        recipient=Party(name='Clinic Alpha', tax_id=CLINIC_TAX_ID, address=None),
        document_number='F-001',
        issue_date='2026-03-15',
        due_date='2026-04-15',
        currency='EUR',
        base_amount='100.00',
        tax_lines=[TaxLine(kind='vat', rate='21', base='100.00', amount='21.00')],
        total_amount='121.00',
        iban=None,
        order_reference=None,
        delivery_note_references=[],
        lines=[
            Line(description='Fieltro adhesivo', quantity='2', unit_price='30.00', tax_rate='21', amount='60.00', page=1),
            Line(description='Bisturí desechable', quantity='4', unit_price='10.00', tax_rate='21', amount='40.00', page=1),
        ],
        confidence=Confidence(overall=0.95, issuer=0.95, document_number=0.95, date=0.95, amounts=0.95, total=0.95),
        notes=None,
    )
    base.update(over)
    return ExtractionResult(**base)


def confidence(value) -> Confidence:
    return Confidence(overall=value, issuer=value, document_number=value, date=value, amounts=value, total=value)


class FakeExtractor:
    """Devuelve (o lanza) lo que se le indique, en orden, y registra las llamadas."""

    def __init__(self, model='claude-haiku-5-5', responses=None):
        self.model = model
        self.responses = list(responses or [make_result()])
        self.calls = []

    def extract(self, inp):
        self.calls.append(inp)
        item = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if isinstance(item, Exception):
            raise item
        return ExtractionOutput(
            result=item, model=self.model, prompt_version=PROMPT_VERSION,
            usage=Usage(input_tokens=1000, output_tokens=200), request_id='req_fake', stop_reason='end_turn',
        )


class FakeAnthropic:
    """Imita `anthropic.Anthropic().messages.parse` para probar `ClaudeExtractor`."""

    def __init__(self, response=None, error=None):
        self.calls = []
        self._response, self._error = response, error
        self.messages = SimpleNamespace(parse=self._parse)

    def _parse(self, **kwargs):
        self.calls.append(kwargs)
        if self._error:
            raise self._error
        return self._response


def fake_response(parsed=None, stop_reason='end_turn', model='claude-haiku-5-5'):
    usage = SimpleNamespace(input_tokens=1200, output_tokens=300, cache_read_input_tokens=0, cache_creation_input_tokens=0)
    return SimpleNamespace(parsed_output=parsed, stop_reason=stop_reason, usage=usage, model=model, _request_id='req_1')


def pdf_bytes(pages=1, tag=None) -> bytes:
    """PDF en blanco; `tag` cambia el contenido (y el SHA-256) sin cambiar las páginas."""
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=595, height=842)
    if tag is not None:
        writer.add_metadata({'/Title': str(tag)})
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def jpeg_with_exif() -> bytes:
    img = Image.new('RGB', (40, 30), 'white')
    exif = Image.Exif()
    exif[0x010F] = 'PhoneMaker'   # Make
    buf = io.BytesIO()
    img.save(buf, format='JPEG', exif=exif)
    return buf.getvalue()
