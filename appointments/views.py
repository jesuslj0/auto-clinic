import unicodedata
from datetime import date as date_type, datetime, time, timedelta
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import django_filters
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Q
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.views.generic import CreateView, FormView, ListView, TemplateView, UpdateView, View
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from appointments.filters import (
    PROCEDURE_CHOICES,
    AppointmentFilters,
    annotate_procedures,
    list_url_between,
)
from appointments.forms import (
    AppointmentEditForm,
    AppointmentForm,
    ClinicClosureForm,
    ProfessionalForm,
    build_schedule_formsets,
)
from appointments.reminders import pending_reminder_queryset
from appointments.models import (
    Appointment,
    AppointmentStatusHistory,
    ClinicClosure,
    Professional,
    ProfessionalExtraHours,
    ProfessionalSchedule,
    ProfessionalTimeOff,
)
from appointments.services import (
    LIVE_STATUSES,
    booking_cutoff,
    AppointmentDomainError,
    InvalidTransition,
    appointments_inside_time_off,
    cancel_appointment,
    confirm_by_clinic,
    create_appointment,
    get_clinic_available_slots,
    get_professional_availability,
    live_appointments_between,
    register_patient_confirmation,
    time_off_warning,
    update_appointment,
)
from appointments.serializers import AppointmentSerializer, ProfessionalScheduleSerializer, ProfessionalSerializer
from clinical.forms import PerformedProcedureForm, VisitOpenForm, extra_lines_formset
from clinical.procedures import (
    describe_recorded, open_episode, record_procedures, visit_for_appointment,
)
from audit.mixins import AccessLogMixin, log_access
from audit.models import AccessLog
from core.authentication import ClinicAgent
from core.mixins import BulkCreateMixin, BulkUpdateMixin, ClinicAdminRequiredMixin, ExportMixin, is_clinic_admin
from core.navigation import back_url
from core.models import Clinic, TOTPDevice
from core.permissions import IsAgentClinicKey, IsStaffOrAdmin
from notifications.whatsapp_notices import notice_blocker
from patients.models import Patient
from services.models import Service


class AppointmentFilter(django_filters.FilterSet):
    clinic = django_filters.CharFilter(field_name='clinic_id')
    status = django_filters.BaseInFilter(field_name='status', lookup_expr='in')
    service = django_filters.NumberFilter(field_name='service_id')
    patient = django_filters.NumberFilter(field_name='patient_id')
    professional = django_filters.NumberFilter(field_name='professional_id')
    patient_phone = django_filters.CharFilter(field_name='patient__phone', lookup_expr='exact')
    reminder_24h_sent = django_filters.BooleanFilter(field_name='reminder_24h_sent')
    reminder_3h_sent = django_filters.BooleanFilter(field_name='reminder_3h_sent')
    reminder_responded = django_filters.BooleanFilter(field_name='reminder_responded')
    scheduled_at_after = django_filters.IsoDateTimeFilter(field_name='scheduled_at', lookup_expr='gte')
    scheduled_at_before = django_filters.IsoDateTimeFilter(field_name='scheduled_at', lookup_expr='lte')
    status_exclude = django_filters.CharFilter(method='filter_status_exclude')

    def filter_status_exclude(self, queryset, name, value):
        return queryset.exclude(status=value)

    class Meta:
        model = Appointment
        fields = [
            'clinic', 'status', 'service', 'patient', 'professional', 'patient_phone',
            'reminder_24h_sent', 'reminder_3h_sent', 'reminder_responded',
        ]


