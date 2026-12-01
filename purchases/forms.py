from django import forms
from django.conf import settings
from django.utils import timezone

from purchases.models import PurchaseDocument, PurchaseOrder, PurchaseOrderLine, Supplier
from purchases.tax_id import check_tax_id, clean_tax_id

INPUT_CLASS = (
    'block w-full rounded-xl border border-line-strong bg-surface px-4 py-2.5 text-sm text-content '
    'placeholder-content-faint shadow-sm transition focus:border-transparent focus:outline-none '
    'focus:ring-2 focus:ring-brand-500'
)


class MultipleFileInput(forms.ClearableFileInput):
    allow_multiple_selected = True


class MultipleFileField(forms.FileField):
    """Varios archivos en un solo campo (patrón de la documentación de Django)."""

    def __init__(self, *args, **kwargs):
        kwargs.setdefault('widget', MultipleFileInput(attrs={
            'accept': 'application/pdf,image/jpeg,image/png,image/webp',
        }))
        super().__init__(*args, **kwargs)

    def clean(self, data, initial=None):
        single = super().clean
        if isinstance(data, (list, tuple)):
            return [single(d, initial) for d in data]
        return [single(data, initial)] if data else []


class UploadForm(forms.Form):
    files = MultipleFileField(label='Archivos')

    def clean_files(self):
        files = self.cleaned_data['files']
        if not files:
            raise forms.ValidationError('Elige al menos un archivo.')
        limit = settings.PURCHASE_UPLOAD_MAX_FILES
        if len(files) > limit:
            raise forms.ValidationError(f'Sube como mucho {limit} archivos a la vez.')
        return files


def _styled(fields):
    for field in fields.values():
        if isinstance(field.widget, (forms.CheckboxInput, forms.CheckboxSelectMultiple)):
            field.widget.attrs.setdefault('class', 'h-4 w-4 rounded border-line-strong text-brand-600 focus:ring-brand-500')
            continue
        css = INPUT_CLASS
        if isinstance(field.widget, forms.Select):
            css += ' pr-10'
        field.widget.attrs.setdefault('class', css)


class ReviewForm(forms.ModelForm):
    """Lo que una persona revisa y corrige antes de confirmar.

    Con `confirming=True` se exige lo mínimo para que el documento cuente: proveedor,
    fecha y total (fecha y total solo en los tipos que son gasto).
    """

    class Meta:
        model = PurchaseDocument
        fields = [
            'kind', 'supplier', 'supplier_name', 'supplier_tax_id', 'document_number',
            'issue_date', 'due_date', 'base_amount', 'vat_amount', 'surcharge_amount',
            'withholding_amount', 'total_amount', 'paid_on', 'notes', 'order',
        ]
        widgets = {
            'issue_date': forms.DateInput(attrs={'type': 'date'}, format='%Y-%m-%d'),
            'due_date': forms.DateInput(attrs={'type': 'date'}, format='%Y-%m-%d'),
            'paid_on': forms.DateInput(attrs={'type': 'date'}, format='%Y-%m-%d'),
            'notes': forms.Textarea(attrs={'rows': 3}),
        }
        labels = {
            'supplier': 'Proveedor dado de alta',
            'supplier_name': 'Nombre del proveedor',
            'order': 'Pedido',
        }

    delivery_notes = forms.ModelMultipleChoiceField(
        label='Albaranes que cubre esta factura', required=False,
        queryset=PurchaseDocument.objects.none(), widget=forms.CheckboxSelectMultiple,
    )
    order_complete = forms.BooleanField(
        label='Con este albarán el pedido está completo', required=False,
    )

    def __init__(self, *args, clinic, confirming=False, **kwargs):
        from purchases.orders import (
            delivery_note_candidates,
            order_candidates,
            suggested_delivery_notes,
            suggested_order,
        )

        super().__init__(*args, **kwargs)
        doc = self.instance
        self.confirming = confirming
        self.fields['supplier'].queryset = Supplier.objects.filter(clinic=clinic)
        self.fields['supplier'].empty_label = '— Nuevo o sin elegir —'

        # Enlaces: candidatos calculados con lo que hay guardado; lo que propone el
        # OCR entra marcado de inicio, pero es la persona quien lo deja o lo quita.
        self.fields['order'].queryset = order_candidates(doc)
        self.fields['order'].empty_label = '— Sin pedido —'
        self.fields['order'].required = False
        self.suggested_order = None
        if not doc.order_id:
            self.suggested_order = suggested_order(doc)
            if self.suggested_order:
                self.initial['order'] = self.suggested_order.pk
        self.fields['delivery_notes'].queryset = delivery_note_candidates(doc)
        suggested = suggested_delivery_notes(doc)
        self.suggested_delivery_note_ids = {n.pk for n in suggested if n.invoice_id != doc.pk}
        self.initial['delivery_notes'] = [n.pk for n in suggested]
        self.initial.setdefault('order_complete', True)
        if not doc.links_to_order:
            del self.fields['order']
        if not doc.is_invoice_like:
            del self.fields['delivery_notes']
        if not doc.is_delivery_note:
            del self.fields['order_complete']
        for name in ('base_amount', 'vat_amount', 'surcharge_amount', 'withholding_amount', 'total_amount'):
            self.fields[name].widget.attrs.update({'inputmode': 'decimal', 'step': '0.01'})
        _styled(self.fields)

    def clean_supplier_tax_id(self):
        return clean_tax_id(self.cleaned_data.get('supplier_tax_id'))

    def clean(self):
        data = super().clean()
        kind = data.get('kind')
        # El tipo se puede cambiar en la revisión: los enlaces que no le tocan se ignoran.
        if kind not in (PurchaseDocument.Kind.INVOICE, PurchaseDocument.Kind.CREDIT_NOTE):
            data['delivery_notes'] = []
        if kind not in (PurchaseDocument.Kind.INVOICE, PurchaseDocument.Kind.CREDIT_NOTE,
                        PurchaseDocument.Kind.DELIVERY_NOTE):
            data['order'] = None
        if not self.confirming:
            return data
        if not (data.get('supplier') or data.get('supplier_name') or data.get('supplier_tax_id')):
            self.add_error('supplier_name', 'Indica el proveedor: elígelo o escribe su nombre.')
        if data.get('kind') in PurchaseDocument.EXPENSE_KINDS:
            if not data.get('issue_date'):
                self.add_error('issue_date', 'Hace falta la fecha para confirmar.')
            if data.get('total_amount') is None:
                self.add_error('total_amount', 'Hace falta el total para confirmar.')
        return data


    def links(self):
        from purchases.orders import Links

        return Links(
            order=self.cleaned_data.get('order'),
            delivery_notes=list(self.cleaned_data.get('delivery_notes') or []),
        )


