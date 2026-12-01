"""Datos de la base fiscal y la barrera de la cadena de registros.

1. A cada clínica que ya facture se le crea su emisor por defecto con sus datos
   (nombre, NIF, dirección) y sus dos series: `F` (ordinaria) y `R`
   (rectificativas). El contador de `F` arranca donde lo dejó `InvoiceSequence`,
   así que la numeración sigue sin saltos: la próxima factura es la siguiente de
   siempre.
2. Las facturas ya emitidas se enganchan a ese emisor y a la serie `F` como
   procedencia, pero **no se reescribe su contenido**: no llevan tipo (F1/F2), ni
   copia del emisor, ni desglose. Son anteriores a la base fiscal y se leen como
   estaban. Tampoco entran en la cadena de registros, que empieza con la primera
   factura emitida después de esta migración.
3. Trigger de PostgreSQL: un registro de facturación no admite UPDATE ni DELETE,
   igual que la auditoría y las adendas clínicas.
"""
from django.db import migrations

FORWARD_SQL = r"""
CREATE OR REPLACE FUNCTION billing_invoicerecord_append_only()
RETURNS TRIGGER AS $$
BEGIN
    RAISE EXCEPTION
        'billing: % no permitido sobre billing_invoicerecord (cadena de solo insercion)', TG_OP
        USING ERRCODE = 'raise_exception';
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS billing_invoicerecord_no_modify ON billing_invoicerecord;
CREATE TRIGGER billing_invoicerecord_no_modify
    BEFORE UPDATE OR DELETE ON billing_invoicerecord
    FOR EACH ROW EXECUTE FUNCTION billing_invoicerecord_append_only();
"""

REVERSE_SQL = r"""
DROP TRIGGER IF EXISTS billing_invoicerecord_no_modify ON billing_invoicerecord;
DROP FUNCTION IF EXISTS billing_invoicerecord_append_only();
"""


def _clean_tax_id(value):
    import re

    s = re.sub(r'[^A-Z0-9]', '', (value or '').upper())
    if re.fullmatch(r'ES[A-Z0-9]{9}', s):
        s = s[2:]
    return s


def create_default_issuers(apps, schema_editor):
    Clinic = apps.get_model('core', 'Clinic')
    PatientInvoice = apps.get_model('billing', 'PatientInvoice')
    InvoiceSequence = apps.get_model('billing', 'InvoiceSequence')
    FiscalIssuer = apps.get_model('billing', 'FiscalIssuer')
    InvoiceSeries = apps.get_model('billing', 'InvoiceSeries')
    SeriesCounter = apps.get_model('billing', 'SeriesCounter')

    clinic_ids = set(PatientInvoice.objects.values_list('clinic_id', flat=True))
    clinic_ids |= set(InvoiceSequence.objects.values_list('clinic_id', flat=True))
    for clinic in Clinic.objects.filter(pk__in=clinic_ids):
        issuer = FiscalIssuer.objects.create(
            clinic=clinic, legal_name=clinic.name, tax_id=_clean_tax_id(clinic.nif),
            address=clinic.address or '', postal_code=clinic.postal_code or '',
            city=clinic.city or '', province=clinic.province or '',
            country=clinic.country or 'ES', is_default=True,
        )
        ordinary = InvoiceSeries.objects.create(clinic=clinic, issuer=issuer, kind='ordinary', prefix='F')
        InvoiceSeries.objects.create(clinic=clinic, issuer=issuer, kind='rectifying', prefix='R')
        for seq in InvoiceSequence.objects.filter(clinic=clinic):
            SeriesCounter.objects.create(series=ordinary, year=seq.year, last_value=seq.last_value)
        # Procedencia, sin tocar el contenido: `update()` sobre un modelo auditado se
        # salta las señales a propósito aquí (es una migración de esquema, no un
        # cambio de nadie), y solo rellena dos FK que antes no existían.
        PatientInvoice.objects.filter(clinic=clinic).update(issuer=issuer)
        PatientInvoice.objects.filter(clinic=clinic).exclude(status='draft').update(series=ordinary)


class Migration(migrations.Migration):

    dependencies = [
        ('billing', '0006_base_fiscal'),
        ('core', '0001_initial'),
    ]

    operations = [
        migrations.RunPython(create_default_issuers, migrations.RunPython.noop),
        migrations.RunSQL(sql=FORWARD_SQL, reverse_sql=REVERSE_SQL),
    ]
