"""Panel de compras: documentos de proveedores (con lectura automática) y proveedores.

Sesión, cualquier usuario de la clínica (staff y administradores): recibir un
albarán y subirlo es trabajo de recepción tanto como del titular. Otra clínica es
un 404. Sin API REST: el agente (`Api-Key`) no llega aquí.
"""
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied
from django.db.models import Count, Q, Sum
from django.http import Http404, HttpResponse, HttpResponseRedirect
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django.views.generic import ListView

from audit.mixins import log_access
from audit.models import AccessLog
from core.managers import ProtectedRecordError
from purchases.extraction.preprocess import PreprocessError
from purchases.forms import (
    DocumentLineFormSet,
    OrderForm,
    OrderLineFormSet,
    ReviewForm,
    SupplierForm,
    UploadForm,
    lines_from_formset,
    lines_initial,
)
from purchases.models import PurchaseDocument, PurchaseOrder, Supplier
from purchases.orders import (
    LinkError,
    cancel_order,
    mark_received,
    mark_sent,
    order_mail_body,
    reopen_reception,
    save_order,
)
from purchases.services import (
    DuplicateDocument,
    DuplicateUpload,
    InvalidState,
    confirm_document,
    create_document,
    reopen_document,
    request_reprocess,
    save_review,
)

TABS = {
    'pending': ('Por revisar', Q(status__in=[
        PurchaseDocument.Status.UPLOADED, PurchaseDocument.Status.PROCESSING,
        PurchaseDocument.Status.REVIEW, PurchaseDocument.Status.FAILED,
    ])),
    'confirmed': ('Confirmados', Q(status=PurchaseDocument.Status.CONFIRMED)),
    'all': ('Todos', Q()),
}


class ClinicMemberMixin(LoginRequiredMixin):
    """Usuario con clínica. Un superusuario de la plataforma sin clínica no entra."""

    section = 'purchases'

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated and getattr(request.user, 'clinic_id', None) is None:
            raise PermissionDenied('Tu usuario no pertenece a ninguna clínica.')
        return super().dispatch(request, *args, **kwargs)

    @property
    def clinic(self):
        return self.request.user.clinic

    def get_document(self, pk):
        return get_object_or_404(
            PurchaseDocument.objects.select_related('supplier', 'clinic'), pk=pk, clinic=self.clinic,
        )


# ---------------------------------------------------------------------------
# Documentos
# ---------------------------------------------------------------------------

class DocumentListView(ClinicMemberMixin, ListView):
    """Bandeja de documentos. Mientras alguno se está leyendo, la tabla se refresca sola."""

    context_object_name = 'documents'
    paginate_by = 25

    def get_tab(self):
        tab = self.request.GET.get('tab', 'pending')
        return tab if tab in TABS else 'pending'

    def base_queryset(self):
        return PurchaseDocument.objects.filter(clinic=self.clinic)

    def get_queryset(self):
        qs = self.base_queryset().filter(TABS[self.get_tab()][1]).select_related('supplier')
        q = (self.request.GET.get('q') or '').strip()
        if q:
            qs = qs.filter(
                Q(document_number__icontains=q) | Q(supplier_name__icontains=q)
                | Q(supplier__name__icontains=q) | Q(supplier_tax_id__icontains=q)
            )
        supplier = self.request.GET.get('supplier')
        if supplier and supplier.isdigit():
            qs = qs.filter(supplier_id=int(supplier))
        kind = self.request.GET.get('kind')
        if kind in PurchaseDocument.Kind.values:
            qs = qs.filter(kind=kind)
        if self.request.GET.get('uninvoiced'):
            qs = qs.filter(kind=PurchaseDocument.Kind.DELIVERY_NOTE, invoice__isnull=True)
        if self.get_tab() == 'pending':
            return qs.order_by('created_at', 'pk')   # lo más antiguo primero: es una cola
        return qs.order_by('-issue_date', '-created_at', '-pk')

    def get_template_names(self):
        if self.request.GET.get('fragment'):
            return ['purchases/_document_table.html']
        return ['purchases/document_list.html']

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        base = self.base_queryset()
        counts = base.aggregate(**{key: Count('pk', filter=cond) for key, (_, cond) in TABS.items()})
        unpaid = base.filter(
            status=PurchaseDocument.Status.CONFIRMED, kind__in=PurchaseDocument.EXPENSE_KINDS,
            paid_on__isnull=True,
        ).aggregate(count=Count('pk'), total=Sum('total_amount'))
        uninvoiced = base.filter(
            kind=PurchaseDocument.Kind.DELIVERY_NOTE, status=PurchaseDocument.Status.CONFIRMED,
            invoice__isnull=True,
        ).count()
        supplier_id = self.request.GET.get('supplier')
        query = self.request.GET.copy()
        query.pop('fragment', None)
        query['fragment'] = '1'
        context.update({
            'fragment_query': query.urlencode(),
            'section': self.section,
            'tab': self.get_tab(),
            'tabs': [(key, label, counts[key]) for key, (label, _) in TABS.items()],
            'q': self.request.GET.get('q', ''),
            'kind': self.request.GET.get('kind', ''),
            'kinds': PurchaseDocument.Kind.choices,
            'filter_supplier': (
                Supplier.all_objects.filter(clinic=self.clinic, pk=supplier_id).first()
                if supplier_id and supplier_id.isdigit() else None
            ),
            'unpaid': unpaid,
            'uninvoiced_count': uninvoiced,
            'uninvoiced': bool(self.request.GET.get('uninvoiced')),
            'has_pending': any(doc.is_pending for doc in context['documents']),
            'upload_form': UploadForm(),
        })
        return context


