import math

from django.conf import settings
from django.contrib import messages
from django.core.exceptions import ObjectDoesNotExist, PermissionDenied
from django.db.models import Q
from django.contrib.auth import update_session_auth_hash
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.views import LoginView, LogoutView
from django.utils.http import urlencode
from django.http import HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse_lazy
from django.utils import timezone
from django.views import View
from django.views.generic import TemplateView, UpdateView
from django.views.generic.base import ContextMixin, TemplateResponseMixin
from rest_framework import status, viewsets
from rest_framework.authtoken.views import ObtainAuthToken
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from appointments.forms import ProfessionalProfileForm, build_schedule_formsets
from appointments.filters import month_bounds
from appointments.models import Appointment, AppointmentStatusHistory
from appointments.services import (
    AppointmentDomainError,
    appointments_inside_time_off,
    cancel_appointment,
    confirm_by_clinic,
    create_patient_from_appointment,
    time_off_warning,
)
from audit.mixins import log_access
from audit.models import AccessLog
from billing.metrics import dashboard_revenue
from core import login_guard, two_factor
from core.dashboard import (
    appointments_by_status,
    booking_sources,
    clinic_professionals,
    agenda_by_hour,
    mark_free_slots,
    dashboard_alerts,
    greeting,
    month_quality,
    new_patients_summary,
    patients_to_recontact,
    today_agenda,
    top_services,
    upcoming_days,
    week_occupancy,
)
from notifications.inbox import push_enabled
from notifications.preferences import preference_rows, save_preferences
from patients.models import Patient, PatientGuardian
from core.forms import (
    AccountPasswordChangeForm,
    ClinicForm,
    PanelPreferenceForm,
    EmailAuthenticationForm,
)
from core.mixins import ClinicAdminRequiredMixin, ExportMixin, is_clinic_admin
from core.models import Clinic, PanelPreference, User
from core.permissions import IsAgentMasterKey, IsClinicAdminOrReadOnly, IsStaffOrAdmin
from core.serializers import AgentConfigSerializer, ClinicSerializer, UserSerializer


class ClinicLoginView(LoginView):
    """Login con límite de intentos y segundo factor.

    - El límite se consulta ANTES de mirar la contraseña (`core/login_guard.py`): un
      bloqueo que aun así la comprobara le diría al atacante si acertó.
    - Quien necesita el segundo factor (`requires_two_factor`) NO recibe sesión al
      acertar la contraseña: queda «pendiente» y pasa a `core/two_factor_views.py`.
      Solo se llama a `login()` cuando el código también es bueno.
    """

    form_class = EmailAuthenticationForm
    template_name = 'registration/login.html'
    redirect_authenticated_user = True

    def post(self, request, *args, **kwargs):
        self.email = login_guard.normalize_email(request.POST.get('username'))
        if login_guard.login_locked(request, self.email):
            # Ni se valida el formulario: `is_valid()` comprobaría la contraseña.
            form = self.form_class(request, initial={'username': request.POST.get('username', '')})
            return self.render_to_response(
                self.get_context_data(form=form, locked_message=login_guard.LOCKED_MESSAGE),
                status=429,
            )
        return super().post(request, *args, **kwargs)

    def form_invalid(self, form):
        # Solo cuentan las credenciales equivocadas: un campo vacío o un correo mal
        # escrito es un descuido, no un intento.
        if not form.errors.get('username') and not form.errors.get('password'):
            login_guard.record_login_failure(self.request, self.email)
        return super().form_invalid(form)

    def form_valid(self, form):
        user = form.get_user()
        login_guard.record_login_success(self.email)
        if two_factor.requires_two_factor(user):
            two_factor.start_pending(self.request, user, self.get_redirect_url())
            if two_factor.has_confirmed_device(user):
                return redirect('core:two-factor-verify')
            return redirect('core:two-factor-setup')
        response = super().form_valid(form)
        log_access(
            action=AccessLog.Action.LOGIN,
            description='Inicio de sesión',
            request=self.request,
        )
        return response


class ThrottledObtainAuthToken(ObtainAuthToken):
    """`POST /api/auth/token/` con el mismo límite de intentos que el login.

    Es otra puerta a la misma contraseña, y sin límite sería la más cómoda para
    probarlas. Comparte contadores con el login: cuenta por correo y por IP.
    """

    def post(self, request, *args, **kwargs):
        email = login_guard.normalize_email(request.data.get('username'))
        if login_guard.login_locked(request, email):
            return Response({'detail': login_guard.LOCKED_MESSAGE}, status=status.HTTP_429_TOO_MANY_REQUESTS)
        try:
            response = super().post(request, *args, **kwargs)
        except ValidationError:
            # Credenciales equivocadas (o campos vacíos): el serializador lanza, DRF
            # lo convierte en 400 más arriba. Un correo vacío no cuenta como intento.
            if email:
                login_guard.record_login_failure(request, email)
            raise
        login_guard.record_login_success(email)
        return response


