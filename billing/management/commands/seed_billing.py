"""Facturación y compras de ejemplo, para ver el panel con datos. Solo desarrollo.

`seed_demo` ya deja facturas emitidas y cobros que salen de las citas (todas
simplificadas, todas del mismo emisor y todas exentas). Esto siembra lo que vino
después, para poder mirar cada pantalla de «Facturación» con algo dentro:

- **Base fiscal**: el emisor por defecto con su pie de factura, y un segundo emisor
  (un profesional autónomo) con sus propias series `F2`/`R2`.
- **Datos de facturación** de unos pocos pacientes (NIF/NIE y domicilio), para que
  haya facturas completas (`F1`), incluida una de más de 400 €.
- **Catálogo de productos** con IVA del 10 % y del 21 %, y uno dado de baja.
- **Facturas**: ventas de productos, procedimientos + productos, conceptos libres,
  borradores, cobros parciales e impagados, una devolución parcial, rectificativas
  (`R4` y `R5`), una anulada y enlaces para el paciente (vivo, enviado, descargado,
  anulado y caducado).
- **Compras**: proveedores (con NIF válido, y uno sin NIF), pedidos en todos los
  estados con sus líneas, albaranes con lo recibido por línea, facturas que cubren
  albaranes, abono, ticket, presupuesto, documentos por revisar (uno con incidencias,
  otro leído con el modelo de respaldo), uno que no se pudo leer, y las lecturas
  automáticas (`ExtractionRun`) con su coste.

    python manage.py seed_billing                      # sobre la clínica de seed_demo
    python manage.py seed_billing --clinic mi-clinica  # sobre otra clínica (de desarrollo)
    python manage.py seed_billing --skip-purchases     # solo facturación a pacientes

`seed_demo` lo llama al final (salvo `--skip-billing`), y `seed_demo --undo` lo borra
con la clínica. **No tiene `--undo` propio**: una factura emitida gastó número y deja
su registro encadenado (`InvoiceRecord`, protegido por trigger), así que no se puede
quitar sin desactivar triggers. Sobre una clínica que no sea la de la demo, lo que
siembra se queda. Por eso solo corre con `DEBUG=True` y se niega a sembrar dos veces.

Todo pasa por los mismos métodos que usa el panel (`issue()`, `rectify()`, `void()`,
`Payment`, `Payment.refund()`, `issue_link()`, `confirm_document()`…), dentro de un
`audit_context` del comando: deja su `ChangeLog` como cualquier otra escritura.

**El reloj se adelanta o atrasa a propósito** (`_at`): cada factura se emite, cada
cobro se registra y cada documento se confirma con `timezone.now()` puesto en su
fecha, en vez de emitir hoy y reescribir después campos congelados. Así la fecha de
emisión, el año de la serie, el registro encadenado (`InvoiceRecord`) y las marcas
`created_at` cuentan lo mismo. El `ChangeLog` de lo sembrado también queda con esas
fechas: es un comando de desarrollo y lo firma `comando seed_billing`. Las facturas
se emiten en orden de fecha y numeran correlativas entre ellas, pero van detrás de
las de `seed_demo` (que se emiten antes) aunque su fecha sea anterior.

Los documentos de compra necesitan su archivo en el bucket privado (`clinical_media`),
como en producción: se genera una imagen de la factura con Pillow y se sube. Sin
almacén configurado (`R2_*`) o con `--skip-files`, se siembran proveedores y pedidos
pero no documentos.
"""
import hashlib
import io
import random
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from decimal import Decimal
from unittest import mock

from django.conf import settings
from django.core.files.base import ContentFile
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from appointments.models import Professional
from audit.context import ORIGIN_COMMAND, audit_context
from billing import share
from billing.managers import clinic_zone
from billing.models import (
    FiscalIssuer,
    InvoiceItem,
    InvoiceSeries,
    InvoiceShareLink,
    PatientInvoice,
    Payment,
    Product,
)
from billing.taxes import Exemption
from clinical.models import PerformedProcedure
from core.models import Clinic, User
from patients.models import Patient

DEMO_CLINIC_ID = 'demo-propus'
SEED = 20261203

E1 = Exemption.ART_20
NO_EXEMPTION = Exemption.NONE

# (clave, nombre, precio con IVA, IVA %, activo)
PRODUCTS = [
    ('urea', 'Crema hidratante urea 20 % (100 ml)', '14.90', '21', True),
    ('antifungico', 'Spray antifúngico para calzado (150 ml)', '11.50', '21', True),
    ('separador', 'Separador de dedos de silicona', '6.50', '21', True),
    ('juanete', 'Protector de juanete de gel', '9.90', '21', True),
    ('calcetines', 'Calcetines para pie diabético (par)', '12.00', '21', True),
    ('plantilla', 'Plantillas de descarga prefabricadas (par)', '29.00', '10', True),
    ('ortesis', 'Ortesis de silicona a medida', '35.00', '10', True),
    ('tonico', 'Tónico podológico refrescante (descatalogado)', '8.50', '21', False),
]

# (clave, razón social, tipo de NIF, email, teléfono, dirección)
SUPPLIERS = [
    ('podoortho', 'Podoortho Suministros, S.L.', 'B', 'pedidos@podoortho.example',
     '+34 952 300 410', 'Polígono Santa Teresa, nave 14, 29004 Málaga'),
    ('dermofarma', 'Dermofarma Levante, S.A.', 'A', 'comercial@dermofarma.example',
     '+34 963 551 020', 'Calle Colón, 18, 46004 Valencia'),
    ('instrumental', 'Instrumental Quirúrgico del Sur, S.L.', 'B', 'ventas@iqsur.example',
     '+34 954 120 877', 'Avenida de la Innovación, 3, 41020 Sevilla'),
    ('residuos', 'Biorresiduos Sanitarios Andalucía, S.L.', 'B', 'facturacion@biorresiduos.example',
     '+34 951 440 233', 'Calle Hermes, 7, 29590 Málaga'),
    ('gestoria', 'Pedro Martín Ortega (asesoría fiscal)', 'DNI', 'pedro@martinasesores.example',
     '+34 952 610 905', 'Calle Larios, 9, 2.º, 29005 Málaga'),
    # Ticket de mostrador sin NIF: también pasa, y el proveedor se da de alta sin él.
    ('ferreteria', 'Ferretería El Puerto', None, '', '+34 952 220 118', 'Calle Ancha del Carmen, 31, Málaga'),
]