class DocumentUploadView(ClinicMemberMixin, View):
    """Sube uno o varios archivos. Cada uno se valida por separado: uno malo no tumba al resto."""

    template_name = 'purchases/document_upload.html'

    def get(self, request):
        return render(request, self.template_name, {'form': UploadForm(), 'section': self.section})

    def post(self, request):
        form = UploadForm(request.POST, request.FILES)
        if not form.is_valid():
            return render(request, self.template_name, {'form': form, 'section': self.section}, status=400)

        created, rejected = [], []
        for upload in form.cleaned_data['files']:
            # El nombre solo se usa para el mensaje: no se guarda (puede llevar datos personales).
            name = upload.name
            try:
                created.append(create_document(clinic=self.clinic, user=request.user, content=upload.read()))
            except DuplicateUpload as exc:
                rejected.append((name, str(exc), exc.existing))
            except PreprocessError as exc:
                rejected.append((name, str(exc), None))

        if created:
            messages.success(
                request,
                f'{len(created)} documento{"s" if len(created) != 1 else ""} subido{"s" if len(created) != 1 else ""}. '
                'Se están leyendo; en unos segundos estarán listos para revisar.',
            )
        if rejected:
            return render(request, self.template_name, {
                'form': UploadForm(), 'section': self.section, 'rejected': rejected, 'created': created,
            }, status=200 if created else 400)
        if len(created) == 1:
            return redirect('purchases:document-detail', pk=created[0].pk)
        return redirect('purchases:document-list')


