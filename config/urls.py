from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.http import HttpResponse
from django.urls import include, path
from drf_spectacular.views import SpectacularAPIView, SpectacularSwaggerView
from rest_framework.routers import DefaultRouter

from agent.views import (
    AgentMemoryViewSet,
    AgentProfileView,
    ChatMessageViewSet,
    ConversationSessionViewSet,
    PlatformWorkflowErrorView,
    WorkflowErrorViewSet,
)
from appointments.views import AppointmentActionByTokenAPIView, AppointmentViewSet, ProfessionalScheduleViewSet, ProfessionalViewSet
from billing.views import SubscriptionViewSet
from core.views import (
    AdminLoginRedirectView,
    AgentConfigByPhoneView,
    AgentConfigView,
    ClinicViewSet,
    ThrottledObtainAuthToken,
    UserViewSet,
)
from knowledge.views import ClinicInfoCacheViewSet, ClinicInfoQueryViewSet, ClinicKnowledgeBaseViewSet
from notifications.panel_views import ManifestView, ServiceWorkerView
from notifications.views import ReminderViewSet
from patients.views import PatientViewSet
from services.views import ServiceCategoryViewSet, ServiceViewSet

router = DefaultRouter()

# Core
router.register(r'clinics', ClinicViewSet, basename='clinic')
router.register(r'users', UserViewSet, basename='user')

# Clinical data
router.register(r'patients', PatientViewSet, basename='patient')
router.register(r'services', ServiceViewSet, basename='service')
router.register(r'service-categories', ServiceCategoryViewSet, basename='service-category')
router.register(r'appointments', AppointmentViewSet, basename='appointment')
router.register(r'professionals', ProfessionalViewSet, basename='professional')
router.register(r'professional-schedules', ProfessionalScheduleViewSet, basename='professional-schedule')
router.register(r'reminders', ReminderViewSet, basename='reminder')
router.register(r'subscriptions', SubscriptionViewSet, basename='subscription')

# Knowledge base
router.register(r'knowledge/entries', ClinicKnowledgeBaseViewSet, basename='knowledge-entry')
router.register(r'knowledge/queries', ClinicInfoQueryViewSet, basename='knowledge-query')
router.register(r'knowledge/cache', ClinicInfoCacheViewSet, basename='knowledge-cache')

# Agent
router.register(r'agent/memory', AgentMemoryViewSet, basename='agent-memory')
router.register(r'agent/errors', WorkflowErrorViewSet, basename='agent-error')
router.register(r'agent/sessions', ConversationSessionViewSet, basename='agent-session')
router.register(r'agent/messages', ChatMessageViewSet, basename='agent-message')

urlpatterns = [
    # Liveness probe para el healthcheck de Docker/Coolify. A propósito no toca
    # la base de datos: sólo dice que Daphne acepta peticiones y que Django
    # arrancó (es decir, que las migraciones del `command` no reventaron). Si
    # consultara Postgres, un parpadeo de la base tumbaría el contenedor.
    path('healthz/', lambda request: HttpResponse('ok', content_type='text/plain'), name='healthz'),

    # Django admin. Su login se redirige al nuestro (límite de intentos + 2FA).
    path('admin/login/', AdminLoginRedirectView.as_view(), name='admin-login-redirect'),
    path('admin/', admin.site.urls),

    # Template views
    path('', include('core.urls')),
    path('citas/', include('appointments.urls')),
    path('profesionales/', include('appointments.professional_urls')),
    path('pacientes/', include('patients.urls')),
    path('servicios/', include('services.urls')),
    path('conocimiento/', include('knowledge.urls')),
    path('chats/', include('agent.urls')),
    path('agente/', include('agent.settings_urls')),
    path('facturacion/', include('billing.urls')),
    # Enlace personal de la factura para el paciente: público, sin sesión.
    path('factura/', include('billing.public_urls')),
    # Compras: documentos de proveedores con lectura automática (Claude). Ver `purchases/`.
    path('compras/', include('purchases.urls')),
    path('notificaciones/', include('notifications.urls')),
    # Exportación de datos (paciente y clínica): solo administradores, sin API. Ver `exports/`.
    path('exportaciones/', include('exports.urls')),
    # PWA: el service worker ha de colgar de la raíz para controlar todo el panel.
    path('sw.js', ServiceWorkerView.as_view(), name='service-worker'),
    path('manifest.webmanifest', ManifestView.as_view(), name='manifest'),
    # Capa clínica: NO es API. Solo el servido protegido de adjuntos, bajo
    # sesión y con AccessLog. Ver `clinical/README.md`.
    path('clinico/', include('clinical.urls')),
    # Ficha del paciente desde el móvil: la ÚNICA ruta de la capa clínica sin
    # sesión. Enlace con token de un solo uso y caducidad. Ver `clinical/intake.py`.
    path('ficha/', include('clinical.public_urls')),

    # REST API
    path(
        'api/clinics/agent-config/',
        AgentConfigByPhoneView.as_view(),
        name='clinic-agent-config-by-phone',
    ),
    path(
        'api/clinics/<str:clinic_id>/agent-config/',
        AgentConfigView.as_view(),
        name='clinic-agent-config',
    ),
    # Manejador de errores global de n8n: sin clínica, con su propia clave.
    path(
        'api/agent/platform-errors/',
        PlatformWorkflowErrorView.as_view(),
        name='agent-platform-error',
    ),
    path('api/agent/profile/', AgentProfileView.as_view(), name='agent-profile'),
    path('api/', include(router.urls)),

    # Token auth for n8n (POST with username + password → returns token)
    path('api/auth/token/', ThrottledObtainAuthToken.as_view(), name='api-token-auth'),

    # Public appointment actions (no auth required)
    path(
        'api/public/appointments/<uuid:token>/<str:action>/',
        AppointmentActionByTokenAPIView.as_view(),
        name='appointment-token-action',
    ),

    # OpenAPI schema & Swagger UI
    path('api/schema/', SpectacularAPIView.as_view(), name='schema'),
    path('api/docs/', SpectacularSwaggerView.as_view(url_name='schema'), name='swagger-ui'),
] + static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
