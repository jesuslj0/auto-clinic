"""Esquema de salida de la extracción (lo que Claude devuelve).

Deliberadamente simple (importes como texto, sin restricciones numéricas) para que
sea compatible con la salida estructurada de la API. La conversión a `Decimal` y a
fechas, y la validación real, se hacen en `normalize.py` y en `purchases/validation.py`.

Mismo esquema que facturia más:
- `due_date` (vencimiento): para saber qué hay pendiente de pagar;
- `order_reference` y `delivery_note_references`: el pedido y los albaranes que el
  documento cita, para proponer los enlaces pedido → albarán → factura.
"""
from typing import Literal

from pydantic import BaseModel

DocumentKind = Literal['invoice', 'receipt', 'quote', 'delivery_note', 'credit_note', 'other']


class Party(BaseModel):
    name: str | None
    tax_id: str | None
    address: str | None


class TaxLine(BaseModel):
    kind: Literal['vat', 'surcharge', 'withholding']
    rate: str
    base: str | None
    amount: str


class Line(BaseModel):
    description: str | None
    quantity: str | None
    unit_price: str | None
    tax_rate: str | None
    amount: str | None
    page: int | None = None   # nº de página del PDF (1 = primera) donde figura la línea


class Confidence(BaseModel):
    """Confianza de 0 a 1 (honesta: baja si el texto es ilegible o hay que inferir)."""

    overall: float
    issuer: float
    document_number: float
    date: float
    amounts: float
    total: float


class ExtractionResult(BaseModel):
    document_type: DocumentKind
    issuer: Party
    recipient: Party
    document_number: str | None
    issue_date: str | None
    due_date: str | None
    currency: str | None
    base_amount: str | None
    tax_lines: list[TaxLine]
    total_amount: str | None
    iban: str | None
    order_reference: str | None
    delivery_note_references: list[str]
    lines: list[Line]
    confidence: Confidence
    notes: str | None