class AdminLoginRedirectView(View):
    """El login del admin de Django, redirigido al nuestro.

    El de Django es otra puerta de entrada con su propio formulario: sin límite de
    intentos y sin segundo factor. Aquí se cierra; quien entra por nuestro login y
    es staff accede al admin igual.
    """

    def get(self, request):
        if request.user.is_authenticated:
            # Dentro pero sin permiso para el admin: redirigir al login lo
            # mandaría de vuelta aquí en bucle.
            raise PermissionDenied('Tu usuario no tiene acceso al panel de administración.')
        query = urlencode({'next': request.GET.get('next', '/admin/')})
        return redirect(f'{reverse_lazy("core:login")}?{query}')


class ClinicLogoutView(LogoutView):
    next_page = reverse_lazy('core:login')


class ClinicViewSet(ExportMixin, viewsets.ModelViewSet):
    serializer_class = ClinicSerializer
    permission_classes = [IsClinicAdminOrReadOnly]
    search_fields = ['name', 'clinic_id']
    ordering_fields = ['name', 'clinic_id']
    ordering = ['name']

    def get_queryset(self):
        user = self.request.user
        if user.is_superuser:
            return Clinic.objects.all()
        if not user.clinic_id:
            return Clinic.objects.none()
        return Clinic.objects.filter(clinic_id=user.clinic_id)


class UserViewSet(ExportMixin, viewsets.ModelViewSet):
    serializer_class = UserSerializer
    permission_classes = [IsClinicAdminOrReadOnly]
    search_fields = ['email', 'first_name', 'last_name']
    ordering_fields = ['email', 'first_name', 'last_name', 'role']
    ordering = ['email']

    def get_queryset(self):
        user = self.request.user
        queryset = User.objects.select_related('clinic', 'professional_profile')
        if not user.clinic_id:
            return queryset
        return queryset.filter(clinic=user.clinic)


class ClinicInfoView(LoginRequiredMixin, TemplateView):
    template_name = 'clinics/clinic_info.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['clinic_obj'] = self.request.user.clinic
        # Solo administración edita la clínica: sin esto, el botón llevaría a un 403.
        context['can_manage'] = is_clinic_admin(self.request.user)
        context['section'] = 'clinic'
        return context


class ClinicEditView(ClinicAdminRequiredMixin, UpdateView):
    # Los plazos de reserva y la integración condicionan lo que ofrece el agente
    # a los pacientes: es configuración, no un dato de perfil.
    model = Clinic
    form_class = ClinicForm
    template_name = 'clinics/clinic_edit.html'
    success_url = reverse_lazy('core:clinic-info')

    def get_object(self, queryset=None):
        return self.request.user.clinic

    def form_valid(self, form):
        messages.success(self.request, 'Información de la clínica actualizada correctamente.')
        return super().form_valid(form)


# --- Mi cuenta --------------------------------------------------------------
#
# Límite de intentos al teclear la contraseña actual. El contador vive en la
# sesión y no en una caché compartida a propósito: para llegar a este formulario
# hay que estar YA autenticado, así que la amenaza real es la sesión ajena (un
# equipo desatendido, una cookie robada), y quien borre la cookie para reiniciar
# el contador pierde con ella la sesión que le daba acceso.
PASSWORD_CHANGE_MAX_ATTEMPTS = 5
PASSWORD_CHANGE_LOCKOUT_SECONDS = 15 * 60
_PASSWORD_FAILS_KEY = 'pwd_change_fails'
_PASSWORD_LOCKED_UNTIL_KEY = 'pwd_change_locked_until'


def _password_lockout_remaining(session) -> int:
    """Minutos que quedan de bloqueo, o 0 si se puede intentar."""
    locked_until = session.get(_PASSWORD_LOCKED_UNTIL_KEY)
    if not locked_until:
        return 0
    remaining = locked_until - timezone.now().timestamp()
    if remaining <= 0:
        # Cumplido el castigo, se empieza de cero.
        _password_attempts_reset(session)
        return 0
    return max(1, math.ceil(remaining / 60))


def _password_attempt_failed(session) -> None:
    fails = session.get(_PASSWORD_FAILS_KEY, 0) + 1
    session[_PASSWORD_FAILS_KEY] = fails
    if fails >= PASSWORD_CHANGE_MAX_ATTEMPTS:
        session[_PASSWORD_LOCKED_UNTIL_KEY] = (
            timezone.now().timestamp() + PASSWORD_CHANGE_LOCKOUT_SECONDS
        )
    session.modified = True


def _password_attempts_reset(session) -> None:
    session.pop(_PASSWORD_FAILS_KEY, None)
    session.pop(_PASSWORD_LOCKED_UNTIL_KEY, None)
    session.modified = True