class DocumentDetailView(ClinicMemberMixin, View):
    """Revisión: el archivo a un lado y lo leído al otro. «Guardar» o «Confirmar»."""

    template_name = 'purchases/document_detail.html'

    def render_page(self, request, doc, form, status=200, lines_formset=None):
        if lines_formset is None and doc.is_editable:
            lines_formset = DocumentLineFormSet(initial=lines_initial(doc), prefix='lines')
        return render(request, self.template_name, {
            'section': self.section,
            'doc': doc,
            'form': form,
            'lines_formset': lines_formset,
            'issues_by_field': _issues_by_field(doc.issues),
            'field_confidence': _field_confidence(doc),
            'runs': doc.extraction_runs.all()[:5],
            'delivery_notes': doc.delivery_notes.all() if doc.is_invoice_like else [],
        }, status=status)

    def get(self, request, pk):
        doc = self.get_document(pk)
        form = ReviewForm(instance=doc, clinic=self.clinic)
        if not doc.is_editable:
            for field in form.fields.values():
                field.disabled = True
        return self.render_page(request, doc, form)

    def post(self, request, pk):
        doc = self.get_document(pk)
        if not doc.is_editable:
            messages.error(request, 'Este documento no se puede editar ahora.')
            return redirect('purchases:document-detail', pk=doc.pk)
        confirming = request.POST.get('action') == 'confirm'
        form = ReviewForm(request.POST, instance=doc, clinic=self.clinic, confirming=confirming)
        # Sin el formset en el POST (un cliente viejo, una prueba) las líneas no se tocan.
        lines_formset = None
        if 'lines-TOTAL_FORMS' in request.POST:
            lines_formset = DocumentLineFormSet(request.POST, prefix='lines')
        if not form.is_valid() or (lines_formset is not None and not lines_formset.is_valid()):
            return self.render_page(request, doc, form, status=400, lines_formset=lines_formset)
        doc = form.save(commit=False)
        if lines_formset is not None:
            doc.lines = lines_from_formset(lines_formset)
        links = form.links()
        received = form.received()
        try:
            if confirming:
                confirm_document(
                    doc, request.user, links, received=received,
                    order_complete=form.cleaned_data.get('order_complete', False),
                )
                messages.success(request, f'{doc} confirmado.')
                return redirect(_next_pending_url(doc) or reverse('purchases:document-list'))
            save_review(doc, links, received)
        except DuplicateDocument as exc:
            form.add_error('document_number', str(exc))
            return self.render_page(request, doc, form, status=400, lines_formset=lines_formset)
        except LinkError as exc:
            form.add_error(None, str(exc))
            return self.render_page(request, doc, form, status=400, lines_formset=lines_formset)
        except InvalidState as exc:
            messages.error(request, str(exc))
            return redirect('purchases:document-detail', pk=doc.pk)
        messages.success(request, 'Cambios guardados.')
        return redirect('purchases:document-detail', pk=doc.pk)


def _issues_by_field(issues):
    grouped = {}
    for issue in issues or []:
        grouped.setdefault(issue.get('field') or '', []).append(issue)
    return grouped


#: Qué confianza del OCR corresponde a cada campo del formulario.
CONFIDENCE_FIELDS = {
    'supplier_name': 'issuer', 'supplier_tax_id': 'issuer',
    'document_number': 'document_number',
    'issue_date': 'date', 'due_date': 'date',
    'base_amount': 'amounts', 'vat_amount': 'amounts', 'surcharge_amount': 'amounts',
    'withholding_amount': 'amounts', 'total_amount': 'total',
}


def _field_confidence(doc):
    """{campo: confianza 0-1} de lo que leyó el OCR; vacío si se rellenó a mano."""
    conf = doc.confidence or {}
    return {name: conf[key] for name, key in CONFIDENCE_FIELDS.items() if key in conf}


def _next_pending_url(doc):
    """Tras confirmar, el siguiente de la cola de revisión, si lo hay."""
    nxt = (
        PurchaseDocument.objects.filter(clinic_id=doc.clinic_id, status=PurchaseDocument.Status.REVIEW)
        .exclude(pk=doc.pk).order_by('created_at', 'pk').first()
    )
    return reverse('purchases:document-detail', args=[nxt.pk]) if nxt else None


@method_decorator(xframe_options_sameorigin, name='dispatch')
class DocumentFileView(ClinicMemberMixin, View):
    """Redirige al archivo en una URL firmada de vida corta. Django nunca lo sirve.

    Deja `AccessLog`: un albarán puede llevar el nombre de un paciente. Se permite
    enmarcarlo en la propia página de revisión (misma web), en ningún otro sitio.
    """

    def get(self, request, pk):
        doc = self.get_document(pk)
        log_access(
            action=AccessLog.Action.DOWNLOAD_ATTACHMENT, obj=doc, request=request,
            description='Archivo de un documento de compra',
        )
        response = HttpResponseRedirect(doc.file.url)
        response['Cache-Control'] = 'private, no-store, max-age=0'
        response['Referrer-Policy'] = 'no-referrer'
        return response


class DocumentActionView(ClinicMemberMixin, View):
    http_method_names = ['post']

    def post(self, request, pk):
        doc = self.get_document(pk)
        try:
            return self.perform(request, doc)
        except (InvalidState, ProtectedRecordError) as exc:
            messages.error(request, str(exc))
            return redirect('purchases:document-detail', pk=doc.pk)

    def perform(self, request, doc):
        raise NotImplementedError


