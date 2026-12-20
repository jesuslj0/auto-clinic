import uuid
from datetime import timedelta
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError
from django.db import models

from core.models import Clinic, User
from patients.models import Patient
from services.models import Service

# Duración de una cita cuando no hay servicio asociado (citas creadas por el bot).
DEFAULT_DURATION_MINUTES = 30


class Professional(models.Model):
    class ProfessionalType(models.TextChoices):
        MEDICO = 'medico', 'Médico'
        DENTISTA = 'dentista', 'Dentista'
        PSICOLOGO = 'psicologo', 'Psicólogo'
        ENFERMERO = 'enfermero', 'Enfermero/a'
        FISIOTERAPEUTA = 'fisioterapeuta', 'Fisioterapeuta'
        NUTRICIONISTA = 'nutricionista', 'Nutricionista'
        PODOLOGO = 'podologo', 'Podólogo'

    class Title(models.TextChoices):
        DR = 'dr', 'Dr.'
        DRA = 'dra', 'Dra.'
        D = 'd', 'D.'
        DNA = 'dna', 'Dña.'

    # Formas masculina y femenina de cada tipo, para concordar con el
    # tratamiento («la Dra. Garrido es podóloga»). La etiqueta del choice no
    # puede llevar género: es la que ve el panel y la que filtra la API. Un tipo
    # que no esté aquí es invariable (dentista, fisioterapeuta, nutricionista).
    TYPE_GENDERED_LABELS = {
        ProfessionalType.MEDICO: ('Médico', 'Médica'),
        ProfessionalType.PSICOLOGO: ('Psicólogo', 'Psicóloga'),
        ProfessionalType.ENFERMERO: ('Enfermero', 'Enfermera'),
        ProfessionalType.PODOLOGO: ('Podólogo', 'Podóloga'),
    }
    FEMININE_TITLES = frozenset({Title.DRA, Title.DNA})

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='professional_profile')
    clinic = models.ForeignKey(Clinic, on_delete=models.CASCADE, related_name='professionals')
    services = models.ManyToManyField(Service, related_name='professionals', blank=True)
    professional_type = models.CharField(
        max_length=30,
        choices=ProfessionalType.choices,
        default=ProfessionalType.MEDICO,
    )
    photo = models.ImageField(upload_to='professional_photos/', blank=True)
    # Tratamiento con el que se presenta («Te atenderá la Dra. López»). Vacío = sin tratamiento.
    title = models.CharField(max_length=5, choices=Title.choices, blank=True)
    bio = models.TextField(max_length=500, blank=True)
    # Datos de colegiación: salen en informes, justificantes y facturas. Texto
    # libre porque el formato del número cambia de un colegio a otro.
    license_number = models.CharField(max_length=30, blank=True)
    license_body = models.CharField(max_length=120, blank=True)

    class Language(models.TextChoices):
        ES = 'es', 'Español'
        EN = 'en', 'Inglés'
        FR = 'fr', 'Francés'
        DE = 'de', 'Alemán'
        PT = 'pt', 'Portugués'
        IT = 'it', 'Italiano'
        CA = 'ca', 'Catalán'
        EU = 'eu', 'Euskera'
        GL = 'gl', 'Gallego'
        RO = 'ro', 'Rumano'
        AR = 'ar', 'Árabe'
        ZH = 'zh', 'Chino'

    # Datos de contacto y trayectoria. Son de presentación: no tocan la
    # elegibilidad ni la agenda, y no se exponen al agente ni a la API.
    # Teléfono de trabajo (firmas, informes, facturas); no es el del paciente
    # ni sirve para identificar a nadie, así que va como texto libre.
    contact_phone = models.CharField(max_length=30, blank=True)
    # Áreas en las que trabaja, separadas por comas («Pie diabético, Ortopodología»).
    specialties = models.CharField(max_length=200, blank=True)
    education = models.CharField(max_length=300, blank=True)
    years_experience = models.PositiveSmallIntegerField(null=True, blank=True)
    # Códigos de `Language`, sin repetir y en el orden del catálogo.
    languages = models.JSONField(default=list, blank=True)

    is_active = models.BooleanField(default=True, db_index=True)
    accepts_online_booking = models.BooleanField(default=True)
    buffer_minutes = models.PositiveSmallIntegerField(default=0)
    slot_granularity_minutes = models.PositiveSmallIntegerField(default=15)

    class Meta:
        db_table = 'professionals'
        ordering = ['user__first_name', 'user__last_name', 'user__email']
        verbose_name = 'profesional'
        verbose_name_plural = 'profesionales'

    def __str__(self):
        return self.user.get_full_name() or self.user.email

    @property
    def display_name(self):
        """Nombre con tratamiento («Dra. Lucía Martín»). `__str__` no lo lleva a
        propósito: lo usan el agente y los avisos, que no deben cambiar por esto."""
        name = str(self)
        return f'{self.get_title_display()} {name}' if self.title else name

    @property
    def languages_display(self):
        """Nombres de los idiomas guardados, en el orden del catálogo."""
        names = dict(self.Language.choices)
        return [names[code] for code in self.Language.values if code in (self.languages or [])]

    @property
    def specialties_list(self):
        return [item.strip() for item in self.specialties.split(',') if item.strip()]

    @property
    def professional_type_label(self):
        """Tipo concordado con el tratamiento («Podóloga» si es Dra.).

        El género se deduce del tratamiento y de nada más: no hay campo de sexo
        en la ficha, y no se infiere del nombre. Sin tratamiento no hay nada que
        deducir, así que se devuelve la etiqueta del choice tal cual."""
        forms = self.TYPE_GENDERED_LABELS.get(self.professional_type)
        if not forms or not self.title:
            return self.get_professional_type_display()
        masculine, feminine = forms
        return feminine if self.title in self.FEMININE_TITLES else masculine


