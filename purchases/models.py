"""Compras: proveedores y los documentos que mandan (facturas, abonos, tickets, albaranes).

Un documento de compra entra como archivo (PDF o foto), lo lee Claude
(`purchases/extraction`) y queda **pendiente de revisar**. Nada cuenta como gasto
hasta que una persona lo confirma: el OCR propone, la clínica decide.

Ciclo de vida (`PurchaseDocument.Status`):

    uploaded ─► processing ─► review ─► confirmed
                     │                     │
                     └─► failed ─► review  └─► review (reabrir)

`failed` no es un callejón: se puede volver a leer o rellenar a mano. Un documento
confirmado no se edita; se reabre (queda en `ChangeLog` quién y cuándo).

No es capa clínica, pero un albarán de ortopedia puede llevar el nombre del paciente
para el que se hizo el producto: las líneas y las observaciones van como `sensitive`
en la auditoría, el archivo vive en el bucket privado y solo se sirve con URL firmada.

Pedidos (fase C2): la clínica pide (`PurchaseOrder`), el proveedor entrega con un
albarán (`PurchaseDocument` de tipo albarán, `order` apunta al pedido) y luego
factura uno o varios albaranes (`invoice` del albarán apunta a la factura). Los
enlaces los propone el OCR (números de pedido y de albarán citados en el documento)
y los confirma la persona en la revisión.
"""
from django.conf import settings
from django.db import models
from django.db.models import Q

from clinical.files import clinical_media_storage
from core.models import SoftDeleteModel, TimeStampedModel
from purchases.files import purchase_document_upload_to
from purchases.tax_id import clean_tax_id


class Supplier(SoftDeleteModel, TimeStampedModel):
    """Proveedor de la clínica. Se identifica por su NIF/CIF dentro de la clínica."""

    clinic = models.ForeignKey('core.Clinic', on_delete=models.CASCADE, related_name='suppliers')
    name = models.CharField('Nombre o razón social', max_length=255)
    tax_id = models.CharField(
        'NIF/CIF', max_length=20, blank=True,
        help_text='Forma canónica, sin espacios ni prefijo ES.',
    )
    email = models.EmailField('Email', blank=True)
    phone = models.CharField('Teléfono', max_length=30, blank=True)
    address = models.CharField('Dirección', max_length=255, blank=True)
    iban = models.CharField('IBAN', max_length=34, blank=True)
    notes = models.TextField('Notas', blank=True)

    class Meta(SoftDeleteModel.Meta):
        abstract = False
        ordering = ['name', 'pk']
        verbose_name = 'proveedor'
        verbose_name_plural = 'proveedores'
        constraints = [
            # Un NIF, un proveedor vivo por clínica. Vacío no cuenta (proveedores de
            # ticket sin NIF) y los dados de baja tampoco: se puede volver a dar de alta.
            models.UniqueConstraint(
                fields=['clinic', 'tax_id'],
                condition=Q(deleted_at__isnull=True) & ~Q(tax_id=''),
                name='purchases_supplier_unique_tax_id',
            ),
        ]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        self.tax_id = clean_tax_id(self.tax_id)
        self.iban = (self.iban or '').replace(' ', '').upper()
        super().save(*args, **kwargs)


