from django.apps import AppConfig


class BillingConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'billing'
    verbose_name = 'Facturación'

    def ready(self):
        from audit import registry

        from billing.models import (
            FiscalIssuer,
            InvoiceItem,
            InvoiceRecord,
            InvoiceSeries,
            InvoiceShareLink,
            PatientInvoice,
            Payment,
            Product,
            Refund,
        )

        # La factura cuelga de procedimientos clínicos y es justo el documento
        # que se discute años después: qué se cobró, cuándo y por cuánto. Se
        # audita entera —el nombre del servicio sale del catálogo y el importe
        # está congelado, no son texto libre—, salvo el motivo de anulación, que
        # sí lo es y puede contener detalle del paciente.
        #
        # `InvoiceSequence` NO se audita: es el contador, no el documento.
        registry.register(
            PatientInvoice,
            sensitive=['void_reason', 'rectification_reason'],
            patient_resolver=lambda invoice: invoice.patient,
        )

        # El cobro, igual: nada de lo que guarda es texto libre ni dato clínico
        # —importe, método, fecha y número de recibo—, así que se registra
        # entero. Que un pago no se pueda borrar ni corregir hace del ChangeLog
        # la única forma de saber cuándo se registró y por quién.
        #
        # `ReceiptSequence` NO se audita: es el contador, no el documento.
        registry.register(
            Payment,
            patient_resolver=lambda payment: payment.invoice.patient,
        )

        # Base fiscal. El emisor y sus series son configuración de la clínica; los
        # productos, su catálogo. Una línea libre de un borrador puede llevar texto
        # que identifique al paciente: su concepto va como sensible. La devolución,
        # como el cobro, entera. El registro encadenado ya es inmutable (trigger),
        # pero su alta queda también en el ChangeLog con quién la provocó.
        registry.register(FiscalIssuer)
        registry.register(InvoiceSeries)
        registry.register(Product)
        registry.register(
            InvoiceItem, sensitive=['description'],
            patient_resolver=lambda item: item.invoice.patient,
        )
        registry.register(
            Refund, sensitive=['reason'],
            patient_resolver=lambda refund: refund.invoice.patient,
        )
        registry.register(
            InvoiceRecord, patient_resolver=lambda record: record.invoice.patient,
        )
        # El enlace de la factura para el paciente: quién lo creó, si se envió y cuándo se
        # anuló. El hash del token, aunque no sirva para abrirlo, no se copia al log.
        registry.register(
            InvoiceShareLink, sensitive=['token_hash'], exclude=['downloads', 'last_downloaded_at'],
            patient_resolver=lambda link: link.invoice.patient,
        )