class ProfessionalSchedule(models.Model):
    """Horario recurrente semanal de un profesional.

    IMPORTANTE: `start_time` y `end_time` son hora LOCAL de la clínica, no UTC.
    Un horario recurrente no tiene UTC: el mismo "9:00" cae en +01:00 o +02:00
    según el horario de verano. La conversión a UTC ocurre en `services.py`, al
    materializar los slots de una fecha concreta con el timezone de la clínica.

    Un profesional puede tener VARIOS tramos el mismo día (jornada partida:
    9:00–14:00 + 16:00–20:00).
    """

    class DayOfWeek(models.IntegerChoices):
        MONDAY = 0, 'Lunes'
        TUESDAY = 1, 'Martes'
        WEDNESDAY = 2, 'Miércoles'
        THURSDAY = 3, 'Jueves'
        FRIDAY = 4, 'Viernes'
        SATURDAY = 5, 'Sábado'
        SUNDAY = 6, 'Domingo'

    professional = models.ForeignKey(Professional, on_delete=models.CASCADE, related_name='schedules')
    day_of_week = models.IntegerField(choices=DayOfWeek.choices)
    start_time = models.TimeField()
    end_time = models.TimeField()
    is_active = models.BooleanField(default=True)

    class Meta:
        db_table = 'professional_schedules'
        ordering = ['day_of_week', 'start_time']
        verbose_name = 'horario de profesional'
        verbose_name_plural = 'horarios de profesionales'
        constraints = [
            models.UniqueConstraint(
                fields=['professional', 'day_of_week', 'start_time'],
                name='uniq_prof_day_start',
            ),
        ]

    def __str__(self):
        return f'{self.professional} — {self.get_day_of_week_display()} {self.start_time:%H:%M}–{self.end_time:%H:%M}'

    def clean(self):
        super().clean()
        if self.start_time and self.end_time and self.start_time >= self.end_time:
            raise ValidationError({'end_time': 'La hora de fin debe ser posterior a la hora de inicio.'})

        if not (self.is_active and self.professional_id and self.start_time and self.end_time):
            return

        overlapping = ProfessionalSchedule.objects.filter(
            professional_id=self.professional_id,
            day_of_week=self.day_of_week,
            is_active=True,
            start_time__lt=self.end_time,
            end_time__gt=self.start_time,
        ).exclude(pk=self.pk)

        conflict = overlapping.first()
        if conflict:
            raise ValidationError({
                'start_time': (
                    f'Este tramo se solapa con otro ya existente: '
                    f'{conflict.start_time:%H:%M}–{conflict.end_time:%H:%M}.'
                )
            })


