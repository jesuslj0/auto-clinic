from datetime import datetime, timedelta
from datetime import time as time_of_day
from zoneinfo import ZoneInfo

from django import forms
from django.db.models import Q
from django.forms import inlineformset_factory
from django.utils import timezone

from appointments.models import (
    ClinicClosure,
    Professional,
    ProfessionalExtraHours,
    ProfessionalSchedule,
    ProfessionalTimeOff,
)
from core.models import User
from patients.models import Patient
from services.models import Service


# Campos de presentación y colegiación: los mismos en el edit del admin y en
# «Mi cuenta», con el mismo marcado (`appointments/partials/_professional_identity_fields.html`).
PROFESSIONAL_IDENTITY_FIELDS = [
    'title', 'bio', 'license_number', 'license_body',
    'contact_phone', 'specialties', 'education', 'years_experience', 'languages',
]
PROFESSIONAL_IDENTITY_LABELS = {
    'title': 'Tratamiento',
    'bio': 'Presentación',
    'license_number': 'Nº de colegiado',
    'license_body': 'Colegio profesional',
    'contact_phone': 'Teléfono profesional',
    'specialties': 'Especialidades',
    'education': 'Formación',
    'years_experience': 'Años de experiencia',
    'languages': 'Idiomas',
}
PROFESSIONAL_IDENTITY_HELP = {
    'bio': 'Unas líneas sobre experiencia y enfoque. Máximo 500 caracteres.',
    'license_body': 'Ej. Colegio Oficial de Podólogos de Madrid.',
    'contact_phone': 'Teléfono de trabajo para informes y facturas.',
    'specialties': 'Separadas por comas. Ej. Pie diabético, Ortopodología.',
    'education': 'Ej. Grado en Podología, Universidad Complutense.',
}
PROFESSIONAL_IDENTITY_WIDGETS = {
    'bio': forms.Textarea(attrs={'rows': 4, 'maxlength': 500}),
    'years_experience': forms.NumberInput(attrs={'min': 0, 'max': 70}),
}


def languages_field():
    """JSONField no ofrece una lista cerrada: se valida contra el catálogo."""
    return forms.MultipleChoiceField(
        choices=Professional.Language.choices, required=False,
        widget=forms.CheckboxSelectMultiple, label='Idiomas',
    )


def clean_years_experience(form):
    value = form.cleaned_data.get('years_experience')
    if value is not None and not 0 <= value <= 70:
        raise forms.ValidationError('Indica un valor entre 0 y 70.')
    return value