# «Mi cuenta» es una sola pantalla con pestañas, no varias páginas sueltas: antes
# había dos («Mi cuenta» y «Mi perfil») que compartían la tarjeta de contraseña y
# se diferenciaban en poco más que el rol y la clínica en solo lectura. Cada
# pestaña tiene su URL real —se comparte, se marca y se recarga— y htmx solo
# intercambia la región; sin JavaScript son enlaces normales. Mismo patrón que la
# ficha del paciente (`patients/_tab_region.html`).
#
# `needs_professional` deja fuera las dos pestañas de la ficha profesional para
# quien no la tenga. En la práctica es un caso raro —`ensure_professional_for_user`
# crea una ficha a todo usuario con clínica—, pero un superusuario de plataforma
# sin clínica sigue necesitando entrar aquí a cambiar su contraseña.
#
# `needs_clinic` deja fuera las notificaciones: sin clínica no se recibe ninguna.
#
# `icon` es la clave que resuelve `core/_account_icon.html`, y la comparten la
# pestaña y el título de su tarjeta: mismo trazo en los dos sitios.
ACCOUNT_TABS = [
    {'key': 'cuenta', 'label': 'Cuenta', 'url_name': 'core:account', 'icon': 'cuenta', 'needs_professional': False},
    {'key': 'horario', 'label': 'Horario y ausencias', 'url_name': 'core:account-schedule', 'icon': 'horario', 'needs_professional': True},
    {'key': 'personalizacion', 'label': 'Personalización', 'url_name': 'core:account-personalization', 'icon': 'personalizacion', 'needs_professional': False},
    {'key': 'notificaciones', 'label': 'Notificaciones', 'url_name': 'core:account-notifications', 'icon': 'notificaciones', 'needs_professional': False, 'needs_clinic': True},
    {'key': 'seguridad', 'label': 'Seguridad', 'url_name': 'core:account-security', 'icon': 'seguridad', 'needs_professional': False},
]


def account_tabs_for(user):
    """Las pestañas visibles para este usuario, en orden."""
    professional = getattr(user, 'professional_profile', None)
    return [
        tab for tab in ACCOUNT_TABS
        if (professional or not tab['needs_professional'])
        and (user.clinic_id or not tab.get('needs_clinic'))
    ]


def account_tab_context(user, *, active_tab, panel_template):
    """El contexto que necesitan la página completa y el fragmento de pestañas."""
    return {
        'section': 'account',
        'account_tabs': account_tabs_for(user),
        'active_tab': active_tab,
        'panel_template': panel_template,
    }


class AccountTabMixin(LoginRequiredMixin, TemplateResponseMixin, ContextMixin):
    """Lo común a las pestañas de «Mi cuenta».

    Sirve la página entera o solo la región de pestañas según quién pregunte,
    igual que `PasswordChangeSectionView` hace con su tarjeta: el marcado es el
    mismo se llegue por clic de htmx, por F5 o por un enlace pegado.
    """

    template_name = 'core/account.html'
    partial_template_name = 'core/_tab_region.html'
    active_tab = 'cuenta'
    panel_template = None
    #: Las pestañas de la ficha profesional no existen para quien no la tiene.
    needs_professional = False

    def dispatch(self, request, *args, **kwargs):
        self.professional = None
        if request.user.is_authenticated:
            self.professional = getattr(request.user, 'professional_profile', None)
            if self.needs_professional and self.professional is None:
                messages.info(request, 'Tu usuario no tiene una ficha de profesional asociada.')
                return redirect('core:account')
        return super().dispatch(request, *args, **kwargs)

    def is_htmx_request(self):
        # Se descarta la restauración de historial: si no, volver atrás sin
        # caché dejaría la página reducida al fragmento.
        headers = self.request.headers
        return bool(headers.get('HX-Request')) and not headers.get('HX-History-Restore-Request')

    def get_template_names(self):
        return [self.partial_template_name if self.is_htmx_request() else self.template_name]

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(
            account_tab_context(
                self.request.user,
                active_tab=self.active_tab,
                panel_template=self.panel_template,
            )
        )
        context.setdefault('professional', self.professional)
        return context