class ProfessionalTimeOff(models.Model):
    """Excepciones puntuales al horario recurrente: vacaciones, bajas, reuniones.

    A diferencia de `ProfessionalSchedule`, aquí sí hay instantes concretos, así
    que los campos son `DateTimeField` en UTC. Al ser datetimes y no fechas,
    cubre tanto "toda la semana de vacaciones" como "el martes de 11 a 13 tengo
    una reunión".
    """

    # Solo es una etiqueta para quien lee el calendario: todos los motivos bloquean
    # la agenda igual. `other` va el último a propósito, que es donde se espera.
    # Las claves caben en `max_length=20`.
    class Reason(models.TextChoices):
        VACATION = 'vacation', 'Vacaciones'
        SICK_LEAVE = 'sick_leave', 'Baja'
        TRAINING = 'training', 'Formación'
        CONGRESS = 'congress', 'Congreso'
        MEETING = 'meeting', 'Reunión'
        HOME_VISITS = 'home_visits', 'Visitas a domicilio'
        PERSONAL = 'personal', 'Asuntos propios'
        MEDICAL_APPOINTMENT = 'medical_appt', 'Cita médica'
        PARENTAL_LEAVE = 'parental_leave', 'Maternidad o paternidad'
        HOLIDAY = 'holiday', 'Festivo'
        OTHER = 'other', 'Otro'

    professional = models.ForeignKey(
        Professional, on_delete=models.CASCADE, related_name='time_off'
    )
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField()
    reason = models.CharField(max_length=20, choices=Reason.choices, default=Reason.OTHER)
    note = models.CharField(max_length=200, blank=True)

    class Meta:
        db_table = 'professional_time_off'
        ordering = ['starts_at']
        verbose_name = 'ausencia de profesional'
        verbose_name_plural = 'ausencias de profesionales'
        indexes = [models.Index(fields=['professional', 'starts_at', 'ends_at'])]

    def __str__(self):
        return (
            f'{self.professional} — {self.get_reason_display()} '
            f'{self.starts_at:%Y-%m-%d %H:%M}–{self.ends_at:%Y-%m-%d %H:%M}'
        )

    def clean(self):
        super().clean()
        if self.starts_at and self.ends_at and self.ends_at <= self.starts_at:
            raise ValidationError({'ends_at': 'La fecha de fin debe ser posterior a la de inicio.'})


class ProfessionalExtraHours(models.Model):
    """Horas extra de un profesional **un solo día**: «hoy cierro a las 21:00, no a las 20:00».

    Amplía el horario semanal sin tocar la semana entera. Es lo contrario de una
    ausencia: aquí se **añade** atención a una fecha concreta (sirve igual para alargar
    un día que ya se trabaja que para abrir uno que no, como un sábado suelto).

    **Solo para las citas que da el personal desde el panel.** El agente y la API
    pública nunca las ven: `services.ineligibility_reason` solo mira esta tabla cuando
    `require_online_booking=False`, y el motor de huecos (`get_professional_availability`,
    `get_clinic_available_slots`) no la lee. Abrirlo al agente sería cambiar esas dos
    cosas (y decidir si se hace con un interruptor), no tocar este modelo.

    Una ausencia y un cierre de la clínica siguen mandando: si algo cierra esa hora, la
    ampliación no la abre.

    A diferencia de la ausencia, `start_time`/`end_time` son hora LOCAL de la clínica,
    como `ProfessionalSchedule`: son «de 20:00 a 21:00» de un día del calendario, no un
    instante. La conversión a UTC ocurre al comprobar una cita, con el timezone de la
    clínica.
    """

    professional = models.ForeignKey(
        Professional, on_delete=models.CASCADE, related_name='extra_hours'
    )
    date = models.DateField()
    start_time = models.TimeField()
    end_time = models.TimeField()
    note = models.CharField(max_length=200, blank=True)

    class Meta:
        db_table = 'professional_extra_hours'
        ordering = ['date', 'start_time']
        verbose_name = 'ampliación de horario'
        verbose_name_plural = 'ampliaciones de horario'
        constraints = [
            models.UniqueConstraint(
                fields=['professional', 'date', 'start_time'],
                name='uniq_prof_extra_date_start',
            ),
        ]

    def __str__(self):
        return f'{self.professional} — {self.date:%Y-%m-%d} {self.start_time:%H:%M}–{self.end_time:%H:%M}'

    def clean(self):
        super().clean()
        if self.start_time and self.end_time and self.start_time >= self.end_time:
            raise ValidationError({'end_time': 'La hora de fin debe ser posterior a la hora de inicio.'})

        if not (self.professional_id and self.date and self.start_time and self.end_time):
            return

        conflict = ProfessionalExtraHours.objects.filter(
            professional_id=self.professional_id,
            date=self.date,
            start_time__lt=self.end_time,
            end_time__gt=self.start_time,
        ).exclude(pk=self.pk).first()
        if conflict:
            raise ValidationError({
                'start_time': (
                    f'Este tramo se solapa con otra ampliación de ese día: '
                    f'{conflict.start_time:%H:%M}–{conflict.end_time:%H:%M}.'
                )
            })


