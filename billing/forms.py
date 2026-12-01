"""Formularios de facturación.

Una factura de paciente **no se teclea**: se compone. Sus importes no los
escribe nadie —salen congelados de los procedimientos ya registrados— y su
número lo pone la serie de la clínica al emitir. Por eso este formulario solo
pregunta dos cosas: a quién se le factura y qué procedimientos entran.

Lo que NO es un campo, y no debe llegar a serlo:

- `total` — se calcula de las líneas (`refresh_total()`), y una vez emitida está
  congelado. Un campo editable dejaría cobrar un importe que no cuadra con nada.
- `number` e `issued_at` — los pone `issue()`. Teclear el número a mano rompería
  la serie correlativa, que es justo lo que no puede tener saltos.
- `frozen_*` — son copias que hace el modelo, no datos de entrada.
"""
from decimal import Decimal

from django import forms

from billing.filters import pending_procedures_for
from billing.models import FiscalIssuer, Payment, Product
from patients.models import Patient


def pending_for_patient(user, patient):
    """Procedimientos de `patient` que aún puede cobrar `user`.

    Se apoya en `pending_procedures_for()` —el mismo queryset que alimenta el KPI
    «pendiente de facturar»— y no en una consulta propia: si el panel dice que
    hay 450 € por cobrar, el formulario tiene que ofrecer exactamente esos, no
    una lista parecida. De ahí sale también el aislamiento por clínica.
    """
    from clinical.models import PerformedProcedure

    if patient is None:
        return PerformedProcedure.objects.none()
    return (
        pending_procedures_for(user)
        .filter(visit__episode__history__patient=patient)
        .order_by('performed_at', 'id')
    )


class PatientInvoiceForm(forms.Form):
    """Alta de una factura: paciente, procedimientos y si se emite ya.

    No es un `ModelForm` a propósito. Un `ModelForm` sobre `PatientInvoice`
    expondría campos que el modelo se reserva (`total`, `number`, `lines`) y
    dejaría la puerta abierta a que un `fields = '__all__'` de mañana los
    hiciera editables. Aquí solo existe lo que una persona decide.

    El queryset de `procedures` se acota al paciente **en el `__init__`**, con
    los datos que traiga el POST. Es la parte delicada: si se dejara abierto, un
    formulario manipulado podría enganchar a esta factura procedimientos de otro
    paciente o de otra clínica. Con el queryset acotado, un id que no esté en él
    es sencillamente inválido y Django lo rechaza solo.
    """

    patient = forms.ModelChoiceField(
        queryset=Patient.objects.none(),
        label='Paciente',
        empty_label='Selecciona un paciente',
        error_messages={'required': 'Elige a quién se le factura.'},
    )
    procedures = forms.ModelMultipleChoiceField(
        queryset=None,
        label='Procedimientos a facturar',
        widget=forms.CheckboxSelectMultiple,
        required=False,
        error_messages={
            'invalid_choice': 'Alguno de los procedimientos ya no está '
                              'disponible para facturar. Revisa la selección.',
        },
    )
    issue_now = forms.BooleanField(
        label='Emitir la factura al guardar',
        required=False,
        help_text='Al emitirla toma número, congela su importe y deja de poder '
                  'editarse. Si lo dejas sin marcar, se guarda como borrador.',
    )

    def __init__(self, *args, user, patient=None, can_issue=True, **kwargs):
        """`user` acota la clínica; `patient`, si viene, fija el destinatario.

        `can_issue` es si quien rellena el formulario puede emitir (los
        administradores). Sin permiso la casilla «emitir» **no existe** en el
        formulario, en vez de existir y ignorarse: lo que no se ofrece tampoco se
        puede forzar a mano en el POST, y la vista solo lee `issue_now` si está.

        `patient` llega cuando se factura desde la ficha de alguien concreto: en
        ese caso el campo se deja deshabilitado y su valor se impone en
        `clean_patient()`, para que un POST no pueda cambiarlo por el camino.
        """
        super().__init__(*args, **kwargs)
        self.user = user
        self.locked_patient = patient
        if not can_issue:
            del self.fields['issue_now']

        patients = Patient.objects.all()
        if user.clinic_id:
            patients = patients.filter(clinic=user.clinic)
        elif not user.is_superuser:
            patients = patients.none()
        self.fields['patient'].queryset = patients.order_by('last_name', 'first_name')

        if patient is not None:
            self.fields['patient'].initial = patient
            self.fields['patient'].disabled = True

        # El paciente que manda para acotar los procedimientos: el fijado por la
        # URL, o el que venga en el POST (una recarga del formulario con
        # errores tiene que seguir enseñando la lista correcta).
        self.selected_patient = patient or self._patient_from_data()
        self.fields['procedures'].queryset = pending_for_patient(
            user, self.selected_patient,
        )

    def _patient_from_data(self):
        """El paciente elegido en el POST, validado contra el queryset del campo."""
        if not self.is_bound:
            return None
        raw = self.data.get(self.add_prefix('patient'))
        if not raw:
            return None
        return self.fields['patient'].queryset.filter(pk=raw).first()

    def clean_patient(self):
        # Un campo `disabled` no se lee del POST, pero dejarlo explícito evita
        # que un cambio futuro en el widget abra el hueco sin que nadie lo note.
        if self.locked_patient is not None:
            return self.locked_patient
        return self.cleaned_data['patient']

    def clean(self):
        cleaned = super().clean()
        procedures = cleaned.get('procedures')

        # Emitir exige contenido: `issue()` lo rechazaría con `EmptyInvoice`, y
        # es mejor decirlo aquí que dejar reventar el guardado a medias.
        if cleaned.get('issue_now') and not procedures:
            self.add_error(
                'procedures',
                'Marca al menos un procedimiento: una factura vacía no se '
                'puede emitir. Si aún no sabes qué entra, guárdala como borrador.',
            )
        return cleaned


