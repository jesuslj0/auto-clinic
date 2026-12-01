"""Base fiscal de las facturas a pacientes.

- `FiscalIssuer`: quién factura. Por defecto la clínica, con sus datos; puede haber
  más (un podólogo autónomo que factura con su NIF dentro de la clínica).
- `InvoiceSeries` + `SeriesCounter`: cada emisor tiene su serie ordinaria y su serie
  de rectificativas, con un contador por año. Prefijos únicos por clínica, así el
  número sigue siendo único en la clínica aunque haya varios emisores.
- `Product`: lo que se vende que no es un procedimiento (plantillas, cremas…), con
  su IVA. `InvoiceItem`: una línea así en un borrador.
- `Refund`: la devolución de (parte de) un cobro. Un recibo no se corrige ni se
  borra; si hay que devolver dinero, se registra la devolución.
- `InvoiceRecord`: el registro encadenado de cada emisión y anulación, con su
  huella SHA-256 (ver `billing/verifactu.py`). Solo se añade; nunca se cambia.
"""
import copy
from decimal import Decimal

from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.core.validators import MinValueValidator, RegexValidator
from django.db import models, transaction
from django.db.models import Q
from django.utils import timezone

from billing import taxes
from core.models import SoftDeleteModel, TimeStampedModel

PREFIX_VALIDATOR = RegexValidator(
    r'^[A-Z0-9]{1,6}$', 'Usa de 1 a 6 letras mayúsculas o cifras, sin guiones (p. ej. F, R, F2).',
)


class FiscalIssuer(SoftDeleteModel, TimeStampedModel):
    """Quién emite la factura: nombre fiscal, NIF y domicilio.

    Lo que se imprime sale de una **copia** guardada en la factura al emitirla
    (`PatientInvoice.issuer_snapshot`): cambiar aquí la dirección no reescribe
    facturas ya entregadas.
    """

    REQUIRED = ('legal_name', 'tax_id', 'address', 'postal_code', 'city')

    clinic = models.ForeignKey('core.Clinic', on_delete=models.CASCADE, related_name='fiscal_issuers')
    legal_name = models.CharField('Nombre o razón social', max_length=255)
    tax_id = models.CharField('NIF', max_length=20)
    address = models.CharField('Dirección', max_length=255, blank=True)
    postal_code = models.CharField('Código postal', max_length=10, blank=True)
    city = models.CharField('Población', max_length=100, blank=True)
    province = models.CharField('Provincia', max_length=100, blank=True)
    country = models.CharField('País', max_length=2, default='ES')
    # Un autónomo que factura con su NIF dentro de la clínica. Solo informativo:
    # quién puede emitir lo sigue decidiendo el rol del usuario.
    professional = models.ForeignKey(
        'appointments.Professional', on_delete=models.DO_NOTHING, db_constraint=False,
        null=True, blank=True, related_name='+', verbose_name='Profesional (si es autónomo)',
    )
    invoice_note = models.TextField(
        'Pie de factura', blank=True,
        help_text='Se imprime al pie: nº de colegiado, registro sanitario, inscripción mercantil…',
    )
    is_default = models.BooleanField('Emisor por defecto', default=False)

    class Meta(SoftDeleteModel.Meta):
        abstract = False
        ordering = ['-is_default', 'legal_name', 'pk']
        verbose_name = 'emisor fiscal'
        verbose_name_plural = 'emisores fiscales'
        constraints = [
            models.UniqueConstraint(
                fields=['clinic'], condition=Q(is_default=True, deleted_at__isnull=True),
                name='billing_issuer_one_default_per_clinic',
            ),
            models.UniqueConstraint(
                fields=['clinic', 'tax_id'], condition=Q(deleted_at__isnull=True),
                name='billing_issuer_unique_tax_id',
            ),
        ]

    def __str__(self):
        return f'{self.legal_name} ({self.tax_id})' if self.tax_id else self.legal_name

    def save(self, *args, **kwargs):
        from purchases.tax_id import clean_tax_id

        self.tax_id = clean_tax_id(self.tax_id)
        super().save(*args, **kwargs)

    def missing_fields(self) -> list[str]:
        """Etiquetas de los datos obligatorios que faltan para poder emitir."""
        return [str(self._meta.get_field(name).verbose_name) for name in self.REQUIRED if not getattr(self, name)]

    def snapshot(self) -> dict:
        return {
            'legal_name': self.legal_name, 'tax_id': self.tax_id, 'address': self.address,
            'postal_code': self.postal_code, 'city': self.city, 'province': self.province,
            'country': self.country, 'invoice_note': self.invoice_note,
        }

    def series_for(self, kind) -> 'InvoiceSeries':
        series = self.series.filter(kind=kind).first()
        if series is None:
            series = InvoiceSeries.create_default(self, kind)
        return series

    @classmethod
    def default_for(cls, clinic) -> 'FiscalIssuer':
        """El emisor por defecto de la clínica; si no hay, se crea con sus datos."""
        issuer = cls.objects.filter(clinic=clinic, is_default=True).first()
        if issuer is not None:
            return issuer
        with transaction.atomic():
            issuer = cls.objects.select_for_update().filter(clinic=clinic, is_default=True).first()
            if issuer is None:
                issuer = cls.objects.create(
                    clinic=clinic, legal_name=clinic.name, tax_id=clinic.nif or '',
                    address=clinic.address or '', postal_code=clinic.postal_code or '',
                    city=clinic.city or '', province=clinic.province or '',
                    country=clinic.country or 'ES', is_default=True,
                )
                for kind in InvoiceSeries.Kind:
                    issuer.series_for(kind)
        return issuer