class ClinicClosure(models.Model):
    """La clínica entera no atiende: un festivo, unas vacaciones, una reunión de equipo.

    Es lo que `ProfessionalTimeOff` no es. La ausencia dice que *una persona* no está
    y el resto sigue atendiendo; el cierre dice que **nadie** atiende. Se guarda una
    sola vez por clínica, no una por profesional, así que quien se dé de alta mañana
    también queda cubierto y se deshace de una vez.

    Como la ausencia, son instantes concretos (`DateTimeField`, UTC), de modo que
    sirve igual para «el 24 de diciembre» (de las 00:00 de ese día a las 00:00 del
    siguiente, hora de la clínica) que para «el martes de 14 a 15, reunión de
    equipo». Quien lo teclea habla en hora local; la conversión vive en
    `ClinicClosureForm`.

    Bloquea por igual al agente y al panel (ver `services.ineligibility_reason`): es
    la clínica la que está cerrada, no una vía de entrada. Para encajar a alguien
    igualmente hay que quitar el cierre.
    """

    # Solo es una etiqueta para quien lee la agenda: todos los motivos cierran igual.
    # `other` va el último a propósito. Las claves caben en `max_length=20`.
    class Reason(models.TextChoices):
        HOLIDAY = 'holiday', 'Festivo'
        VACATION = 'vacation', 'Vacaciones'
        TEAM_MEETING = 'team_meeting', 'Reunión de equipo'
        WORKS = 'works', 'Obras o reformas'
        OTHER = 'other', 'Otro'

    clinic = models.ForeignKey(Clinic, on_delete=models.CASCADE, related_name='closures')
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField()
    reason = models.CharField(max_length=20, choices=Reason.choices, default=Reason.OTHER)
    note = models.CharField(max_length=200, blank=True)

    class Meta:
        db_table = 'clinic_closures'
        ordering = ['starts_at']
        verbose_name = 'cierre de la clínica'
        verbose_name_plural = 'cierres de la clínica'
        indexes = [
            # Nombre explícito: así la migración escrita a mano y el modelo no pueden
            # discrepar en el que Django calcularía solo.
            models.Index(fields=['clinic', 'starts_at', 'ends_at'], name='clinic_closure_span_idx'),
        ]

    def __str__(self):
        return f'{self.clinic_id} — {self.get_reason_display()} {self.span_label()}'

    def clean(self):
        super().clean()
        if self.starts_at and self.ends_at and self.ends_at <= self.starts_at:
            raise ValidationError({'ends_at': 'La fecha de fin debe ser posterior a la de inicio.'})

    def local_bounds(self, tz=None):
        """Inicio y fin en hora de la clínica (los guarda en UTC)."""
        tz = tz or ZoneInfo(self.clinic.timezone)
        return self.starts_at.astimezone(tz), self.ends_at.astimezone(tz)

    def covers_whole_days(self, tz=None) -> bool:
        """¿Va de medianoche a medianoche (hora local)? Es lo que significa «cerrado todo el día»."""
        start, end = self.local_bounds(tz)
        return (start.hour, start.minute) == (0, 0) and (end.hour, end.minute) == (0, 0)

    def span_label(self, tz=None) -> str:
        """El tramo en hora local, tal y como se lee en la lista de cierres.

        «24/12/2026 · todo el día», «05/08/2026 – 20/08/2026», «24/12/2026 · 14:00–15:00».
        """
        start, end = self.local_bounds(tz)
        if self.covers_whole_days(tz):
            # El fin es la medianoche del día siguiente al último día cerrado.
            last = (end - timedelta(days=1)).date()
            if last <= start.date():
                return f'{start:%d/%m/%Y} · todo el día'
            return f'{start:%d/%m/%Y} – {last:%d/%m/%Y}'
        if start.date() == end.date():
            return f'{start:%d/%m/%Y} · {start:%H:%M}–{end:%H:%M}'
        return f'{start:%d/%m/%Y %H:%M} – {end:%d/%m/%Y %H:%M}'


