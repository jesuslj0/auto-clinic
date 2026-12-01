"""Managers y utilidades de facturación.

- `next_invoice_number()` / `next_receipt_number()`: correlativos por clínica y
  año, con bloqueo de fila. Es el mismo patrón que
  `clinical.managers.next_history_number`, y por el mismo motivo: dos emisiones
  simultáneas no pueden obtener el mismo número. Son **dos series
  independientes**, cada una con su contador: una factura y un recibo son dos
  documentos distintos, y compartir tabla haría además que emitir una factura
  bloqueara el registro de un cobro.
- `PatientInvoiceQuerySet`: los tres estados de una factura, resueltos en un
  sitio en vez de repartidos por las vistas, y el estado de cobro anotado en una
  sola consulta (`with_collection()`).
- `PaymentQuerySet`: los cobros vivos de una factura.
- `unbilled_procedures()`: lo que le queda por cobrar a un paciente. Es la
  consulta con la que se construye una factura, así que vive aquí.
"""
from decimal import Decimal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.db import models, transaction
from django.db.models import (
    Case,
    DecimalField,
    Exists,
    F,
    OuterRef,
    Subquery,
    Sum,
    Value,
    When,
)
from django.db.models.functions import Coalesce
from django.utils import timezone

from core.managers import SoftDeleteQuerySet

#: Tipo de salida del dinero anotado. Explícito porque `Coalesce` mezcla una
#: subconsulta con un `Value` y sin esto Django no sabe con qué tipo quedarse.
#: Mismo criterio —y mismo tamaño— que el `_MONEY` de `billing.filters`.
_MONEY = DecimalField(max_digits=12, decimal_places=2)


class PatientInvoiceQuerySet(SoftDeleteQuerySet):
    """Consultas de facturas de paciente."""

    def drafts(self):
        return self.filter(status=self.model.Status.DRAFT)

    def issued(self):
        return self.filter(status=self.model.Status.ISSUED)

    def voided(self):
        return self.filter(status=self.model.Status.VOID)

    def for_patient(self, patient):
        return self.filter(patient=patient)

    def with_collection(self):
        """Anota `amount_collected` y deriva `payment_state`, en una sola consulta.

        El estado de cobro **no se almacena**: es una función de los pagos, y un
        campo lo obligaría a mantenerse sincronizado a mano en cada alta, cada
        anulación y cada reembolso futuro. Un campo desincronizado con el dinero
        real es peor que no tener campo.

        `amount_collected` es una **subconsulta escalar**, no un `Sum` con JOIN, y
        eso no es una optimización: es lo que hace posible todo lo demás.

        - Un `Sum('payments__amount')` traía un JOIN a una tabla hija, y
          combinarlo con el `Count('procedures')` del listado multiplicaba las
          filas e inflaba las dos sumas a la vez. Sin JOIN no hay nada que
          multiplicar, y las dos anotaciones conviven.
        - `payment_state` queda como un `Case` sobre una expresión ESCALAR, así
          que se puede filtrar por él en el `WHERE` (`filter(payment_state=...)`)
          y agregar por encima (`Sum(F('total') - F('amount_collected'))`) sin
          `HAVING` ni `GROUP BY` postizos. Es lo que sostiene el filtro por estado
          de cobro del listado y el KPI «Pendiente de cobro».
        - El borrado lógico de los pagos ya NO se filtra a mano: la subconsulta
          parte de `Payment.objects`, que es un manager y lo excluye. Antes hacía
          falta un `filter=Q(payments__deleted_at__isnull=True)` DENTRO del `Sum`,
          porque una agregación sobre la relación inversa no pasa por el manager
          del otro lado.

        Se paga una subconsulta correlada por fila. Con el índice de `invoice_id`
        es un index-scan por factura, y es el precio de poder filtrar y agregar
        por el estado de cobro en la base de datos en vez de en Python.

        Es idempotente a propósito: lo llaman el listado, `invoice_kpis()` y el
        filtro de cobro, y los tres pueden coincidir sobre el mismo queryset.
        """
        from billing.models import Payment, Refund

        if 'amount_collected' in self.query.annotations:
            return self

        model = self.model
        collected = (
            Payment.objects
            .filter(invoice=OuterRef('pk'))
            .values('invoice')
            .annotate(collected=Sum('amount'))
            .values('collected')
        )
        # Lo devuelto resta: cobrado = cobros − devoluciones (mismo patrón, sin JOIN).
        refunded = (
            Refund.objects
            .filter(invoice=OuterRef('pk'))
            .values('invoice')
            .annotate(refunded=Sum('amount'))
            .values('refunded')
        )
        rectified = model.objects.filter(rectifies=OuterRef('pk'), status=model.Status.ISSUED)
        return self.annotate(
            amount_collected=Coalesce(
                Subquery(collected, output_field=_MONEY),
                Value(Decimal('0.00')),
                output_field=_MONEY,
            ) - Coalesce(
                Subquery(refunded, output_field=_MONEY),
                Value(Decimal('0.00')),
                output_field=_MONEY,
            ),
            is_rectified_flag=Exists(rectified),
        ).annotate(
            payment_state=Case(
                # Una rectificativa no se cobra y una rectificada ya no se debe.
                When(invoice_type__in=['R4', 'R5'], then=Value(model.PaymentState.PAID)),
                When(is_rectified_flag=True, then=Value(model.PaymentState.PAID)),
                When(
                    amount_collected__lte=Decimal('0.00'),
                    then=Value(model.PaymentState.UNPAID),
                ),
                When(
                    amount_collected__lt=F('total'),
                    then=Value(model.PaymentState.PARTIAL),
                ),
                default=Value(model.PaymentState.PAID),
                output_field=models.CharField(),
            ),
        )