class ProfessionalForm(forms.ModelForm):
    languages = languages_field()

    def clean_years_experience(self):
        return clean_years_experience(self)

    class Meta:
        model = Professional
        fields = ['user', 'professional_type', *PROFESSIONAL_IDENTITY_FIELDS, 'services']
        labels = {
            'user': 'Usuario',
            'professional_type': 'Tipo de profesional',
            'services': 'Servicios que ofrece',
            **PROFESSIONAL_IDENTITY_LABELS,
        }
        help_texts = PROFESSIONAL_IDENTITY_HELP
        widgets = {
            'services': forms.SelectMultiple(attrs={'size': 8}),
            **PROFESSIONAL_IDENTITY_WIDGETS,
        }

    def __init__(self, *args, request_user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.request_user = request_user

        # Cada usuario tiene su ficha profesional (se crea con él): reasignarla a
        # otro usuario no tiene sentido. `disabled` hace que Django ignore lo que
        # llegue en el POST y use siempre el valor inicial.
        if self.instance.pk:
            self.fields['user'].disabled = True
            self.fields['user'].help_text = 'El usuario asociado a un profesional no se puede cambiar.'

        # Alcance de plataforma (todas las clínicas) solo sin usuario de contexto
        # o para un superusuario SIN clínica. Un superusuario con clínica queda
        # acotado a ella igual que el staff.
        if request_user is None or (request_user.is_superuser and not request_user.clinic_id):
            self.fields['user'].queryset = User.objects.order_by('first_name', 'last_name', 'email')
            self.fields['services'].queryset = Service.objects.order_by('name')
            return

        if not request_user.clinic_id:
            self.fields['user'].queryset = User.objects.none()
            self.fields['services'].queryset = Service.objects.none()
            return

        user_queryset = User.objects.filter(clinic=request_user.clinic)
        if self.instance.pk:
            user_queryset = user_queryset.filter(Q(professional_profile__isnull=True) | Q(pk=self.instance.user_id))
        else:
            user_queryset = user_queryset.filter(professional_profile__isnull=True)

        self.fields['user'].queryset = user_queryset.order_by('first_name', 'last_name', 'email')
        self.fields['services'].queryset = Service.objects.filter(clinic=request_user.clinic).order_by('name')

    def clean_user(self):
        user = self.cleaned_data['user']
        if self.request_user and self.request_user.clinic_id:
            if user.clinic_id != self.request_user.clinic_id:
                raise forms.ValidationError('El usuario seleccionado no pertenece a tu clínica.')
        return user


class ProfessionalProfileForm(forms.ModelForm):
    """Perfil editable por el propio profesional autenticado.

    Combina datos personales del User (nombre/apellidos) con los del
    Professional (foto, tipo, presentación, colegiación y servicios).
    """

    first_name = forms.CharField(label='Nombre', max_length=150, required=False)
    last_name = forms.CharField(label='Apellidos', max_length=150, required=False)
    languages = languages_field()

    def clean_years_experience(self):
        return clean_years_experience(self)

    class Meta:
        model = Professional
        fields = [
            'photo', 'first_name', 'last_name', 'professional_type',
            *PROFESSIONAL_IDENTITY_FIELDS, 'services', 'accepts_online_booking',
        ]
        labels = {
            'photo': 'Foto de perfil',
            'professional_type': 'Tipo de profesional',
            'services': 'Servicios que ofrece',
            'accepts_online_booking': 'Aceptar reservas online',
            **PROFESSIONAL_IDENTITY_LABELS,
        }
        help_texts = {
            **PROFESSIONAL_IDENTITY_HELP,
            # Lo que este flag significa de verdad, según `es_elegible()` en
            # `appointments/services.py`: apaga la vía pública, no al profesional.
            # Para eso está `is_active`, que decide la clínica y aquí no se toca.
            'accepts_online_booking': (
                'Si lo desactivas, el agente de WhatsApp dejará de ofrecerte '
                'a los pacientes. La clínica podrá seguir dándote citas a mano.'
            ),
        }
        widgets = {
            'photo': forms.ClearableFileInput(attrs={'accept': 'image/*'}),
            'services': forms.SelectMultiple(attrs={'size': 8}),
            **PROFESSIONAL_IDENTITY_WIDGETS,
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance and self.instance.user_id:
            self.fields['first_name'].initial = self.instance.user.first_name
            self.fields['last_name'].initial = self.instance.user.last_name

        if self.instance and self.instance.clinic_id:
            self.fields['services'].queryset = Service.objects.filter(
                clinic=self.instance.clinic
            ).order_by('name')
        else:
            self.fields['services'].queryset = Service.objects.none()

    def save(self, commit=True):
        professional = super().save(commit=commit)
        user = professional.user
        user.first_name = self.cleaned_data.get('first_name', '')
        user.last_name = self.cleaned_data.get('last_name', '')
        if commit:
            user.save(update_fields=['first_name', 'last_name'])
        return professional


def _end_at_from_form(cleaned, date, tz, scheduled_at, add_error):
    """`end_at` en UTC desde `end_time` (hora local de la clínica), o None si va vacía.

    La cita termina el mismo día que empieza, y después de empezar. Con None el
    service calcula el fin desde la duración del servicio.
    """
    end_time = cleaned.get('end_time')
    if not end_time:
        return None
    end_at = datetime.combine(date, end_time).replace(tzinfo=tz).astimezone(ZoneInfo('UTC'))
    if end_at <= scheduled_at:
        add_error('end_time', 'La hora de fin debe ser posterior a la de inicio.')
        return None
    return end_at


class AppointmentForm(forms.Form):
    """
    Alta manual de citas desde el panel.

    No incluye `clinic` (se inyecta desde request.user.clinic) ni `status`
    (la cita nace siempre 'pending' a través del service). La fecha y la hora
    se introducen en el timezone de la clínica y se convierten a UTC en clean().
    """

    # Primera visita: la cita se crea sin ficha, con el contacto de quien viene.
    # La ficha se abre después, cuando la clínica sabe que es su paciente (ver
    # `services.create_patient_from_appointment`).
    no_record = forms.BooleanField(label='Sin ficha de paciente', required=False)
    patient = forms.ModelChoiceField(
        queryset=Patient.objects.none(),
        label='Paciente',
        required=False,
        empty_label='— Selecciona un paciente —',
    )
    patient_name = forms.CharField(label='Nombre y apellidos', required=False, max_length=255)
    patient_phone = forms.CharField(label='Teléfono', required=False, max_length=32)
    contact_email = forms.EmailField(label='Correo electrónico', required=False)
    service = forms.ModelChoiceField(
        queryset=Service.objects.none(),
        label='Servicio',
        empty_label='— Selecciona un servicio —',
    )
    professional = forms.ModelChoiceField(
        queryset=Professional.objects.none(),
        label='Profesional',
        empty_label='— Selecciona un profesional —',
    )
    date = forms.DateField(
        label='Fecha',
        widget=forms.DateInput(attrs={'type': 'date'}),
    )
    time = forms.TimeField(
        label='Hora de inicio',
        widget=forms.TimeInput(attrs={'type': 'time'}),
    )
    # Opcional: vacía, la cita dura lo que el servicio (`booking_duration_minutes`).
    # Rellena, manda ella aunque difiera de la duración del servicio.
    end_time = forms.TimeField(
        label='Hora de fin',
        required=False,
        widget=forms.TimeInput(attrs={'type': 'time'}),
    )
    notes = forms.CharField(
        label='Notas',
        required=False,
        widget=forms.Textarea(attrs={'rows': 3}),
    )

    def __init__(self, *args, clinic=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.clinic = clinic

        if clinic is None:
            return

        self.fields['patient'].queryset = Patient.objects.filter(clinic=clinic, archived_at__isnull=True).order_by(
            'last_name', 'first_name'
        )
        self.fields['service'].queryset = Service.objects.filter(
            clinic=clinic, is_active=True
        ).order_by('name')
        self.fields['professional'].queryset = Professional.objects.filter(
            clinic=clinic, is_active=True
        ).select_related('user').order_by('user__first_name', 'user__last_name')

    def _clean_contact(self, cleaned):
        """Paciente con ficha, o contacto de una primera visita: una cosa u otra.

        Con «sin ficha» se descarta el paciente que pudiera haber quedado
        elegido en el desplegable y se exige nombre y un teléfono válido (se
        guarda en E.164, que es lo que une la cita con la ficha después).
        """
        from patients.services import normalize_phone

        if not cleaned.get('no_record'):
            cleaned['patient_name'] = cleaned['patient_phone'] = cleaned['contact_email'] = ''
            if not cleaned.get('patient') and 'patient' not in self.errors:
                self.add_error('patient', 'Selecciona un paciente o marca la cita como sin ficha.')
            return

        cleaned['patient'] = None
        name = (cleaned.get('patient_name') or '').strip()
        cleaned['patient_name'] = name
        if not name:
            self.add_error('patient_name', 'Indica el nombre de quien viene.')
        phone = (cleaned.get('patient_phone') or '').strip()
        if not phone:
            self.add_error('patient_phone', 'Indica un teléfono de contacto.')
        else:
            try:
                cleaned['patient_phone'] = normalize_phone(phone)
            except ValueError as exc:
                self.add_error('patient_phone', str(exc))

    def clean(self):
        cleaned = super().clean()
        self._clean_contact(cleaned)
        date = cleaned.get('date')
        time_value = cleaned.get('time')

        if date and time_value:
            tz = ZoneInfo(self.clinic.timezone) if self.clinic else timezone.get_current_timezone()
            local_dt = datetime.combine(date, time_value).replace(tzinfo=tz)
            scheduled_at = local_dt.astimezone(ZoneInfo('UTC'))

            if scheduled_at < timezone.now():
                raise forms.ValidationError(
                    {'date': 'La cita no puede programarse en el pasado.'}
                )

            cleaned['scheduled_at'] = scheduled_at
            cleaned['end_at'] = _end_at_from_form(cleaned, date, tz, scheduled_at, self.add_error)

        return cleaned


class AppointmentEditForm(forms.Form):
    """Modificar una cita viva desde el panel: servicio, profesional, fecha, hora y notas.

    El paciente no se edita (cuelga historia clínica y facturación). La hora se
    introduce en el timezone de la clínica y se convierte a UTC en `clean()`.

    Los desplegables ofrecen lo activo **más lo que la cita ya tiene**: un servicio
    retirado o un profesional dado de baja no puede dejar la cita sin poder
    guardarse por una nota.
    """

    service = forms.ModelChoiceField(
        queryset=Service.objects.none(), label='Servicio', empty_label='— Selecciona un servicio —',
    )
    professional = forms.ModelChoiceField(
        queryset=Professional.objects.none(), label='Profesional',
        empty_label='— Selecciona un profesional —',
    )
    date = forms.DateField(label='Fecha', widget=forms.DateInput(attrs={'type': 'date'}))
    time = forms.TimeField(label='Hora de inicio', widget=forms.TimeInput(attrs={'type': 'time'}))
    end_time = forms.TimeField(
        label='Hora de fin', required=False, widget=forms.TimeInput(attrs={'type': 'time'}),
    )
    notes = forms.CharField(label='Notas', required=False, widget=forms.Textarea(attrs={'rows': 3}))
    notify_patient = forms.BooleanField(
        label='Avisar al paciente por WhatsApp', required=False, initial=True,
    )

    def __init__(self, *args, appointment, **kwargs):
        self.appointment = appointment
        clinic = appointment.clinic
        self.clinic = clinic
        self.tz = ZoneInfo(clinic.timezone)
        local = appointment.scheduled_at.astimezone(self.tz)
        initial = {
            'service': appointment.service_id,
            'professional': appointment.professional_id,
            'date': local.date(),
            'time': local.time().replace(second=0, microsecond=0),
            'end_time': appointment.get_end_datetime().astimezone(self.tz).time().replace(second=0, microsecond=0),
            'notes': appointment.notes,
            'notify_patient': True,
            **kwargs.pop('initial', {}),
        }
        super().__init__(*args, initial=initial, **kwargs)

        self.fields['service'].queryset = Service.objects.filter(
            Q(is_active=True) | Q(pk=appointment.service_id), clinic=clinic,
        ).order_by('name')
        self.fields['professional'].queryset = Professional.objects.filter(
            Q(is_active=True) | Q(pk=appointment.professional_id), clinic=clinic,
        ).select_related('user').order_by('user__first_name', 'user__last_name')

    def clean(self):
        cleaned = super().clean()
        date, time_value = cleaned.get('date'), cleaned.get('time')
        if date and time_value:
            scheduled_at = datetime.combine(date, time_value).replace(tzinfo=self.tz).astimezone(
                ZoneInfo('UTC')
            )
            # El formulario enseña la hora redondeada al minuto, pero una cita puede
            # tener segundos (la creó la API o el agente). Reenviar esa misma hora no
            # es moverla: sin esto, guardar solo una nota la daría por movida y
            # avisaría al paciente de un cambio que no existe.
            current = self.appointment.scheduled_at.astimezone(self.tz)
            if (date, time_value) == (current.date(), current.time().replace(second=0, microsecond=0)):
                scheduled_at = self.appointment.scheduled_at
            # Una cita de hoy a la que solo se le cambia una nota no puede fallar por
            # estar ya «en el pasado»: solo importa si la hora se mueve.
            if scheduled_at != self.appointment.scheduled_at and scheduled_at < timezone.now():
                raise forms.ValidationError({'date': 'La cita no puede programarse en el pasado.'})
            cleaned['scheduled_at'] = scheduled_at

            # Igual que con la hora de inicio: reenviar el mismo fin que ya tenía (a
            # minuto) no es cambiarlo, así una nota no recalcula ni pisa segundos.
            current_end = self.appointment.get_end_datetime().astimezone(self.tz)
            if cleaned.get('end_time') == current_end.time().replace(second=0, microsecond=0) and \
                    date == current_end.date():
                cleaned['end_at'] = self.appointment.get_end_datetime()
            else:
                cleaned['end_at'] = _end_at_from_form(cleaned, date, self.tz, scheduled_at, self.add_error)
        return cleaned


# ---------------------------------------------------------------------------
# Horario recurrente y ausencias del profesional (inline formsets del edit)
# ---------------------------------------------------------------------------
#
# Ambos cuelgan del edit de un profesional YA existente, así que su clínica —y
# por tanto su timezone— se conoce sin ambigüedad. Ver `ProfessionalUpdateView`.

# Clase de input compartida con el resto del panel, para que las filas de los
# formsets no desentonen con el form del profesional. Vive aquí (y no repetida en
# el template) para poder usar `{{ campo }}` directo y que el widget ya venga
# estilizado.
_FIELD_CLASS = (
    'block w-full rounded-xl border border-line-strong bg-surface px-3 py-2 text-sm '
    'text-content shadow-sm focus:border-transparent focus:outline-none '
    'focus:ring-2 focus:ring-brand-500 transition'
)


class RemovableRowMixin:
    """Estado de «quitado» de una fila de un inline formset, para la plantilla.

    Quitar una fila en pantalla marca su `DELETE`; el borrado real ocurre al
    guardar. Si el envío vuelve con errores, la fila sigue marcada. Una fila ya
    guardada se enseña atenuada, con «Deshacer», para poder recuperarla: borrar
    es irreversible. Una que solo existía en pantalla no tiene nada que
    recuperar y se oculta. Lo usan el horario semanal y las ausencias.
    """

    @property
    def is_marked_for_deletion(self):
        return bool(self.is_bound and 'DELETE' in self.fields and self['DELETE'].value())

    @property
    def removed_existing(self):
        """Fila guardada que se ha quitado y aún puede recuperarse."""
        return self.is_marked_for_deletion and self.instance.pk is not None

    @property
    def removed_new(self):
        """Fila nueva que se ha quitado: no existe en la base de datos, se oculta."""
        return self.is_marked_for_deletion and self.instance.pk is None


class ProfessionalScheduleForm(RemovableRowMixin, forms.ModelForm):
    """Un tramo del horario semanal. `start_time`/`end_time` son hora LOCAL.

    No hay conversión de zona horaria: un horario recurrente no tiene UTC (ver el
    docstring de `ProfessionalSchedule`). La materialización a instantes absolutos
    ocurre en `services.py`, no aquí.
    """

    class Meta:
        model = ProfessionalSchedule
        fields = ['day_of_week', 'start_time', 'end_time', 'is_active']
        # Las etiquetas salen en los errores de cada tramo («Desde: …»); sin
        # ellas Django usaría el nombre del campo en inglés («Start time: …»).
        labels = {
            'day_of_week': 'Día',
            'start_time': 'Desde',
            'end_time': 'Hasta',
            'is_active': 'Activo',
        }
        widgets = {
            'day_of_week': forms.Select(attrs={'class': _FIELD_CLASS}),
            'start_time': forms.TimeInput(format='%H:%M', attrs={'type': 'time', 'class': _FIELD_CLASS}),
            'end_time': forms.TimeInput(format='%H:%M', attrs={'type': 'time', 'class': _FIELD_CLASS}),
            'is_active': forms.CheckboxInput(
                attrs={'class': 'h-4 w-4 rounded border-line-strong text-brand-600 focus:ring-brand-500'}
            ),
        }

    @property
    def removal_summary(self):
        """Qué se pierde al quitarlo, para el aviso: «09:00 – 14:00»."""
        instance = self.instance
        if instance.start_time is None or instance.end_time is None:
            return ''
        return f'{instance.start_time:%H:%M} – {instance.end_time:%H:%M}'


class BaseScheduleFormSet(forms.BaseInlineFormSet):
    """Detecta solapamientos ENTRE las filas del propio POST.

    `ProfessionalSchedule.clean()` valida contra lo ya guardado en BD, pero durante
    `is_valid()` ninguna fila nueva está aún en BD, así que dos tramos nuevos que
    se pisan pasarían su validación individual. Este `clean()` cierra ese hueco.
    """

    # -- Presentación por días ---------------------------------------------
    #
    # El formset es una lista plana de tramos, y así se guarda y se valida; solo
    # la pantalla los agrupa por día (siete bloques con sus tramos al lado). Se
    # agrupa por el valor del campo —lo guardado, o lo enviado si el formulario
    # vuelve con errores—, de modo que una fila recién añadida o movida de día
    # cae en su bloque al repintar.

    @staticmethod
    def _day_of(form):
        """El día del tramo como entero, o `None` si no es uno de los siete."""
        try:
            day = int(form['day_of_week'].value())
        except (TypeError, ValueError):
            return None
        return day if day in dict(ProfessionalSchedule.DayOfWeek.choices) else None

    @property
    def week(self):
        """Los siete días, de lunes a domingo, cada uno con sus tramos.

        `live` cuenta los tramos que se ven: uno marcado para borrar sigue en el
        formset (se borra al guardar) pero no debe impedir enseñar «sin atención».
        """
        groups = {value: [] for value, _ in ProfessionalSchedule.DayOfWeek.choices}
        for form in self.forms:
            day = self._day_of(form)
            if day is not None:
                groups[day].append(form)
        return [
            {
                'value': value,
                'label': label,
                'forms': groups[value],
                'live': sum(1 for form in groups[value] if not form.is_marked_for_deletion),
            }
            for value, label in ProfessionalSchedule.DayOfWeek.choices
        ]

    @property
    def stray_forms(self):
        """Tramos sin un día válido (un POST manipulado): no se pierden en silencio.

        Se enseñan aparte, con su desplegable de día, para que el error de
        validación tenga dónde leerse.
        """
        return [form for form in self.forms if self._day_of(form) is None]

    def clean(self):
        super().clean()
        if any(self.errors):
            return

        tramos = []
        for form in self.forms:
            if not form.cleaned_data or form.cleaned_data.get('DELETE'):
                continue
            dia = form.cleaned_data.get('day_of_week')
            inicio = form.cleaned_data.get('start_time')
            fin = form.cleaned_data.get('end_time')
            if dia is None or inicio is None or fin is None:
                continue
            for otro_dia, otro_inicio, otro_fin in tramos:
                if dia == otro_dia and inicio < otro_fin and fin > otro_inicio:
                    raise forms.ValidationError(
                        'Hay dos tramos que se solapan el mismo día. Revísalos.'
                    )
            tramos.append((dia, inicio, fin))


class ProfessionalTimeOffForm(RemovableRowMixin, forms.ModelForm):
    """Una ausencia puntual. `starts_at`/`ends_at` son instantes en UTC.

    El staff los teclea en hora LOCAL de la clínica; aquí se convierte a UTC al
    guardar y de vuelta a local al mostrar. Misma responsabilidad que
    `AppointmentForm`: la BD guarda UTC, la UI habla en hora de la clínica.
    """

    class Meta:
        model = ProfessionalTimeOff
        fields = ['starts_at', 'ends_at', 'reason', 'note']
        # Salen en los errores de cada fila («Hasta: …»); sin etiquetas Django
        # usaría el nombre del campo en inglés («Ends at: …»).
        labels = {
            'starts_at': 'Desde',
            'ends_at': 'Hasta',
            'reason': 'Motivo',
            'note': 'Nota',
        }
        widgets = {
            'starts_at': forms.DateTimeInput(attrs={'type': 'datetime-local', 'class': _FIELD_CLASS}),
            'ends_at': forms.DateTimeInput(attrs={'type': 'datetime-local', 'class': _FIELD_CLASS}),
            'reason': forms.Select(attrs={'class': _FIELD_CLASS}),
            'note': forms.TextInput(attrs={'placeholder': 'Opcional', 'class': _FIELD_CLASS}),
        }

    def __init__(self, *args, clinic_tz=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.clinic_tz = clinic_tz or ZoneInfo(timezone.get_current_timezone_name())
        # El input datetime-local no lleva zona: acepta 'YYYY-MM-DDTHH:MM'.
        for campo in ('starts_at', 'ends_at'):
            self.fields[campo].input_formats = ['%Y-%m-%dT%H:%M', '%Y-%m-%dT%H:%M:%S']

        # Prellenar en hora local: la instancia guarda UTC, el widget muestra local.
        if self.instance and self.instance.pk:
            for campo in ('starts_at', 'ends_at'):
                valor = getattr(self.instance, campo)
                if valor:
                    self.initial[campo] = valor.astimezone(self.clinic_tz).strftime('%Y-%m-%dT%H:%M')

    @property
    def removal_summary(self):
        """Qué se pierde al quitarla, en hora local: «01/07/2026 09:00 – 15/07/2026 20:00 · Vacaciones»."""
        instance = self.instance
        if instance.starts_at is None or instance.ends_at is None:
            return ''
        start = instance.starts_at.astimezone(self.clinic_tz)
        end = instance.ends_at.astimezone(self.clinic_tz)
        return f'{start:%d/%m/%Y %H:%M} – {end:%d/%m/%Y %H:%M} · {instance.get_reason_display()}'

    def _to_utc(self, valor):
        """Interpreta un datetime naive del input como hora local y lo pasa a UTC."""
        if valor and timezone.is_naive(valor):
            return valor.replace(tzinfo=self.clinic_tz).astimezone(ZoneInfo('UTC'))
        return valor

    def clean_starts_at(self):
        return self._to_utc(self.cleaned_data.get('starts_at'))

    def clean_ends_at(self):
        ends_at = self._to_utc(self.cleaned_data.get('ends_at'))
        if ends_at is None:
            return ends_at
        # Un periodo que ya ha acabado no bloquea nada y solo ensucia la lista. Se mira el FIN,
        # no el inicio: una baja que empezó ayer y sigue sí se puede registrar hoy.
        # Una fila ya guardada cuyo fin no se toca no se vuelve a juzgar: si no, guardar el
        # horario con una ausencia antigua en la lista fallaría siempre. (No se usa
        # `changed_data`: el valor inicial de estos campos es un texto en hora local, y
        # contra un datetime siempre saldría «cambiado».)
        if self.instance.pk and self.instance.ends_at == ends_at:
            return ends_at
        if ends_at <= timezone.now():
            raise forms.ValidationError('Ese periodo ya ha pasado.')
        return ends_at

    @property
    def booked_appointments(self):
        """Citas vivas de esta persona que ya caen dentro de la ausencia, para avisar.

        Solo de una ausencia guardada y aún no terminada. Crear una ausencia NO toca las
        citas que hubiera dentro: este aviso es para que quien la crea decida qué hacer con
        cada paciente. Una ausencia sin guardar no cuenta (todavía no bloquea nada).
        """
        instance = self.instance
        if (
            not instance.pk or instance.starts_at is None or instance.ends_at is None
            or instance.ends_at <= timezone.now()
        ):
            return None
        from appointments.services import live_appointments_between

        professional = instance.professional
        return live_appointments_between(
            professional.clinic, instance.starts_at, instance.ends_at, professional=professional,
        )

    @property
    def booked_count(self) -> int:
        appointments = self.booked_appointments
        return appointments.count() if appointments is not None else 0

    @property
    def booked_list_url(self) -> str:
        """El listado de citas de esos días, de esa persona."""
        from appointments.filters import list_url_between

        instance = self.instance
        return list_url_between(instance.starts_at, instance.ends_at, professional_id=instance.professional_id)


#: Hasta dónde se puede programar una ampliación. Como el tope de un cierre: más allá es
#: casi seguro un año mal tecleado.
MAX_EXTRA_HOURS_DAYS_AHEAD = 366


class ProfessionalExtraHoursForm(RemovableRowMixin, forms.ModelForm):
    """Una ampliación de horario de un día. Día y horas son LOCALES de la clínica.

    Como un tramo del horario semanal (`ProfessionalScheduleForm`), no hay conversión
    a UTC: «el jueves 8 de 20:00 a 21:00» no es un instante hasta que se comprueba una
    cita. Solo se piden fechas que no hayan pasado (una ampliación ya vivida no sirve
    para nada), y no más de un año vista.
    """

    class Meta:
        model = ProfessionalExtraHours
        fields = ['date', 'start_time', 'end_time', 'note']
        # Salen en los errores de cada fila («Día: …»); sin etiquetas Django usaría
        # el nombre del campo en inglés.
        labels = {
            'date': 'Día',
            'start_time': 'Desde',
            'end_time': 'Hasta',
            'note': 'Nota',
        }
        widgets = {
            'date': forms.DateInput(format='%Y-%m-%d', attrs={'type': 'date', 'class': _FIELD_CLASS}),
            'start_time': forms.TimeInput(format='%H:%M', attrs={'type': 'time', 'class': _FIELD_CLASS}),
            'end_time': forms.TimeInput(format='%H:%M', attrs={'type': 'time', 'class': _FIELD_CLASS}),
            'note': forms.TextInput(attrs={'placeholder': 'Opcional', 'class': _FIELD_CLASS}),
        }

    def __init__(self, *args, clinic_tz=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.clinic_tz = clinic_tz or ZoneInfo(timezone.get_current_timezone_name())

    def clean_date(self):
        day = self.cleaned_data.get('date')
        if day is None:
            return day
        # Una fila ya guardada cuyo día no se toca no se vuelve a juzgar: si no, no se
        # podría cambiar la nota de una ampliación que está ocurriendo hoy.
        if self.instance.pk and 'date' not in self.changed_data:
            return day
        today = datetime.now(self.clinic_tz).date()
        if day < today:
            raise forms.ValidationError('Ese día ya ha pasado.')
        if day > today + timedelta(days=MAX_EXTRA_HOURS_DAYS_AHEAD):
            raise forms.ValidationError('Ese día queda demasiado lejos. Revisa el año.')
        return day

    @property
    def removal_summary(self):
        """Qué se pierde al quitarla: «08/01/2026 · 20:00 – 21:00»."""
        instance = self.instance
        if instance.date is None or instance.start_time is None or instance.end_time is None:
            return ''
        return f'{instance.date:%d/%m/%Y} · {instance.start_time:%H:%M} – {instance.end_time:%H:%M}'


class BaseExtraHoursFormSet(forms.BaseInlineFormSet):
    """Detecta solapamientos ENTRE las filas del propio POST, como `BaseScheduleFormSet`.

    `ProfessionalExtraHours.clean()` mira lo ya guardado, pero durante `is_valid()` las
    filas nuevas aún no están en la base: dos ampliaciones nuevas del mismo día que se
    pisan pasarían su validación individual.
    """

    def clean(self):
        super().clean()
        if any(self.errors):
            return

        tramos = []
        for form in self.forms:
            if not form.cleaned_data or form.cleaned_data.get('DELETE'):
                continue
            dia = form.cleaned_data.get('date')
            inicio = form.cleaned_data.get('start_time')
            fin = form.cleaned_data.get('end_time')
            if dia is None or inicio is None or fin is None:
                continue
            for otro_dia, otro_inicio, otro_fin in tramos:
                if dia == otro_dia and inicio < otro_fin and fin > otro_inicio:
                    raise forms.ValidationError(
                        'Hay dos ampliaciones que se solapan el mismo día. Revísalas.'
                    )
            tramos.append((dia, inicio, fin))


#: Tope de un cierre. Un año de cierre es casi seguro un error al teclear el año;
#: mejor avisar que dejar la clínica sin poder reservar nada durante años.
MAX_CLOSURE_DAYS = 366


class ClinicClosureForm(forms.Form):
    """Cierre de la clínica, tecleado en fechas y —si hace falta— horas de la clínica.

    Tres usos, y la pantalla los explica:

      - «Cerrar el 24 de diciembre»: solo «Desde».
      - «Cerrar del 5 al 20 de agosto»: «Desde» y «Hasta», sin horas.
      - «Cerrar el martes de 14:00 a 15:00»: «Desde» y las dos horas.

    Con horas el cierre es de **un solo día**. Si se admitiera «del 5 al 7 de 14:00 a
    15:00», no habría forma de saber si quien lo teclea quiere esa hora cada día o un
    único tramo seguido de dos días; es mejor negarse que adivinar.

    Lo que se guarda son instantes UTC (`ClinicClosure`): las fechas y horas se leen
    en la zona de la clínica y se convierten aquí, igual que el formulario de
    ausencias.
    """

    start_date = forms.DateField(
        label='Desde',
        widget=forms.DateInput(attrs={'type': 'date', 'class': _FIELD_CLASS}, format='%Y-%m-%d'),
    )
    end_date = forms.DateField(
        label='Hasta', required=False,
        widget=forms.DateInput(attrs={'type': 'date', 'class': _FIELD_CLASS}, format='%Y-%m-%d'),
    )
    start_time = forms.TimeField(
        label='De', required=False,
        widget=forms.TimeInput(attrs={'type': 'time', 'class': _FIELD_CLASS}, format='%H:%M'),
    )
    end_time = forms.TimeField(
        label='A', required=False,
        widget=forms.TimeInput(attrs={'type': 'time', 'class': _FIELD_CLASS}, format='%H:%M'),
    )
    reason = forms.ChoiceField(
        label='Motivo', choices=ClinicClosure.Reason.choices,
        initial=ClinicClosure.Reason.HOLIDAY,
        widget=forms.Select(attrs={'class': _FIELD_CLASS}),
    )
    note = forms.CharField(
        label='Nota', required=False, max_length=200,
        widget=forms.TextInput(attrs={'placeholder': 'Opcional', 'class': _FIELD_CLASS}),
    )

    def __init__(self, *args, clinic, **kwargs):
        super().__init__(*args, **kwargs)
        self.clinic = clinic
        self.tz = ZoneInfo(clinic.timezone)
        self.starts_at = None
        self.ends_at = None

    def clean(self):
        cleaned = super().clean()
        start_date = cleaned.get('start_date')
        if start_date is None:
            return cleaned  # ya hay un error en ese campo

        end_date = cleaned.get('end_date') or start_date
        start_time = cleaned.get('start_time')
        end_time = cleaned.get('end_time')

        if end_date < start_date:
            self.add_error('end_date', 'La fecha final no puede ser anterior a la inicial.')
            return cleaned
        if (end_date - start_date).days >= MAX_CLOSURE_DAYS:
            self.add_error('end_date', 'Un cierre no puede durar más de un año. Revisa las fechas.')
            return cleaned

        if start_time or end_time:
            if not (start_time and end_time):
                self.add_error(
                    'end_time' if start_time else 'start_time',
                    'Indica las dos horas, o ninguna para cerrar el día entero.',
                )
                return cleaned
            if end_date != start_date:
                self.add_error(
                    'end_date',
                    'Con horas, el cierre es de un solo día. Para varios días, deja las horas en blanco.',
                )
                return cleaned
            starts = datetime.combine(start_date, start_time, tzinfo=self.tz)
            ends = datetime.combine(end_date, end_time, tzinfo=self.tz)
            if ends <= starts:
                self.add_error('end_time', 'La hora de fin tiene que ser posterior a la de inicio.')
                return cleaned
        else:
            # Día(s) entero(s): de la medianoche del primero a la del día siguiente al último.
            starts = datetime.combine(start_date, time_of_day(0), tzinfo=self.tz)
            ends = datetime.combine(end_date + timedelta(days=1), time_of_day(0), tzinfo=self.tz)

        utc = ZoneInfo('UTC')
        self.starts_at = starts.astimezone(utc)
        self.ends_at = ends.astimezone(utc)

        if self.ends_at <= timezone.now():
            raise forms.ValidationError('Ese periodo ya ha pasado.')
        return cleaned

    def save(self):
        return ClinicClosure.objects.create(
            clinic=self.clinic,
            starts_at=self.starts_at,
            ends_at=self.ends_at,
            reason=self.cleaned_data['reason'],
            note=self.cleaned_data.get('note', ''),
        )


ScheduleFormSet = inlineformset_factory(
    Professional, ProfessionalSchedule,
    form=ProfessionalScheduleForm, formset=BaseScheduleFormSet,
    extra=0, can_delete=True,
)

TimeOffFormSet = inlineformset_factory(
    Professional, ProfessionalTimeOff,
    form=ProfessionalTimeOffForm,
    extra=0, can_delete=True,
)


ExtraHoursFormSet = inlineformset_factory(
    Professional, ProfessionalExtraHours,
    form=ProfessionalExtraHoursForm, formset=BaseExtraHoursFormSet,
    extra=0, can_delete=True,
)


def build_schedule_formsets(professional, data=None):
    """Los tres inline formsets de un profesional: horario, ausencias y ampliaciones de un día.

    Vive aquí y no en una vista porque lo usan dos pantallas distintas: el edit
    del profesional (un admin gestionando a otro) y la pestaña «Horario» de «Mi
    cuenta» (cada uno el suyo). El de ausencias necesita la timezone de la
    clínica para convertir los instantes que se teclean —hora local— a los UTC
    que guarda la BD; si el profesional aún no tiene clínica, `clinic_tz=None`
    deja que el formulario use la del proyecto.

    El de ampliaciones (`extra_formset`) enseña solo las de hoy en adelante: las que ya
    pasaron no se pueden editar ni sirven para nada, y no hay por qué dejarlas en la
    lista (siguen en la base, y en la auditoría). Quitarlas de aquí no las borra.

    **Con datos, solo entra en juego si el envío trae su formulario de gestión**
    (`extra-TOTAL_FORMS`): un formset enlazado al que le falta lo da por manipulado y haría
    inválido todo el guardado. Es lo que le pasa a quien tenía la pantalla abierta de antes
    de que existieran las ampliaciones: guarda su horario como siempre, sin perder nada.
    """
    clinic_tz = ZoneInfo(professional.clinic.timezone) if professional.clinic_id else None
    formsets = {
        'schedule_formset': ScheduleFormSet(
            data, instance=professional, prefix='schedules',
        ),
        'timeoff_formset': TimeOffFormSet(
            data, instance=professional, prefix='timeoff',
            form_kwargs={'clinic_tz': clinic_tz},
        ),
    }
    if data is None or 'extra-TOTAL_FORMS' in data:
        today = datetime.now(clinic_tz or ZoneInfo(timezone.get_current_timezone_name())).date()
        formsets['extra_formset'] = ExtraHoursFormSet(
            data, instance=professional, prefix='extra',
            queryset=ProfessionalExtraHours.objects.filter(date__gte=today),
            form_kwargs={'clinic_tz': clinic_tz},
        )
    return formsets