class Appointment(models.Model):
    class Status(models.TextChoices):
        PENDING = 'pending', 'Pendiente'
        CONFIRMED = 'confirmed', 'Confirmada'
        COMPLETED = 'completed', 'Completada'
        CANCELLED = 'cancelled', 'Cancelada'
        RESCHEDULED = 'rescheduled', 'Reagendada'
        NO_SHOW = 'no_show', 'No asistió'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    clinic = models.ForeignKey(Clinic, on_delete=models.PROTECT, related_name='appointments', db_column='clinic_id')

    # Structured relations (may be null for bot-created appointments)
    patient = models.ForeignKey(Patient, on_delete=models.SET_NULL, null=True, blank=True, related_name='appointments')
    service = models.ForeignKey(Service, on_delete=models.SET_NULL, null=True, blank=True, related_name='appointments')
    # Toda cita nace ligada a un profesional, pero el campo es opcional en la
    # capa de entrada: si el cliente no lo manda (el agente de WhatsApp no lo
    # hace), `services.create_appointment()` lo auto-asigna. Nullable en BD por
    # el SET_NULL: borrar un profesional no debe borrar su historial de citas.
    professional = models.ForeignKey(
        Professional,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='appointments',
    )

    # Denormalized fields used by the WhatsApp bot
    # Contacto de una cita SIN ficha (`patient` vacío): primera visita desde el
    # panel o reserva del agente antes de que el paciente exista como tal. Con
    # ficha, estos campos no mandan: se lee de `patient`. Ver
    # `services.link_patient_by_contact()` y `services.create_patient_from_appointment()`.
    patient_phone = models.CharField(max_length=32, blank=True)
    patient_name = models.CharField(max_length=255, blank=True)
    contact_email = models.EmailField(blank=True)
    # Cita para OTRA persona (el hijo que pide por su padre): sin ficha, con el
    # nombre del familiar en `patient_name` y, como teléfono de contacto, el de quien
    # la gestiona. Ese teléfono NO identifica al paciente: nunca enlaza esta cita con
    # una ficha (ver `services.link_patient_by_contact`). `contact_name` y
    # `contact_relationship` (lo que ES quien escribe respecto al paciente, como en
    # `PatientGuardian`) dicen quién la pidió; al abrir la ficha pasan a ser su contacto.
    booked_for_other = models.BooleanField(default=False)
    contact_name = models.CharField(max_length=255, blank=True)
    contact_relationship = models.CharField(max_length=20, blank=True)
    service_name = models.CharField(max_length=255, blank=True)

    class CancelledBy(models.TextChoices):
        PATIENT = 'patient', 'Paciente'
        STAFF = 'staff', 'Clínica'

    class Source(models.TextChoices):
        AGENT = 'agent', 'Agente WhatsApp'
        STAFF = 'staff', 'Panel'
        # Origen retirado (la reserva web se eliminó): ya no se crea, pero puede
        # haber citas antiguas con este valor, así que se conserva para leerlas.
        BOOKING = 'booking', 'Reserva web (antigua)'

    scheduled_at = models.DateTimeField()
    end_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING)

    # De dónde vino la cita. Lo fija SIEMPRE la capa que llama al service (API,
    # form del panel, admin), nunca el propio service: `services.py` no sabe de
    # HTTP. Decide dos cosas: en qué estado nace la cita y si lleva hold.
    source = models.CharField(
        max_length=20, choices=Source.choices, default=Source.STAFF, db_index=True
    )

    # Cuándo el PACIENTE dijo "SÍ" al recordatorio. Es un HECHO REGISTRADO, no un
    # estado: escribirlo NO cambia `status`, y esa asimetría es intencionada.
    #
    #   Paciente dice "SÍ" → patient_confirmed_at = now(). El hueco ya estaba
    #     bloqueado antes y sigue bloqueado después: no libera ni ocupa nada, así
    #     que no hay transición que registrar.
    #   Paciente dice "NO" → status = cancelled. Esto SÍ es una transición,
    #     porque libera un recurso.
    #
    # `confirmed` significa una sola cosa: "la clínica tiene la cita en firme".
    # Que el paciente reconfirme asistencia es un eje ortogonal. No los vuelvas a
    # juntar: es exactamente el bug que este campo vino a cerrar.
    patient_confirmed_at = models.DateTimeField(null=True, blank=True)

    # Hasta cuándo se le guarda el hueco a una cita que aún no ha validado el
    # staff. Solo lo llevan las citas que nacen `pending` por una vía no
    # presencial (agente). Al validarla, `confirm_by_clinic()`
    # lo pone a None: una cita en firme no caduca.
    hold_expires_at = models.DateTimeField(null=True, blank=True, db_index=True)
    cancelled_by = models.CharField(
        max_length=10,
        choices=CancelledBy.choices,
        null=True,
        blank=True,
    )
    confirmation_token = models.UUIDField(default=uuid.uuid4, unique=True)

    # External calendar integration
    external_id = models.CharField(max_length=255, blank=True)
    external_calendar_id = models.CharField(max_length=255, blank=True)

    notes = models.TextField(blank=True)
    cancellation_policy_hours = models.IntegerField(default=24)

    # 24h reminder
    reminder_24h_sent = models.BooleanField(default=False)
    reminder_24h_sent_at = models.DateTimeField(null=True, blank=True)
    reminder_responded = models.BooleanField(default=False)

    # 3h reminder
    reminder_3h_sent = models.BooleanField(default=False)
    reminder_3h_sent_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'appointments'
        ordering = ['scheduled_at']
        verbose_name = 'cita'
        verbose_name_plural = 'citas'
        indexes = [
            models.Index(fields=['clinic', 'scheduled_at', 'status'], name='idx_appointments_clinic_status'),
            models.Index(
                fields=['patient_phone', 'status', 'scheduled_at'],
                name='idx_appointments_phone_status',
            ),
            models.Index(
                fields=['reminder_24h_sent', 'reminder_responded', 'reminder_3h_sent'],
                name='idx_appointments_reminder',
            ),
        ]

    def __str__(self):
        name = str(self.patient) if self.patient else self.patient_name
        return f'{name} - {self.scheduled_at:%Y-%m-%d %H:%M}'

    # ------------------------------------------------------------------
    # Helpers de tiempo
    # ------------------------------------------------------------------

    def get_end_datetime(self):
        """Devuelve la hora de fin real de la cita."""
        if self.end_at:
            return self.end_at
        if self.service_id and self.service:
            return self.scheduled_at + timedelta(minutes=self.service.booking_duration_minutes)
        return self.scheduled_at + timedelta(minutes=DEFAULT_DURATION_MINUTES)

    @classmethod
    def find_overlap(cls, professional, start, end, exclude_pk=None, statuses=None):
        """
        Devuelve la primera cita del profesional que se solapa con el rango
        [start, end), o None si no existe conflicto.

        Qué estados ocupan un hueco lo decide `BLOCKING_STATUSES`, la misma
        constante que lee el motor de disponibilidad: si aquí se bloqueara por
        estados distintos, la API rechazaría huecos que ella misma acaba de
        ofrecer. Se puede acotar con `statuses` cuando haga falta otra regla.
        """
        if statuses is None:
            statuses = BLOCKING_STATUSES

        # Candidatas: empiezan antes de que termine la nueva
        candidates = (
            cls.objects
            .filter(
                professional=professional,
                status__in=statuses,
                scheduled_at__lt=end,
            )
            .select_related('service')
        )
        if exclude_pk:
            candidates = candidates.exclude(pk=exclude_pk)

        for appt in candidates:
            if appt.get_end_datetime() > start:
                return appt
        return None

    # ------------------------------------------------------------------
    # Validación
    # ------------------------------------------------------------------

    def clean(self):
        super().clean()
        if not self.professional or not self.service:
            return

        if self.professional.clinic_id != self.clinic_id:
            raise ValidationError({'professional': 'The selected professional does not belong to this clinic.'})

        if not self.professional.services.filter(pk=self.service_id).exists():
            raise ValidationError({'professional': 'The selected professional does not provide the selected service.'})

        if self.scheduled_at and self.status in LIVE_STATUSES:
            end = self.get_end_datetime()
            conflict = self.find_overlap(self.professional, self.scheduled_at, end, exclude_pk=self.pk)
            if conflict:
                raise ValidationError({
                    'scheduled_at': (
                        f'El profesional ya tiene una cita confirmada que se solapa: '
                        f'{conflict} ({conflict.scheduled_at:%H:%M}–{conflict.get_end_datetime():%H:%M}).'
                    )
                })