class AccountView(AccountTabMixin, UpdateView):
    """Pestaña «Cuenta»: datos de acceso y datos profesionales, en un solo formulario.

    Se accede solo con estar autenticado, sin mirar el rol: toda cuenta necesita
    poder entrar aquí, tenga ficha de profesional o no (sin ficha solo se ve la
    tarjeta de acceso y no hay nada que editar). La contraseña vive en
    «Seguridad». Cada uno edita lo suyo; la ficha de OTRO se gestiona desde
    Profesionales (`ProfessionalUpdateView`), reservada a administradores.
    """

    form_class = ProfessionalProfileForm
    active_tab = 'cuenta'
    panel_template = 'core/tabs/_cuenta.html'
    context_object_name = 'professional'
    success_url = reverse_lazy('core:account')

    def get_object(self, queryset=None):
        return self.professional

    def get(self, request, *args, **kwargs):
        if self.professional is None:
            self.object = None
            return self.render_to_response(self.get_context_data())
        return super().get(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        if self.professional is None:
            return redirect('core:account')
        return super().post(request, *args, **kwargs)

    def form_valid(self, form):
        messages.success(self.request, 'Datos actualizados correctamente.')
        return super().form_valid(form)


class AccountScheduleView(AccountTabMixin, View):
    """Pestaña «Horario y ausencias»: los tramos y las ausencias propios.

    Los mismos dos formsets que usa el edit del profesional, con el mismo
    marcado (`appointments/partials/_schedule_fieldsets.html`): allí un admin
    gestiona a cualquiera, aquí cada uno lo suyo.
    """

    active_tab = 'horario'
    panel_template = 'core/tabs/_horario.html'
    needs_professional = True

    def get(self, request):
        return self.render_to_response(
            self.get_context_data(**build_schedule_formsets(self.professional))
        )

    def post(self, request):
        formsets = build_schedule_formsets(self.professional, request.POST)
        if not all(fs.is_valid() for fs in formsets.values()):
            # Un formset inválido invalida todo el guardado: nada se escribe.
            return self.render_to_response(self.get_context_data(**formsets))

        for fs in formsets.values():
            fs.save()
        messages.success(request, 'Horario actualizado correctamente.')
        # Una ausencia no cancela ni mueve las citas que ya hubiera dentro: se avisa (sin que
        # se vaya solo) para que se revisen. El mismo aviso sigue en la fila, en la lista.
        inside = appointments_inside_time_off(self.professional)
        if inside:
            messages.warning(request, time_off_warning(inside))
        return redirect('core:account-schedule')


class PersonalizationView(AccountTabMixin, UpdateView):
    """Pestaña «Personalización»: tema y barra superior, dos tarjetas independientes.

    El tema es del navegador y lo aplica `_head_theme.html` sin pasar por aquí; el
    formulario solo guarda la barra superior, en `PanelPreference`.
    """

    form_class = PanelPreferenceForm
    active_tab = 'personalizacion'
    panel_template = 'core/tabs/_personalizacion.html'
    success_url = reverse_lazy('core:account-personalization')

    def get_object(self, queryset=None):
        return PanelPreference.for_user(self.request.user)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        now = timezone.now()
        today = timezone.localdate(now)
        # Cada fecha se enseña con el día de hoy: se elige viendo el resultado.
        context['date_options'] = [
            (value, label, PanelPreference(date_format=value).date_line(today))
            for value, label in PanelPreference.DateFormat.choices
        ]
        context['greeting_options'] = [
            (value, label, {'time_of_day': greeting(now), 'hello': 'Hola'}.get(value, ''))
            for value, label in PanelPreference.Greeting.choices
        ]
        context['profile_options'] = PanelPreference.Profile.choices
        return context

    def form_valid(self, form):
        messages.success(self.request, 'Barra superior actualizada.')
        return super().form_valid(form)


class AccountNotificationsView(AccountTabMixin, TemplateView):
    """Pestaña «Notificaciones»: de qué avisar a este usuario y el push de este dispositivo."""

    active_tab = 'notificaciones'
    panel_template = 'core/tabs/_notificaciones.html'

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated and not request.user.clinic_id:
            messages.info(request, 'Tu usuario no tiene clínica: no recibe notificaciones.')
            return redirect('core:account')
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        push_available = push_enabled()
        context.update(
            rows=preference_rows(self.request.user),
            push_available=push_available,
            vapid_public_key=settings.VAPID_PUBLIC_KEY if push_available else '',
            devices=self.request.user.push_subscriptions.count(),
        )
        return context

    def post(self, request):
        save_preferences(request.user, request.POST)
        messages.success(request, 'Preferencias de notificaciones guardadas.')
        return redirect('core:account-notifications')


def security_tab_context(user):
    """El estado de la verificación en dos pasos, para pintar la pestaña «Seguridad».

    Aparte de la vista porque la pestaña se pinta desde dos sitios: la propia
    vista y el envío sin htmx del cambio de contraseña, que repinta la página
    entera cuando algo sale mal.
    """
    return {
        'two_factor_active': two_factor.has_confirmed_device(user),
        'two_factor_required': two_factor.required_by_role(user),
        'recovery_codes_left': two_factor.remaining_recovery_codes(user),
        'recovery_codes_total': two_factor.RECOVERY_CODE_COUNT,
    }


class AccountSecurityView(AccountTabMixin, TemplateView):
    """Pestaña «Seguridad»: la contraseña y la verificación en dos pasos, en ese orden.

    La contraseña es una tarjeta que se envía a `core:password-change`
    (`PasswordChangeSectionView`); la verificación en dos pasos solo muestra el
    estado y los formularios, y cada acción tiene su vista en
    `core/two_factor_views.py` y vuelve a pedir contraseña y código.
    """

    active_tab = 'seguridad'
    panel_template = 'core/tabs/_seguridad.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.setdefault('password_form', AccountPasswordChangeForm(user=self.request.user))
        context.update(security_tab_context(self.request.user))
        return context


class PasswordChangeSectionView(LoginRequiredMixin, View):
    """La tarjeta de contraseña de «Mi cuenta» (pestaña «Seguridad»), intercambiable por htmx.

    El mismo formulario se sirve entero (con recarga) o como fragmento, según
    quien pregunte: el marcado es un `<form method="post">` de verdad y sigue
    funcionando sin JavaScript.
    """

    partial_template_name = 'core/_password_form.html'

    def is_htmx_request(self):
        # Se descarta la restauración de historial: si no, volver atrás sin
        # caché dejaría la página reducida al fragmento.
        headers = self.request.headers
        return bool(headers.get('HX-Request')) and not headers.get('HX-History-Restore-Request')

    def get(self, request):
        # Sin htmx no hay nada que pintar por separado: la página es la que
        # contiene la tarjeta.
        if not self.is_htmx_request():
            return redirect('core:account-security')
        return self.render_partial(AccountPasswordChangeForm(user=request.user))

    def post(self, request):
        locked_minutes = _password_lockout_remaining(request.session)
        if locked_minutes:
            # Bloqueado: ni se mira lo que ha enviado.
            return self.respond(
                request,
                AccountPasswordChangeForm(user=request.user),
                locked_minutes=locked_minutes,
            )

        form = AccountPasswordChangeForm(user=request.user, data=request.POST)
        if not form.is_valid():
            if form.failed_on_old_password():
                _password_attempt_failed(request.session)
                locked_minutes = _password_lockout_remaining(request.session)
            return self.respond(request, form, locked_minutes=locked_minutes)

        form.save()
        # Sin esto, cambiar la contraseña invalida el hash de la sesión y el
        # usuario se queda en la calle justo después de acertar.
        update_session_auth_hash(request, form.user)
        _password_attempts_reset(request.session)
        # `password` está excluido de los diffs del registry, así que este
        # cambio no deja ningún `ChangeLog`: si no se registra aquí, no queda
        # rastro en ninguna parte. Va el hecho, nunca la contraseña.
        log_access(
            action=AccessLog.Action.PASSWORD_CHANGE,
            obj=request.user,
            request=request,
        )

        if self.is_htmx_request():
            # Formulario nuevo y vacío: los campos enviados no vuelven al
            # navegador.
            return self.render_partial(
                AccountPasswordChangeForm(user=request.user),
                password_changed=True,
            )
        messages.success(request, 'Contraseña actualizada correctamente.')
        return redirect('core:account-security')

    def respond(self, request, form, *, locked_minutes=0):
        """Repinta la tarjeta, como fragmento o dentro de la página completa."""
        if self.is_htmx_request():
            return self.render_partial(form, locked_minutes=locked_minutes)
        return render(
            request,
            'core/account.html',
            {
                **account_tab_context(
                    request.user, active_tab='seguridad', panel_template='core/tabs/_seguridad.html'
                ),
                **security_tab_context(request.user),
                'password_form': form,
                'locked_minutes': locked_minutes,
            },
        )

    def render_partial(self, form, *, password_changed=False, locked_minutes=0):
        response = render(
            self.request,
            self.partial_template_name,
            {
                'password_form': form,
                'password_changed': password_changed,
                'locked_minutes': locked_minutes,
            },
        )
        # Un fragmento con un formulario de credenciales no se guarda en ningún
        # sitio, ni en el disco del navegador ni en un proxy por el camino.
        response['Cache-Control'] = 'private, no-store, max-age=0'
        return response


class DashboardView(LoginRequiredMixin, TemplateView):
    template_name = 'dashboard/dashboard.html'
    #: Fragmento que htmx pide al cambiar de periodo en la tarjeta de citas.
    status_card_template = 'dashboard/_appointments_status.html'

    def get_template_names(self):
        if self._wants_status_card():
            return [self.status_card_template]
        return super().get_template_names()

    def _wants_status_card(self):
        request = self.request
        return request.headers.get('HX-Request') == 'true' and request.GET.get('bloque') == 'citas'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        today = timezone.localdate()
        now = timezone.now()
        appointments = Appointment.objects.select_related('patient', 'service').order_by('scheduled_at')
        user = self.request.user
        if user.clinic_id:
            appointments = appointments.filter(clinic=user.clinic)

        period = self.request.GET.get('periodo', 'hoy')
        context['status_card'] = appointments_by_status(appointments, period, today)
        if self._wants_status_card():
            return context

        today_schedule = appointments.filter(scheduled_at__date=today)
        professional = getattr(user, 'professional_profile', None)

        # Mes actual, completo, para las métricas mensuales.
        month_start, month_end = month_bounds(today)

        # Todo el bloque económico, agregado en la base de datos. Vive en
        # `billing` porque allí está decidido qué cuenta como cobrado y qué como
        # pendiente; el panel solo lo enseña.
        revenue = dashboard_revenue(user, today)

        # Selector de profesional de la agenda. Solo se ofrece si hay más de uno
        # y solo acepta un id que sea de la clínica: lo demás se ignora.
        # Sin elegir nada, la agenda es la de quien mira, si tiene ficha de
        # profesional (lo normal es querer ver tus citas); «todos» es una opción
        # explícita (`?profesional=todos`), y quien no tiene ficha ve las de todos.
        professionals = clinic_professionals(user)
        # El selector solo ofrece a quien está en activo (ficha y usuario): con un solo
        # profesional activo no se pinta, aunque haya otros dados de baja.
        selectable = [p for p in professionals if p.is_active and p.user.is_active]
        professional_ids = {p.pk for p in selectable}
        try:
            own_professional = user.professional_profile.pk
        except ObjectDoesNotExist:
            own_professional = None
        if own_professional not in professional_ids:
            own_professional = None
        chosen = self.request.GET.get('profesional')
        if chosen is None or chosen == '':
            agenda_professional = own_professional
        else:
            try:
                agenda_professional = int(chosen)
            except ValueError:
                agenda_professional = None      # «todos» o cualquier otra cosa
            if agenda_professional not in professional_ids:
                agenda_professional = None

        new_patients = new_patients_summary(user, today)
        agenda = today_agenda(user, appointments, today, now, agenda_professional)

        context.update(
            {
                'today': today,
                'month_start': month_start,
                'month_end': month_end,
                'today_schedule': today_schedule,
                # Se conservan por compatibilidad con las pruebas y los enlaces
                # que ya los usan; la tarjeta nueva reparte por estado y periodo.
                'pending_appointments': appointments.filter(status=Appointment.Status.PENDING).count(),
                # Las canceladas SÍ se acotan al mes y las pendientes no: una cita
                # que espera confirmación importa sea de cuando sea —es trabajo
                # por hacer—, mientras que un recuento de canceladas sin fecha
                # solo crece. El mes se cierra por los DOS extremos y el eje es
                # `scheduled_at`, porque no hay fecha de cancelación en el modelo.
                'cancelled_appointments': appointments.filter(
                    status=Appointment.Status.CANCELLED,
                    scheduled_at__date__gte=month_start,
                    scheduled_at__date__lte=month_end,
                ).count(),
                'new_patients_month': new_patients['count'],
                'new_patients': new_patients,
                'revenue': revenue,
                'alerts': dashboard_alerts(user, appointments, revenue, today, now),
                'agenda': agenda,
                # La misma agenda en columnas por hora, para la mini agenda horizontal.
                'agenda_hours': mark_free_slots(agenda_by_hour(agenda, now), agenda, now),
                'agenda_professionals': selectable,
                'agenda_professional': agenda_professional,
                'agenda_is_mine': agenda_professional is not None and agenda_professional == own_professional,
                'now': now,
                'upcoming': upcoming_days(appointments, today),
                'occupancy': week_occupancy(professionals, appointments, today),
                'quality': month_quality(appointments, today),
                'top_services': top_services(appointments, today),
                'sources': booking_sources(appointments, today),
                'recontact': patients_to_recontact(user, now),
                'professional': professional,
                'section': 'dashboard',
            }
        )
        return context


class SearchView(LoginRequiredMixin, TemplateView):
    """Búsqueda unificada de pacientes y citas."""
    template_name = 'search/results.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        query = self.request.GET.get('q', '').strip()
        user = self.request.user

        patients = Patient.objects.none()
        appointments = Appointment.objects.none()

        if query:
            patients = Patient.objects.filter(archived_at__isnull=True)
            appointments = Appointment.objects.select_related('patient', 'service', 'professional__user')

            if user.clinic_id:
                patients = patients.filter(clinic=user.clinic)
                appointments = appointments.filter(clinic=user.clinic)

            patients = patients.filter(
                Q(first_name__icontains=query)
                | Q(last_name__icontains=query)
                | Q(email__icontains=query)
                | Q(phone__icontains=query)
            )[:50]

            appointments = appointments.filter(
                Q(patient__first_name__icontains=query)
                | Q(patient__last_name__icontains=query)
                | Q(patient_name__icontains=query)
                | Q(patient_phone__icontains=query)
                | Q(service__name__icontains=query)
                | Q(service_name__icontains=query)
            ).order_by('-scheduled_at')[:50]

        context.update(
            {
                'query': query,
                'patients': patients,
                'appointments': appointments,
                'section': 'search',
            }
        )
        return context


class DashboardAppointmentActionView(LoginRequiredMixin, View):
    def post(self, request, appointment_id):
        appointment = get_object_or_404(Appointment, pk=appointment_id)

        user = request.user
        # Un superusuario con clínica queda acotado a ella; solo el superusuario
        # sin clínica (equipo de plataforma) puede gestionar cualquier cita.
        if (user.clinic_id and appointment.clinic_id != user.clinic_id) or (
            not user.clinic_id and not user.is_superuser
        ):
            messages.error(request, 'No tienes permiso para gestionar esta cita.')
            return redirect('core:dashboard')

        action = request.POST.get('action')
        actor_label = user.get_full_name() or user.email
        if action == 'confirm':
            # La transición (y su guardia de solapamiento, y el historial) vive
            # en el service: es la MISMA que aplica POST /api/appointments/{id}/confirm/.
            # Esta view solo traduce el error de dominio a un mensaje del panel.
            try:
                confirm_by_clinic(appointment, user=user)
            except AppointmentDomainError as error:
                messages.error(request, error.detail['message'])
                next_url = request.POST.get('next') or 'core:dashboard'
                return redirect(next_url)
            success_message = 'Cita confirmada correctamente.'
        elif action == 'reject':
            cancel_appointment(
                appointment,
                actor=AppointmentStatusHistory.Actor.STAFF,
                actor_label=actor_label,
                cancelled_by=Appointment.CancelledBy.STAFF,
            )
            success_message = 'Cita rechazada correctamente.'
        elif action == 'complete':
            if appointment.status in (Appointment.Status.CANCELLED, Appointment.Status.NO_SHOW):
                messages.error(request, 'Esta cita no puede marcarse como completada.')
                next_url = request.POST.get('next') or 'core:dashboard'
                return redirect(next_url)
            if not appointment.patient_id:
                # Una cita se completa porque se atendió, y atender es abrir
                # historia: sin ficha no hay a quién colgársela. Se pide crearla
                # (o vincularla) antes, desde esta misma pantalla.
                messages.error(
                    request,
                    'Antes de completar la cita hay que crear o vincular la ficha del paciente.',
                )
                return redirect('core:dashboard-manage-appointment', appointment_id=appointment.pk)
            prev = appointment.status
            appointment.status = Appointment.Status.COMPLETED
            appointment.save(update_fields=['status', 'updated_at'])
            AppointmentStatusHistory.objects.create(
                appointment=appointment,
                from_status=prev,
                to_status=Appointment.Status.COMPLETED,
                actor=AppointmentStatusHistory.Actor.STAFF,
                actor_label=actor_label,
            )
            success_message = 'Cita marcada como completada.'
        elif action == 'no_show':
            if appointment.status in (Appointment.Status.CANCELLED, Appointment.Status.COMPLETED):
                messages.error(request, 'Esta cita no puede marcarse como no presentada.')
                next_url = request.POST.get('next') or 'core:dashboard'
                return redirect(next_url)
            prev = appointment.status
            appointment.status = Appointment.Status.NO_SHOW
            appointment.save(update_fields=['status', 'updated_at'])
            AppointmentStatusHistory.objects.create(
                appointment=appointment,
                from_status=prev,
                to_status=Appointment.Status.NO_SHOW,
                actor=AppointmentStatusHistory.Actor.STAFF,
                actor_label=actor_label,
            )
            success_message = 'Cita marcada como no presentada.'
        elif action in ('create_patient', 'link_patient'):
            # Cita de una primera visita: el contacto pasa a ser ficha, o se
            # vincula con la que ya exista con ese teléfono. El modal deja
            # corregir antes de confirmar (un nombre mal escrito, un teléfono
            # que se apuntó mal al reservar): lo tecleado sustituye al contacto
            # de la cita ANTES de crear o vincular, así que una corrección que
            # haga coincidir el teléfono con una ficha existente vincula en vez
            # de duplicar.
            if appointment.patient_id:
                messages.info(request, 'Esta cita ya tiene ficha de paciente.')
            else:
                appointment.patient_name = request.POST.get('patient_name', appointment.patient_name).strip()
                appointment.patient_phone = request.POST.get('patient_phone', appointment.patient_phone).strip()
                appointment.contact_email = request.POST.get('contact_email', appointment.contact_email).strip()
                update_fields = ['patient_name', 'patient_phone', 'contact_email']
                if appointment.booked_for_other:
                    appointment.contact_name = request.POST.get('contact_name', appointment.contact_name).strip()
                    relationship = request.POST.get('contact_relationship', appointment.contact_relationship)
                    if relationship in PatientGuardian.Relationship.values:
                        appointment.contact_relationship = relationship
                        update_fields.append('contact_relationship')
                    update_fields.append('contact_name')
                appointment.save(update_fields=update_fields + ['updated_at'])
                try:
                    patient, created = create_patient_from_appointment(appointment)
                except ValueError as exc:
                    messages.error(request, str(exc))
                else:
                    messages.success(
                        request,
                        f'Ficha de {patient} creada y vinculada a la cita.' if created
                        else f'Cita vinculada a la ficha existente de {patient}.',
                    )
            return redirect('core:dashboard-manage-appointment', appointment_id=appointment.pk)
        elif action == 'save_notes':
            # Nota de agenda, no de historia clínica: ver el docstring de
            # `DashboardAppointmentManageView` para dónde está esa frontera. El
            # campo está registrado como SENSIBLE en la auditoría, así que el log
            # anota que la nota cambió y nunca lo que pone.
            #
            # No toca el estado, así que no hay transición que registrar en
            # `AppointmentStatusHistory`; y se puede escribir en cualquier estado,
            # porque anotar por qué una cita se canceló o por qué el paciente no
            # vino es justo cuando más falta hace.
            appointment.notes = request.POST.get('notes', '').strip()
            appointment.save(update_fields=['notes', 'updated_at'])
            messages.success(request, 'Notas guardadas.')
            # Vuelve al detalle, que es de donde se edita. A propósito NO usa el
            # `next` del POST: es un destino fijo y conocido, y así no hay que
            # fiarse de una URL que llega en el formulario.
            return redirect('core:dashboard-manage-appointment', appointment_id=appointment.pk)
        else:
            return HttpResponseBadRequest('Acción no soportada.')

        messages.success(request, success_message)
        return redirect('core:dashboard')

class DashboardAppointmentManageView(LoginRequiredMixin, TemplateView):
    """Detalle y gestión de una cita.

    **Esta pantalla no enseña historia clínica, y por eso no lleva `AccessLog`.**
    De los procedimientos de la cita solo sale CUÁNTOS hay: ni qué se hizo, ni
    por cuánto, ni sobre qué zona. Un recuento dice que la cita acabó en algo
    —que es información de agenda, la misma que ya distingue el listado entre
    «con» y «sin» procedimiento—, no qué le pasa al paciente.

    Para ver el contenido hay un enlace a la pestaña de la ficha
    (`patients:tab-procedures`), que sí es una lectura de historia clínica y sí
    la registra. La frontera está ahí a propósito: se cruza con un clic
    deliberado, y ese clic queda anotado.

    Si algún día esta pantalla pasa a enseñar el nombre, el importe o la zona de
    un procedimiento, tiene que instrumentar `AccessLog` (ver `audit/README.md`).
    """

    template_name = 'dashboard/appointment_manage.html'

    def count_procedures(self, appointment):
        """Cuántos procedimientos se registraron en esta cita. Solo el número.

        `PerformedProcedure.objects` ya excluye los dados de baja, pero el salto
        a `visit` es un JOIN y ese NO pasa por el manager de `Visit`: sin el
        `deleted_at` explícito, una visita borrada seguiría contando los suyos.
        """
        from clinical.models import PerformedProcedure

        if not appointment.patient_id:
            return 0
        return (
            PerformedProcedure.objects
            .filter(visit__appointment=appointment, visit__deleted_at__isnull=True)
            .count()
        )

    def count_unbilled(self, appointment):
        """Cuántos de esos procedimientos no están en ninguna factura viva. Solo el número."""
        from clinical.models import PerformedProcedure

        if not appointment.patient_id:
            return 0
        return (
            PerformedProcedure.objects
            .filter(visit__appointment=appointment, visit__deleted_at__isnull=True, invoice__isnull=True)
            .count()
        )

    def has_visit(self, appointment):
        """¿Esta cita ya tiene visita clínica abierta? Un booleano, nada de su contenido.

        Decide solo si el botón dice «Abrir visita» o «Ir a la nota»; por lo mismo
        que el recuento de procedimientos, no lleva `AccessLog`.
        """
        from clinical.models import Visit

        return bool(appointment.patient_id) and Visit.objects.filter(
            appointment=appointment
        ).exists()

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        appointment = self._get_scoped_appointment()
        context['appointment'] = appointment
        context['procedure_count'] = self.count_procedures(appointment)
        context['unbilled_count'] = self.count_unbilled(appointment)
        context['has_visit'] = self.has_visit(appointment)
        context['section'] = 'dashboard'
        if appointment.booked_for_other and not appointment.patient_id:
            context['relationship_choices'] = PatientGuardian.Relationship.choices
        return context

    def _get_scoped_appointment(self):
        appointment = get_object_or_404(
            Appointment.objects.select_related('patient', 'service', 'professional__user', 'clinic')
                               .prefetch_related('status_history'),
            pk=self.kwargs['appointment_id'],
        )

        user = self.request.user
        if (user.clinic_id and appointment.clinic_id != user.clinic_id) or (not user.clinic_id and not user.is_superuser):
            raise PermissionDenied('No tienes permiso para gestionar esta cita.')

        return appointment


class AppointmentQuickDetailView(LoginRequiredMixin, View):
    """Devuelve un fragmento HTML con el resumen de una cita para el panel lateral del calendario."""

    def get(self, request, appointment_id):
        appointment = get_object_or_404(
            Appointment.objects.select_related('patient', 'service', 'professional__user'),
            pk=appointment_id,
        )
        user = request.user
        if (user.clinic_id and appointment.clinic_id != user.clinic_id) or (not user.clinic_id and not user.is_superuser):
            raise PermissionDenied
        return render(request, 'dashboard/_appointment_quick_detail.html', self._context(appointment, user))

    @staticmethod
    def _context(appointment, user):
        start = timezone.localtime(appointment.scheduled_at)
        end = timezone.localtime(appointment.get_end_datetime())
        days = (start.date() - timezone.localdate()).days
        service = appointment.service
        # El alta es la entrada del historial sin estado anterior: dice quién la creó.
        creation = appointment.status_history.filter(from_status__isnull=True).first()
        creator = ''
        if appointment.source == Appointment.Source.STAFF and creation and creation.actor_label:
            own = {user.get_full_name(), user.email} - {''}
            creator = 'ti' if creation.actor_label in own else creation.actor_label
        # Con ficha manda la ficha, salvo en la cita pedida para un familiar.
        phone = appointment.patient_phone
        if appointment.patient and appointment.patient.phone and not appointment.booked_for_other:
            phone = appointment.patient.phone
        return {
            'appointment': appointment,
            'start': start,
            'end': end,
            'minutes': int((end - start).total_seconds() // 60),
            'relative_day': {-1: 'Ayer', 0: 'Hoy', 1: 'Mañana'}.get(days, ''),
            'service_color': (service and service.color) or '#64748b',
            'is_me': bool(appointment.professional and appointment.professional.user_id == user.pk),
            'creator': creator,
            'phone': phone,
        }


class AgentConfigView(APIView):
    permission_classes = [IsAgentMasterKey]
    authentication_classes = []

    def get(self, request, clinic_id):
        clinic = get_object_or_404(Clinic, clinic_id=clinic_id)
        return Response(AgentConfigSerializer(clinic).data)


class AgentConfigByPhoneView(APIView):
    permission_classes = [IsAgentMasterKey]
    authentication_classes = []

    def get(self, request):
        phone_number_id = request.query_params.get('phone_number_id', '').strip()
        if not phone_number_id:
            return Response(
                {'detail': 'El parámetro phone_number_id es obligatorio.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        clinic = get_object_or_404(Clinic, whatsapp_phone_number_id=phone_number_id)
        return Response(AgentConfigSerializer(clinic).data)
