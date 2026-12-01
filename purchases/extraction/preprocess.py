"""Comprobación y preparación de un archivo antes de guardarlo y leerlo.

- El tipo se decide por el contenido (firma), nunca por la extensión ni por el MIME
  que manda el navegador: los pone quien sube.
- PDF: se guarda y se envía tal cual (Claude lo lee de forma nativa, varias páginas
  incluidas); solo se comprueba que no esté cifrado ni dañado y que no pase del
  máximo de páginas.
- Imágenes: corrección de la rotación EXIF, límite de lado y de peso, y **sin
  metadatos** (una foto de móvil lleva GPS y modelo de teléfono). Si no hay nada
  que tocar se deja tal cual.
- Nunca se trunca en silencio: si se pasa de un límite se rechaza con un mensaje claro.

Viene de facturia, sin HEIC: el navegador del iPhone ya convierte a JPEG al subir
desde un `<input type="file" accept="image/*">`, y así no hace falta `pillow-heif`.
"""
import io
from dataclasses import dataclass, field

from django.conf import settings
from PIL import Image, ImageOps, UnidentifiedImageError
from pypdf import PdfReader
from pypdf.errors import PdfReadError

# Protección frente a «bombas de descompresión» (pocos bytes, muchísimos píxeles).
MAX_IMAGE_PIXELS = 80_000_000

PDF = 'application/pdf'
JPEG, PNG, WEBP, GIF = 'image/jpeg', 'image/png', 'image/webp', 'image/gif'
EXTENSIONS = {PDF: '.pdf', JPEG: '.jpg', PNG: '.png', WEBP: '.webp', GIF: '.gif'}


class PreprocessError(Exception):
    code = 'preprocess_error'


class UnsupportedFileType(PreprocessError):
    code = 'unsupported_type'


class FileTooLarge(PreprocessError):
    code = 'file_too_large'


class TooManyPages(PreprocessError):
    code = 'too_many_pages'


class CorruptFile(PreprocessError):
    code = 'corrupt_file'


class EncryptedPdf(PreprocessError):
    code = 'encrypted_pdf'


@dataclass
class PreprocessedFile:
    content: bytes
    mime_type: str
    page_count: int | None = None
    converted: bool = False
    notes: list[str] = field(default_factory=list)


def detect_mime(content: bytes) -> str | None:
    """Tipo real a partir de la firma del archivo; None si no es un formato admitido."""
    head = content[:16]
    if head.startswith(b'%PDF'):
        return PDF
    if head.startswith(b'\xff\xd8\xff'):
        return JPEG
    if head.startswith(b'\x89PNG\r\n\x1a\n'):
        return PNG
    if head[:4] == b'RIFF' and head[8:12] == b'WEBP':
        return WEBP
    if head[:6] in (b'GIF87a', b'GIF89a'):
        return GIF
    return None


def max_upload_bytes() -> int:
    return settings.PURCHASE_UPLOAD_MAX_MB * 1024 * 1024


def preprocess(content: bytes) -> PreprocessedFile:
    max_bytes = max_upload_bytes()
    if len(content) > max_bytes:
        raise FileTooLarge(f'El archivo supera el máximo de {settings.PURCHASE_UPLOAD_MAX_MB} MB.')
    mime = detect_mime(content)
    if mime is None:
        raise UnsupportedFileType('Tipo de archivo no admitido: sube un PDF o una foto (JPG, PNG, WEBP).')
    if mime == PDF:
        return _pdf(content)
    return _image(content, mime)


# --- PDF -------------------------------------------------------------------

def _pdf(content: bytes) -> PreprocessedFile:
    max_pages = settings.EXTRACTION_MAX_PAGES
    try:
        reader = PdfReader(io.BytesIO(content))
        if reader.is_encrypted:
            # Muchos PDF «cifrados» solo tienen restricciones y abren con contraseña vacía.
            if not reader.decrypt(''):
                raise EncryptedPdf('El PDF está protegido con contraseña.')
        pages = len(reader.pages)
    except PreprocessError:
        raise
    except (PdfReadError, ValueError, KeyError, AttributeError, OSError, RecursionError) as exc:
        raise CorruptFile('El PDF está dañado o no se puede leer.') from exc
    if pages == 0:
        raise CorruptFile('El PDF no tiene páginas.')
    if pages > max_pages:
        raise TooManyPages(f'El PDF tiene {pages} páginas; el máximo es {max_pages}.')
    return PreprocessedFile(content=content, mime_type=PDF, page_count=pages)


# --- Imágenes ---------------------------------------------------------------

def _image(content: bytes, mime: str) -> PreprocessedFile:
    Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
    try:
        with Image.open(io.BytesIO(content)) as img:
            img.load()
            return _process_image(img, content, mime)
    except PreprocessError:
        raise
    except Image.DecompressionBombError as exc:
        raise FileTooLarge('La imagen tiene demasiados píxeles.') from exc
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError, EOFError) as exc:
        raise CorruptFile('La imagen está dañada o no se puede leer.') from exc


def _process_image(img, content: bytes, mime: str) -> PreprocessedFile:
    max_side = settings.EXTRACTION_MAX_IMAGE_SIDE
    max_image_bytes = settings.EXTRACTION_MAX_IMAGE_MB * 1024 * 1024
    exif = img.getexif()
    orientation = exif.get(0x0112, 1)
    has_metadata = bool(exif) or any(k in img.info for k in ('xmp', 'XML:com.adobe.xmp', 'comment'))
    animated = getattr(img, 'n_frames', 1) > 1
    needs_rotate = orientation not in (None, 1)
    too_big_px = max(img.size) > max_side
    too_big_bytes = len(content) > max_image_bytes

    if not (needs_rotate or too_big_px or too_big_bytes or has_metadata or animated):
        return PreprocessedFile(content=content, mime_type=mime, page_count=1)

    notes: list[str] = []
    if needs_rotate:
        notes.append('rotación corregida')
    if has_metadata:
        notes.append('metadatos eliminados')
    if animated:
        img.seek(0)
        notes.append('solo el primer fotograma')

    img = ImageOps.exif_transpose(img)
    img = _flatten_to_rgb(img)
    if max(img.size) > max_side:
        img.thumbnail((max_side, max_side), Image.LANCZOS)
        notes.append(f'reducida a {max_side} px')

    return PreprocessedFile(
        content=_encode_jpeg(img, max_image_bytes), mime_type=JPEG, page_count=1,
        converted=True, notes=notes,
    )


def _flatten_to_rgb(img):
    """Quita la transparencia sobre fondo blanco y deja la imagen en RGB."""
    if img.mode in ('RGBA', 'LA') or (img.mode == 'P' and 'transparency' in img.info):
        rgba = img.convert('RGBA')
        bg = Image.new('RGB', rgba.size, 'white')
        bg.paste(rgba, mask=rgba.getchannel('A'))
        return bg
    return img.convert('RGB')


def _encode_jpeg(img, max_bytes: int) -> bytes:
    """JPEG sin metadatos; baja la calidad (y luego el tamaño) hasta caber en `max_bytes`."""
    quality = 90
    while True:
        buf = io.BytesIO()
        img.save(buf, format='JPEG', quality=quality, optimize=True)
        data = buf.getvalue()
        if len(data) <= max_bytes:
            return data
        if quality > 60:
            quality -= 10
        elif min(img.size) > 400:
            img = img.resize((int(img.width * 0.8), int(img.height * 0.8)), Image.LANCZOS)
        else:
            raise FileTooLarge('No se puede reducir la imagen al tamaño máximo permitido.')
