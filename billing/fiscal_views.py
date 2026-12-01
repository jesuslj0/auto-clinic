"""Vistas de la base fiscal: datos fiscales (emisores y series), productos, líneas
libres de un borrador, emisor de un borrador, rectificar y devolver un cobro.

Configurar emisores y series, rectificar y devolver dinero son de administradores
(gastan números de serie o mueven dinero hacia fuera). Componer un borrador —elegir
emisor, añadir líneas— lo puede hacer cualquiera de la clínica, como hasta ahora.
"""
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.views import View

from billing import verifactu
from billing.forms import FiscalIssuerForm, InvoiceItemForm, ProductForm, RectifyForm, RefundForm
from billing.models import FiscalIssuer, InvoiceItem, InvoiceRecord, InvoiceSeries, Payment, Product
from billing.views import InvoiceActionMixin, _author_for, _first_error
from core.mixins import ClinicAdminRequiredMixin, is_clinic_admin


class ClinicMixin(LoginRequiredMixin):
    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated and getattr(request.user, 'clinic_id', None) is None:
            raise PermissionDenied('Tu usuario no pertenece a ninguna clínica.')
        return super().dispatch(request, *args, **kwargs)

    @property
    def clinic(self):
        return self.request.user.clinic


class AdminClinicMixin(ClinicAdminRequiredMixin, ClinicMixin):
    pass


# ---------------------------------------------------------------------------
# Datos fiscales
# ---------------------------------------------------------------------------

class FiscalSettingsView(AdminClinicMixin, View):
    """Los emisores de la clínica, sus series y el estado de su cadena de registros."""

    def get(self, request):
        FiscalIssuer.default_for(self.clinic)   # la clínica siempre tiene uno
        issuers = []
        for issuer in FiscalIssuer.objects.filter(clinic=self.clinic):
            for kind in InvoiceSeries.Kind:
                issuer.series_for(kind)   # un emisor sin serie la estrena aquí
        for issuer in FiscalIssuer.objects.filter(clinic=self.clinic).prefetch_related('series__counters'):
            records = InvoiceRecord.objects.filter(issuer=issuer).count()
            issuers.append({
                'issuer': issuer,
                'missing': issuer.missing_fields(),
                'series': list(issuer.series.all()),
                'records': records,
                'chain_problems': verifactu.verify_chain(issuer) if records else [],
            })
        return render(request, 'billing/fiscal_settings.html', {
            'section': 'fiscal', 'issuers': issuers,
        })


class FiscalIssuerFormView(AdminClinicMixin, View):
    template_name = 'billing/fiscal_issuer_form.html'

    def get_issuer(self, pk):
        return get_object_or_404(FiscalIssuer, pk=pk, clinic=self.clinic) if pk else None

    def get(self, request, pk=None):
        FiscalIssuer.default_for(self.clinic)
        issuer = self.get_issuer(pk)
        form = FiscalIssuerForm(instance=issuer, clinic=self.clinic)
        return render(request, self.template_name, {'section': 'fiscal', 'form': form, 'issuer': issuer})

    def post(self, request, pk=None):
        FiscalIssuer.default_for(self.clinic)
        issuer = self.get_issuer(pk)
        form = FiscalIssuerForm(request.POST, instance=issuer, clinic=self.clinic)
        if not form.is_valid():
            return render(request, self.template_name, {'section': 'fiscal', 'form': form, 'issuer': issuer}, status=400)
        with transaction.atomic():
            obj = form.save(commit=False)
            obj.clinic = self.clinic
            if not FiscalIssuer.objects.filter(clinic=self.clinic).exclude(pk=obj.pk).exists():
                obj.is_default = True
            obj.save()
            for kind, name in ((InvoiceSeries.Kind.ORDINARY, 'ordinary_prefix'),
                               (InvoiceSeries.Kind.RECTIFYING, 'rectifying_prefix')):
                if form.fields[name].disabled:
                    continue
                series = obj.series.filter(kind=kind).first()
                prefix = form.cleaned_data[name]
                if series is None:
                    InvoiceSeries.objects.create(clinic=self.clinic, issuer=obj, kind=kind, prefix=prefix)
                elif series.prefix != prefix:
                    series.prefix = prefix
                    series.save(update_fields=['prefix', 'updated_at'])
        messages.success(request, f'Datos fiscales de {obj.legal_name} guardados.')
        return redirect('billing:fiscal-settings')