class InvoiceVoidForm(forms.Form):
    """Anulación de una factura emitida.

    El motivo es obligatorio aunque el modelo lo admita vacío: anular gasta un
    número de la serie para siempre y deja un documento sin efecto en el
    historial del paciente. Quien lo haga tiene que decir por qué, porque es lo
    único que explicará esa factura anulada dentro de tres años.
    """

    reason = forms.CharField(
        label='Motivo de la anulación',
        widget=forms.Textarea(attrs={'rows': 3}),
        max_length=500,
        error_messages={'required': 'Indica por qué se anula la factura.'},
    )


class PaymentForm(forms.Form):
    """Registro de un cobro contra una factura emitida.

    Es un `Form` plano y **no un `ModelForm`**, y esta vez no es solo por el
    mismo criterio que `PatientInvoiceForm`: un `ModelForm` aquí estaría roto.
    `Payment.clean()` llama a `_prepare_receipt()`, y ese método hace
    `select_for_update()` sobre la factura y toma número de la serie de recibos.
    Un `ModelForm` lo ejecutaría en `is_valid()` (vía `full_clean()`) y otra vez
    en `save()`, con tres consecuencias:

    - `select_for_update()` fuera de una transacción es `TransactionManagementError`,
      y el proyecto no usa `ATOMIC_REQUESTS`: las vistas corren en autocommit.
      Bajo pytest —que envuelve cada test en un `atomic`— eso **no se vería**:
      la suite pasaría y fallaría solo en el navegador.
    - un formulario que se valida y no llega a guardarse dejaría gastado un
      número de recibo, que es justo el hueco en la serie que no puede haber.
    - `InvoiceNotPayable` y `Overpayment` no son `ValidationError`, así que
      escaparían crudas de `is_valid()` en vez de convertirse en errores.

    Así que aquí solo se valida la **forma** de lo que se teclea: que el importe
    es un número positivo, que el método es uno de los cuatro y que la fecha se
    entiende. Que la factura admita el cobro y que no se pase del pendiente lo
    decide el modelo, una sola vez, en el `save()` del alta. Da igual por dónde
    entre el pago: las reglas son las mismas.
    """

    amount = forms.DecimalField(
        label='Importe cobrado',
        max_digits=10,
        decimal_places=2,
        min_value=Decimal('0.01'),
        # `localize` para aceptar «12,50»: el panel está en español y es lo que
        # teclea cualquiera. De paso hace que el widget sea `text` y no `number`,
        # que rechazaría la coma — mismo criterio que los campos de importe del
        # filtro del listado (ver `billing.filters._decimal_or_none`).
        localize=True,
        error_messages={
            'required': 'Indica cuánto se ha cobrado.',
            'invalid': 'El importe tiene que ser un número, por ejemplo 25,50.',
            'min_value': 'Un recibo de cero euros no prueba nada.',
        },
    )
    # NO hay `max_value` con lo pendiente: el tope de verdad es el `Overpayment`
    # del modelo, que lo comprueba con la fila de la factura bloqueada. Repetirlo
    # aquí sería una copia que puede quedarse obsoleta entre que se pinta el
    # formulario y se envía, y que además no protege de nada concurrente.
    method = forms.ChoiceField(
        label='Método de cobro',
        choices=Payment.Method.choices,
        error_messages={
            'required': 'Elige cómo entró el dinero.',
            'invalid_choice': 'Ese método de cobro no existe.',
        },
    )
    paid_at = forms.DateTimeField(
        label='Fecha del cobro',
        required=False,
        help_text='Déjala vacía si el dinero entra ahora mismo.',
        error_messages={'invalid': 'No se entiende esa fecha.'},
    )


