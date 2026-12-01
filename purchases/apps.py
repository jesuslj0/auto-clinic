from django.apps import AppConfig


class PurchasesConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'purchases'
    verbose_name = 'Compras'

    def ready(self):
        from audit import registry

        from purchases.models import (
            PurchaseDocument,
            PurchaseOrder,
            PurchaseOrderLine,
            ReceivedLine,
            Supplier,
        )

        # No es capa clínica, pero son documentos contables y un albarán de
        # ortopedia puede llevar el nombre del paciente para el que se hizo el
        # producto. Las líneas y las notas son texto libre: el log registra que
        # cambiaron, no su valor. `confidence` e `issues` son de la lectura
        # automática y cambian en cada relectura: no aportan nada al rastro.
        registry.register(
            PurchaseDocument,
            sensitive=['lines', 'notes', 'extraction_notes'],
            exclude=['confidence', 'issues'],
        )
        registry.register(Supplier, sensitive=['notes'])
        # Pedidos: una línea puede ser «plantillas a medida para la Sra. X».
        registry.register(PurchaseOrder, sensitive=['notes'])
        registry.register(PurchaseOrderLine, sensitive=['description'])
        # Lo recibido por línea con cada albarán: cantidades, sin texto libre.
        registry.register(ReceivedLine)
        # `ExtractionRun` y `PurchaseOrderSequence` NO se auditan: son infraestructura.
