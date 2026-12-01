"""Clave del archivo de un documento de compra en el bucket privado.

Mismas reglas que el resto de ficheros del bucket (`clinical/files.py`,
`exports/files.py`): un UUID bajo su propio prefijo, nunca el nombre original —
«albaran_ortopedia_maria_garcia.pdf» en la clave sería un dato personal en un
identificador— y en la base solo se guarda la clave, jamás una URL.
"""
import uuid

PREFIX = 'purchase-docs'


def purchase_document_key(extension: str = '') -> str:
    key = uuid.uuid4().hex
    return f'{PREFIX}/{key[:2]}/{key}{extension}'


def purchase_document_upload_to(instance, filename):
    """`filename` se ignora salvo para la extensión, que fija el servicio de subida."""
    from purchases.extraction.preprocess import EXTENSIONS

    return purchase_document_key(EXTENSIONS.get(getattr(instance, 'mime_type', ''), ''))