# Estados que ocupan un hueco en la agenda. Una cita 'pending' YA lo ocupa: en
# cuanto el agente reserva, el hueco se cierra para todos los demás. Antes no era
# así, y el resultado era que N pacientes podían reservar las 9:00 del día 20 y a
# todos se les decía por escrito que su cita estaba hecha; el día 19 se lo
# quedaba el primero que respondiera al recordatorio y al resto se le cancelaba.
#
# Lo que evita que un 'pending' bloquee el hueco para siempre es el hold
# (`hold_expires_at`): si el staff no la valida a tiempo, se cancela y el hueco
# se libera. Ver `expire_appointment_holds`.
#
# `rescheduled` es una cita que el agente movió de hora y que sigue en pie: ocupa
# su hueco NUEVO igual que cualquier otra. Dejarla fuera de este conjunto sería
# exactamente el bug que el párrafo de arriba describe, pero peor, porque además
# `validate_appointment_update()` se salta la comprobación de solapamiento cuando
# el estado no está vivo: el propio PATCH que la mueve dejaría de mirar si el
# hueco de destino está libre.
#
# Fuente de verdad ÚNICA de la regla de bloqueo: la leen tanto `find_overlap()`
# como el motor de disponibilidad (`services.py` la reexporta). Vive aquí, y no
# en services.py, porque models.py no puede importar de services.py sin crear un
# ciclo. Léela, no la redefinas.
BLOCKING_STATUSES = frozenset({
    Appointment.Status.PENDING,
    Appointment.Status.CONFIRMED,
    Appointment.Status.RESCHEDULED,
})