# ---------------------------------------------------------------------------
# Base fiscal: emisores, productos, líneas libres, rectificar y devolver
# ---------------------------------------------------------------------------

_INPUT = (
    'block w-full rounded-xl border border-line-strong bg-surface px-4 py-2.5 text-sm text-content '
    'placeholder-content-faint shadow-sm transition focus:border-transparent focus:outline-none '
    'focus:ring-2 focus:ring-brand-500'
)


def _style(fields):
    for field in fields.values():
        if isinstance(field.widget, forms.CheckboxInput):
            field.widget.attrs.setdefault('class', 'h-4 w-4 rounded border-line-strong text-brand-600 focus:ring-brand-500')
        else:
            field.widget.attrs.setdefault('class', _INPUT)


class FiscalIssuerForm(forms.ModelForm):
    """Datos de un emisor y los prefijos de sus dos series.

    Un prefijo solo se cambia mientras su serie no ha numerado nada: cambiarlo
    después partiría la numeración correlativa.
    """

    ordinary_prefix = forms.CharField(label='Prefijo de la serie ordinaria', max_length=6)
    rectifying_prefix = forms.CharField(label='Prefijo de las rectificativas', max_length=6)

    class Meta:
        model = FiscalIssuer
        fields = ['legal_name', 'tax_id', 'address', 'postal_code', 'city', 'province', 'professional', 'invoice_note']
        widgets = {'invoice_note': forms.Textarea(attrs={'rows': 3})}

    def __init__(self, *args, clinic, **kwargs):
        from appointments.models import Professional
        from billing.models import InvoiceSeries

        super().__init__(*args, **kwargs)
        self.clinic = clinic
        self.fields['professional'].queryset = Professional.objects.filter(clinic=clinic)
        self.fields['professional'].required = False
        self.series = {}
        if self.instance.pk:
            for kind in (InvoiceSeries.Kind.ORDINARY, InvoiceSeries.Kind.RECTIFYING):
                series = self.instance.series.filter(kind=kind).first()
                self.series[kind] = series
            for kind, name in ((InvoiceSeries.Kind.ORDINARY, 'ordinary_prefix'),
                               (InvoiceSeries.Kind.RECTIFYING, 'rectifying_prefix')):
                series = self.series.get(kind)
                if series is not None:
                    self.fields[name].initial = series.prefix
                    if series.is_used:
                        self.fields[name].disabled = True
                        self.fields[name].help_text = 'Ya ha numerado facturas: no se cambia.'
        else:
            taken = set(InvoiceSeries.objects.filter(clinic=clinic).values_list('prefix', flat=True))
            for name, base in (('ordinary_prefix', 'F'), ('rectifying_prefix', 'R')):
                prefix, n = base, 2
                while prefix in taken:
                    prefix, n = f'{base}{n}', n + 1
                self.fields[name].initial = prefix
        _style(self.fields)

    def clean_tax_id(self):
        from purchases.tax_id import check_tax_id, clean_tax_id

        value = clean_tax_id(self.cleaned_data.get('tax_id'))
        if not value:
            raise forms.ValidationError('El NIF es obligatorio en una factura.')
        chk = check_tax_id(value)
        if chk is not None and chk.valid is False:
            raise forms.ValidationError('Este NIF no es válido: revisa el dígito de control.')
        clash = FiscalIssuer.objects.filter(clinic=self.clinic, tax_id=value)
        if self.instance.pk:
            clash = clash.exclude(pk=self.instance.pk)
        if clash.exists():
            raise forms.ValidationError('Ya hay un emisor con este NIF.')
        return value

    def _clean_prefix(self, name, kind):
        from billing.models import InvoiceSeries
        from billing.models.fiscal import PREFIX_VALIDATOR

        value = (self.cleaned_data.get(name) or '').strip().upper()
        PREFIX_VALIDATOR(value)
        clash = InvoiceSeries.objects.filter(clinic=self.clinic, prefix=value)
        own = self.series.get(kind)
        if own is not None:
            clash = clash.exclude(pk=own.pk)
        if clash.exists():
            raise forms.ValidationError('Ese prefijo ya lo usa otra serie de la clínica.')
        return value

    def clean_ordinary_prefix(self):
        from billing.models import InvoiceSeries

        return self._clean_prefix('ordinary_prefix', InvoiceSeries.Kind.ORDINARY)

    def clean_rectifying_prefix(self):
        from billing.models import InvoiceSeries

        return self._clean_prefix('rectifying_prefix', InvoiceSeries.Kind.RECTIFYING)

    def clean(self):
        data = super().clean()
        if data.get('ordinary_prefix') and data.get('ordinary_prefix') == data.get('rectifying_prefix'):
            self.add_error('rectifying_prefix', 'Las dos series necesitan prefijos distintos.')
        return data


