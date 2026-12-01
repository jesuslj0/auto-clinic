from django import forms
from django.conf import settings

from purchases.models import PurchaseDocument, Supplier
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
            'withholding_amount', 'total_amount', 'paid_on', 'notes',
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
        }

    def __init__(self, *args, clinic, confirming=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.confirming = confirming
        self.fields['supplier'].queryset = Supplier.objects.filter(clinic=clinic)
        self.fields['supplier'].empty_label = '— Nuevo o sin elegir —'
        for name in ('base_amount', 'vat_amount', 'surcharge_amount', 'withholding_amount', 'total_amount'):
            self.fields[name].widget.attrs.update({'inputmode': 'decimal', 'step': '0.01'})
        _styled(self.fields)

    def clean_supplier_tax_id(self):
        return clean_tax_id(self.cleaned_data.get('supplier_tax_id'))

    def clean(self):
        data = super().clean()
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