class AppointmentViewSet(ExportMixin, BulkCreateMixin, BulkUpdateMixin, viewsets.ModelViewSet):
    serializer_class = AppointmentSerializer
    permission_classes = [IsStaffOrAdmin | IsAgentClinicKey]
    search_fields = ['patient__first_name', 'patient__last_name', 'patient_name', 'patient_phone', 'status']
    filterset_class = AppointmentFilter
    ordering_fields = ['scheduled_at', 'status', 'created_at', 'patient_name']
    ordering = ['-scheduled_at']

    def get_queryset(self):
        queryset = Appointment.objects.select_related('clinic', 'patient', 'service', 'professional__user')
        user = self.request.user
        if isinstance(user, ClinicAgent):
            return queryset.filter(clinic=user.clinic)
        if not user.clinic_id:
            return queryset
        return queryset.filter(clinic=user.clinic)

    @action(detail=False, methods=['get'], url_path='available-slots')
    def available_slots(self, request):
        date_str = request.query_params.get('date')
        clinic_param = request.query_params.get('clinic')
        user = request.user

        # Bug 5: control de acceso — solo superusuario puede consultar cualquier clínica
        if clinic_param:
            if not user.is_superuser and not isinstance(user, ClinicAgent):
                user_clinic_id = str(user.clinic_id) if user.clinic_id else None
                if user_clinic_id != str(clinic_param):
                    return Response({'detail': 'No tienes permiso para consultar esta clínica.'}, status=status.HTTP_403_FORBIDDEN)
            try:
                clinic = Clinic.objects.get(pk=clinic_param)
            except Clinic.DoesNotExist:
                return Response({'detail': 'Clínica no encontrada.'}, status=status.HTTP_400_BAD_REQUEST)
        elif isinstance(user, ClinicAgent):
            clinic = user.clinic
        elif user.clinic_id:
            clinic = user.clinic
        else:
            return Response({'detail': 'El usuario no tiene clínica asignada.'}, status=status.HTTP_400_BAD_REQUEST)

        if not date_str:
            return Response({'detail': 'El parámetro "date" es requerido (YYYY-MM-DD).'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            target_date = datetime.strptime(date_str, '%Y-%m-%d').date()
        except ValueError:
            return Response({'detail': 'Formato de fecha inválido. Usa YYYY-MM-DD.'}, status=status.HTTP_400_BAD_REQUEST)

        # Bug 6: no permitir fechas pasadas
        if target_date < timezone.localdate():
            return Response({'detail': 'No se pueden consultar slots para fechas pasadas.'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            duration = int(request.query_params.get('duration', 30))
            start_hour = int(request.query_params.get('start_hour', 8))
            end_hour = int(request.query_params.get('end_hour', 18))
        except ValueError:
            return Response({'detail': 'Los parámetros duration, start_hour y end_hour deben ser enteros.'}, status=status.HTTP_400_BAD_REQUEST)

        if duration <= 0 or start_hour < 0 or end_hour > 24 or start_hour >= end_hour:
            return Response({'detail': 'Parámetros de horario inválidos.'}, status=status.HTTP_400_BAD_REQUEST)

        slots = get_clinic_available_slots(
            clinic,
            target_date,
            duration_minutes=duration,
            start_hour=start_hour,
            end_hour=end_hour,
        )

        return Response({
            'date': date_str,
            'duration_minutes': duration,
            'available_slots': [slot.isoformat() for slot in slots],
        })

    @action(detail=True, methods=['get'], url_path='status')
    def get_status(self, request, pk=None):
        appointment = self.get_object()
        return Response({
            'id': str(appointment.pk),
            'status': appointment.status,
            'patient_name': appointment.patient_name or str(appointment.patient),
            'scheduled_at': appointment.scheduled_at,
            'confirmation_token': str(appointment.confirmation_token),
        })
    
    @action(
        detail=True,
        methods=['post'],
        url_path='confirm',
        permission_classes=[IsStaffOrAdmin],
    )
    def confirm(self, request, pk=None):
        """La clínica pone la cita en firme: `pending` → `confirmed`, y sin hold.

        Es la contrapartida autenticada de `/api/public/appointments/<token>/confirm/`,
        que es del paciente y NO cambia el estado. Confirmar es de la clínica, así
        que aquí no vale la API key del agente: solo staff o admin.
        """
        appointment = self.get_object()
        confirm_by_clinic(appointment, user=request.user)
        return Response(self.get_serializer(appointment).data)

    @action(detail=False, methods=['get'], url_path='pending-reminders')
    def pending_reminders(self, request):
        """Citas a las que toca mandarles recordatorio (`type=24h|3h`).

        La regla vive en `appointments.reminders.pending_reminder_queryset`, que
        comparte con el envío de WhatsApp desde Celery.
        """
        qs = pending_reminder_queryset(self.get_queryset(), request.query_params.get('type', '24h'))

        serializer = self.get_serializer(qs, many=True)
        return Response({'results': serializer.data, 'count': qs.count()})



class ProfessionalFilter(django_filters.FilterSet):
    clinic = django_filters.CharFilter(field_name='clinic_id')
    professional_type = django_filters.CharFilter(field_name='professional_type')
    service = django_filters.NumberFilter(field_name='services', lookup_expr='exact')
    is_active = django_filters.BooleanFilter(field_name='is_active')
    accepts_online_booking = django_filters.BooleanFilter(field_name='accepts_online_booking')

    class Meta:
        model = Professional
        fields = ['clinic', 'professional_type', 'service', 'is_active', 'accepts_online_booking']


class ProfessionalViewSet(viewsets.ModelViewSet):
    serializer_class = ProfessionalSerializer
    permission_classes = [IsStaffOrAdmin | IsAgentClinicKey]
    filterset_class = ProfessionalFilter
    search_fields = ['user__first_name', 'user__last_name', 'user__email']
    ordering_fields = ['user__first_name', 'user__last_name', 'user__email', 'professional_type']
    ordering = ['user__first_name', 'user__last_name']

    def get_queryset(self):
        queryset = Professional.objects.select_related('user', 'clinic').prefetch_related('services', 'schedules')
        user = self.request.user
        if isinstance(user, ClinicAgent):
            return queryset.filter(clinic=user.clinic)
        if not user.clinic_id:
            return queryset
        return queryset.filter(clinic=user.clinic)

    @action(detail=True, methods=['get'], url_path='available-slots')
    def available_slots(self, request, pk=None):
        professional = self.get_object()
        date_str = request.query_params.get('date')

        if not date_str:
            return Response(
                {'detail': 'El parámetro "date" es requerido (YYYY-MM-DD).'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            target_date = datetime.strptime(date_str, '%Y-%m-%d').date()
        except ValueError:
            return Response(
                {'detail': 'Formato de fecha inválido. Usa YYYY-MM-DD.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            duration = int(request.query_params.get('duration', 30))
        except ValueError:
            return Response(
                {'detail': 'El parámetro "duration" debe ser un entero.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if duration <= 0:
            return Response({'detail': 'El parámetro "duration" debe ser mayor que 0.'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            start_hour = request.query_params.get('start_hour')
            end_hour = request.query_params.get('end_hour')
            start_hour = int(start_hour) if start_hour is not None else None
            end_hour = int(end_hour) if end_hour is not None else None
        except ValueError:
            return Response(
                {'detail': 'Los parámetros start_hour y end_hour deben ser enteros.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        availability = get_professional_availability(
            professional,
            target_date,
            duration_minutes=duration,
            start_hour=start_hour,
            end_hour=end_hour,
        )

        clinic = professional.clinic
        # Primer instante reservable, en la zona de la clínica (como los huecos).
        # El agente lo usa para saber si lo que pide el paciente se queda fuera
        # SOLO por la antelación mínima, y avisar únicamente entonces.
        earliest = booking_cutoff(clinic).astimezone(ZoneInfo(clinic.timezone)).isoformat()

        if not availability.works_this_day:
            return Response({
                'professional_id': professional.pk,
                'professional_name': str(professional),
                'date': date_str,
                'works_this_day': False,
                'min_notice_minutes': clinic.min_booking_notice_minutes,
                'earliest_bookable': earliest,
                'available_slots': [],
            })

        return Response({
            'professional_id': professional.pk,
            'professional_name': str(professional),
            'date': date_str,
            'works_this_day': True,
            'schedule': {
                'start_time': availability.schedule_start.strftime('%H:%M'),
                'end_time': availability.schedule_end.strftime('%H:%M'),
            },
            'duration_minutes': duration,
            'min_notice_minutes': clinic.min_booking_notice_minutes,
            'earliest_bookable': earliest,
            'available_slots': [slot.isoformat() for slot in availability.slots],
        })

    @action(detail=True, methods=['get'], url_path='services')
    def services(self, request, pk=None):
        professional = self.get_object()
        from appointments.serializers import ServiceMinimalSerializer
        serializer = ServiceMinimalSerializer(professional.services.all(), many=True)
        return Response({'professional_id': professional.pk, 'services': serializer.data})


class ProfessionalScheduleFilter(django_filters.FilterSet):
    professional = django_filters.NumberFilter(field_name='professional_id')
    day_of_week = django_filters.NumberFilter(field_name='day_of_week')
    is_active = django_filters.BooleanFilter(field_name='is_active')

    class Meta:
        model = ProfessionalSchedule
        fields = ['professional', 'day_of_week', 'is_active']


class ProfessionalScheduleViewSet(viewsets.ModelViewSet):
    serializer_class = ProfessionalScheduleSerializer
    permission_classes = [IsStaffOrAdmin | IsAgentClinicKey]
    filterset_class = ProfessionalScheduleFilter
    ordering_fields = ['day_of_week', 'start_time']
    ordering = ['day_of_week']

    def get_queryset(self):
        queryset = ProfessionalSchedule.objects.select_related('professional__user', 'professional__clinic')
        user = self.request.user
        if isinstance(user, ClinicAgent):
            return queryset.filter(professional__clinic=user.clinic)
        if not user.clinic_id:
            return queryset
        return queryset.filter(professional__clinic=user.clinic)


#: Cada fila de la agenda es media hora (también cada casilla donde se crea una cita).
SLOT_MINUTES = 30
#: Alto mínimo de una fila. Por debajo de esto una tarjeta de 30 min no cabe ni con
#: una línea; por encima, las filas se reparten el alto de pantalla.
ROW_MIN_PX = 28
#: Gris pizarra: color de una cita sin servicio (o de un servicio sin color).
FALLBACK_SERVICE_COLOR = '#64748b'


class AppointmentCalendarView(LoginRequiredMixin, TemplateView):
    template_name = 'appointments/calendar.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        week_start = self._get_week_start()
        week_days = [week_start + timedelta(days=offset) for offset in range(7)]

        user = self.request.user

        # Determinar si el usuario tiene perfil de profesional
        try:
            professional = user.professional_profile if user.is_authenticated else None
        except Professional.DoesNotExist:
            professional = None

        appointments_qs = Appointment.objects.select_related('patient', 'service', 'professional__user').filter(
            scheduled_at__date__gte=week_start,
            scheduled_at__date__lte=week_start + timedelta(days=6),
        ).exclude(status=Appointment.Status.CANCELLED)
        schedules_qs = ProfessionalSchedule.objects.filter(is_active=True).select_related('professional__user')
        # Ampliaciones de un día (`ProfessionalExtraHours`) de la semana: abren la agenda
        # igual que un tramo del horario, pero solo ese día.
        extras_qs = ProfessionalExtraHours.objects.filter(
            date__gte=week_start, date__lte=week_start + timedelta(days=6),
        )

        if professional:
            # Vista personal: solo sus citas y su horario
            appointments_qs = appointments_qs.filter(professional=professional)
            schedules_qs = schedules_qs.filter(professional=professional)
            extras_qs = extras_qs.filter(professional=professional)
        elif user.clinic_id:
            # Admin de clínica (o superusuario con clínica): toda su clínica
            appointments_qs = appointments_qs.filter(clinic=user.clinic)
            schedules_qs = schedules_qs.filter(professional__clinic=user.clinic)
            extras_qs = extras_qs.filter(professional__clinic=user.clinic)
        elif user.is_superuser:
            # Superusuario de plataforma (sin clínica): ve todas las clínicas
            pass
        else:
            # Usuario autenticado sin clínica ni perfil: no ve nada de otras clínicas
            appointments_qs = appointments_qs.none()
            schedules_qs = schedules_qs.none()
            extras_qs = extras_qs.none()

        # Materializar para poder anotar cada cita con su columna de solapamiento.
        appointments = list(appointments_qs)
        self._assign_overlap_columns(appointments)

        # Agrupar por día de la semana
        schedule_by_dow = {}
        for s in schedules_qs:
            schedule_by_dow.setdefault(s.day_of_week, []).append(s)

        has_schedules = bool(schedule_by_dow)

        def minutes(t):
            return t.hour * 60 + t.minute

        # Tramos de cada día en minutos desde medianoche: [(inicio, fin), ...]
        intervals_by_dow = {
            dow: [(minutes(s.start_time), minutes(s.end_time)) for s in sl]
            for dow, sl in schedule_by_dow.items()
        }

        # Lo ampliado un día concreto, por fecha y en los mismos minutos. Sin horarios
        # semanales en el alcance (`has_schedules` falso) la agenda ya está toda abierta y
        # no hay nada que ampliar.
        extras_by_day = {}
        if has_schedules:
            for extra in extras_qs:
                extras_by_day.setdefault(extra.date, []).append(
                    (minutes(extra.start_time), minutes(extra.end_time))
                )

        # Citas con su posición en minutos locales. Una cita fuera de horario (dada
        # a mano o antes de cambiar el horario) también tiene que verse: amplía el
        # rango de la rejilla en vez de quedarse sin pintar.
        placed = []
        for appt in appointments:
            start_local = timezone.localtime(appt.scheduled_at)
            end_local = timezone.localtime(appt.get_end_datetime())
            start_min = minutes(start_local)
            end_min = 24 * 60 if end_local.date() > start_local.date() else minutes(end_local)
            end_min = max(end_min, start_min + 5)
            placed.append((appt, start_local.date(), start_min, end_min))

        # Rango global: lo que cubra cualquier horario o cita, a filas de media hora.
        if has_schedules:
            # La ampliación entra en el rango aunque cuelgue del horario de cualquier día:
            # sin esto, abrir hasta las 21:00 no dibujaría ninguna casilla nueva.
            every_window = [w for iv in intervals_by_dow.values() for w in iv]
            every_window += [w for ws in extras_by_day.values() for w in ws]
            lo = min(a for a, _ in every_window)
            hi = max(b for _, b in every_window)
        else:
            lo, hi = 8 * 60, 18 * 60
        if placed:
            lo = min(lo, min(p[2] for p in placed))
            hi = max(hi, max(p[3] for p in placed))
        range_start = lo // SLOT_MINUTES * SLOT_MINUTES
        range_end = -(-hi // SLOT_MINUTES) * SLOT_MINUTES
        range_end = min(max(range_end, range_start + SLOT_MINUTES), 24 * 60)
        total_minutes = range_end - range_start
        slot_starts = list(range(range_start, range_end, SLOT_MINUTES))

        # Etiquetas de la columna de horas: una por fila.
        time_slots = [
            {'label': f'{m // 60}:{m % 60:02d}', 'is_hour': m % 60 == 0}
            for m in slot_starts
        ]

        # Cierres de la clínica y ausencias propias de la semana, ya en minutos locales de
        # cada día. Sin clínica (superusuario de plataforma sin perfil) no hay nada que pintar.
        clinic = professional.clinic if professional else user.clinic
        blocked_by_day = self._blocked_spans(week_days, clinic, professional)

        cards_by_day = {}
        for appt, day, start_min, end_min in placed:
            appt.top_pct = str(round((start_min - range_start) / total_minutes * 100, 4))
            appt.height_pct = str(round((end_min - start_min) / total_minutes * 100, 4))
            appt.duration_min = end_min - start_min
            appt.tall = appt.duration_min >= 45
            appt.dot_color = appt.service.color if appt.service_id and appt.service.color else FALLBACK_SERVICE_COLOR
            cards_by_day.setdefault(day, []).append(appt)

        days_with_appointments = set(cards_by_day)

        # Construir info de cada columna del calendario
        week_days_info = []
        for day in week_days:
            dow = day.weekday()
            regular_ivs = intervals_by_dow.get(dow, [])
            day_extras = extras_by_day.get(day, [])
            ivs = regular_ivs + day_extras

            if has_schedules and ivs:
                min_start = min(a for a, _ in ivs)
                max_end = max(b for _, b in ivs)
                schedule_label = f'{min_start // 60:02d}:{min_start % 60:02d}–{max_end // 60:02d}:{max_end % 60:02d}'
                is_working = True
            elif has_schedules:
                min_start = max_end = 0
                schedule_label = ''
                is_working = False
            else:
                # Sin horarios configurados: comportamiento anterior (todo activo). Es lo
                # «normal» de la agenda, no una ampliación: ninguna casilla sale marcada.
                ivs = regular_ivs = [(range_start, range_end)]
                min_start, max_end = range_start, range_end
                schedule_label = ''
                is_working = True

            # Lo que cierra la agenda de este día: el cierre de la clínica y, en la agenda
            # personal, las ausencias de su dueño. En ambos casos una cita ahí la
            # rechazaría la validación, así que las casillas no son pulsables.
            closed_spans = blocked_by_day.get(day, [])

            cells = []
            for m in slot_starts:
                hit = next((s for s in closed_spans if s['start'] < m + SLOT_MINUTES and s['end'] > m), None)
                if hit is not None:
                    # La etiqueta va solo en la primera casilla de cada tramo cerrado.
                    first = m <= hit['start'] < m + SLOT_MINUTES or (m == slot_starts[0] and hit['start'] < m)
                    cells.append({
                        'time': f'{m // 60:02d}:{m % 60:02d}',
                        'state': hit['kind'],
                        'label': hit['label'] if first else '',
                    })
                    continue
                if any(a < m + SLOT_MINUTES and b > m for a, b in ivs):
                    state = 'work'
                elif is_working and min_start <= m < max_end:
                    # Parón entre turnos (jornada partida): dentro de la jornada pero
                    # sin ningún tramo. Se distingue así de la hora de fuera de jornada.
                    state = 'break'
                else:
                    state = 'off'
                cells.append({
                    'time': f'{m // 60:02d}:{m % 60:02d}',
                    'state': state,
                    'label': '',
                    # Abierta solo por la ampliación de ese día: se pinta distinta para que
                    # nadie crea que es el horario de siempre.
                    'extended': state == 'work' and not any(
                        a < m + SLOT_MINUTES and b > m for a, b in regular_ivs
                    ),
                })

            # Cerrado el día entero: se avisa también en la cabecera de la columna.
            whole_day = next(
                (s for s in closed_spans if s['start'] <= 0 and s['end'] >= 24 * 60), None
            )

            week_days_info.append({
                'date': day,
                'dow': dow,
                'has_appointments': day in days_with_appointments,
                'is_working': is_working,
                'schedule_label': schedule_label,
                'cells': cells,
                'cards': cards_by_day.get(day, []),
                'closed_label': whole_day['label'] if whole_day else '',
                'extended_label': _extended_label(day_extras, regular_ivs),
            })

        # Los días no laborables no ocupan columna: se avisan aparte. Salvo que
        # tengan citas (se dieron antes de cambiar el horario o a mano): ocultar
        # una columna con citas las haría desaparecer de la agenda.
        visible_days_info = [d for d in week_days_info if d['is_working'] or d['has_appointments']]
        hidden_days_info = [d for d in week_days_info if d not in visible_days_info]

        context.update({
            'appointments': appointments,
            'professional': professional,
            'visible_days_info': visible_days_info,
            'hidden_days_info': hidden_days_info,
            'week_start': week_start,
            'week_end': week_start + timedelta(days=6),
            'previous_week': week_start - timedelta(days=7),
            'next_week': week_start + timedelta(days=7),
            'week_days_info': week_days_info,
            'time_slots': time_slots,
            'row_min_px': ROW_MIN_PX,
            'has_schedules': has_schedules,
            # Para el aviso de «no hay horarios»: a un admin se le manda a la
            # lista de profesionales, y a quien solo puede tocar el suyo, a su
            # pestaña de «Mi cuenta». Un enlace a una vista prohibida es peor
            # que no ponerlo.
            'can_manage': is_clinic_admin(user),
            'section': 'calendar',
        })
        return context

    @staticmethod
    def _assign_overlap_columns(appointments):
        """Reparte en columnas las citas que se solapan en el tiempo (mismo día).

        Sin esto, dos citas en el mismo tramo (dos profesionales a las 10:00, o
        dos pendientes) se pintan una encima de otra y solo se ve la de arriba.
        A cada cita le fija `col_left` y `col_width` (porcentajes del ancho de la
        casilla) para que N solapadas ocupen 1/N cada una, lado a lado.
        """
        by_day = {}
        for appt in appointments:
            dia = timezone.localtime(appt.scheduled_at).date()
            by_day.setdefault(dia, []).append(appt)

        for day_appts in by_day.values():
            day_appts.sort(key=lambda a: a.scheduled_at)
            # Un "cluster" es un grupo de citas encadenadas por solapamiento: se
            # reparten el ancho entre ellas, independientes de los demás clusters.
            cluster = []
            cluster_end = None
            for appt in day_appts:
                if cluster and appt.scheduled_at >= cluster_end:
                    AppointmentCalendarView._layout_cluster(cluster)
                    cluster = []
                    cluster_end = None
                cluster.append(appt)
                fin = appt.get_end_datetime()
                cluster_end = fin if cluster_end is None else max(cluster_end, fin)
            if cluster:
                AppointmentCalendarView._layout_cluster(cluster)

    @staticmethod
    def _layout_cluster(cluster):
        """Asigna columna a cada cita del cluster (greedy: primera columna libre)."""
        columns = []  # fin de la última cita colocada en cada columna
        for appt in cluster:
            for i, col_end in enumerate(columns):
                if appt.scheduled_at >= col_end:
                    columns[i] = appt.get_end_datetime()
                    appt.col_index = i
                    break
            else:
                appt.col_index = len(columns)
                columns.append(appt.get_end_datetime())

        # Como str (con punto): si se pasaran como float, la localización es_ES los
        # formatea con coma decimal ("50,0") y rompe el calc() del CSS.
        n = len(columns)
        for appt in cluster:
            appt.col_width = str(round(100 / n, 2))
            appt.col_left = str(round(appt.col_index * 100 / n, 2))
            # Cita con el ancho entero: cabe el avatar además del nombre.
            appt.col_wide = n == 1

    def _get_week_start(self):
        week_param = self.request.GET.get('week')
        if week_param:
            try:
                return datetime.strptime(week_param, '%Y-%m-%d').date()
            except ValueError:
                pass
        today = timezone.localdate()
        return today - timedelta(days=today.weekday())

    @staticmethod
    def _blocked_spans(week_days, clinic, professional):
        """Lo que cierra la agenda en la semana, partido por día y en minutos locales.

        Devuelve `{día: [{start, end, label, kind}]}` con dos tipos:

        - `kind='closed'`: cierres de la clínica (`ClinicClosure`), para todos.
        - `kind='absent'`: las ausencias (`ProfessionalTimeOff`) **del propio profesional**,
          en su agenda personal. Las de los compañeros no se pintan: la vista de la clínica
          entera casi no se alcanza (una señal da un perfil de profesional a todo usuario
          con rol y clínica, así que cada cual ve la suya), y mostrar la ausencia ajena
          enseñaría a todo el personal por qué falta alguien.

        La etiqueta de una ausencia es genérica («Ausencia»), sin motivo ni nota: «Baja»
        o «Cita médica» son datos personales que ya tiene su dueño en su horario.
        """
        if clinic is None:
            return {}

        tz = timezone.get_current_timezone()
        window_start = datetime.combine(week_days[0], time(0), tzinfo=tz)
        window_end = datetime.combine(week_days[-1] + timedelta(days=1), time(0), tzinfo=tz)

        spans_by_day = {}

        def add(starts_at, ends_at, label, kind):
            for day, (start, end) in _day_spans(starts_at, ends_at, week_days, tz).items():
                spans_by_day.setdefault(day, []).append(
                    {'start': start, 'end': end, 'label': label, 'kind': kind}
                )

        for closure in ClinicClosure.objects.filter(
            clinic=clinic, starts_at__lt=window_end, ends_at__gt=window_start,
        ):
            add(closure.starts_at, closure.ends_at, _closure_label(closure), 'closed')

        if professional is not None:
            for absence in ProfessionalTimeOff.objects.filter(
                professional=professional, starts_at__lt=window_end, ends_at__gt=window_start,
            ):
                add(absence.starts_at, absence.ends_at, 'Ausencia', 'absent')
        return spans_by_day


def _uncovered(window, covering):
    """Las partes de `window` (inicio, fin en minutos) que ningún tramo de `covering` cubre."""
    pieces = [window]
    for cover_start, cover_end in sorted(covering):
        remaining = []
        for start, end in pieces:
            if cover_end <= start or cover_start >= end:
                remaining.append((start, end))
                continue
            if start < cover_start:
                remaining.append((start, cover_start))
            if cover_end < end:
                remaining.append((cover_end, end))
        pieces = remaining
    return pieces


def _extended_label(extras, regular):
    """Lo que la ampliación de un día añade al horario de siempre: «Ampliado 20:00–21:00».

    Vacío si no hay ampliación o si cae entera dentro de la jornada (no añade nada). Es
    lo que se lee en la cabecera de la columna, para que una hora de más no parezca un
    error del horario.
    """
    pieces = sorted(piece for window in extras for piece in _uncovered(window, regular))
    # En la vista de toda la clínica dos profesionales pueden ampliar las mismas horas.
    added = []
    for start, end in pieces:
        if added and start <= added[-1][1]:
            added[-1] = (added[-1][0], max(added[-1][1], end))
        else:
            added.append((start, end))
    if not added:
        return ''
    ranges = ', '.join(
        f'{start // 60:02d}:{start % 60:02d}–{end // 60:02d}:{end % 60:02d}' for start, end in added
    )
    return f'Ampliado {ranges}'


def _closure_label(closure):
    """Texto corto de un cierre para la agenda: «Cerrado · Festivo»."""
    if closure.reason == ClinicClosure.Reason.OTHER:
        return f'Cerrado · {closure.note}' if closure.note else 'Cerrado'
    return f'Cerrado · {closure.get_reason_display()}'


def _day_spans(starts_at, ends_at, week_days, tz):
    """Qué parte de [starts_at, ends_at) cae en cada día de `week_days`, en minutos locales.

    `{día: (minuto_inicio, minuto_fin)}`, con 0 como la medianoche y 1440 como el final
    del día. Un cierre de varios días da un tramo completo (0–1440) en los intermedios.
    """
    spans = {}
    for day in week_days:
        day_start = datetime.combine(day, time(0), tzinfo=tz)
        day_end = datetime.combine(day + timedelta(days=1), time(0), tzinfo=tz)
        low = max(starts_at, day_start)
        high = min(ends_at, day_end)
        if low >= high:
            continue
        low_local = low.astimezone(tz)
        high_local = high.astimezone(tz)
        start = low_local.hour * 60 + low_local.minute
        end = 24 * 60 if high >= day_end else high_local.hour * 60 + high_local.minute
        spans[day] = (start, end)
    return spans


class ClinicClosuresView(ClinicAdminRequiredMixin, TemplateView):
    """Cierres de la clínica: ver los próximos, añadir uno y quitarlo (solo administradores).

    Una sola pantalla, con el formulario encima de la lista. Un cierre bloquea las
    reservas del agente y las del panel por igual (`services.ineligibility_reason`),
    así que crear uno es una decisión de administrador, como los horarios.

    **No cancela ni mueve citas.** Si ya había citas dentro del tramo, se avisa de
    cuántas son y se dejan como están: quien decide qué hacer con cada paciente es la
    clínica, no una pantalla de configuración.
    """

    template_name = 'appointments/closures.html'

    #: Cuántos cierres pasados se enseñan, por si hay que recordar cuál fue.
    PAST_SHOWN = 10

    def get(self, request, *args, **kwargs):
        if request.user.clinic is None:
            return self._no_clinic(request)
        return self.render_to_response(self.get_context_data(form=ClinicClosureForm(clinic=request.user.clinic)))

    def post(self, request, *args, **kwargs):
        clinic = request.user.clinic
        if clinic is None:
            return self._no_clinic(request)

        form = ClinicClosureForm(request.POST, clinic=clinic)
        if not form.is_valid():
            return self.render_to_response(self.get_context_data(form=form))

        closure = form.save()
        # Las citas que ya hubiera dentro NO se tocan, y el aviso no va en un toast (se
        # iría a los 4 s): lo enseña la lista, junto al cierre, mientras siga habiéndolas.
        messages.success(request, f'Cierre guardado: {closure.span_label()}.')
        return redirect('appointments:closures')

    @staticmethod
    def _no_clinic(request):
        messages.error(request, 'Tu usuario no tiene una clínica asignada. Contacta con el administrador.')
        return redirect('appointments:calendar')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        clinic = self.request.user.clinic
        tz = ZoneInfo(clinic.timezone)
        now = timezone.now()

        upcoming = list(ClinicClosure.objects.filter(clinic=clinic, ends_at__gt=now).order_by('starts_at'))
        past = list(
            ClinicClosure.objects.filter(clinic=clinic, ends_at__lte=now).order_by('-starts_at')[:self.PAST_SHOWN]
        )
        for closure in upcoming + past:
            # Atributo suelto para la plantilla: el tramo ya en hora de la clínica.
            closure.label = closure.span_label(tz)
        for closure in upcoming:
            # Citas que ya estaban dentro cuando se cerró (o que se colaron después por
            # otra vía): hay que verlas para decidir qué hacer con cada paciente.
            closure.booked_count = live_appointments_between(
                clinic, closure.starts_at, closure.ends_at,
            ).count()
            closure.list_url = list_url_between(closure.starts_at, closure.ends_at)

        context.update({
            'upcoming': upcoming,
            'past': past,
            'section': 'calendar',
        })
        return context


class ClinicClosureDeleteView(ClinicAdminRequiredMixin, View):
    """Quita un cierre (POST). El de otra clínica es un 404, como cualquier objeto ajeno."""

    def post(self, request, pk):
        closure = get_object_or_404(ClinicClosure, pk=pk, clinic=request.user.clinic)
        label = closure.span_label()
        # `delete()` de la instancia y no del queryset: el borrado en bloque no deja
        # rastro en la auditoría.
        closure.delete()
        messages.success(request, f'Cierre quitado: {label}. Ese tramo vuelve a admitir citas.')
        return redirect('appointments:closures')


class AppointmentListView(LoginRequiredMixin, TemplateView):
    """Listado de citas del panel.

    Qué citas entran lo decide `AppointmentFilters`, no esta vista: aquí solo se
    encadena filtro → orden → paginación. Los filtros viajan por GET y la URL es
    la dirección real de lo que se ve, así que se puede pegar y recargar.

    **No registra `AccessLog`, y es deliberado.** Del filtro «con / sin
    procedimiento» solo sale un sí o un no: que la cita acabó en algo. Eso es
    información de agenda —la misma que el recuento del detalle de la cita—, no
    qué se le hizo al paciente. El contenido vive en la pestaña de la ficha
    (`patients:tab-procedures`), que sí es una lectura clínica y sí la registra.
    Mismo criterio que `DashboardAppointmentManageView`: la frontera se cruza con
    un clic deliberado, y ese clic queda anotado.

    Si este listado pasa a enseñar el nombre, el importe o la zona de un
    procedimiento, tiene que instrumentar `AccessLog` (ver `audit/README.md`).
    """

    template_name = 'appointments/list.html'
    paginate_by = 20

    def get_professionals(self):
        """Los profesionales del desplegable «Asignado a», acotados a la clínica."""
        queryset = Professional.objects.select_related('user')
        user = self.request.user
        if user.clinic_id:
            return queryset.filter(clinic=user.clinic)
        if user.is_superuser:
            return queryset
        return queryset.none()

    def default_professional_id(self):
        """La ficha de quien mira, que es el valor por defecto de «Asignado a».

        `None` cuando no tiene ficha (un superusuario de plataforma sin clínica),
        y entonces el listado abre con todos.
        """
        professional = getattr(self.request.user, 'professional_profile', None)
        return professional.pk if professional else None

    def get_context_data(self, **kwargs):
        from django.core.paginator import Paginator
        context = super().get_context_data(**kwargs)
        appointments = Appointment.objects.select_related('patient', 'service', 'professional__user')

        # Aislamiento multitenant: cada usuario solo ve las citas de su clínica.
        # Un superusuario con clínica asignada queda acotado a ella; solo el
        # superusuario SIN clínica (equipo de plataforma) ve todas.
        user = self.request.user
        if user.clinic_id:
            appointments = appointments.filter(clinic=user.clinic)
        elif not user.is_superuser:
            appointments = appointments.none()

        filters = AppointmentFilters.from_query(
            self.request.GET,
            default_professional_id=self.default_professional_id(),
        )
        appointments = filters.order(filters.apply(annotate_procedures(appointments)))
        professionals = self.get_professionals()

        paginator = Paginator(appointments, self.paginate_by)
        page_number = self.request.GET.get('page')
        page_obj = paginator.get_page(page_number)

        context.update(
            {
                'appointments': page_obj,
                'page_obj': page_obj,
                'paginator': paginator,
                'is_paginated': paginator.num_pages > 1,
                'filters': filters,
                'professionals': professionals,
                'filter_summary': self.describe_filters(filters, professionals),
                'status_choices': Appointment.Status.choices,
                'procedure_choices': PROCEDURE_CHOICES,
                # Base de las URLs de orden y paginación, ya normalizada. Las
                # arma `{% appointment_query %}` a partir de esto, nunca de
                # request.GET.
                'appointment_query_base': filters.as_params(),
                'sort_query': urlencode(filters.toggled().as_params()),
                'appointments_list_url': 'appointments:list',
                'section': 'appointments',
            }
        )
        return context


    @staticmethod
    def describe_filters(filters, professionals):
        """Los filtros activos en frases cortas, para la barra plegada.

        Con la barra de filtros plegada hay que seguir viendo QUÉ está filtrado: un
        listado que oculta citas sin decir por qué parece que faltan.
        """
        from django.utils.formats import date_format

        summary = []
        if filters.date_from or filters.date_to:
            start = date_format(filters.date_from, 'j M') if filters.date_from else '…'
            end = date_format(filters.date_to, 'j M Y') if filters.date_to else '…'
            summary.append(f'{start} – {end}')
        if filters.professional:
            match = next((p for p in professionals if p.pk == filters.professional), None)
            if match is not None:
                summary.append(match.display_name)
        if filters.status:
            summary.append(dict(Appointment.Status.choices).get(filters.status, filters.status))
        if filters.procedure:
            summary.append(dict(PROCEDURE_CHOICES).get(filters.procedure, filters.procedure))
        return summary


def _searchable(*values) -> str:
    """Texto de búsqueda de una opción: minúsculas y sin acentos.

    Se calcula aquí, en el servidor, y viaja ya normalizado dentro de la opción:
    el filtro del navegador se queda en un `includes` sobre esta cadena, sin
    repetir en JavaScript una normalización que tiene que coincidir exactamente
    con la de aquí. Así «Núñez» aparece escribiendo «nunez» y al revés.

    Los valores repetidos se descartan (el teléfono suele venir a la vez como
    pista visible y como campo buscable): no aportan nada al filtro y engordan el
    HTML de cada opción.
    """
    unique = list(dict.fromkeys(str(value) for value in values if value))
    joined = ' '.join(unique)
    decomposed = unicodedata.normalize('NFKD', joined)
    return ''.join(char for char in decomposed if not unicodedata.combining(char)).lower()


def build_option_payload(*, pk, label, hint='', extra=()):
    """Una opción de los desplegables de la cita.

    Cuatro campos y ninguno de más: `label` es lo que se lee, `hint` lo que
    desambigua (teléfono del paciente, duración y precio del servicio) y
    `haystack` lo que se filtra. Se construye a mano en vez de con el serializer
    de DRF porque aquel devuelve el modelo entero, y esta lista viaja dentro del
    HTML: cuantos menos datos personales lleve, mejor.
    """
    return {
        'id': pk,
        'label': label,
        'hint': hint or '',
        'haystack': _searchable(label, hint, *extra),
    }


class AppointmentCreateView(LoginRequiredMixin, FormView):
    """Alta manual de citas desde el panel (staff/admin).

    Acepta valores iniciales por query string (scheduled_at o date+time,
    patient, service) para que el calendario pueda enlazar aquí con la
    fecha/hora prerrellenadas.

    **Una vista, dos presentaciones.** Con la cabecera de htmx devuelve el
    fragmento que la agenda carga en su **panel lateral** al pulsar una casilla
    vacía; sin ella, la página completa de siempre. La diferencia es la plantilla
    y nada más: el formulario, la validación y el alta por `create_appointment()`
    son los mismos, así que la vía sin JavaScript sigue funcionando igual y no hay
    dos caminos que puedan divergir.

    El panel lateral, y no un diálogo centrado, porque **el calendario tiene que
    seguir a la vista** mientras se rellena la cita: es lo que permite ver qué
    hay alrededor del hueco que se está ocupando.

    Los desplegables de paciente y servicio llegan **con su lista ya dentro**
    (ver `build_option_payload`): un autocompletado que no enseña nada hasta la
    segunda letra no deja *ver* qué hay, y en una clínica con decenas de pacientes
    eso es peor que un desplegable. El filtrado al escribir ocurre en el
    navegador; el servidor solo entra como respaldo si la lista se ha truncado.
    """

    template_name = 'appointments/appointment_form.html'
    #: Lo que se devuelve a htmx: el formulario para el panel lateral de la agenda.
    panel_template_name = 'appointments/partials/_appointment_form_panel.html'
    form_class = AppointmentForm

    #: Cuántas opciones se precargan como máximo en el HTML. Por encima de esto,
    #: el desplegable sigue filtrando en cliente lo que trae y además consulta al
    #: endpoint de búsqueda: así una clínica con miles de pacientes no infla la
    #: página, y ninguna se queda sin poder encontrar a alguien.
    preload_limit = 500

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated and not request.user.clinic_id:
            messages.error(request, 'Tu usuario no tiene una clínica asignada.')
            return redirect('appointments:calendar')
        return super().dispatch(request, *args, **kwargs)

    def get_preload_limit(self):
        """Tope de opciones precargadas. Override: `APPOINTMENT_PICKER_PRELOAD_LIMIT`."""
        from django.conf import settings

        return getattr(settings, 'APPOINTMENT_PICKER_PRELOAD_LIMIT', self.preload_limit)

    def is_htmx_request(self):
        """¿Hay que responder con el fragmento del panel?

        `HX-History-Restore-Request` se excluye por lo mismo que en la ficha del
        paciente (`PatientTabView.is_htmx_swap`): al volver atrás sin caché, htmx
        vuelve a pedir la página con `HX-Request` para restaurar el `body`, y
        devolverle el fragmento dejaría la pantalla reducida al formulario.
        """
        headers = self.request.headers
        return bool(headers.get('HX-Request')) and not headers.get('HX-History-Restore-Request')

    def get_template_names(self):
        if self.is_htmx_request():
            return [self.panel_template_name]
        return [self.template_name]

    def render_to_response(self, context, **response_kwargs):
        """El formulario no se cachea: lleva dentro la lista de pacientes.

        Son datos personales, así que no pueden quedarse en el caché del navegador
        ni en un proxy intermedio. Y de paso evita el efecto de ver una versión
        anterior del formulario al volver a abrir el mismo hueco.
        """
        response = super().render_to_response(context, **response_kwargs)
        response['Cache-Control'] = 'private, no-store, max-age=0'
        return response

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['clinic'] = self.request.user.clinic
        return kwargs

    def get_initial(self):
        initial = super().get_initial()
        params = self.request.GET

        # scheduled_at ISO tiene prioridad; si no, date + time sueltos.
        scheduled_at = params.get('scheduled_at')
        if scheduled_at:
            parsed = timezone.datetime.fromisoformat(scheduled_at)
            if timezone.is_aware(parsed):
                tz = ZoneInfo(self.request.user.clinic.timezone)
                parsed = parsed.astimezone(tz)
            initial['date'] = parsed.date()
            initial['time'] = parsed.time().replace(second=0, microsecond=0)
        else:
            if params.get('date'):
                initial['date'] = params['date']
            if params.get('time'):
                initial['time'] = params['time']

        if params.get('patient'):
            initial['patient'] = params['patient']
        if params.get('service'):
            initial['service'] = params['service']

        # Profesional por defecto: el propio usuario si tiene perfil profesional
        # (salvo que venga otro indicado por query string).
        if params.get('professional'):
            initial['professional'] = params['professional']
        else:
            try:
                initial['professional'] = self.request.user.professional_profile.pk
            except Professional.DoesNotExist:
                pass
        return initial

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['section'] = 'appointments'
        # «Volver» y «Cancelar»: a la página de la que se vino (ver core.navigation).
        context['back_url'] = back_url(self.request, reverse('appointments:calendar'))
        # Enlace de alta rápida de paciente que vuelve a este mismo form.
        new_patient_next = self.request.get_full_path()
        context['new_patient_url'] = f"{reverse_lazy('patients:create')}?{urlencode({'next': new_patient_next})}"

        # URLs de búsqueda: son el RESPALDO de los desplegables, no su fuente
        # normal. Solo se consultan cuando la lista precargada se ha truncado.
        context['patients_search_url'] = reverse('patient-list')
        context['services_search_url'] = reverse('service-list')

        # La cita se envía a esta misma URL con su query string intacta: así el
        # POST del panel conserva la semana que se estaba mirando (y la
        # fecha/hora, si hubiera que repintar el formulario).
        context['form_action'] = self.request.get_full_path()
        context['is_panel'] = self.is_htmx_request()
        context['slot_label'] = self.describe_slot(context['form'])

        patients, patients_truncated = self.get_patient_options()
        services, services_truncated = self.get_service_options()
        context.update({
            'patient_options': patients,
            'service_options': services,
            # Si alguna de las dos listas se ha truncado, el desplegable
            # correspondiente activa la búsqueda en servidor como respaldo.
            'patients_truncated': patients_truncated,
            'services_truncated': services_truncated,
            'options_truncated': patients_truncated or services_truncated,
        })
        self.log_patient_options_access(patients)

        # Texto a mostrar en el combobox al cargar: si venimos de un POST
        # inválido usamos lo que el usuario había tecleado; si no, resolvemos
        # el paciente/servicio inicial (p. ej. prerrellenado desde el calendario).
        if self.request.method == 'POST':
            context['initial_patient_label'] = self.request.POST.get('patient_search', '')
            context['initial_service_label'] = self.request.POST.get('service_search', '')
        else:
            context['initial_patient_label'] = self._initial_label(
                Patient.objects.filter(clinic=self.request.user.clinic), self.request.GET.get('patient')
            )
            context['initial_service_label'] = self._initial_label(
                Service.objects.filter(clinic=self.request.user.clinic), self.request.GET.get('service')
            )
        return context

    def describe_slot(self, form):
        """El hueco elegido, en legible: «viernes 31 de julio a las 10:00».

        Se arma aquí y no en la plantilla porque el valor del campo puede ser una
        cadena ISO (viene del calendario por query string, o de un POST) o ya un
        `date` (`scheduled_at` parseado en `get_initial`), y el filtro `date` de
        las plantillas deja pasar la cadena sin formatear — quedaría un
        «2026-07-31» a la vista.
        """
        from django.utils.dateparse import parse_date
        from django.utils.formats import date_format

        raw_date = form['date'].value()
        raw_time = form['time'].value()
        if not raw_date or not raw_time:
            return ''

        day = raw_date if isinstance(raw_date, date_type) else parse_date(str(raw_date))
        if day is None:
            return ''
        # `str(raw_time)[:5]`: un `time` se imprime como «10:00:00» y lo que se
        # lee es la hora y los minutos.
        return f'{date_format(day, r"l j \d\e F")} a las {str(raw_time)[:5]}'

    # -- opciones de los desplegables ---------------------------------------

    def get_patient_options(self):
        """`(opciones, truncada)` de los pacientes de la clínica del usuario.

        Se pide **una opción más que el tope** para saber si la lista está
        completa sin lanzar un `COUNT` aparte.
        """
        limit = self.get_preload_limit()
        patients = list(
            Patient.objects
            .filter(clinic=self.request.user.clinic, archived_at__isnull=True)
            .order_by('last_name', 'first_name')[:limit + 1]
        )
        truncated = len(patients) > limit
        return [
            build_option_payload(
                pk=patient.pk,
                label=f'{patient.first_name} {patient.last_name}'.strip(),
                hint=patient.phone or patient.email,
                extra=(patient.phone, patient.email),
            )
            for patient in patients[:limit]
        ], truncated

    def get_service_options(self):
        """`(opciones, truncada)` de los servicios ACTIVOS de la clínica.

        El mismo filtro que el `queryset` del formulario
        (`AppointmentForm.__init__`): un desplegable que ofreciera un servicio
        retirado acabaría en un error de validación sin explicación.
        """
        limit = self.get_preload_limit()
        services = list(
            Service.objects
            .filter(clinic=self.request.user.clinic, is_active=True)
            .order_by('name')[:limit + 1]
        )
        truncated = len(services) > limit
        return [
            build_option_payload(
                pk=service.pk,
                label=service.name,
                hint=f'{service.duration_display} · {service.price_display}',
            )
            for service in services[:limit]
        ], truncated

    def log_patient_options_access(self, options):
        """Deja el listado de pacientes en `AccessLog`.

        Cuando el desplegable buscaba contra la API, ese acceso lo registraba
        `AuditedViewSetMixin` en cada consulta. Al precargar la lista aquí, sin
        esta llamada el acceso desaparecería del registro — y el criterio del
        proyecto es que las lecturas se declaran, porque no emiten señales (ver
        `audit/README.md`).
        """
        log_access(
            action=AccessLog.Action.LIST,
            result_count=len(options),
            request=self.request,
        )

    @staticmethod
    def _initial_label(queryset, pk):
        if not pk:
            return ''
        obj = queryset.filter(pk=pk).first()
        return str(obj) if obj else ''

    def form_valid(self, form):
        data = form.cleaned_data
        actor_label = self.request.user.get_full_name() or self.request.user.email
        try:
            self.appointment = create_appointment(
                clinic=self.request.user.clinic,
                patient=data['patient'],
                # Solo con «sin ficha»: el form deja vacíos estos tres si hay paciente.
                patient_name=data['patient_name'],
                patient_phone=data['patient_phone'],
                contact_email=data['contact_email'],
                service=data['service'],
                professional=data.get('professional'),
                scheduled_at=data['scheduled_at'],
                end_at=data.get('end_at'),
                notes=data.get('notes', ''),
                actor=AppointmentStatusHistory.Actor.STAFF,
                actor_label=actor_label,
                # Alta desde el panel: el staff sí puede asignar citas a un
                # profesional que no acepta reservas online. Todo lo demás
                # (horario, ausencias, solapamientos) se sigue validando igual.
                require_online_booking=False,
                # La pone la clínica, así que nace en firme y sin hold: no hay
                # nada que validar después.
                source=Appointment.Source.STAFF,
            )
        except AppointmentDomainError as error:
            # El profesional elegido no puede atender la cita (horario, ausencia,
            # solapamiento…). El motivo viene del service; se muestra en el form,
            # que en el panel se repinta dentro de él.
            form.add_error('professional', error.detail['message'])
            return self.form_invalid(form)

        messages.success(self.request, 'Cita creada correctamente.')

        if self.is_htmx_request():
            # `HX-Redirect` y no un fragmento: la cita nueva cambia el reparto en
            # columnas de las que solapan con ella, así que el grid se vuelve a
            # calcular entero en el servidor. Recargar es también lo que hace
            # salir el aviso de éxito, que se pinta al cargar la página.
            response = HttpResponse(status=204)
            response['HX-Redirect'] = self.get_success_url()
            return response

        return redirect(self.get_success_url())

    def get_success_url(self):
        """La agenda, **en la semana que se estaba mirando**.

        Sin conservar `week`, guardar una cita de la semana que viene devolvería
        a la semana actual y parecería que no se ha creado nada.
        """
        url = str(reverse_lazy('appointments:calendar'))
        week = self.request.GET.get('week') or self.request.POST.get('week')
        if week:
            return f'{url}?{urlencode({"week": week})}'
        return url


class AppointmentUpdateView(LoginRequiredMixin, FormView):
    """Modificar o reagendar una cita viva desde el panel (staff y admin).

    Cambia servicio, profesional, fecha, hora y notas; el paciente no se toca. Todo
    pasa por `update_appointment()`, que valida con las mismas reglas que el alta
    y, si la hora se mueve y la cita está confirmada, avisa al paciente por
    WhatsApp (`booking_changed`). La cita es de la clínica del usuario: de otra
    clínica es un 404, no un 403.

    No es historia clínica (datos de agenda), así que no lleva `AccessLog`; los
    cambios sí quedan en el `ChangeLog` porque `Appointment` está registrada.
    """

    template_name = 'appointments/appointment_edit.html'
    form_class = AppointmentEditForm

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        if not request.user.clinic_id:
            messages.error(request, 'Tu usuario no tiene una clínica asignada.')
            return redirect('appointments:calendar')

        self.appointment = get_object_or_404(
            Appointment.objects.select_related('clinic', 'patient', 'service', 'professional__user'),
            pk=kwargs['appointment_id'],
            clinic_id=request.user.clinic_id,
        )
        if self.appointment.status not in LIVE_STATUSES:
            messages.error(request, 'Esta cita ya no se puede modificar.')
            return redirect('core:dashboard-manage-appointment', appointment_id=self.appointment.pk)
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['appointment'] = self.appointment
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update({
            'section': 'appointments',
            'appointment': self.appointment,
            # Si el paciente se va a enterar, dicho antes de guardar. Vacío = se le avisará.
            'notice_blocker': notice_blocker(self.appointment, 'booking_changed'),
        })
        return context

    def form_valid(self, form):
        data = form.cleaned_data
        try:
            updated = update_appointment(
                self.appointment,
                scheduled_at=data['scheduled_at'],
                # Solo si el usuario tocó la hora de fin: si no, el service decide
                # (duración del servicio nuevo, o la que la cita ya tenía).
                end_at=data.get('end_at') if 'end_time' in form.changed_data else None,
                professional=data['professional'],
                service=data['service'],
                notes=data['notes'],
                notify_patient=data['notify_patient'],
            )
        except InvalidTransition as error:
            # Cambió de estado mientras se rellenaba el formulario (la canceló el paciente).
            messages.error(self.request, error.detail['message'])
            return redirect('core:dashboard-manage-appointment', appointment_id=self.appointment.pk)
        except AppointmentDomainError as error:
            # El hueco no vale (ocupado, fuera de horario, ausencia…): el motivo viene del service.
            form.add_error(None, error.detail['message'])
            return self.form_invalid(form)

        moved = 'date' in form.changed_data or 'time' in form.changed_data
        if not ({'service', 'professional', 'date', 'time', 'end_time', 'notes'} & set(form.changed_data)):
            messages.info(self.request, 'No había cambios que guardar.')
        elif not moved:
            messages.success(self.request, 'Cita actualizada.')
        elif not data['notify_patient']:
            messages.success(self.request, 'Cita actualizada. No se ha avisado al paciente.')
        else:
            blocker = notice_blocker(updated, 'booking_changed')
            messages.success(
                self.request,
                'Cita actualizada. Se avisará al paciente por WhatsApp del cambio.' if not blocker
                else f'Cita actualizada. No se ha avisado al paciente: {blocker}',
            )
        return redirect('core:dashboard-manage-appointment', appointment_id=updated.pk)


class AppointmentActionByTokenAPIView(APIView):
    """Respuesta del PACIENTE al recordatorio, sin autenticación (n8n la llama).

    Mismo contrato de siempre: 200 con la cita serializada, 404 si el token no
    existe, 400 si la acción no se reconoce. Lo que cambió es la semántica de
    `confirm`, no la forma de la respuesta:

      - "SÍ" → se registra `patient_confirmed_at`. El `status` NO se toca: el
        hueco ya estaba bloqueado y sigue estándolo. Confirmar la cita (ponerla
        en firme) es cosa de la clínica, no del paciente.
      - "NO" → se cancela, porque eso sí libera el hueco.
    """

    permission_classes = [AllowAny]

    def post(self, request, token, action):
        try:
            appointment = Appointment.objects.get(confirmation_token=token)
        except Appointment.DoesNotExist:
            return Response({'detail': 'Invalid token.'}, status=status.HTTP_404_NOT_FOUND)

        if action == 'confirm':
            register_patient_confirmation(appointment)
        elif action == 'cancel':
            cancel_appointment(
                appointment,
                actor=AppointmentStatusHistory.Actor.PATIENT,
                actor_label='Paciente (recordatorio)',
                cancelled_by=Appointment.CancelledBy.PATIENT,
            )
        else:
            return Response({'detail': 'Unsupported action.'}, status=status.HTTP_400_BAD_REQUEST)

        return Response(AppointmentSerializer(appointment).data, status=status.HTTP_200_OK)


class ProfessionalListView(LoginRequiredMixin, ListView):
    model = Professional
    template_name = 'appointments/professional_list.html'
    context_object_name = 'professionals'
    ordering = ['user__first_name', 'user__last_name', 'user__email']

    def get_queryset(self):
        queryset = Professional.objects.select_related('user', 'clinic').prefetch_related('services').order_by(*self.ordering)
        user = self.request.user
        if not user.clinic_id:
            return queryset
        return queryset.filter(clinic=user.clinic)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['section'] = 'professionals'
        # La lista la ve todo el mundo (recepción necesita saber quién atiende y
        # qué ofrece); crear y editar fichas ajenas, solo administración.
        context['can_manage'] = is_clinic_admin(self.request.user)
        return context


class ProfessionalCreateView(ClinicAdminRequiredMixin, CreateView):
    model = Professional
    form_class = ProfessionalForm
    template_name = 'appointments/professional_form.html'
    success_url = reverse_lazy('professionals:list')

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated and not request.user.is_superuser and not request.user.clinic_id:
            messages.error(request, 'Tu usuario no tiene una clínica asignada.')
            return redirect('professionals:list')
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['request_user'] = self.request.user
        return kwargs

    def form_valid(self, form):
        if self.request.user.clinic_id:
            form.instance.clinic = self.request.user.clinic
        else:
            form.instance.clinic = form.cleaned_data['user'].clinic
        messages.success(self.request, 'Profesional creado correctamente.')
        return super().form_valid(form)


class ProfessionalUpdateView(ClinicAdminRequiredMixin, UpdateView):
    model = Professional
    form_class = ProfessionalForm
    template_name = 'appointments/professional_form.html'
    success_url = reverse_lazy('professionals:list')

    def get_queryset(self):
        queryset = Professional.objects.select_related('user', 'clinic').prefetch_related('services')
        user = self.request.user
        if not user.clinic_id:
            return queryset
        return queryset.filter(clinic=user.clinic)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['request_user'] = self.request.user
        return kwargs

    def _build_formsets(self, data=None):
        return build_schedule_formsets(self.object, data)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['section'] = 'professionals'
        # Verificación en dos pasos de ese usuario: el reseteo es cosa del admin
        # (`core:two-factor-reset`), y a uno mismo no se le ofrece.
        target = self.object.user
        context['two_factor_device'] = TOTPDevice.objects.filter(user=target).first()
        context['can_reset_two_factor'] = target.pk != self.request.user.pk
        # Al repintar tras un POST inválido, no re-vincular los formsets: ya vienen
        # en kwargs con sus errores. Solo se construyen frescos en el GET.
        if 'schedule_formset' not in context:
            context.update(self._build_formsets())
        return context

    def form_valid(self, form):
        if self.request.user.clinic_id:
            form.instance.clinic = self.request.user.clinic
        else:
            form.instance.clinic = form.cleaned_data['user'].clinic

        formsets = self._build_formsets(self.request.POST)
        if not all(fs.is_valid() for fs in formsets.values()):
            # Un formset inválido invalida todo el guardado: nada se escribe.
            return self.render_to_response(self.get_context_data(form=form, **formsets))

        self.object = form.save()
        for fs in formsets.values():
            fs.instance = self.object
            fs.save()

        messages.success(self.request, 'Profesional actualizado correctamente.')
        inside = appointments_inside_time_off(self.object)
        if inside:
            messages.warning(self.request, time_off_warning(inside))
        return redirect(self.get_success_url())


class AppointmentProcedureCreateView(AccessLogMixin, LoginRequiredMixin, TemplateView):
    """Registrar lo que se ha hecho en una cita. Es la puerta principal.

    Desde aquí la visita queda **enganchada a la cita** (`Visit.appointment`), que
    es lo que hace que el listado pueda distinguir las citas que acabaron en algo
    de las que no. Y no hay que preguntar ni quién atendió ni cuándo: lo dice la
    propia cita.

    El episodio sí se pregunta, porque la cita no lo sabe — salvo que esta cita
    ya tenga visita, y entonces su episodio manda y no se ofrece cambiarlo:
    colgar el procedimiento de otro proceso que el de la visita en la que se hizo
    sería incoherente.

    La otra puerta es `patients:procedure-create`, para lo que no sale de la
    agenda. Comparten formulario y `record_procedure()`.

    Sin API REST: formulario de sesión con CSRF, vedado al `Api-Key` del agente
    como el resto de la capa clínica. La lectura la registra `AccessLogMixin`; la
    escritura, las señales de auditoría.
    """

    template_name = 'appointments/procedure_form.html'

    def get_appointment(self):
        """La cita de la URL, acotada a la clínica de quien mira."""
        appointment = get_object_or_404(
            Appointment.objects.select_related('patient', 'service', 'professional__user', 'clinic'),
            pk=self.kwargs['appointment_id'],
        )
        user = self.request.user
        if (user.clinic_id and appointment.clinic_id != user.clinic_id) or (
            not user.clinic_id and not user.is_superuser
        ):
            raise PermissionDenied('No tienes permiso para gestionar esta cita.')
        return appointment

    def get_professional(self):
        return getattr(self.request.user, 'professional_profile', None)

    def get_existing_visit(self):
        """La visita que ya tenga esta cita, si la hay: fija el episodio."""
        from clinical.models import Visit

        return Visit.objects.filter(appointment=self.appointment).order_by('id').first()

    def get_form(self, data=None):
        return PerformedProcedureForm(
            data,
            patient=self.appointment.patient,
            professional=self.get_professional(),
            episode=self.visit.episode if self.visit else None,
        )

    def get_extra_lines(self, data=None):
        return extra_lines_formset(data, patient=self.appointment.patient)

    def setup_appointment(self):
        self.appointment = self.get_appointment()
        self.visit = self.get_existing_visit() if self.appointment.patient_id else None

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        self.setup_appointment()
        context['appointment'] = self.appointment
        context['patient'] = self.appointment.patient
        context['visit'] = self.visit
        context['section'] = 'appointments'
        context['cancel_url'] = reverse(
            'core:dashboard-manage-appointment', args=[self.appointment.pk]
        )
        # Una cita sin ficha de paciente no puede llegar a la historia clínica:
        # las citas del agente nacen con `patient` vacío si no se abrió ficha.
        if self.appointment.patient_id:
            context.setdefault('form', self.get_form())
            context.setdefault('extra_lines', self.get_extra_lines())
            # Lo normal es que se haya hecho lo que se reservó.
            form = context['form']
            if not form.is_bound and self.appointment.service_id:
                form.fields['service'].initial = self.appointment.service_id
                form.fields['performed_on'].initial = timezone.localdate(
                    self.appointment.scheduled_at
                )
        return context

    def post(self, request, *args, **kwargs):
        self.setup_appointment()
        if not self.appointment.patient_id:
            raise PermissionDenied('La cita no tiene ficha de paciente asociada.')

        form = self.get_form(data=request.POST)
        extra_lines = self.get_extra_lines(request.POST)
        # Las dos se validan siempre: así el error de una línea no esconde el de otra.
        valid = form.is_valid() & extra_lines.is_valid()
        if not valid:
            return self.render_to_response(
                self.get_context_data(form=form, extra_lines=extra_lines)
            )

        procedures = record_procedures(
            form,
            patient=self.appointment.patient,
            professional=self.get_professional(),
            appointment=self.appointment,
            extra_lines=extra_lines,
        )
        messages.success(
            request,
            f'{describe_recorded(procedures)} en la cita de {procedures[0].performed_at:%d/%m/%Y}.',
        )
        return redirect('core:dashboard-manage-appointment', appointment_id=self.appointment.pk)


class AppointmentVisitOpenView(AccessLogMixin, LoginRequiredMixin, TemplateView):
    """Abrir la visita clínica de una cita y pasar a escribir su nota.

    Es la puerta desde la agenda a la historia: la visita queda **enganchada a la
    cita** (`Visit.appointment`), con el profesional y la hora de la cita, y de ahí
    se salta a la nota. Reutiliza `visit_for_appointment`, la misma función que el
    alta de procedimientos, así que abrir la visita aquí y registrar un
    procedimiento después no crea dos visitas para el mismo encuentro.

    - Si la cita **ya tiene visita**, no hay nada que preguntar: se va derecho a su
      nota (el borrador pendiente, la última firmada, o una nota nueva).
    - Si no, solo falta saber de qué episodio cuelga: el abierto más reciente viene
      preseleccionado, o se abre uno nuevo con su motivo.

    Una cita sin ficha de paciente no llega a la historia (la historia clínica
    cuelga del paciente), y una cancelada tampoco. Sesión y CSRF, nunca API.
    La pantalla de elegir episodio lista motivos de consulta (texto clínico): la
    lectura queda en `AccessLog`, a nombre del paciente.
    """

    template_name = 'appointments/visit_open.html'

    def get_appointment(self):
        if not hasattr(self, 'appointment'):
            self.appointment = get_object_or_404(
                Appointment.objects.select_related('patient', 'service', 'professional__user', 'clinic'),
                pk=self.kwargs['appointment_id'],
            )
            user = self.request.user
            if (user.clinic_id and self.appointment.clinic_id != user.clinic_id) or (
                not user.clinic_id and not user.is_superuser
            ):
                raise PermissionDenied('No tienes permiso para gestionar esta cita.')
        return self.appointment

    def get_professional(self):
        return getattr(self.request.user, 'professional_profile', None)

    def get_access_patient(self):
        return self.get_appointment().patient

    def get_access_object(self):
        return self.get_appointment()

    def manage_url(self):
        return reverse('core:dashboard-manage-appointment', args=[self.get_appointment().pk])

    def refusal(self, request):
        """Por qué no se puede abrir la visita, o `None` si se puede."""
        appointment = self.get_appointment()
        if not appointment.patient_id:
            return 'Crea la ficha del paciente antes de abrir su visita: la historia clínica cuelga de ella.'
        if appointment.status == Appointment.Status.CANCELLED:
            return 'La cita está cancelada: no se puede abrir una visita.'
        return None

    def existing_visit(self):
        from clinical.models import Visit

        return Visit.objects.filter(appointment=self.get_appointment()).order_by('id').first()

    def landing(self, visit):
        from patients.history_views import visit_landing_url

        return visit_landing_url(visit, self.get_appointment().patient_id)

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated:
            reason = self.refusal(request)
            if reason:
                messages.error(request, reason)
                return redirect(self.manage_url())
            visit = self.existing_visit()
            if visit is not None:
                return redirect(self.landing(visit))
        return super().dispatch(request, *args, **kwargs)

    def get_form(self, data=None):
        return VisitOpenForm(data, patient=self.get_appointment().patient)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        appointment = self.get_appointment()
        context.update({
            'appointment': appointment,
            'patient': appointment.patient,
            'form': kwargs.get('form') or self.get_form(),
            'section': 'appointments',
            'cancel_url': self.manage_url(),
        })
        return context

    def post(self, request, *args, **kwargs):
        form = self.get_form(data=request.POST)
        if not form.is_valid():
            return self.render_to_response(self.get_context_data(form=form))

        appointment = self.get_appointment()
        professional = self.get_professional()
        # La visita exige profesional: el de la cita o, si la cita no lo tiene, el
        # de quien la abre. Sin ninguno de los dos no hay a quién atribuirla.
        if appointment.professional is None and professional is None:
            messages.error(
                request,
                'La cita no tiene profesional asignado y tu usuario no tiene perfil de profesional.',
            )
            return redirect(self.manage_url())

        with transaction.atomic():
            episode = form.cleaned_data.get('episode') or open_episode(
                appointment.patient,
                reason=form.cleaned_data['episode_reason'],
                professional=appointment.professional or professional,
            )
            visit = visit_for_appointment(appointment, episode=episode, professional=professional)
        messages.success(request, 'Visita abierta. Escribe la nota cuando quieras.')
        return redirect(self.landing(visit))