class FiscalIssuerDefaultView(AdminClinicMixin, View):
    http_method_names = ['post']

    def post(self, request, pk):
        issuer = get_object_or_404(FiscalIssuer, pk=pk, clinic=self.clinic)
        with transaction.atomic():
            for other in FiscalIssuer.objects.select_for_update().filter(clinic=self.clinic, is_default=True):
                if other.pk != issuer.pk:
                    other.is_default = False
                    other.save(update_fields=['is_default', 'updated_at'])
            issuer.is_default = True
            issuer.save(update_fields=['is_default', 'updated_at'])
        messages.success(request, f'{issuer.legal_name} es ahora el emisor por defecto.')
        return redirect('billing:fiscal-settings')


# ---------------------------------------------------------------------------
# Productos
# ---------------------------------------------------------------------------

class ProductListView(ClinicMixin, View):
    def get(self, request):
        products = Product.objects.filter(clinic=self.clinic).order_by('-is_active', 'name')
        return render(request, 'billing/product_list.html', {
            'section': 'products', 'products': products, 'can_manage': is_clinic_admin(request.user),
        })


class ProductFormView(AdminClinicMixin, View):
    template_name = 'billing/product_form.html'

    def get_product(self, pk):
        return get_object_or_404(Product, pk=pk, clinic=self.clinic) if pk else None

    def get(self, request, pk=None):
        product = self.get_product(pk)
        return render(request, self.template_name, {
            'section': 'products', 'form': ProductForm(instance=product), 'product': product,
        })

    def post(self, request, pk=None):
        product = self.get_product(pk)
        form = ProductForm(request.POST, instance=product)
        if not form.is_valid():
            return render(request, self.template_name, {
                'section': 'products', 'form': form, 'product': product,
            }, status=400)
        obj = form.save(commit=False)
        obj.clinic = self.clinic
        obj.save()
        messages.success(request, f'Producto «{obj.name}» guardado.')
        return redirect('billing:product-list')


class ProductDeleteView(AdminClinicMixin, View):
    http_method_names = ['post']

    def post(self, request, pk):
        product = get_object_or_404(Product, pk=pk, clinic=self.clinic)
        product.delete()
        messages.success(request, f'Producto «{product.name}» eliminado. Las facturas que lo llevan no cambian.')
        return redirect('billing:product-list')


# ---------------------------------------------------------------------------
# Sobre una factura
# ---------------------------------------------------------------------------

class InvoiceIssuerView(InvoiceActionMixin):
    """Cambia el emisor de un borrador (si la clínica tiene más de uno)."""

    def perform(self, request):
        invoice = self.object
        if not invoice.is_draft:
            messages.error(request, 'Solo se cambia el emisor de un borrador.')
            return self.back(request)
        issuer = get_object_or_404(FiscalIssuer, pk=request.POST.get('issuer'), clinic=invoice.clinic)
        invoice.issuer = issuer
        invoice.save(update_fields=['issuer', 'updated_at'])
        messages.success(request, f'La factura se emitirá a nombre de {issuer.legal_name}.')
        return self.back(request)


class InvoiceItemAddView(InvoiceActionMixin):
    """Añade un producto o un concepto libre a un borrador."""

    def perform(self, request):
        invoice = self.object
        form = InvoiceItemForm(request.POST, clinic=invoice.clinic)
        if not form.is_valid():
            messages.error(request, _first_error(form))
            return self.back(request)
        data = form.cleaned_data
        InvoiceItem.objects.create(
            invoice=invoice, product=data.get('product'), description=data['description'],
            quantity=data['quantity'], unit_price=data['unit_price'],
            vat_rate=data['vat_rate'], vat_exemption=data.get('vat_exemption') or '',
        )
        invoice.refresh_total()
        messages.success(request, f'Añadido «{data["description"]}» al borrador.')
        return self.back(request)