class InvoiceSeries(TimeStampedModel):
    """Una serie de numeración de un emisor: `{prefijo}-{año}-{correlativo}`."""

    class Kind(models.TextChoices):
        ORDINARY = 'ordinary', 'Ordinaria (completas y simplificadas)'
        RECTIFYING = 'rectifying', 'Rectificativas'

    #: Prefijos del emisor por defecto. `F` continúa la numeración de antes.
    DEFAULT_PREFIX = {Kind.ORDINARY: 'F', Kind.RECTIFYING: 'R'}

    clinic = models.ForeignKey('core.Clinic', on_delete=models.CASCADE, related_name='+')
    issuer = models.ForeignKey(FiscalIssuer, on_delete=models.PROTECT, related_name='series')
    kind = models.CharField(max_length=12, choices=Kind.choices)
    prefix = models.CharField('Prefijo', max_length=6, validators=[PREFIX_VALIDATOR])

    class Meta:
        ordering = ['issuer', 'kind']
        verbose_name = 'serie de facturas'
        verbose_name_plural = 'series de facturas'
        constraints = [
            models.UniqueConstraint(fields=['clinic', 'prefix'], name='billing_series_unique_prefix'),
            models.UniqueConstraint(fields=['issuer', 'kind'], name='billing_series_one_per_kind'),
        ]

    def __str__(self):
        return f'{self.prefix} · {self.get_kind_display()}'

    @property
    def is_used(self) -> bool:
        return self.counters.filter(last_value__gt=0).exists()

    @classmethod
    def create_default(cls, issuer, kind) -> 'InvoiceSeries':
        """Crea la serie con el prefijo estándar o, si ya lo usa otro emisor, con un sufijo."""
        base = cls.DEFAULT_PREFIX[kind]
        taken = set(cls.objects.filter(clinic_id=issuer.clinic_id).values_list('prefix', flat=True))
        prefix, n = base, 2
        while prefix in taken:
            prefix, n = f'{base}{n}', n + 1
        return cls.objects.create(clinic_id=issuer.clinic_id, issuer=issuer, kind=kind, prefix=prefix)

    def next_number(self, clinic, now=None) -> str:
        """Siguiente número, con bloqueo de fila (dos emisiones a la vez no repiten)."""
        from billing.managers import series_year

        year = series_year(clinic, now)
        with transaction.atomic():
            counter, _ = SeriesCounter.objects.select_for_update().get_or_create(series=self, year=year)
            counter.last_value = models.F('last_value') + 1
            counter.save(update_fields=['last_value'])
            counter.refresh_from_db(fields=['last_value'])
        return f'{self.prefix}-{year}-{counter.last_value:05d}'