# Estados en los que una cita sigue VIVA: ni cancelada, ni completada, ni no_show.
# Es un eje distinto al de bloqueo (hoy una cita viva puede no bloquear), y
# estaba copiada a mano en media docena de sitios. Se usa para decidir si hay que
# revalidar su elegibilidad y si sigue teniendo sentido actuar sobre ella.
#
# `rescheduled` está viva y NO es terminal: significa "el agente la movió, falta
# que la clínica la mire", no "esta cita ya no va". Se sale de ahí validándola
# (`confirm_by_clinic`), y mientras tanto la cita se comporta como cualquier otra
# —recibe recordatorios, el paciente puede cancelarla, cuenta como próxima cita—.
LIVE_STATUSES = frozenset({
    Appointment.Status.PENDING,
    Appointment.Status.CONFIRMED,
    Appointment.Status.RESCHEDULED,
})


class AppointmentStatusHistory(models.Model):
    """Registro inmutable de cada cambio de estado en una cita."""

    class Actor(models.TextChoices):
        PATIENT = 'patient', 'Paciente'
        STAFF = 'staff', 'Clínica'
        AGENT = 'agent', 'Agente WhatsApp'
        SYSTEM = 'system', 'Sistema'

    appointment = models.ForeignKey(
        Appointment,
        on_delete=models.CASCADE,
        related_name='status_history',
    )
    from_status = models.CharField(max_length=20, choices=Appointment.Status.choices, null=True, blank=True)
    to_status = models.CharField(max_length=20, choices=Appointment.Status.choices)
    actor = models.CharField(max_length=10, choices=Actor.choices, default=Actor.SYSTEM)
    actor_label = models.CharField(max_length=150, blank=True)
    changed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'appointment_status_history'
        ordering = ['changed_at']
        verbose_name = 'cambio de estado de cita'
        verbose_name_plural = 'cambios de estado de citas'

    def __str__(self):
        return f'{self.appointment} | {self.from_status} → {self.to_status} ({self.actor})'