# Pacientes que reciben datos de facturación: (tipo de documento, dirección, CP, población).
PATIENT_BILLING = [
    ('DNI', 'Calle Mármoles, 22, 3.º B', '29007', 'Málaga'),
    ('DNI', 'Paseo de Sancha, 41', '29016', 'Málaga'),
    ('NIE', 'Avenida de Velázquez, 120, 5.º A', '29003', 'Málaga'),
    ('DNI', 'Calle Real, 8', '29620', 'Torremolinos'),
]


@dataclass
class PlannedInvoice:
    """Una factura que se va a emitir, para emitirlas todas en orden de fecha."""

    when: datetime
    patient: Patient
    tag: str = ''
    issuer: FiscalIssuer | None = None
    procedures: list = field(default_factory=list)
    # (producto o None, descripción, cantidad, precio unidad, IVA %, exención)
    items: list = field(default_factory=list)
    pay: str = 'full'          # full | partial | none
    author: Professional | None = None
    invoice: PatientInvoice | None = None


class Command(BaseCommand):
    help = (
        'Siembra facturación (emisores, productos, facturas completas, rectificativas, '
        'devoluciones, enlaces) y compras (proveedores, pedidos, albaranes, facturas '
        'recibidas) en una clínica de desarrollo. Solo con DEBUG=True.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--clinic', default=DEMO_CLINIC_ID,
            help=f'clinic_id de la clínica (por defecto «{DEMO_CLINIC_ID}», la de seed_demo).',
        )
        parser.add_argument('--seed', type=int, default=SEED, help='Semilla del reparto aleatorio.')
        parser.add_argument(
            '--skip-purchases', action='store_true',
            help='Solo facturación a pacientes: sin proveedores, pedidos ni documentos de compra.',
        )
        parser.add_argument(
            '--skip-files', action='store_true',
            help='Sin documentos de compra (necesitan subir su archivo al bucket privado).',
        )

    # ------------------------------------------------------------------

    def handle(self, *args, **options):
        if not settings.DEBUG:
            raise CommandError(
                'seed_billing solo se ejecuta con DEBUG=True: emite facturas de mentira, y una '
                'factura emitida no se puede borrar.'
            )
        clinic = Clinic.objects.filter(clinic_id=options['clinic']).first()
        if clinic is None:
            hint = ' Ejecuta antes «python manage.py seed_demo».' if options['clinic'] == DEMO_CLINIC_ID else ''
            raise CommandError(f'No existe la clínica «{options["clinic"]}».{hint}')
        if Product.all_objects.filter(clinic=clinic, name=PRODUCTS[0][1]).exists():
            raise CommandError(
                f'La clínica «{clinic.clinic_id}» ya tiene la facturación de ejemplo. En la demo, '
                f'«seed_demo --undo» y vuelve a sembrar.'
            )

        self.clinic = clinic
        self.rng = random.Random(options['seed'])
        self.tz = clinic_zone(clinic)
        self.now = timezone.now()
        self.today = timezone.localdate(self.now, timezone=self.tz)
        self.year_start = datetime(self.today.year, 1, 1, 9, 0, tzinfo=self.tz)
        self.admin = (
            User.objects.filter(clinic=clinic, role=User.Role.ADMIN, is_active=True).order_by('pk').first()
            or User.objects.filter(clinic=clinic, is_active=True).order_by('pk').first()
        )
        self.professionals = list(Professional.objects.filter(clinic=clinic).order_by('pk'))
        self.patients = list(Patient.objects.filter(clinic=clinic).order_by('pk'))
        if not self.patients:
            raise CommandError(
                f'La clínica «{clinic.clinic_id}» no tiene pacientes: siembra antes '
                f'(seed_demo o seed_patients).'
            )
        self.totals = {
            'emisores': 0, 'productos': 0, 'facturas': 0, 'borradores': 0, 'cobros': 0,
            'devoluciones': 0, 'rectificativas': 0, 'anuladas': 0, 'enlaces': 0,
            'proveedores': 0, 'pedidos': 0, 'documentos de compra': 0,
        }

        self.stdout.write(self.style.MIGRATE_HEADING(f'Facturación de ejemplo en {clinic.name}'))
        with audit_context(origin=ORIGIN_COMMAND, user_repr='comando seed_billing'):
            with transaction.atomic():
                self._issuers()
                self._patient_billing_data()
                self._products()
                self._invoices()
            if not options['skip_purchases']:
                files = self._files_enabled(options['skip_files'])
                with transaction.atomic():
                    self._purchases(files)

        summary = ', '.join(f'{count} {name}' for name, count in self.totals.items() if count)
        self.stdout.write(self.style.SUCCESS(f'Facturación sembrada: {summary}.'))

    # ------------------------------------------------------------------
    # Base fiscal
    # ------------------------------------------------------------------

    def _issuers(self):
        """El emisor de la clínica y un autónomo que factura con su NIF."""
        clinic = self.clinic
        # Sin NIF la clínica no emite, y compras no puede comprobar a nombre de quién va
        # cada documento. Solo se rellena si falta.
        if not clinic.nif:
            clinic.nif = cif('B', self.rng)
            clinic.save(update_fields=['nif'])
        self.issuer = FiscalIssuer.default_for(clinic)
        # Lo mismo con el domicilio fiscal: sin él, `issue()` se niega (`FiscalDataMissing`).
        for name, value in (('address', 'Avenida de Andalucía, 42'), ('postal_code', '29006'), ('city', 'Málaga')):
            if not getattr(self.issuer, name):
                setattr(self.issuer, name, value)
        if not self.issuer.invoice_note:
            self.issuer.invoice_note = (
                'Centro sanitario inscrito en el Registro de Centros, Servicios y '
                'Establecimientos Sanitarios de Andalucía con el n.º NICA 41234.'
            )
        self.issuer.save()
        self.totals['emisores'] += 1

        self.freelancer = None
        candidates = [p for p in self.professionals if p.user.role != User.Role.ADMIN] or self.professionals[1:]
        if candidates:
            pro = candidates[0]
            self.freelancer = FiscalIssuer.objects.create(
                clinic=clinic,
                legal_name=str(pro),
                tax_id=dni(self.rng),
                address=clinic.address or 'Avenida de Andalucía, 42',
                postal_code=clinic.postal_code or '29006',
                city=clinic.city or 'Málaga',
                province=clinic.province or 'Málaga',
                professional=pro,
                invoice_note=f'Podólogo colegiado n.º 29-{self.rng.randint(1000, 4999)} (COPOAN).',
            )
            for kind in InvoiceSeries.Kind:
                self.freelancer.series_for(kind)
            self.freelancer_pro = pro
            self.totals['emisores'] += 1
        self.stdout.write(f'  {self.totals["emisores"]} emisores fiscales.')

    def _patient_billing_data(self):
        """NIF y domicilio a unos pocos pacientes: sin ellos no hay factura completa (F1)."""
        without = [p for p in self.patients if not p.tax_id]
        chosen = self.rng.sample(without, min(len(PATIENT_BILLING), len(without)))
        self.billable = [p for p in self.patients if p.tax_id]
        for patient, (doc, address, postal_code, city) in zip(chosen, PATIENT_BILLING):
            patient.tax_id = nie(self.rng) if doc == 'NIE' else dni(self.rng)
            patient.address = address
            patient.postal_code = postal_code
            patient.city = city
            patient.save()
            self.billable.append(patient)
        self.stdout.write(f'  {len(chosen)} pacientes con datos de facturación.')

    def _products(self):
        self.products = {}
        for key, name, price, rate, active in PRODUCTS:
            rate = Decimal(rate)
            self.products[key] = Product.objects.create(
                clinic=self.clinic, name=name, price=Decimal(price), is_active=active,
                vat_rate=rate, vat_exemption=E1 if rate == 0 else NO_EXEMPTION,
            )
            self.totals['productos'] += 1
        self.stdout.write(f'  {self.totals["productos"]} productos.')

    # ------------------------------------------------------------------
    # Facturas a pacientes
    # ------------------------------------------------------------------

    def _invoices(self):
        plans = self._plan()
        # Emitidas en orden de fecha: así su numeración es correlativa con el calendario.
        for plan in sorted(plans, key=lambda p: p.when):
            plan.invoice = self._issue(plan)
        by_tag = {p.tag: p.invoice for p in plans if p.tag}

        self._drafts()
        self._after_issue(by_tag)
        self._share_links([p.invoice for p in plans if p.invoice.collects_money])
        self.stdout.write(
            f'  {self.totals["facturas"]} facturas emitidas, {self.totals["borradores"]} borradores, '
            f'{self.totals["cobros"]} cobros, {self.totals["devoluciones"]} devoluciones, '
            f'{self.totals["rectificativas"]} rectificativas, {self.totals["anuladas"]} anulada.'
        )

    def _plan(self) -> list[PlannedInvoice]:
        rng, products = self.rng, self.products
        plans = []

        def item(key, qty=1):
            product = products[key]
            return (product, product.name, Decimal(qty), product.price, product.vat_rate, product.vat_exemption)

        def free(description, price, rate='0'):
            rate = Decimal(rate)
            return (None, description, Decimal(1), Decimal(price), rate, E1 if rate == 0 else NO_EXEMPTION)

        # Ventas de mostrador: productos sueltos, repartidas por las últimas seis semanas.
        sellable = [k for k, *_rest, active in PRODUCTS if active]
        for index in range(9):
            keys = rng.sample(sellable, rng.choice([1, 1, 2]))
            plans.append(PlannedInvoice(
                when=self._moment(rng.randint(2, 42)),
                patient=rng.choice(self.patients),
                items=[item(k, rng.choice([1, 1, 2])) for k in keys],
                pay=rng.choices(['full', 'none'], weights=[85, 15])[0],
                tag={0: 'refund_partial', 1: 'void', 2: 'rectify_simplified'}.get(index, ''),
            ))
        # La anulada no tiene cobros (con dinero cobrado no se anula), ni la que se rectifica
        # sin devolución. Esa última es simplificada (paciente sin NIF), para que salga una R5.
        without_tax_id = [p for p in self.patients if not p.tax_id]
        for plan in plans:
            if plan.tag in ('void', 'rectify_simplified'):
                plan.pay = 'none'
            if plan.tag == 'rectify_simplified' and without_tax_id:
                plan.patient = rng.choice(without_tax_id)
            if plan.tag == 'refund_partial':
                plan.items = [item('calcetines', 2), item('urea')]
                plan.pay = 'full'

        billable = self.billable or self.patients[:1]
        # Completa (F1) de más de 400 €: soportes y material, cobrada a medias.
        plans.append(PlannedInvoice(
            when=self._moment(19), patient=billable[0], pay='partial',
            items=[
                free('Soportes plantares personalizados — par adicional en EVA de alta densidad', '240.00'),
                item('ortesis', 2), item('plantilla', 2), item('calcetines', 3),
            ],
        ))
        # Completa que después se rectifica (se cobró, se devuelve y se rectifica: R4).
        plans.append(PlannedInvoice(
            when=self._moment(24), patient=billable[1 % len(billable)], tag='rectify_complete',
            items=[item('plantilla'), item('antifungico')],
        ))
        # Más completas, cobradas.
        for days in (11, 4):
            plans.append(PlannedInvoice(
                when=self._moment(days), patient=rng.choice(billable),
                items=[item(rng.choice(['urea', 'juanete', 'separador'])), item('calcetines')],
            ))

        # El autónomo factura con su NIF y sus series (F2-…).
        if self.freelancer is not None:
            for days, concept, price in (
                (33, 'Estudio biomecánico — consulta privada', '80.00'),
                (17, 'Valoración de la pisada en carrera', '60.00'),
                (6, 'Revisión biomecánica — consulta privada', '40.00'),
            ):
                plans.append(PlannedInvoice(
                    when=self._moment(days), patient=rng.choice(self.patients), issuer=self.freelancer,
                    author=self.freelancer_pro, items=[free(concept, price)],
                    pay='none' if days == 6 else 'full',
                ))

        # Procedimientos sin facturar + algún producto: lo normal al salir de consulta.
        # Se toma solo una parte, para que el panel siga teniendo «sin facturar».
        pending = self._unbilled_by_patient()
        for patient_id, procedures in list(pending.items())[: max(1, len(pending) // 4)]:
            first = procedures[0]
            plans.append(PlannedInvoice(
                when=max(first.performed_at + timedelta(hours=1), self.year_start),
                patient=first.patient, procedures=procedures[:2], author=first.visit.professional,
                items=[item(rng.choice(['urea', 'separador', 'antifungico']))],
                pay=rng.choices(['full', 'partial'], weights=[80, 20])[0],
            ))
            del pending[patient_id]
        self.pending_procedures = pending
        return plans

    def _issue(self, plan: PlannedInvoice) -> PatientInvoice:
        author = plan.author or (self.rng.choice(self.professionals) if self.professionals else None)
        when = min(plan.when, self.now - timedelta(minutes=5))
        with self._at(when):
            invoice = PatientInvoice.objects.create(
                clinic=self.clinic, patient=plan.patient, created_by=author, issuer=plan.issuer,
            )
            for procedure in plan.procedures:
                invoice.add_procedure(procedure)
            self._add_items(invoice, plan.items)
            # Sin NIF del paciente la factura es simplificada, y una simplificada no pasa de
            # 400 €: se sueltan procedimientos (vuelven a «sin facturar») hasta que quepa.
            if not plan.patient.tax_id:
                procedures = list(invoice.procedures.order_by('-performed_at', '-pk'))
                while procedures and invoice.compute_total() > PatientInvoice.SIMPLIFIED_LIMIT:
                    invoice.remove_procedure(procedures.pop(0))
            invoice.issue()
        self.totals['facturas'] += 1

        if plan.pay != 'none':
            amount = invoice.total
            if plan.pay == 'partial':
                amount = (invoice.total / 2).quantize(Decimal('0.01'))
            self._pay(invoice, amount, when, author)
        return invoice

    def _add_items(self, invoice, items):
        for product, description, quantity, price, rate, exemption in items:
            InvoiceItem.objects.create(
                invoice=invoice, product=product, description=description, quantity=quantity,
                unit_price=price, vat_rate=rate, vat_exemption=exemption,
            )
        if items:
            invoice.refresh_total()

    def _pay(self, invoice, amount, issued_at, author):
        paid_at = self._clamp(issued_at + timedelta(days=self.rng.choice([0, 0, 0, 1, 3]), minutes=10))
        with self._at(paid_at):
            payment = Payment.objects.create(
                clinic=self.clinic, invoice=invoice, amount=amount,
                method=self.rng.choices(
                    [Payment.Method.CARD, Payment.Method.BIZUM, Payment.Method.CASH, Payment.Method.TRANSFER],
                    weights=[50, 25, 18, 7],
                )[0],
                paid_at=paid_at, created_by=author,
            )
        self.totals['cobros'] += 1
        return payment

    def _drafts(self):
        """Borradores: trabajo preparado por recepción que aún no ha emitido un admin."""
        pending = list(self.pending_procedures.values())
        for procedures in pending[:2]:
            first = procedures[0]
            invoice = PatientInvoice.objects.create(
                clinic=self.clinic, patient=first.patient, created_by=first.visit.professional,
            )
            for procedure in procedures[:2]:
                invoice.add_procedure(procedure)
            self.totals['borradores'] += 1
        if pending:
            # Uno de ellos con un producto añadido.
            self._add_items(invoice, [(
                self.products['urea'], self.products['urea'].name, Decimal(1),
                self.products['urea'].price, self.products['urea'].vat_rate, self.products['urea'].vat_exemption,
            )])
        # Y un borrador de solo producto.
        invoice = PatientInvoice.objects.create(clinic=self.clinic, patient=self.rng.choice(self.patients))
        juanete = self.products['juanete']
        self._add_items(invoice, [(juanete, juanete.name, Decimal(2), juanete.price, juanete.vat_rate, '')])
        self.totals['borradores'] += 1

    def _after_issue(self, by_tag):
        """Devoluciones, rectificativas y anulación: lo que les pasa a facturas ya emitidas."""
        author = self.professionals[0] if self.professionals else None

        invoice = by_tag.get('refund_partial')
        if invoice is not None and invoice.payments.exists():
            payment = invoice.payments.first()
            refund_at = self._clamp(payment.paid_at + timedelta(days=2))
            with self._at(refund_at):
                payment.refund(
                    self.products['calcetines'].price, payment.method, created_by=author, refunded_at=refund_at,
                    reason='Devuelve un par de calcetines sin abrir (talla equivocada).',
                )
            self.totals['devoluciones'] += 1

        invoice = by_tag.get('void')
        if invoice is not None:
            with self._at(self._clamp(invoice.issued_at + timedelta(hours=3))):
                invoice.void('Emitida por duplicado: la venta ya estaba en otra factura.')
            self.totals['anuladas'] += 1

        rectified = []
        invoice = by_tag.get('rectify_complete')
        if invoice is not None:
            # Se cobró entera; antes de rectificar se devuelve lo cobrado.
            for payment in invoice.payments.all():
                when = self._clamp(payment.paid_at + timedelta(days=1))
                with self._at(when):
                    payment.refund(payment.amount, payment.method, created_by=author, refunded_at=when,
                                   reason='Devolución previa a la rectificación de la factura.')
                self.totals['devoluciones'] += 1
            rectified.append((invoice, 'Precio de las plantillas mal aplicado: la tarifa vigente es otra.'))
        invoice = by_tag.get('rectify_simplified')
        if invoice is not None:
            rectified.append((invoice, 'El paciente no se llevó el producto: venta sin efecto.'))

        # En orden de fecha, como las demás: la serie de rectificativas también es correlativa.
        for invoice, reason in sorted(rectified, key=lambda pair: pair[0].issued_at):
            last_refund = invoice.refunds.order_by('-refunded_at').first()
            when = invoice.issued_at + timedelta(days=3)
            if last_refund is not None:
                when = max(when, last_refund.refunded_at + timedelta(hours=1))
            with self._at(self._clamp(when)):
                invoice.rectify(reason, created_by=author)
            self.totals['rectificativas'] += 1

    def _share_links(self, invoices):
        """Enlaces del paciente en todos sus estados, sobre las últimas facturas."""
        invoices = sorted(invoices, key=lambda i: i.issued_at, reverse=True)
        for index, invoice in enumerate(invoices[:4]):
            link, _token = share.issue_link(invoice, created_by=self.admin)
            if index == 0:
                share.mark_sent(link, InvoiceShareLink.Channel.WHATSAPP)
                share.register_download(link)
                share.register_download(link)
            elif index == 1:
                share.mark_sent(link, InvoiceShareLink.Channel.COPIED)
            elif index == 3:
                link.revoke()
            self.totals['enlaces'] += 1
        # Y uno caducado: se creó el día de la factura, hace más de lo que dura un enlace.
        ttl = timedelta(days=share.ttl_days())
        old = [i for i in invoices[4:] if i.issued_at < self.now - ttl - timedelta(days=1)]
        if old:
            when = old[0].issued_at + timedelta(hours=2)
            with self._at(when):
                share.issue_link(old[0], created_by=self.admin, now=when)
            self.totals['enlaces'] += 1

    def _unbilled_by_patient(self) -> dict:
        """Procedimientos sin factura, agrupados por paciente (cada factura es de uno)."""
        out = {}
        procedures = (
            PerformedProcedure.objects
            .filter(invoice__isnull=True, visit__episode__history__clinic=self.clinic)
            .select_related('visit__episode__history__patient', 'visit__professional')
            .order_by('performed_at', 'pk')
        )
        for procedure in procedures:
            if procedure.performed_at < self.year_start:
                continue
            out.setdefault(procedure.patient.pk, []).append(procedure)
        return out

    # ------------------------------------------------------------------
    # Compras
    # ------------------------------------------------------------------

    def _files_enabled(self, skip_files) -> bool:
        if skip_files:
            self.stdout.write(self.style.WARNING('  --skip-files: sin documentos de compra.'))
            return False
        alias = settings.STORAGES.get('clinical_media', {}).get('BACKEND', '')
        if 's3' in alias.lower() and not (
            settings.R2_ACCESS_KEY_ID and settings.R2_BUCKET_NAME and settings.R2_ENDPOINT_URL
        ):
            self.stdout.write(self.style.WARNING(
                '  Sin almacén de ficheros configurado (R2_*): se siembran proveedores y pedidos, '
                'pero no documentos de compra (cada uno necesita su archivo).'
            ))
            return False
        return True

    def _purchases(self, files_enabled):
        from purchases.models import PurchaseOrder

        self._suppliers()
        orders = self._orders()
        self.stdout.write(f'  {self.totals["proveedores"]} proveedores y {self.totals["pedidos"]} pedidos.')
        if files_enabled:
            self._documents(orders)
            self.stdout.write(f'  {self.totals["documentos de compra"]} documentos de compra.')
        else:
            # Sin albaranes no se recibe nada: los pedidos se quedan enviados.
            for order in orders.values():
                if order.status == PurchaseOrder.Status.PARTIAL:
                    order.status = PurchaseOrder.Status.SENT
                    order.save(update_fields=['status', 'updated_at'])

    def _suppliers(self):
        from purchases.models import Supplier

        self.suppliers = {}
        for key, name, kind, email, phone, address in SUPPLIERS:
            tax_id = '' if kind is None else (dni(self.rng) if kind == 'DNI' else cif(kind, self.rng))
            self.suppliers[key] = Supplier.objects.create(
                clinic=self.clinic, name=name, tax_id=tax_id, email=email, phone=phone,
                address=address, iban='' if kind is None else es_iban(self.rng),
                notes='Pedido mínimo 60 €; portes gratis desde 150 €.' if key == 'podoortho' else '',
            )
            self.totals['proveedores'] += 1

    def _orders(self) -> dict:
        from purchases import orders as order_services
        from purchases.models import PurchaseOrder, PurchaseOrderLine

        # (clave, proveedor, hace días, estado final, días hasta la entrega prevista, líneas)
        spec = [
            ('received', 'podoortho', 40, 'sent', 7, [
                ('Plantilla EVA 3 mm (par)', 'EVA-3', 20, '4.80'),
                ('Fresas de carburo de tungsteno', 'FT-12', 10, '6.50'),
                ('Fieltro adhesivo 5 mm (rollo)', 'FA-5', 4, '12.90'),
            ]),
            ('manual', 'podoortho', 30, 'sent', 6, [
                ('Plantilla EVA 3 mm (par)', 'EVA-3', 30, '4.80'),
                ('Látex foam 3 mm (plancha)', 'LF-3', 5, '9.90'),
            ]),
            ('partial', 'dermofarma', 15, 'sent', 7, [
                ('Crema urea 20 % 100 ml', 'DU-20', 24, '7.10'),
                ('Spray antifúngico 150 ml', 'SA-150', 12, '5.40'),
                ('Calcetines pie diabético (par)', 'CPD-M', 20, '5.20'),
            ]),
            ('sent', 'instrumental', 5, 'sent', 12, [
                ('Gubia ungueal de 2 mm', 'GU-2', 2, '38.00'),
                ('Alicate de uñas recto', 'AL-R', 2, '45.00'),
            ]),
            ('cancelled', 'dermofarma', 25, 'cancelled', None, [
                ('Protector de juanete de gel', 'PJ-G', 30, '3.20'),
            ]),
            ('draft', 'podoortho', 0, 'draft', None, [
                ('Silicona podológica (bote 500 g)', 'SP-500', 3, '18.50'),
                ('Separador de dedos de silicona', 'SD-S', 50, None),
            ]),
        ]
        out = {}
        # Del más antiguo al más reciente: la numeración PED-… sigue al calendario.
        for key, supplier, days, status, lead_days, lines in sorted(spec, key=lambda row: -row[2]):
            order_date = self.today - timedelta(days=days)
            with self._at(self._moment(days, 9)):
                order = PurchaseOrder.objects.create(
                    clinic=self.clinic, supplier=self.suppliers[supplier],
                    number=order_services.next_order_number(self.clinic),
                    order_date=order_date,
                    expected_date=order_date + timedelta(days=lead_days) if lead_days is not None else None,
                    notes='Entregar por la mañana, de 9:00 a 14:00.' if key == 'sent' else '',
                    created_by=self.admin,
                )
                for position, (description, reference, qty, price) in enumerate(lines, start=1):
                    PurchaseOrderLine.objects.create(
                        order=order, position=position, description=description, reference=reference,
                        quantity=Decimal(qty), unit_price=Decimal(price) if price else None,
                    )
            if status != 'draft':
                with self._at(self._moment(days, 10)):
                    order_services.mark_sent(order)
            if status == 'cancelled':
                with self._at(self._moment(days - 2, 11)):
                    order_services.cancel_order(order)
            order.refresh_from_db()
            out[key] = order
            self.totals['pedidos'] += 1
        return out

    def _documents(self, orders):
        """Documentos de los proveedores, leídos «por Claude» y la mayoría ya confirmados."""
        from purchases.models import PurchaseDocument as Doc

        INV, ALB, ABO, TCK, PRE = (
            Doc.Kind.INVOICE, Doc.Kind.DELIVERY_NOTE, Doc.Kind.CREDIT_NOTE, Doc.Kind.RECEIPT, Doc.Kind.QUOTE,
        )

        def order_lines(order, quantities=None):
            lines = []
            for line, qty in zip(order.lines.all(), quantities or [None] * order.lines.count()):
                qty = line.quantity if qty is None else Decimal(qty)
                if qty > 0:
                    lines.append((line.description, qty, line.unit_price))
            return lines

        # Recurrentes: residuos sanitarios y la gestoría, un mes tras otro.
        residuos = [('Retirada de residuos biosanitarios (contenedor 30 l)', 1, Decimal('45.00'))]
        gestoria = [('Honorarios de asesoría fiscal y contable — mes vencido', 1, Decimal('120.00'))]
        for days, confirmed in ((62, True), (32, True), (2, False)):
            self._document(
                'residuos', INV, days, residuos, vat='21', due_days=30,
                confirmed=confirmed, paid_days=days - 5 if confirmed else None,
            )
        for days in (60, 30):
            self._document(
                'gestoria', INV, days, gestoria, vat='21', withholding='15', due_days=10,
                confirmed=True, paid_days=days - 3,
            )

        # Pedido recibido entero: albarán con todo y la factura que lo cubre, pagada.
        received = orders['received']
        note_full = self._document(
            'podoortho', ALB, 38, order_lines(received), vat='21', confirmed=True,
            order=received, received={line.pk: line.quantity for line in received.lines.all()},
        )
        self._document(
            'podoortho', INV, 35, order_lines(received), vat='21', due_days=30, confirmed=True,
            paid_days=8, order=received, covers=[note_full], order_reference=received.number,
        )

        # Pedido dado por recibido a mano: llegó menos de lo pedido y no se espera el resto.
        manual = orders['manual']
        quantities = ['24', '5']
        note_manual = self._document(
            'podoortho', ALB, 27, order_lines(manual, quantities), vat='21', confirmed=True,
            order=manual, order_complete=True,
            received={line.pk: Decimal(q) for line, q in zip(manual.lines.all(), quantities)},
        )

        # Pedido recibido en parte.
        partial = orders['partial']
        quantities = ['24', '6', '0']
        self._document(
            'dermofarma', ALB, 8, order_lines(partial, quantities), vat='21', confirmed=True, order=partial,
            received={line.pk: Decimal(q) for line, q in zip(partial.lines.all(), quantities) if Decimal(q) > 0},
        )

        # Dermofarma: factura vencida sin pagar y su abono parcial.
        stock = [
            ('Crema urea 20 % 100 ml', Decimal(12), Decimal('7.10')),
            ('Spray antifúngico 150 ml', Decimal(6), Decimal('5.40')),
        ]
        invoice = self._document('dermofarma', INV, 50, stock, vat='21', due_days=30, confirmed=True)
        self._document(
            'dermofarma', ABO, 45, [('Abono: 3 cremas urea con el envase dañado', Decimal(-3), Decimal('7.10'))],
            vat='21', confirmed=True, paid_days=45,
            notes=f'Abono sobre la factura {invoice.document_number}.',
        )

        # Ticket sin NIF, pagado en el acto; y un presupuesto (no es gasto).
        self._document(
            'ferreteria', TCK, 18, [('Tornillería y tacos', Decimal(1), Decimal('6.20')),
                                    ('Pilas AA (pack 8)', Decimal(1), Decimal('6.78'))],
            vat='21', confirmed=True, paid_days=18,
        )
        self._document(
            'instrumental', PRE, 12, [('Autoclave clase B 18 l', Decimal(1), Decimal('2890.00')),
                                      ('Instalación y validación', Decimal(1), Decimal('180.00'))],
            vat='21', confirmed=True,
        )

        # Bandeja «por revisar»: una con el total que no cuadra (incidencia de error), y la
        # factura del albarán del pedido «a mano», leída con el modelo de respaldo y con los
        # enlaces solo propuestos (los aplica la persona al confirmar).
        self._document(
            'instrumental', INV, 1, [('Pinza de disección sin dientes', Decimal(4), Decimal('12.40'))],
            vat='21', due_days=30, confirmed=False, total_offset=Decimal('10.00'),
        )
        self._document(
            'podoortho', INV, 3, order_lines(manual, ['24', '5']), vat='21', due_days=30, confirmed=False,
            fallback=True, order_reference=manual.number,
            referenced=[note_manual.document_number],
        )

        # Y uno que no se pudo leer.
        self._document(None, INV, 0, [], failed=True)

    def _document(self, supplier_key, kind, days_ago, lines, *, vat='21', withholding=None, due_days=None,
                  confirmed=False, paid_days=None, order=None, received=None, order_complete=False,
                  covers=(), order_reference='', referenced=(), notes='', fallback=False, failed=False,
                  total_offset=Decimal('0')):
        from purchases import services
        from purchases.extraction.preprocess import EXTENSIONS, preprocess
        from purchases.models import PurchaseDocument as Doc
        from purchases.orders import Links

        supplier = self.suppliers.get(supplier_key)
        issue_date = self.today - timedelta(days=days_ago)
        prefix = {
            Doc.Kind.INVOICE: 'FV', Doc.Kind.DELIVERY_NOTE: 'ALB', Doc.Kind.CREDIT_NOTE: 'AB',
            Doc.Kind.RECEIPT: 'T', Doc.Kind.QUOTE: 'P',
        }[kind]
        # Único por proveedor: confirmar dos documentos con el mismo número es un duplicado.
        used = self.__dict__.setdefault('_used_numbers', set())
        number = None
        while number is None or (supplier_key, number) in used:
            number = f'{prefix}{issue_date:%y}/{self.rng.randint(100, 9999):04d}'
        used.add((supplier_key, number))

        base = sum((qty * price for _d, qty, price in lines), Decimal('0')).quantize(Decimal('0.01'))
        vat_amount = (base * Decimal(vat) / 100).quantize(Decimal('0.01'))
        withheld = (base * Decimal(withholding) / 100).quantize(Decimal('0.01')) if withholding else None
        total = base + vat_amount - (withheld or 0) + total_offset
        tax_lines = [{'kind': 'vat', 'rate': vat, 'base': str(base), 'amount': str(vat_amount)}]
        if withheld is not None:
            tax_lines.append({'kind': 'withholding', 'rate': withholding, 'base': str(base), 'amount': str(withheld)})

        content = invoice_image(
            supplier=supplier, kind_label=Doc.Kind(kind).label.upper(), number=number, issue_date=issue_date,
            clinic=self.clinic, lines=lines, base=base, vat=vat, vat_amount=vat_amount,
            withholding=withholding, withheld=withheld, total=total, unreadable=failed,
        )
        pre = preprocess(content)
        # Subido el día después de su fecha, a mediodía; revisado y confirmado al día siguiente.
        moment = self._moment(max(days_ago - 1, 0), 12)
        reviewed = self._clamp(moment + timedelta(days=1))
        doc = Doc(
            clinic=self.clinic, kind=kind, uploaded_by=self.admin, mime_type=pre.mime_type,
            size_bytes=len(pre.content), page_count=pre.page_count,
            checksum=hashlib.sha256(pre.content).hexdigest(), status=Doc.Status.REVIEW,
        )
        # El archivo sube con el reloj de verdad: es una petición firmada al bucket.
        doc.file.save(f'documento{EXTENSIONS[pre.mime_type]}', ContentFile(pre.content), save=False)

        if failed:
            with self._at(moment):
                doc.status = Doc.Status.FAILED
                doc.error_code = 'invalid_response'
                doc.error_message = services.FAILURE_MESSAGES['invalid_response']
                doc.save()
            self._runs(doc, moment, failed=True)
            self.totals['documentos de compra'] += 1
            return doc

        confidence = round(self.rng.uniform(0.86, 0.98), 2)
        doc.supplier = supplier
        doc.supplier_name = supplier.name
        doc.supplier_tax_id = supplier.tax_id
        doc.recipient_tax_id = self.clinic.nif or ''
        doc.document_number = number
        doc.issue_date = issue_date
        doc.due_date = issue_date + timedelta(days=due_days) if due_days else None
        doc.base_amount = base
        doc.vat_amount = vat_amount
        doc.withholding_amount = withheld
        doc.total_amount = total
        doc.tax_lines = tax_lines
        doc.lines = [
            {'position': i, 'description': d, 'quantity': str(q), 'unit_price': str(p) if p is not None else None,
             'amount': str((q * p).quantize(Decimal('0.01'))) if p is not None else None,
             'tax_rate': vat, 'page': 1}
            for i, (d, q, p) in enumerate(lines, start=1)
        ]
        doc.iban = supplier.iban
        doc.notes = notes
        doc.order_reference = order_reference
        doc.referenced_delivery_notes = list(referenced)
        doc.confidence_global = 0.93 if fallback else confidence
        doc.confidence = {'total_amount': doc.confidence_global, 'supplier_tax_id': 0.99}
        doc.used_fallback = fallback
        doc.extracted_at = moment
        with self._at(moment):
            doc.save()
            # Lo que haría la lectura automática: validar y dejar las incidencias.
            services.revalidate(doc)
            doc.save(update_fields=['issues', 'updated_at'])
        self._runs(doc, moment, fallback=fallback)

        if confirmed:
            links = Links(order=order, delivery_notes=list(covers)) if (order or covers) else None
            with self._at(reviewed):
                services.confirm_document(
                    doc, self.admin, links=links, received=received, order_complete=order_complete,
                )
                if paid_days is not None:
                    doc.paid_on = self.today - timedelta(days=max(paid_days, 0))
                    doc.save(update_fields=['paid_on', 'updated_at'])

        self.totals['documentos de compra'] += 1
        return doc

    def _runs(self, doc, moment, *, fallback=False, failed=False):
        """Las lecturas automáticas del documento: modelo, tokens y coste."""
        from purchases.extraction.base import Usage
        from purchases.extraction.pricing import estimate_cost
        from purchases.extraction.prompts import PROMPT_VERSION
        from purchases.models import ExtractionRun

        attempts = [(settings.EXTRACTION_MODEL, False)]
        if fallback:
            attempts.append((settings.EXTRACTION_FALLBACK_MODEL, True))
        for index, (model, is_fallback) in enumerate(attempts):
            last = index == len(attempts) - 1
            usage = Usage(
                input_tokens=self.rng.randint(1800, 4200), output_tokens=self.rng.randint(500, 1100),
                cache_read_tokens=self.rng.choice([0, 2900, 2900]), cache_creation_tokens=0,
            )
            started = moment - timedelta(seconds=40 - index * 15)
            ExtractionRun.objects.create(
                clinic=self.clinic, document=doc, model=model, is_fallback=is_fallback, attempt=1,
                status=ExtractionRun.Status.FAILED if failed else ExtractionRun.Status.SUCCEEDED,
                prompt_version=PROMPT_VERSION, request_id=f'req_seed{self.rng.getrandbits(48):012x}',
                confidence=None if failed else (doc.confidence_global if last else 0.71),
                input_tokens=usage.input_tokens, output_tokens=usage.output_tokens,
                cache_read_tokens=usage.cache_read_tokens, cache_creation_tokens=usage.cache_creation_tokens,
                cost_usd=estimate_cost(model, usage),
                error_code='invalid_response' if failed else '',
                started_at=started, finished_at=started + timedelta(seconds=self.rng.randint(4, 14)),
            )

    # ------------------------------------------------------------------

    @contextmanager
    def _at(self, when):
        """Pone el reloj de Django en `when` mientras dura el bloque (ver el docstring)."""
        with mock.patch('django.utils.timezone.now', return_value=when):
            yield

    def _clamp(self, when) -> datetime:
        """Nada sembrado puede pasar en el futuro."""
        return min(when, self.now - timedelta(minutes=1))

    def _moment(self, days_ago, hour=None) -> datetime:
        """Un instante de hace `days_ago` días en horario de consulta, dentro de este año."""
        day = self.today - timedelta(days=days_ago)
        hour = hour if hour is not None else self.rng.choice([10, 11, 12, 13, 17, 18, 19])
        when = datetime.combine(day, time(hour, self.rng.choice([0, 15, 30, 45])), tzinfo=self.tz)
        return min(max(when, self.year_start), self.now - timedelta(minutes=10))


# ---------------------------------------------------------------------------
# Utilidades
# ---------------------------------------------------------------------------

def dni(rng) -> str:
    """DNI con su letra de control correcta."""
    from purchases.tax_id import DNI_LETTERS

    number = rng.randint(10_000_000, 79_999_999)
    return f'{number:08d}{DNI_LETTERS[number % 23]}'


def nie(rng) -> str:
    from purchases.tax_id import DNI_LETTERS

    prefix = rng.choice('XY')
    digits = rng.randint(1_000_000, 9_999_999)
    number = int(f'{"XYZ".index(prefix)}{digits:07d}')
    return f'{prefix}{digits:07d}{DNI_LETTERS[number % 23]}'


def cif(letter, rng) -> str:
    """CIF con su dígito (o letra) de control correcto."""
    from purchases.tax_id import CIF_LETTER_ONLY, CIF_LETTERS, _cif_control_digit

    digits = f'{rng.randint(0, 9_999_999):07d}'
    control = _cif_control_digit(digits)
    return f'{letter}{digits}{CIF_LETTERS[control] if letter in CIF_LETTER_ONLY else control}'


def es_iban(rng) -> str:
    """IBAN español con los dígitos de control bien calculados (mod 97)."""
    bban = ''.join(str(rng.randint(0, 9)) for _ in range(20))
    check = 98 - int(bban + '142800') % 97        # E=14, S=28, «00»
    return f'ES{check:02d}{bban}'


def _font(size, bold=False):
    from PIL import ImageFont

    name = 'DejaVuSans-Bold.ttf' if bold else 'DejaVuSans.ttf'
    for path in (name, f'/usr/share/fonts/truetype/dejavu/{name}'):
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:       # Pillow < 10.1
        return ImageFont.load_default()


def invoice_image(*, supplier, kind_label, number, issue_date, clinic, lines, base, vat, vat_amount,
                  withholding, withheld, total, unreadable=False) -> bytes:
    """Una «foto» de la factura del proveedor: lo que se sube a la bandeja de compras."""
    from PIL import Image, ImageDraw, ImageFilter

    width, height = 900, 1270
    img = Image.new('RGB', (width, height), (252, 251, 247))
    draw = ImageDraw.Draw(img)
    ink, soft = (30, 30, 34), (110, 110, 118)
    title, regular, small = _font(30, bold=True), _font(19), _font(16)

    y = 60
    if supplier is not None:
        draw.text((60, y), supplier.name, fill=ink, font=_font(24, bold=True))
        y += 36
        for text in (f'NIF: {supplier.tax_id}' if supplier.tax_id else '', supplier.address, supplier.phone):
            if text:
                draw.text((60, y), text, fill=soft, font=small)
                y += 22
    draw.text((width - 360, 60), kind_label, fill=ink, font=title)
    draw.text((width - 360, 104), f'N.º {number}', fill=ink, font=regular)
    draw.text((width - 360, 132), f'Fecha: {issue_date:%d/%m/%Y}', fill=ink, font=regular)

    y = 230
    draw.rectangle((60, y, width - 60, y + 92), outline=(200, 200, 205))
    draw.text((76, y + 12), 'Cliente', fill=soft, font=small)
    draw.text((76, y + 34), clinic.name, fill=ink, font=regular)
    draw.text((76, y + 60), f'NIF: {clinic.nif or "—"}   {clinic.address or ""}', fill=soft, font=small)

    y += 130
    draw.line((60, y, width - 60, y), fill=ink, width=2)
    for x, label in ((60, 'Concepto'), (560, 'Cant.'), (650, 'Precio'), (770, 'Importe')):
        draw.text((x, y + 8), label, fill=ink, font=small)
    y += 36
    draw.line((60, y, width - 60, y), fill=(200, 200, 205))
    for description, qty, price in lines:
        y += 12
        draw.text((60, y), description[:44], fill=ink, font=small)
        draw.text((560, y), f'{qty:g}', fill=ink, font=small)
        if price is not None:
            draw.text((650, y), f'{price:.2f}', fill=ink, font=small)
            draw.text((770, y), f'{qty * price:.2f}', fill=ink, font=small)
        y += 24

    y = max(y + 40, 820)
    rows = [('Base imponible', base), (f'IVA {vat} %', vat_amount)]
    if withheld is not None:
        rows.append((f'Retención IRPF {withholding} %', -withheld))
    for label, amount in rows:
        draw.text((520, y), label, fill=soft, font=regular)
        draw.text((770, y), f'{amount:.2f} €', fill=ink, font=regular)
        y += 32
    draw.line((520, y + 4, width - 60, y + 4), fill=ink, width=2)
    draw.text((520, y + 14), 'TOTAL', fill=ink, font=_font(22, bold=True))
    draw.text((770, y + 14), f'{total:.2f} €', fill=ink, font=_font(22, bold=True))

    if supplier is not None and supplier.iban:
        draw.text((60, height - 110), f'Pago por transferencia: {supplier.iban}', fill=soft, font=small)
    draw.text((60, height - 80), 'Documento de ejemplo generado por seed_billing.', fill=soft, font=small)

    if unreadable:
        # Una foto movida y torcida: la que acaba en «No se pudo leer».
        img = img.rotate(7, expand=False, fillcolor=(60, 60, 60)).filter(ImageFilter.GaussianBlur(6))

    out = io.BytesIO()
    img.save(out, format='JPEG', quality=72)
    return out.getvalue()