class InvoiceItemRemoveView(InvoiceActionMixin):
    def perform(self, request):
        invoice = self.object
        item = get_object_or_404(invoice.items, pk=self.kwargs['item_id'])
        item.delete()
        invoice.refresh_total()
        messages.success(request, 'Línea quitada del borrador.')
        return self.back(request)


class InvoiceRectifyView(ClinicAdminRequiredMixin, InvoiceActionMixin):
    """Emite una rectificativa que deja la factura sin efecto. Solo administradores."""

    def perform(self, request):
        form = RectifyForm(request.POST)
        if not form.is_valid():
            messages.error(request, _first_error(form))
            return self.back(request)
        rect = self.object.rectify(form.cleaned_data['reason'], created_by=_author_for(request.user))
        messages.success(
            request,
            f'Rectificativa {rect.number} emitida. Los procedimientos de {self.object.number} vuelven a '
            f'estar pendientes de facturar.',
        )
        return redirect('billing:invoice-detail', pk=rect.pk)


class PaymentRefundView(ClinicAdminRequiredMixin, InvoiceActionMixin):
    """Devuelve (parte de) un cobro de esta factura. Solo administradores: saca dinero."""

    def perform(self, request):
        invoice = self.object
        payment = get_object_or_404(Payment, pk=self.kwargs['payment_id'], invoice=invoice)
        form = RefundForm(request.POST)
        if not form.is_valid():
            messages.error(request, _first_error(form))
            return self.back(request)
        refund = payment.refund(
            form.cleaned_data['amount'], form.cleaned_data['method'],
            reason=form.cleaned_data.get('reason') or '', created_by=_author_for(request.user),
        )
        messages.success(request, f'Devolución {refund.refund_number} registrada: {refund.amount} €.')
        return self.back(request)


# ---------------------------------------------------------------------------
# Libro registro de facturas emitidas
# ---------------------------------------------------------------------------

class IssuedLedgerView(ClinicMixin, View):
    """Facturas emitidas del periodo, por tipo de IVA, con descarga en CSV."""

    def get_period(self, request):
        from django.http import Http404
        from django.utils import timezone

        from purchases.ledger import Period

        today = timezone.localdate()
        year = request.GET.get('year') or str(today.year)
        part = request.GET.get('part')
        if part is None:
            part = f'T{(today.month - 1) // 3 + 1}'
        try:
            return Period.parse(year, part), int(year), part
        except (ValueError, TypeError):
            raise Http404('Periodo no válido.') from None

    def get(self, request):
        from django.utils import timezone

        from billing import ledger
        from patients.templatetags.patient_extras import euros
        from purchases.views import LEDGER_PARTS

        period, year, part = self.get_period(request)
        invoices = list(ledger.invoices_for(self.clinic, period))
        rows = ledger.rows_for(invoices)
        summary = ledger.summarize(invoices, rows)
        this_year = timezone.localdate().year
        return render(request, 'billing/ledger.html', {
            'section': 'ledgers', 'period': period, 'year': year, 'part': part,
            'years': list(range(this_year, this_year - 6, -1)), 'parts': LEDGER_PARTS,
            'rows': rows, 'summary': summary, 'type_labels': ledger.TYPE_LABELS,
            'totals': [
                ('Facturas', summary.count),
                ('Base imponible', euros(summary.base)),
                ('IVA repercutido', euros(summary.vat)),
                ('Total', euros(summary.total)),
                ('Anuladas', summary.voided),
            ],
        })


class IssuedLedgerCsvView(IssuedLedgerView):
    def get(self, request):
        from django.http import HttpResponse

        from billing import ledger

        period, _, _ = self.get_period(request)
        rows = ledger.rows_for(ledger.invoices_for(self.clinic, period))
        response = HttpResponse(ledger.to_csv(rows), content_type='text/csv; charset=utf-8')
        response['Content-Disposition'] = f'attachment; filename="facturas-emitidas-{period.label}.csv"'
        response['Cache-Control'] = 'private, no-store'
        return response