class PurchaseDocument(SoftDeleteModel, TimeStampedModel):
    class Kind(models.TextChoices):
        INVOICE = 'invoice', 'Factura'
        CREDIT_NOTE = 'credit_note', 'Abono / rectificativa'
        RECEIPT = 'receipt', 'Ticket'
        DELIVERY_NOTE = 'delivery_note', 'Albarán'
        QUOTE = 'quote', 'Presupuesto'
        OTHER = 'other', 'Otro'

    class Status(models.TextChoices):
        UPLOADED = 'uploaded', 'En cola'
        PROCESSING = 'processing', 'Leyendo'
        REVIEW = 'review', 'Por revisar'
        FAILED = 'failed', 'No se pudo leer'
        CONFIRMED = 'confirmed', 'Confirmado'

    #: Estados en los que el documento todavía se está leyendo.
    PENDING_STATUSES = (Status.UPLOADED, Status.PROCESSING)
    #: Tipos que son gasto (los que suman en los totales).
    EXPENSE_KINDS = (Kind.INVOICE, Kind.CREDIT_NOTE, Kind.RECEIPT)

    clinic = models.ForeignKey('core.Clinic', on_delete=models.CASCADE, related_name='purchase_documents')
    # PROTECT: un proveedor no se borra físicamente (borrado lógico), y si alguien lo
    # intentara no debe arrastrar ni vaciar documentos contables.
    supplier = models.ForeignKey(
        Supplier, on_delete=models.PROTECT, null=True, blank=True, related_name='documents',
    )
    kind = models.CharField('Tipo', max_length=20, choices=Kind.choices, default=Kind.INVOICE, db_index=True)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.UPLOADED, db_index=True)

    # -- El archivo -----------------------------------------------------------
    # Solo la clave del objeto en el bucket privado, nunca una URL.
    file = models.FileField(
        storage=clinical_media_storage, upload_to=purchase_document_upload_to, max_length=255,
    )
    mime_type = models.CharField(max_length=50)
    size_bytes = models.PositiveIntegerField(default=0)
    page_count = models.PositiveSmallIntegerField(null=True, blank=True)
    # SHA-256 del archivo guardado: detecta la misma factura subida dos veces.
    checksum = models.CharField(max_length=64, db_index=True)

    # -- Lo que dice el documento (lo propone el OCR, lo confirma una persona) --
    supplier_name = models.CharField('Proveedor (según el documento)', max_length=255, blank=True)
    supplier_tax_id = models.CharField('NIF/CIF del proveedor', max_length=20, blank=True)
    # A nombre de quién va (según el documento). Solo para comprobar que es la clínica;
    # no se edita en la revisión.
    recipient_tax_id = models.CharField('NIF/CIF del destinatario', max_length=20, blank=True)
    document_number = models.CharField('Número', max_length=60, blank=True)
    issue_date = models.DateField('Fecha', null=True, blank=True)
    due_date = models.DateField('Vencimiento', null=True, blank=True)
    currency = models.CharField(max_length=3, default='EUR')
    base_amount = models.DecimalField('Base imponible', max_digits=12, decimal_places=2, null=True, blank=True)
    vat_amount = models.DecimalField('IVA', max_digits=12, decimal_places=2, null=True, blank=True)
    surcharge_amount = models.DecimalField(
        'Recargo de equivalencia', max_digits=12, decimal_places=2, null=True, blank=True,
    )
    withholding_amount = models.DecimalField(
        'Retención (IRPF)', max_digits=12, decimal_places=2, null=True, blank=True,
    )
    total_amount = models.DecimalField('Total', max_digits=12, decimal_places=2, null=True, blank=True)
    # [{kind, rate, base, amount}] como texto decimal; y las líneas de detalle.
    tax_lines = models.JSONField(default=list, blank=True)
    lines = models.JSONField(default=list, blank=True)
    iban = models.CharField('IBAN', max_length=34, blank=True)
    notes = models.TextField('Notas', blank=True)

    # -- Pago ---------------------------------------------------------------
    paid_on = models.DateField('Pagado el', null=True, blank=True)

    # -- Pedido, albarán, factura (C2) ----------------------------------------
    # PROTECT en los dos: pedidos y documentos solo se borran lógicamente, y si
    # alguien lo intentara de verdad no debe vaciar enlaces contables en silencio.
    order = models.ForeignKey(
        'purchases.PurchaseOrder', on_delete=models.PROTECT, null=True, blank=True,
        related_name='documents', verbose_name='Pedido',
    )
    # Solo en albaranes: la factura que los cubre.
    invoice = models.ForeignKey(
        'self', on_delete=models.PROTECT, null=True, blank=True,
        related_name='delivery_notes', verbose_name='Factura',
    )
    # Lo que el documento cita, tal y como lo leyó el OCR. Solo sirve para proponer
    # enlaces en la revisión; lo que vale son `order` e `invoice`.
    order_reference = models.CharField('Pedido citado', max_length=60, blank=True)
    referenced_delivery_notes = models.JSONField(default=list, blank=True)

    # -- La lectura automática -----------------------------------------------
    confidence = models.JSONField(default=dict, blank=True)
    confidence_global = models.FloatField(null=True, blank=True)
    issues = models.JSONField(
        default=list, blank=True,
        help_text='Incidencias de la validación: [{code, severity, message, field}].',
    )
    extraction_notes = models.TextField(blank=True)
    used_fallback = models.BooleanField(default=False)
    extracted_at = models.DateTimeField(null=True, blank=True)
    # Texto corto y genérico: nunca contenido del documento.
    error_code = models.CharField(max_length=40, blank=True)
    error_message = models.CharField(max_length=255, blank=True)

    # -- Quién ----------------------------------------------------------------
    # DO_NOTHING + db_constraint=False (como en `billing`): borrar un usuario no debe
    # emitir un UPDATE masivo sin auditar sobre esta tabla.
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.DO_NOTHING, db_constraint=False,
        null=True, blank=True, related_name='+',
    )
    confirmed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.DO_NOTHING, db_constraint=False,
        null=True, blank=True, related_name='+',
    )
    confirmed_at = models.DateTimeField(null=True, blank=True)

    class Meta(SoftDeleteModel.Meta):
        abstract = False
        ordering = ['-created_at', '-pk']
        verbose_name = 'documento de compra'
        verbose_name_plural = 'documentos de compra'
        indexes = [
            models.Index(fields=['clinic', 'status'], name='idx_purchase_clinic_status'),
            models.Index(fields=['clinic', 'issue_date'], name='idx_purchase_clinic_date'),
        ]

    def __str__(self):
        label = self.get_kind_display()
        if self.document_number:
            return f'{label} {self.document_number}'
        return f'{label} #{self.pk}'

    @property
    def is_pending(self) -> bool:
        return self.status in self.PENDING_STATUSES

    @property
    def is_confirmed(self) -> bool:
        return self.status == self.Status.CONFIRMED

    @property
    def is_editable(self) -> bool:
        return self.status in (self.Status.REVIEW, self.Status.FAILED)

    @property
    def is_pdf(self) -> bool:
        return self.mime_type == 'application/pdf'

    @property
    def display_supplier(self) -> str:
        if self.supplier_id:
            return self.supplier.name
        return self.supplier_name

    @property
    def has_errors(self) -> bool:
        return any(i.get('severity') == 'error' for i in self.issues or [])

    @property
    def payment_state(self) -> str:
        """`paid` | `overdue` | `due` | `''` (no aplica: albarán, presupuesto…)."""
        from django.utils import timezone

        if self.kind not in self.EXPENSE_KINDS or not self.is_confirmed:
            return ''
        if self.paid_on:
            return 'paid'
        if self.due_date and self.due_date < timezone.localdate():
            return 'overdue'
        return 'due'

    @property
    def is_delivery_note(self) -> bool:
        return self.kind == self.Kind.DELIVERY_NOTE

    @property
    def is_invoice_like(self) -> bool:
        return self.kind in (self.Kind.INVOICE, self.Kind.CREDIT_NOTE)

    @property
    def links_to_order(self) -> bool:
        """Albaranes y facturas pueden venir de un pedido; tickets y presupuestos no."""
        return self.is_delivery_note or self.is_invoice_like

    def can_be_deleted(self) -> bool:
        # Un documento confirmado es un gasto anotado: primero se reabre.
        return not self.is_confirmed

    def delete(self, using=None, keep_parents=False):
        """Borrado lógico que suelta los enlaces: una factura borrada no puede seguir
        «cubriendo» albaranes, y un albarán borrado no cuenta como entrega del pedido.
        Uno a uno con `save()`, nunca `update()`: el cambio queda auditado."""
        if not self.can_be_deleted():
            from core.managers import ProtectedRecordError

            raise ProtectedRecordError(f'{self} está confirmado: primero hay que reabrirlo.')
        for note in self.delivery_notes.all():
            note.invoice = None
            note.save(update_fields=['invoice', 'updated_at'])
        if self.invoice_id or self.order_id:
            self.invoice = None
            self.order = None
            self.save(update_fields=['invoice', 'order', 'updated_at'])
        super().delete(using=using, keep_parents=keep_parents)


