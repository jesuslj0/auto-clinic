"""IVA de las facturas a pacientes: tipos, exenciones y desglose.

Convención del proyecto: **los precios del catálogo (servicios y productos) son
precios finales, con IVA incluido**, que es como se cobran en consulta. La base y
la cuota se sacan del precio al emitir (`split_gross`), línea a línea, y la suma
de bases + cuotas es exactamente el total cobrado.

La asistencia sanitaria de un podólogo está **exenta** (art. 20.Uno.3º LIVA): tipo
0 y causa de exención E1, que es lo que llevan por defecto los servicios. Un
producto (plantillas, cremas…) puede llevar IVA; el tipo correcto lo decide el
asesor fiscal de la clínica, no este código.

Los códigos (E1…E6, S1) son los de Verifactu / SII, para que el día que se envíe
a la AEAT no haya que traducir nada.
"""
from decimal import ROUND_HALF_UP, Decimal

CENT = Decimal('0.01')
ZERO = Decimal('0.00')

#: Tipos de IVA que se ofrecen. 0 solo con causa de exención.
VAT_RATE_CHOICES = [
    (Decimal('0'), 'Exento (0 %)'),
    (Decimal('4'), '4 %'),
    (Decimal('10'), '10 %'),
    (Decimal('21'), '21 %'),
]


class Exemption:
    NONE = ''
    ART_20 = 'E1'     # art. 20 LIVA: asistencia sanitaria, entre otras
    OTHER = 'E6'      # otra causa de exención

    CHOICES = [
        (NONE, 'Sujeto a IVA'),
        (ART_20, 'Exento: asistencia sanitaria (art. 20 LIVA)'),
        (OTHER, 'Exento por otra causa'),
    ]
    #: Lo que se imprime en la factura junto a una línea exenta.
    LEGEND = {
        ART_20: 'Operación exenta de IVA (art. 20.Uno.3º de la Ley 37/1992)',
        OTHER: 'Operación exenta de IVA',
    }
    LABELS = dict(CHOICES)


#: Lo que lleva por defecto un servicio sanitario nuevo, y cualquier línea cuyo
#: servicio ya no exista: exento por el art. 20.
DEFAULT_SERVICE_TAX = (Decimal('0'), Exemption.ART_20)


def money(value) -> Decimal:
    return Decimal(value).quantize(CENT, rounding=ROUND_HALF_UP)


def split_gross(gross, rate) -> tuple[Decimal, Decimal]:
    """(base, cuota) de un importe con IVA incluido. Base + cuota = importe, siempre.

    La cuota sale por diferencia, no por multiplicación: así el redondeo nunca deja
    un céntimo suelto entre lo cobrado y lo facturado.
    """
    gross = money(gross)
    rate = Decimal(rate or 0)
    if rate == 0:
        return gross, ZERO
    base = money(gross / (1 + rate / 100))
    return base, gross - base


def validate_tax(rate, exemption) -> str | None:
    """Mensaje de error si el par tipo/exención no tiene sentido; None si vale."""
    rate = Decimal(rate or 0)
    if rate == 0 and not exemption:
        return 'Un tipo del 0 % necesita la causa de exención.'
    if rate > 0 and exemption:
        return 'Una operación exenta no lleva tipo de IVA: pon 0 % o quita la exención.'
    return None


def breakdown(lines) -> list[dict]:
    """Desglose por tipo y exención: [{rate, exemption, base, vat}] (texto decimal)."""
    groups: dict[tuple, list[Decimal]] = {}
    for line in lines:
        key = (str(Decimal(line['vat_rate']).normalize()), line.get('vat_exemption') or '')
        base, vat = groups.setdefault(key, [ZERO, ZERO])
        groups[key] = [base + Decimal(line['base']), vat + Decimal(line['vat'])]
    return [
        {'rate': rate, 'exemption': exemption, 'base': str(money(base)), 'vat': str(money(vat))}
        for (rate, exemption), (base, vat) in sorted(groups.items(), key=lambda kv: Decimal(kv[0][0]))
    ]