class DocumentReprocessView(DocumentActionView):
    def perform(self, request, doc):
        request_reprocess(doc)
        messages.success(request, 'Volviendo a leer el documento.')
        return redirect('purchases:document-detail', pk=doc.pk)


class DocumentReopenView(DocumentActionView):
    def perform(self, request, doc):
        reopen_document(doc)
        messages.success(request, 'Documento reabierto: ya se puede corregir.')
        return redirect('purchases:document-detail', pk=doc.pk)


class DocumentDeleteView(DocumentActionView):
    def perform(self, request, doc):
        if not doc.can_be_deleted():
            raise InvalidState('Un documento confirmado no se elimina: primero reábrelo.')
        doc.delete()
        messages.success(request, 'Documento eliminado.')
        return redirect('purchases:document-list')


# ---------------------------------------------------------------------------
# Proveedores
# ---------------------------------------------------------------------------

class SupplierListView(ClinicMemberMixin, ListView):
    section = 'suppliers'
    template_name = 'purchases/supplier_list.html'
    context_object_name = 'suppliers'
    paginate_by = 50

    def get_queryset(self):
        qs = Supplier.objects.filter(clinic=self.clinic).annotate(
            documents_count=Count('documents', filter=Q(documents__deleted_at__isnull=True)),
            confirmed_total=Sum(
                'documents__total_amount',
                filter=Q(
                    documents__deleted_at__isnull=True,
                    documents__status=PurchaseDocument.Status.CONFIRMED,
                    documents__kind__in=PurchaseDocument.EXPENSE_KINDS,
                ),
            ),
        )
        q = (self.request.GET.get('q') or '').strip()
        if q:
            qs = qs.filter(Q(name__icontains=q) | Q(tax_id__icontains=q))
        return qs.order_by('name', 'pk')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update({'section': self.section, 'q': self.request.GET.get('q', '')})
        return context


class SupplierFormView(ClinicMemberMixin, View):
    section = 'suppliers'
    template_name = 'purchases/supplier_form.html'

    def get_supplier(self, pk):
        if pk is None:
            return None
        return get_object_or_404(Supplier, pk=pk, clinic=self.clinic)

    def get(self, request, pk=None):
        supplier = self.get_supplier(pk)
        form = SupplierForm(instance=supplier, clinic=self.clinic)
        return render(request, self.template_name, {'form': form, 'supplier': supplier, 'section': self.section})

    def post(self, request, pk=None):
        supplier = self.get_supplier(pk)
        form = SupplierForm(request.POST, instance=supplier, clinic=self.clinic)
        if not form.is_valid():
            return render(request, self.template_name, {
                'form': form, 'supplier': supplier, 'section': self.section,
            }, status=400)
        obj = form.save(commit=False)
        obj.clinic = self.clinic
        obj.save()
        messages.success(request, 'Proveedor guardado.')
        return redirect('purchases:supplier-list')


class SupplierDeleteView(ClinicMemberMixin, View):
    """Baja lógica: sus documentos siguen apuntándole y se siguen leyendo enteros."""

    http_method_names = ['post']

    def post(self, request, pk):
        supplier = get_object_or_404(Supplier, pk=pk, clinic=self.clinic)
        supplier.delete()
        messages.success(request, f'{supplier} dado de baja.')
        return redirect('purchases:supplier-list')


# ---------------------------------------------------------------------------
# Pedidos
# ---------------------------------------------------------------------------

ORDER_TABS = {
    'open': ('En curso', Q(status__in=[
        PurchaseOrder.Status.DRAFT, PurchaseOrder.Status.SENT, PurchaseOrder.Status.PARTIAL,
    ])),
    'received': ('Recibidos', Q(status=PurchaseOrder.Status.RECEIVED)),
    'cancelled': ('Cancelados', Q(status=PurchaseOrder.Status.CANCELLED)),
    'all': ('Todos', Q()),
}


class OrderMixin(ClinicMemberMixin):
    section = 'purchase_orders'
    def get_order(self, pk):
        return get_object_or_404(
            PurchaseOrder.objects.select_related('supplier', 'clinic'), pk=pk, clinic=self.clinic,
        )