class ExtractionRun(TimeStampedModel):
    """Un intento de lectura automática: qué modelo, cuánto tardó y cuánto costó.

    Infraestructura: no guarda el contenido del documento ni la respuesta del
    modelo (lo que se leyó ya está en el documento), solo metadatos. No se audita.
    Sirve para vigilar el gasto por clínica y la tasa de respaldo a Sonnet.
    """

    class Status(models.TextChoices):
        RUNNING = 'running', 'En curso'
        SUCCEEDED = 'succeeded', 'Correcto'
        FAILED = 'failed', 'Fallido'

    clinic = models.ForeignKey('core.Clinic', on_delete=models.CASCADE, related_name='+')
    document = models.ForeignKey(PurchaseDocument, on_delete=models.CASCADE, related_name='extraction_runs')
    status = models.CharField(max_length=10, choices=Status.choices)
    model = models.CharField(max_length=60)
    is_fallback = models.BooleanField(default=False)
    attempt = models.PositiveSmallIntegerField(default=1)
    prompt_version = models.CharField(max_length=20, blank=True)
    request_id = models.CharField(max_length=100, blank=True)
    confidence = models.FloatField(null=True, blank=True)
    input_tokens = models.PositiveIntegerField(default=0)
    output_tokens = models.PositiveIntegerField(default=0)
    cache_read_tokens = models.PositiveIntegerField(default=0)
    cache_creation_tokens = models.PositiveIntegerField(default=0)
    cost_usd = models.DecimalField(max_digits=10, decimal_places=6, null=True, blank=True)
    error_code = models.CharField(max_length=40, blank=True)
    error_message = models.CharField(max_length=500, blank=True)
    started_at = models.DateTimeField()
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-started_at', '-pk']
        verbose_name = 'lectura automática'
        verbose_name_plural = 'lecturas automáticas'
        indexes = [models.Index(fields=['clinic', 'started_at'], name='idx_extraction_clinic_started')]

    def __str__(self):
        return f'{self.model} · {self.get_status_display()}'