class ProductForm(forms.ModelForm):
    class Meta:
        model = Product
        fields = ['name', 'price', 'vat_rate', 'vat_exemption', 'is_active']

    def __init__(self, *args, **kwargs):
        from billing import taxes

        super().__init__(*args, **kwargs)
        self.fields['vat_rate'] = forms.TypedChoiceField(
            label='IVA', choices=[(str(r), label) for r, label in taxes.VAT_RATE_CHOICES],
            coerce=Decimal,
        )
        # «21.00» de la base de datos tiene que marcar la opción «21».
        self.initial['vat_rate'] = (
            str(Decimal(self.instance.vat_rate).normalize()) if self.instance.pk else '21'
        )
        if not self.instance.pk:
            self.initial.setdefault('vat_exemption', '')
        self.fields['price'].localize = True
        self.fields['price'].widget = forms.TextInput(attrs={'inputmode': 'decimal'})
        _style(self.fields)

    def clean(self):
        from billing import taxes

        data = super().clean()
        error = taxes.validate_tax(data.get('vat_rate'), data.get('vat_exemption'))
        if error:
            self.add_error('vat_exemption', error)
        return data


class InvoiceItemForm(forms.Form):
    """Una línea de un borrador: un producto del catálogo o un concepto libre."""

    product = forms.ModelChoiceField(queryset=None, required=False, label='Producto', empty_label='— Concepto libre —')
    description = forms.CharField(label='Concepto', max_length=255, required=False)
    quantity = forms.DecimalField(label='Cantidad', min_value=Decimal('0.01'), max_digits=8, decimal_places=2,
                                  initial=1, localize=True)
    unit_price = forms.DecimalField(label='Precio (IVA incl.)', min_value=0, max_digits=10, decimal_places=2,
                                    required=False, localize=True)
    vat_rate = forms.TypedChoiceField(label='IVA', coerce=Decimal, required=False)
    vat_exemption = forms.ChoiceField(label='Exención', required=False)

    def __init__(self, *args, clinic, **kwargs):
        from billing import taxes

        super().__init__(*args, **kwargs)
        self.fields['product'].queryset = Product.objects.filter(clinic=clinic, is_active=True)
        self.fields['vat_rate'].choices = [(str(r), label) for r, label in taxes.VAT_RATE_CHOICES]
        self.fields['vat_exemption'].choices = taxes.Exemption.CHOICES
        _style(self.fields)

    def clean(self):
        from billing import taxes

        data = super().clean()
        product = data.get('product')
        if product is not None:
            # Del catálogo: manda el producto, salvo un precio tecleado (un descuento).
            data['description'] = data.get('description') or product.name
            if data.get('unit_price') is None:
                data['unit_price'] = product.price
            data['vat_rate'], data['vat_exemption'] = product.vat_rate, product.vat_exemption
            return data
        if not data.get('description'):
            self.add_error('description', 'Escribe el concepto o elige un producto.')
        if data.get('unit_price') is None:
            self.add_error('unit_price', 'Indica el precio.')
        rate = data.get('vat_rate') if data.get('vat_rate') is not None else Decimal('0')
        data['vat_rate'] = rate
        error = taxes.validate_tax(rate, data.get('vat_exemption') or '')
        if error:
            self.add_error('vat_exemption', error)
        return data


class RectifyForm(forms.Form):
    reason = forms.CharField(
        label='Motivo de la rectificación', widget=forms.Textarea(attrs={'rows': 3}), max_length=500,
        error_messages={'required': 'Indica por qué se rectifica la factura.'},
    )


class RefundForm(forms.Form):
    amount = forms.DecimalField(
        label='Importe a devolver', max_digits=10, decimal_places=2, min_value=Decimal('0.01'), localize=True,
        error_messages={'required': 'Indica cuánto se devuelve.', 'invalid': 'El importe tiene que ser un número.'},
    )
    method = forms.ChoiceField(label='Cómo se devuelve', choices=Payment.Method.choices)
    reason = forms.CharField(label='Motivo', max_length=500, required=False)