class SeriesCounter(models.Model):
    """Contador de una serie por año. Infraestructura: no se audita."""

    series = models.ForeignKey(InvoiceSeries, on_delete=models.CASCADE, related_name='counters')
    year = models.PositiveIntegerField()
    last_value = models.PositiveIntegerField(default=0)

    class Meta:
        unique_together = ('series', 'year')
        verbose_name = 'contador de serie'
        verbose_name_plural = 'contadores de serie'


class TaxFieldsMixin(models.Model):
    """Tipo de IVA y causa de exención, con la regla que los une."""

    vat_rate = models.DecimalField(
        'IVA %', max_digits=5, decimal_places=2, default=Decimal('0'),
        validators=[MinValueValidator(0)],
    )
    vat_exemption = models.CharField(
        'Exención', max_length=2, choices=taxes.Exemption.CHOICES, default=taxes.Exemption.ART_20, blank=True,
    )

    class Meta:
        abstract = True

    def clean(self):
        super().clean()
        error = taxes.validate_tax(self.vat_rate, self.vat_exemption)
        if error:
            raise ValidationError({'vat_exemption': error})


class Product(SoftDeleteModel, TimeStampedModel, TaxFieldsMixin):
    """Algo que se vende y no es un procedimiento. Precio final, con IVA incluido."""

    clinic = models.ForeignKey('core.Clinic', on_delete=models.CASCADE, related_name='products')
    name = models.CharField('Nombre', max_length=255)
    price = models.DecimalField(
        'Precio (IVA incluido)', max_digits=10, decimal_places=2, validators=[MinValueValidator(0)],
    )
    is_active = models.BooleanField('Activo', default=True)

    class Meta(SoftDeleteModel.Meta):
        abstract = False
        ordering = ['name', 'pk']
        verbose_name = 'producto'
        verbose_name_plural = 'productos'

    def __str__(self):
        return self.name


class InvoiceItem(TimeStampedModel, TaxFieldsMixin):
    """Una línea de un borrador que no es un procedimiento (producto o concepto libre).

    Solo existe mientras la factura es un borrador; al emitirla, su contenido se
    copia a `PatientInvoice.lines` y la factura ya no la vuelve a mirar.
    """

    invoice = models.ForeignKey('billing.PatientInvoice', on_delete=models.CASCADE, related_name='items')
    product = models.ForeignKey(
        Product, on_delete=models.DO_NOTHING, db_constraint=False, null=True, blank=True, related_name='+',
    )
    description = models.CharField('Concepto', max_length=255)
    quantity = models.DecimalField(
        'Cantidad', max_digits=8, decimal_places=2, default=Decimal('1'),
        validators=[MinValueValidator(Decimal('0.01'))],
    )
    unit_price = models.DecimalField(
        'Precio unidad (IVA incluido)', max_digits=10, decimal_places=2, validators=[MinValueValidator(0)],
    )

    class Meta:
        ordering = ['pk']
        verbose_name = 'línea de factura'
        verbose_name_plural = 'líneas de factura'

    def __str__(self):
        return self.description

    @property
    def amount(self) -> Decimal:
        return taxes.money(self.quantity * self.unit_price)

    def _require_draft(self):
        from billing.exceptions import InvoiceNotDraft

        if not self.invoice.is_draft:
            raise InvoiceNotDraft(f'La factura {self.invoice} ya no es un borrador: sus líneas no cambian.')

    def save(self, *args, **kwargs):
        self._require_draft()
        error = taxes.validate_tax(self.vat_rate, self.vat_exemption)
        if error:
            raise ValidationError({'vat_exemption': error})
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        self._require_draft()
        return super().delete(*args, **kwargs)


class RefundSequence(models.Model):
    """Contador de devoluciones por clínica y año. Infraestructura: no se audita."""

    clinic = models.ForeignKey('core.Clinic', on_delete=models.CASCADE, related_name='+')
    year = models.PositiveIntegerField()
    last_value = models.PositiveIntegerField(default=0)

    class Meta:
        unique_together = ('clinic', 'year')
        verbose_name = 'serie de devoluciones'
        verbose_name_plural = 'series de devoluciones'