class PurchaseOrderSequence(models.Model):
    """Contador de pedidos por clínica y año. Infraestructura: no se audita.

    Un pedido no es un documento fiscal: un hueco en la serie (un borrador que se
    descarta) no importa. El contador solo evita números repetidos.
    """

    clinic = models.ForeignKey('core.Clinic', on_delete=models.CASCADE, related_name='+')
    year = models.PositiveIntegerField()
    last_value = models.PositiveIntegerField(default=0)

    class Meta:
        unique_together = ('clinic', 'year')
        verbose_name = 'serie de pedidos'
        verbose_name_plural = 'series de pedidos'


class PurchaseOrder(SoftDeleteModel, TimeStampedModel):
    """Lo que la clínica pide a un proveedor.

    Ciclo: `draft` (se compone, se edita) → `sent` (se ha mandado; ya no se edita)
    → `partial` (llegó algo) → `received` (llegó todo). `cancelled` desde borrador o
    enviado. `partial`/`received` se calculan solos a partir de lo recibido por
    líneas (`ReceivedLine`, de albaranes confirmados); una persona puede darlo por
    recibido aunque falte algo (`received_manually`).
    """

    class Status(models.TextChoices):
        DRAFT = 'draft', 'Borrador'
        SENT = 'sent', 'Enviado'
        PARTIAL = 'partial', 'Recibido en parte'
        RECEIVED = 'received', 'Recibido'
        CANCELLED = 'cancelled', 'Cancelado'

    #: Pedidos a los que todavía puede llegar un albarán.
    OPEN_STATUSES = (Status.SENT, Status.PARTIAL)

    clinic = models.ForeignKey('core.Clinic', on_delete=models.CASCADE, related_name='purchase_orders')
    supplier = models.ForeignKey(Supplier, on_delete=models.PROTECT, related_name='orders', verbose_name='Proveedor')
    number = models.CharField('Número', max_length=20)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.DRAFT, db_index=True)
    order_date = models.DateField('Fecha del pedido')
    expected_date = models.DateField('Entrega prevista', null=True, blank=True)
    notes = models.TextField('Notas para el proveedor', blank=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    received_at = models.DateTimeField(null=True, blank=True)
    # «Recibido completo» pulsado a mano: se respeta aunque las líneas digan que falta algo
    # (el proveedor no va a mandar el resto, por ejemplo).
    received_manually = models.BooleanField(default=False)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.DO_NOTHING, db_constraint=False,
        null=True, blank=True, related_name='+',
    )

    class Meta(SoftDeleteModel.Meta):
        abstract = False
        ordering = ['-order_date', '-pk']
        verbose_name = 'pedido'
        verbose_name_plural = 'pedidos'
        constraints = [
            models.UniqueConstraint(fields=['clinic', 'number'], name='purchases_order_unique_number'),
        ]

    def __str__(self):
        return f'Pedido {self.number}'

    @property
    def is_editable(self) -> bool:
        return self.status == self.Status.DRAFT

    @property
    def is_open(self) -> bool:
        return self.status in self.OPEN_STATUSES

    @property
    def estimated_total(self):
        """Suma de cantidad × precio de las líneas con precio. Orientativo: el que vale
        es el de la factura."""
        from decimal import Decimal

        total = Decimal('0.00')
        for line in self.lines.all():
            if line.unit_price is not None:
                total += line.quantity * line.unit_price
        return total.quantize(Decimal('0.01'))

    def can_be_deleted(self) -> bool:
        # Un pedido enviado ya existe para el proveedor: se cancela, no se borra.
        return self.status == self.Status.DRAFT