class SupplierForm(forms.ModelForm):
    class Meta:
        model = Supplier
        fields = ['name', 'tax_id', 'email', 'phone', 'address', 'iban', 'notes']
        widgets = {'notes': forms.Textarea(attrs={'rows': 3})}

    def __init__(self, *args, clinic, **kwargs):
        super().__init__(*args, **kwargs)
        self.clinic = clinic
        _styled(self.fields)

    def clean_tax_id(self):
        value = clean_tax_id(self.cleaned_data.get('tax_id'))
        if not value:
            return value
        chk = check_tax_id(value)
        if chk is not None and chk.valid is False:
            raise forms.ValidationError('Este NIF/CIF no es válido: revisa el dígito de control.')
        clash = Supplier.objects.filter(clinic=self.clinic, tax_id=value)
        if self.instance.pk:
            clash = clash.exclude(pk=self.instance.pk)
        if clash.exists():
            raise forms.ValidationError('Ya hay un proveedor con este NIF/CIF.')
        return value


class OrderForm(forms.ModelForm):
    class Meta:
        model = PurchaseOrder
        fields = ['supplier', 'order_date', 'expected_date', 'notes']
        widgets = {
            'order_date': forms.DateInput(attrs={'type': 'date'}, format='%Y-%m-%d'),
            'expected_date': forms.DateInput(attrs={'type': 'date'}, format='%Y-%m-%d'),
            'notes': forms.Textarea(attrs={'rows': 3, 'placeholder': 'Se imprimen en el pedido'}),
        }

    def __init__(self, *args, clinic, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['supplier'].queryset = Supplier.objects.filter(clinic=clinic)
        self.fields['supplier'].empty_label = '— Elige un proveedor —'
        if not self.instance.pk:
            self.initial.setdefault('order_date', timezone.localdate())
        _styled(self.fields)

    def clean(self):
        data = super().clean()
        if data.get('order_date') and data.get('expected_date') and data['expected_date'] < data['order_date']:
            self.add_error('expected_date', 'La entrega prevista no puede ser anterior al pedido.')
        return data


class OrderLineForm(forms.ModelForm):
    class Meta:
        model = PurchaseOrderLine
        fields = ['description', 'reference', 'quantity', 'unit_price']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['quantity'].widget.attrs.update({'inputmode': 'decimal', 'step': '0.01', 'min': '0.01'})
        self.fields['unit_price'].widget.attrs.update({'inputmode': 'decimal', 'step': '0.01', 'min': '0'})
        self.fields['description'].widget.attrs['placeholder'] = 'Ej. Fieltro adhesivo 5 mm'
        _styled(self.fields)

    def clean_quantity(self):
        value = self.cleaned_data.get('quantity')
        if value is not None and value <= 0:
            raise forms.ValidationError('La cantidad tiene que ser mayor que cero.')
        return value


class BaseOrderLineFormSet(forms.BaseInlineFormSet):
    def clean(self):
        super().clean()
        alive = [f for f in self.forms if f.cleaned_data and not f.cleaned_data.get('DELETE')]
        if not alive:
            raise forms.ValidationError('Añade al menos una línea al pedido.')


OrderLineFormSet = forms.inlineformset_factory(
    PurchaseOrder, PurchaseOrderLine, form=OrderLineForm, formset=BaseOrderLineFormSet,
    extra=1, can_delete=True, max_num=100, validate_max=True,
)