class Refund(SoftDeleteModel, TimeStampedModel):
    """Devolución de (parte de) un cobro. Como un recibo: nace congelada y no se borra.

    Lo cobrado de una factura es la suma de sus cobros menos la de sus devoluciones.
    No se puede devolver más de lo que entró con ese cobro.
    """

    FROZEN_FIELDS = (
        'clinic_id', 'payment_id', 'invoice_id', 'refund_number', 'amount', 'method',
        'refunded_at', 'frozen_receipt_number', 'created_by_id', 'frozen_created_by_name',
    )

    clinic = models.ForeignKey('core.Clinic', on_delete=models.DO_NOTHING, db_constraint=False, related_name='+')
    payment = models.ForeignKey(
        'billing.Payment', on_delete=models.DO_NOTHING, db_constraint=False, related_name='refunds',
    )
    invoice = models.ForeignKey(
        'billing.PatientInvoice', on_delete=models.DO_NOTHING, db_constraint=False, related_name='refunds',
    )
    refund_number = models.CharField(max_length=20, blank=True)
    frozen_receipt_number = models.CharField(max_length=20, blank=True)
    amount = models.DecimalField(max_digits=10, decimal_places=2, validators=[MinValueValidator(Decimal('0.01'))])
    method = models.CharField(max_length=10)
    refunded_at = models.DateTimeField(default=timezone.now)
    reason = models.TextField(blank=True)
    created_by = models.ForeignKey(
        'appointments.Professional', on_delete=models.DO_NOTHING, db_constraint=False,
        null=True, blank=True, related_name='+',
    )
    frozen_created_by_name = models.CharField(max_length=255, blank=True)

    class Meta(SoftDeleteModel.Meta):
        abstract = False
        ordering = ['refunded_at', 'pk']
        verbose_name = 'devolución'
        verbose_name_plural = 'devoluciones'
        constraints = [
            models.CheckConstraint(condition=Q(amount__gt=0), name='billing_refund_amount_positive'),
            models.UniqueConstraint(
                fields=['clinic', 'refund_number'], condition=~Q(refund_number=''),
                name='billing_refund_unique_number',
            ),
        ]

    def __str__(self):
        return self.refund_number or f'Devolución #{self.pk}'

    @classmethod
    def from_db(cls, db, field_names, values):
        instance = super().from_db(db, field_names, values)
        instance._loaded = {f: copy.deepcopy(getattr(instance, f)) for f in cls.FROZEN_FIELDS if f in field_names}
        return instance

    def save(self, *args, **kwargs):
        from billing.exceptions import PaymentFrozen

        if not self._state.adding:
            changed = [f for f, v in getattr(self, '_loaded', {}).items() if getattr(self, f) != v]
            if changed:
                raise PaymentFrozen(f'La devolución {self} está congelada: {", ".join(changed)} no se puede modificar.')
        super().save(*args, **kwargs)

    def can_be_deleted(self) -> bool:
        return False

    def delete(self, using=None, keep_parents=False):
        from core.managers import ProtectedRecordError

        raise ProtectedRecordError(f'La devolución {self} no se puede borrar: gastó un número de la serie.')


def next_refund_number(clinic, now=None) -> str:
    from billing.managers import series_year

    year = series_year(clinic, now)
    with transaction.atomic():
        seq, _ = RefundSequence.objects.select_for_update().get_or_create(clinic=clinic, year=year)
        seq.last_value = models.F('last_value') + 1
        seq.save(update_fields=['last_value'])
        seq.refresh_from_db(fields=['last_value'])
    return f'D-{year}-{seq.last_value:05d}'