class PaymentQuerySet(SoftDeleteQuerySet):
    """Consultas de cobros."""

    def for_invoice(self, invoice):
        return self.filter(invoice=invoice)

    def chronological(self):
        """Del cobro más antiguo al más reciente.

        El `ordering` del modelo es el contrario (lo reciente primero, que es
        como se lee una ficha); una secuencia de cobros parciales se lee al
        derecho y se pide explícitamente, como la evolución de una lesión.
        """
        return self.order_by('paid_at', 'id')


class PaymentManager(models.Manager.from_queryset(PaymentQuerySet)):
    """Manager por defecto de los cobros: oculta los borrados lógicamente."""

    def get_queryset(self):
        return super().get_queryset().filter(deleted_at__isnull=True)


class PatientInvoiceManager(models.Manager.from_queryset(PatientInvoiceQuerySet)):
    """Manager por defecto de las facturas: oculta las borradas lógicamente."""

    def get_queryset(self):
        return super().get_queryset().filter(deleted_at__isnull=True)


def unbilled_procedures(patient):
    """Procedimientos de `patient` que aún no cuelgan de ninguna factura.

    En orden cronológico, que es como se leen las líneas de una factura. Los
    procedimientos borrados lógicamente quedan fuera: no se cobra lo que se dio
    de baja.
    """
    from clinical.models import PerformedProcedure

    return PerformedProcedure.objects.filter(
        visit__episode__history__patient=patient, invoice__isnull=True,
    ).order_by('performed_at', 'id')


def clinic_zone(clinic):
    """Zona horaria de la clínica; la del proyecto si la suya no es válida.

    El calendario de una clínica es el suyo, no el UTC en que se guardan los
    instantes. Una zona mal escrita no puede impedir facturar, así que cae a la
    del proyecto en vez de reventar.
    """
    try:
        return ZoneInfo(clinic.timezone)
    except (ZoneInfoNotFoundError, ValueError, KeyError):
        return timezone.get_current_timezone()


def series_year(clinic, now=None) -> int:
    """Año de la serie en la que cae `now`, contado en el calendario de la clínica.

    Con `timezone.now().year` (UTC) una factura emitida el 1 de enero a las 00:30
    en Madrid tomaba número del año anterior, a pesar de llevar fecha de enero.
    """
    return (now or timezone.now()).astimezone(clinic_zone(clinic)).year


def next_invoice_number(clinic, now=None) -> str:
    """Siguiente número de factura para `clinic`: ``F-{año}-{correlativo}``.

    El correlativo se reinicia por año y es único dentro de la clínica —cada
    clínica lleva su propia serie, que es justo lo que exige una numeración
    correlativa sin saltos—. Se apoya en un contador con bloqueo de fila
    (`select_for_update`) para que dos emisiones concurrentes no obtengan el
    mismo número; el `unique_together=(clinic, number)` de la factura es la red
    de seguridad.

    El año es el del calendario de la clínica (`series_year`). `now` permite a
    quien emite fijar el instante una sola vez: así número y `issued_at` no
    pueden caer a ambos lados de un cambio de año.
    """
    from billing.models import InvoiceSequence

    year = series_year(clinic, now)
    with transaction.atomic():
        sequence, _ = (
            InvoiceSequence.objects.select_for_update()
            .get_or_create(clinic=clinic, year=year)
        )
        sequence.last_value = models.F('last_value') + 1
        sequence.save(update_fields=['last_value'])
        sequence.refresh_from_db(fields=['last_value'])
    return f'F-{year}-{sequence.last_value:05d}'


def next_receipt_number(clinic, now=None) -> str:
    """Siguiente número de recibo para `clinic`: ``R-{año}-{correlativo}``.

    Serie propia, separada de la de facturas: un recibo prueba que entró el
    dinero y una factura prueba qué se debía, y numerarlos juntos haría ilegibles
    los dos. Por lo demás, mismo mecanismo que `next_invoice_number` —contador
    con bloqueo de fila y `unique_together=(clinic, receipt_number)` como red de
    seguridad—, y por el mismo motivo: dos cobros simultáneos no pueden llevarse
    el mismo número. El año es el de CUANDO SE REGISTRA el recibo, no el de
    `paid_at`: la serie es correlativa en el orden en que se emiten.
    """
    from billing.models import ReceiptSequence

    year = series_year(clinic, now)
    with transaction.atomic():
        sequence, _ = (
            ReceiptSequence.objects.select_for_update()
            .get_or_create(clinic=clinic, year=year)
        )
        sequence.last_value = models.F('last_value') + 1
        sequence.save(update_fields=['last_value'])
        sequence.refresh_from_db(fields=['last_value'])
    return f'R-{year}-{sequence.last_value:05d}'