class OrderListView(OrderMixin, ListView):
    template_name = 'purchases/order_list.html'
    context_object_name = 'orders'
    paginate_by = 25

    def get_tab(self):
        tab = self.request.GET.get('tab', 'open')
        return tab if tab in ORDER_TABS else 'open'

    def get_queryset(self):
        qs = PurchaseOrder.objects.filter(clinic=self.clinic).filter(ORDER_TABS[self.get_tab()][1])
        q = (self.request.GET.get('q') or '').strip()
        if q:
            qs = qs.filter(Q(number__icontains=q) | Q(supplier__name__icontains=q))
        return qs.select_related('supplier').annotate(
            lines_count=Count('lines', distinct=True),
            delivery_count=Count(
                'documents', distinct=True,
                filter=Q(documents__kind=PurchaseDocument.Kind.DELIVERY_NOTE, documents__deleted_at__isnull=True),
            ),
        ).order_by('-order_date', '-pk')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        base = PurchaseOrder.objects.filter(clinic=self.clinic)
        counts = base.aggregate(**{key: Count('pk', filter=cond) for key, (_, cond) in ORDER_TABS.items()})
        context.update({
            'section': self.section,
            'tab': self.get_tab(),
            'tabs': [(key, label, counts[key]) for key, (label, _) in ORDER_TABS.items()],
            'q': self.request.GET.get('q', ''),
        })
        return context


class OrderFormView(OrderMixin, View):
    """Alta y edición de un pedido en borrador, con sus líneas."""

    template_name = 'purchases/order_form.html'

    def render_page(self, request, order, form, formset, status=200):
        return render(request, self.template_name, {
            'section': self.section, 'order': order, 'form': form, 'formset': formset,
        }, status=status)

    def get(self, request, pk=None):
        order = self.get_order(pk) if pk else None
        if order and not order.is_editable:
            messages.error(request, 'Un pedido enviado no se edita.')
            return redirect('purchases:order-detail', pk=order.pk)
        initial = {}
        supplier_id = request.GET.get('supplier')
        if not order and supplier_id and supplier_id.isdigit():
            initial['supplier'] = supplier_id
        form = OrderForm(instance=order, clinic=self.clinic, initial=initial)
        formset = OrderLineFormSet(instance=order or PurchaseOrder(), prefix='lines')
        return self.render_page(request, order, form, formset)

    def post(self, request, pk=None):
        order = self.get_order(pk) if pk else None
        if order and not order.is_editable:
            messages.error(request, 'Un pedido enviado no se edita.')
            return redirect('purchases:order-detail', pk=order.pk)
        form = OrderForm(request.POST, instance=order, clinic=self.clinic)
        formset = OrderLineFormSet(request.POST, instance=order or PurchaseOrder(), prefix='lines')
        if not (form.is_valid() and formset.is_valid()):
            return self.render_page(request, order, form, formset, status=400)
        obj = form.save(commit=False)
        obj.clinic = self.clinic
        try:
            save_order(obj, formset, user=request.user)
        except LinkError as exc:
            messages.error(request, str(exc))
            return redirect('purchases:order-detail', pk=obj.pk)
        messages.success(request, f'{obj} guardado.')
        return redirect('purchases:order-detail', pk=obj.pk)


class OrderDetailView(OrderMixin, View):
    template_name = 'purchases/order_detail.html'

    def get(self, request, pk):
        from urllib.parse import quote

        order = self.get_order(pk)
        documents = order.documents.select_related('invoice').order_by('issue_date', 'pk')
        supplier_email = order.supplier.email
        mailto = ''
        if supplier_email:
            subject = f'Pedido {order.number} · {order.clinic.name}'
            mailto = f'mailto:{supplier_email}?subject={quote(subject)}&body={quote(order_mail_body(order))}'
        lines = list(order.lines.annotate(received_total=Sum(
            'received_lines__quantity',
            filter=Q(
                received_lines__document__status=PurchaseDocument.Status.CONFIRMED,
                received_lines__document__deleted_at__isnull=True,
            ),
        )))
        show_reception = order.status in (
            PurchaseOrder.Status.SENT, PurchaseOrder.Status.PARTIAL, PurchaseOrder.Status.RECEIVED,
        )
        return render(request, self.template_name, {
            'section': self.section,
            'order': order,
            'lines': lines,
            'show_reception': show_reception,
            'manual_incomplete': (
                order.status == PurchaseOrder.Status.RECEIVED and order.received_manually
                and any(line.pending_quantity for line in lines)
            ),
            'delivery_notes': [d for d in documents if d.is_delivery_note],
            'invoices': [d for d in documents if d.is_invoice_like],
            'mailto': mailto,
        })


