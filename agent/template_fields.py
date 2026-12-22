"""Datos que una plantilla de envío automático puede poner en sus variables, según el uso.

Los de cita (recordatorio y avisos) viven en `appointments.reminder_fields`. Aquí están
los de los otros tres usos que no cuelgan de una cita:

- `conversation_start`: abrir conversación con un paciente que nunca ha escrito
  (`agent.outreach`). Salen de la ficha y de la clínica.
- `invoice_share`: mandar la factura (`billing.share`). Salen de la factura y de su enlace.
- `form_share`: mandar el enlace de la ficha (anamnesis y/o consentimiento,
  `clinical.intake`). Salen de la ficha, de la clínica y del enlace; nunca qué se le pide.

Cada `{{n}}` de la plantilla se enlaza (`WhatsAppTemplate.variable_map`) con una clave de
una lista **cerrada** por uso. Queda fuera a propósito todo dato clínico, el servicio y el
importe: el mensaje pasa por los servidores de Meta. Añadir un campo es una decisión de
privacidad, no un detalle técnico. (Los enlaces de la factura y de la ficha sí viajan: ya viajaban en el
texto libre, son personales, caducan y se pueden anular; la factura entera solo está en el PDF.)
"""
from dataclasses import dataclass, field
from typing import Callable

from django.utils import timezone


class MissingTemplateField(Exception):
    """Falta el dato que la plantilla pide (p. ej. la clínica no tiene teléfono)."""

    def __init__(self, auto_field):
        self.field = auto_field
        super().__init__(f'Falta «{auto_field.label.lower()}».')


@dataclass(frozen=True)
class Context:
    """Con qué se rellena una plantilla: el paciente y, si toca, la factura o el enlace."""

    patient: object
    clinic: object
    invoice: object = None
    link: object = None
    url: str = ''
    extra: dict = field(default_factory=dict)


@dataclass(frozen=True)
class AutoField:
    key: str
    label: str
    example: str
    resolve: Callable


def _first_name(ctx):
    return (getattr(ctx.patient, 'first_name', '') or '').strip() or 'paciente'


def _full_name(ctx):
    patient = ctx.patient
    name = f'{getattr(patient, "first_name", "")} {getattr(patient, "last_name", "")}'.strip()
    return name or 'paciente'


def _address(ctx):
    return ', '.join(part for part in (ctx.clinic.address, ctx.clinic.city) if part)


def _expires(ctx):
    return f'{timezone.localtime(ctx.link.expires_at):%d/%m/%Y}' if ctx.link else ''


COMMON = [
    AutoField('patient_first_name', 'Nombre del paciente', 'Ana', _first_name),
    AutoField('clinic_name', 'Nombre de la clínica', 'Tu clínica', lambda c: c.clinic.name),
]

CONVERSATION_START_FIELDS = COMMON + [
    AutoField('patient_full_name', 'Nombre completo del paciente', 'Ana Pérez', _full_name),
    AutoField('clinic_phone', 'Teléfono de la clínica', '954 000 000', lambda c: c.clinic.phone or ''),
    AutoField('clinic_address', 'Dirección de la clínica', 'C/ Sierpes 12, Sevilla', _address),
]

INVOICE_SHARE_FIELDS = COMMON + [
    AutoField('invoice_number', 'Número de la factura', 'F-2026-00012', lambda c: c.invoice.number or ''),
    AutoField('invoice_link', 'Enlace para descargarla', 'https://…/factura/…', lambda c: c.url),
    AutoField('link_expires', 'Fecha en que caduca el enlace', '31/12/2026', _expires),
]

FORM_SHARE_FIELDS = COMMON + [
    AutoField('form_link', 'Enlace al cuestionario', 'https://…/ficha/…', lambda c: c.url),
    AutoField('link_expires', 'Fecha en que caduca el enlace', '31/12/2026', _expires),
    AutoField('clinic_phone', 'Teléfono de la clínica', '954 000 000', lambda c: c.clinic.phone or ''),
]

#: Sin este dato el mensaje no sirve de nada (y el enlace se daría por enviado).
REQUIRED = {'form_share': 'form_link'}

#: Orden con el que se preselecciona una plantilla sin mapeo.
DEFAULT_ORDER = {
    'conversation_start': ['patient_first_name', 'clinic_name', 'clinic_phone'],
    'invoice_share': ['patient_first_name', 'clinic_name', 'invoice_number', 'invoice_link', 'link_expires'],
    'form_share': ['patient_first_name', 'clinic_name', 'form_link', 'link_expires'],
}

_BY_PURPOSE = {
    'conversation_start': CONVERSATION_START_FIELDS,
    'invoice_share': INVOICE_SHARE_FIELDS,
    'form_share': FORM_SHARE_FIELDS,
}


def is_own(purpose) -> bool:
    """Si los datos de ese uso están aquí (y no en `appointments.reminder_fields`)."""
    return purpose in _BY_PURPOSE


def missing_required(purpose, chosen) -> str:
    """Por qué el mapeo no vale porque le falta el dato imprescindible del uso, o ''."""
    key = REQUIRED.get(purpose)
    if key is None or key in chosen:
        return ''
    label = next(f.label for f in _BY_PURPOSE[purpose] if f.key == key)
    return f'Alguna variable tiene que llevar el «{label.lower()}».'


def fields_for(purpose):
    """Lista de datos que el panel ofrece para `purpose` (de cita o de los de aquí)."""
    if purpose in _BY_PURPOSE:
        return list(_BY_PURPOSE[purpose])
    from appointments.reminder_fields import fields_for as appointment_fields

    return appointment_fields(purpose)


def valid_keys(purpose) -> set:
    """Claves aceptables en el mapeo de un uso ya guardado."""
    if purpose in _BY_PURPOSE:
        return {f.key for f in _BY_PURPOSE[purpose]}
    from appointments.reminder_fields import BY_KEY

    return set(BY_KEY)


def default_map(purpose, variables):
    if purpose in DEFAULT_ORDER:
        order = DEFAULT_ORDER[purpose]
        return {str(n): order[i] for i, n in enumerate(variables) if i < len(order)}
    from appointments.reminder_fields import default_map as appointment_default

    return appointment_default(variables)


def resolve_values(purpose, ctx: Context, variable_map, variables):
    """Un valor por variable y en su orden. Lanza `MissingTemplateField` si falta alguno."""
    by_key = {f.key: f for f in _BY_PURPOSE[purpose]}
    values = []
    for number in variables:
        auto_field = by_key[variable_map[str(number)]]
        value = ' '.join(str(auto_field.resolve(ctx) or '').split())
        if not value:
            raise MissingTemplateField(auto_field)
        values.append(value)
    return values