class InvoiceRecord(models.Model):
    """Registro de facturación encadenado: uno por cada emisión (alta) y anulación.

    Cada registro guarda la huella del anterior del mismo emisor y la suya propia,
    calculada como pide la AEAT para Verifactu (`billing/verifactu.py`). Cambiar o
    borrar uno rompería la cadena: un trigger de PostgreSQL lo impide además de
    `save()`/`delete()` (`billing/migrations`). Hoy no se envía a la AEAT; el día que
    haga falta, estos registros son lo que se envía.
    """

    class Type(models.TextChoices):
        ISSUE = 'alta', 'Alta'
        CANCEL = 'anulacion', 'Anulación'

    clinic = models.ForeignKey('core.Clinic', on_delete=models.DO_NOTHING, db_constraint=False, related_name='+')
    issuer = models.ForeignKey(FiscalIssuer, on_delete=models.PROTECT, related_name='records')
    invoice = models.ForeignKey('billing.PatientInvoice', on_delete=models.PROTECT, related_name='records')
    record_type = models.CharField(max_length=10, choices=Type.choices)
    sequence = models.PositiveIntegerField()
    issuer_tax_id = models.CharField(max_length=20)
    invoice_number = models.CharField(max_length=30)
    issue_date = models.DateField()
    invoice_type = models.CharField(max_length=2, blank=True)
    vat_total = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0'))
    total = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0'))
    previous_hash = models.CharField(max_length=64, blank=True)
    hash = models.CharField(max_length=64)
    #: El instante tal y como entra en la huella (ISO 8601 con huso), para poder
    #: recalcularla sin depender de cómo se serializa un `DateTimeField`.
    generated_at = models.CharField(max_length=32)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['issuer', 'sequence']
        verbose_name = 'registro de facturación'
        verbose_name_plural = 'registros de facturación'
        constraints = [
            models.UniqueConstraint(fields=['issuer', 'sequence'], name='billing_record_unique_sequence'),
        ]

    def __str__(self):
        return f'{self.get_record_type_display()} {self.invoice_number}'

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError('Un registro de facturación no se modifica.')
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError('Un registro de facturación no se borra.')

    def recompute_hash(self) -> str:
        from billing import verifactu

        return verifactu.record_hash(self)


def issuer_of(invoice):
    """El emisor de una factura, o None si no hay (borrador antiguo)."""
    if invoice.issuer_id is None:
        return None
    try:
        return invoice.issuer
    except ObjectDoesNotExist:
        return None


__all__ = [
    'FiscalIssuer', 'InvoiceItem', 'InvoiceShareLink', 'InvoiceRecord', 'InvoiceSeries', 'Product', 'Refund',
    'RefundSequence', 'SeriesCounter', 'issuer_of', 'next_refund_number',
]


class InvoiceShareLink(TimeStampedModel):
    """Enlace personal para que el paciente descargue su factura sin entrar en el panel.

    Mismas reglas que el enlace de la ficha (`clinical/intake.py`): el token **no se
    guarda** (solo su SHA-256, el claro se enseña una vez), caduca, se puede anular, y
    la página pública no enseña nada clínico. La factura sí lleva qué servicios se
    hicieron: por eso caduca y cada descarga deja `AccessLog`.
    """

    class Channel(models.TextChoices):
        WHATSAPP = 'whatsapp', 'WhatsApp'
        COPIED = 'copied', 'Copiado'

    clinic = models.ForeignKey('core.Clinic', on_delete=models.CASCADE, related_name='+')
    invoice = models.ForeignKey('billing.PatientInvoice', on_delete=models.CASCADE, related_name='share_links')
    token_hash = models.CharField(max_length=64, unique=True)
    created_by = models.ForeignKey(
        'core.User', on_delete=models.DO_NOTHING, db_constraint=False, null=True, blank=True, related_name='+',
    )
    expires_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True, blank=True)
    channel = models.CharField(max_length=10, choices=Channel.choices, default=Channel.COPIED)
    sent_at = models.DateTimeField(null=True, blank=True)
    downloads = models.PositiveIntegerField(default=0)
    last_downloaded_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'enlace de factura'
        verbose_name_plural = 'enlaces de factura'

    def __str__(self):
        return f'Enlace de {self.invoice}'

    def is_usable(self, now=None) -> bool:
        now = now or timezone.now()
        return self.revoked_at is None and self.expires_at > now

    def revoke(self):
        if self.revoked_at is None:
            self.revoked_at = timezone.now()
            self.save(update_fields=['revoked_at', 'updated_at'])