class OrderPrintView(OrderMixin, View):
    """El pedido en una página para imprimir o guardar como PDF desde el navegador."""

    def get(self, request, pk):
        order = self.get_order(pk)
        return render(request, 'purchases/order_print.html', {
            'order': order, 'lines': order.lines.all(), 'clinic': order.clinic,
        })


class OrderActionView(OrderMixin, View):
    http_method_names = ['post']
    actions = {
        'enviado': (mark_sent, 'Pedido marcado como enviado.'),
        'recibido': (mark_received, 'Pedido dado por recibido.'),
        'reabrir': (reopen_reception, 'El pedido vuelve a esperar entregas.'),
        'cancelar': (cancel_order, 'Pedido cancelado.'),
    }

    def post(self, request, pk, action):
        order = self.get_order(pk)
        if action == 'eliminar':
            if not order.can_be_deleted():
                messages.error(request, 'Solo se elimina un pedido en borrador; si ya se envió, cancélalo.')
                return redirect('purchases:order-detail', pk=order.pk)
            order.delete()
            messages.success(request, f'{order} eliminado.')
            return redirect('purchases:order-list')
        if action not in self.actions:
            raise Http404
        func, message = self.actions[action]
        try:
            func(order)
        except LinkError as exc:
            messages.error(request, str(exc))
        else:
            messages.success(request, message)
        return redirect('purchases:order-detail', pk=order.pk)


# ---------------------------------------------------------------------------
# Libro registro de facturas recibidas
# ---------------------------------------------------------------------------

LEDGER_PARTS = [('T1', '1.er trimestre'), ('T2', '2.º trimestre'), ('T3', '3.er trimestre'), ('T4', '4.º trimestre'),
                ('', 'Año completo')] + [
    (str(m), name) for m, name in enumerate(
        ['Enero', 'Febrero', 'Marzo', 'Abril', 'Mayo', 'Junio', 'Julio', 'Agosto',
         'Septiembre', 'Octubre', 'Noviembre', 'Diciembre'], start=1)
]


class LedgerMixin(ClinicMemberMixin):
    section = 'purchase_ledger'

    def get_period(self, request):
        """Periodo pedido, o el trimestre en curso. Uno inválido es un 404, no un 500."""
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


class LedgerView(LedgerMixin, View):
    template_name = 'purchases/ledger.html'

    def get(self, request):
        from django.utils import timezone

        from patients.templatetags.patient_extras import euros
        from purchases import ledger

        period, year, part = self.get_period(request)
        documents = list(ledger.documents_for(self.clinic, period))
        rows = ledger.rows_for(documents)
        summary = ledger.summarize(documents, rows)
        pending = PurchaseDocument.objects.filter(
            clinic=self.clinic, kind__in=PurchaseDocument.EXPENSE_KINDS,
            status__in=[s for s in PurchaseDocument.Status if s != PurchaseDocument.Status.CONFIRMED],
            issue_date__gte=period.start, issue_date__lt=period.end,
        ).count()
        this_year = timezone.localdate().year
        return render(request, self.template_name, {
            'section': self.section,
            'period': period, 'year': year, 'part': part,
            'years': list(range(this_year, this_year - 6, -1)),
            'parts': LEDGER_PARTS,
            'rows': rows, 'summary': summary, 'pending_review': pending,
            'totals': [
                ('Facturas', summary.count),
                ('Base imponible', euros(summary.base)),
                ('IVA soportado', euros(summary.vat)),
                ('Retenciones', euros(summary.withholding)),
                ('Total', euros(summary.total)),
            ],
        })


class LedgerCsvView(LedgerMixin, View):
    def get(self, request):
        from purchases import ledger

        period, _, _ = self.get_period(request)
        rows = ledger.rows_for(ledger.documents_for(self.clinic, period))
        response = HttpResponse(ledger.to_csv(rows), content_type='text/csv; charset=utf-8')
        response['Content-Disposition'] = f'attachment; filename="facturas-recibidas-{period.label}.csv"'
        response['Cache-Control'] = 'private, no-store'
        return response