class PurchaseOrderLine(TimeStampedModel):
    """Una línea del pedido. Se edita mientras el pedido es borrador."""

    order = models.ForeignKey(PurchaseOrder, on_delete=models.CASCADE, related_name='lines')
    position = models.PositiveSmallIntegerField(default=1)
    description = models.CharField('Producto', max_length=255)
    reference = models.CharField('Referencia', max_length=60, blank=True)
    quantity = models.DecimalField('Cantidad', max_digits=10, decimal_places=2)
    unit_price = models.DecimalField('Precio unidad', max_digits=10, decimal_places=2, null=True, blank=True)

    class Meta:
        ordering = ['position', 'pk']
        verbose_name = 'línea de pedido'
        verbose_name_plural = 'líneas de pedido'
        constraints = [
            models.CheckConstraint(condition=Q(quantity__gt=0), name='purchases_order_line_quantity_positive'),
        ]

    def __str__(self):
        return self.description

    @property
    def received_quantity(self):
        """Lo recibido con albaranes confirmados y vivos. Anotado por
        `PurchaseOrderLine.objects.with_received()` en listados; si no, se calcula."""
        if 'received_total' in self.__dict__:
            return self.__dict__['received_total'] or 0
        from decimal import Decimal

        total = self.received_lines.filter(
            document__status=PurchaseDocument.Status.CONFIRMED, document__deleted_at__isnull=True,
        ).aggregate(total=models.Sum('quantity'))['total']
        return total or Decimal('0')

    @property
    def pending_quantity(self):
        from decimal import Decimal

        return max(self.quantity - self.received_quantity, Decimal('0'))

    @property
    def over_received(self):
        return self.received_quantity > self.quantity

    @property
    def amount(self):
        from decimal import Decimal

        if self.unit_price is None:
            return None
        return (self.quantity * self.unit_price).quantize(Decimal('0.01'))


class ReceivedLine(TimeStampedModel):
    """Cuánto de una línea del pedido llegó con un albarán.

    Solo cuentan los albaranes **confirmados** (`PurchaseOrderLine.received_quantity`):
    mientras se revisa, lo anotado es una propuesta. Se rehace entera cada vez que se
    guarda la revisión del albarán, fila a fila con `save()`/`delete()` (auditado).
    """

    document = models.ForeignKey(PurchaseDocument, on_delete=models.CASCADE, related_name='received_lines')
    order_line = models.ForeignKey(PurchaseOrderLine, on_delete=models.PROTECT, related_name='received_lines')
    quantity = models.DecimalField('Cantidad recibida', max_digits=10, decimal_places=2)

    class Meta:
        ordering = ['order_line__position', 'pk']
        verbose_name = 'línea recibida'
        verbose_name_plural = 'líneas recibidas'
        constraints = [
            models.UniqueConstraint(fields=['document', 'order_line'], name='purchases_received_line_unique'),
            models.CheckConstraint(condition=Q(quantity__gt=0), name='purchases_received_line_quantity_positive'),
        ]

    def __str__(self):
        return f'{self.quantity} × {self.order_line}'
