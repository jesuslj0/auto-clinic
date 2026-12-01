from celery import shared_task

from purchases.extraction import ExtractionError

#: Reintentos ante errores pasajeros (límite de peticiones, timeout, caída del
#: servicio): 1, 2, 4, 8 y 16 minutos. Después, el documento queda en `failed` y se
#: puede relanzar a mano.
MAX_RETRIES = 5


@shared_task(bind=True, max_retries=MAX_RETRIES, soft_time_limit=5 * 60, time_limit=6 * 60)
def extract_purchase_document(self, document_id):
    """Lee un documento de compra con Claude. Recibe el id, no el objeto."""
    from purchases.services import mark_failed, process_document

    try:
        process_document(document_id)
    except ExtractionError as exc:
        if not exc.retryable:
            raise
        if self.request.retries >= self.max_retries:
            mark_failed(document_id, exc.code)
            return
        countdown = getattr(exc, 'retry_after', None) or 60 * (2 ** self.request.retries)
        raise self.retry(exc=exc, countdown=countdown) from None
