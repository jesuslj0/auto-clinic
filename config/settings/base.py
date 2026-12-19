from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from celery.schedules import crontab
from decouple import Csv, config

BASE_DIR = Path(__file__).resolve().parents[2]

SECRET_KEY = config('SECRET_KEY', default='dummy-key-for-collectstatic')
DEBUG = config('DEBUG', default=False, cast=bool)
ALLOWED_HOSTS = config('ALLOWED_HOSTS', default='127.0.0.1,localhost', cast=Csv())
CSRF_TRUSTED_ORIGINS = config(
    'CSRF_TRUSTED_ORIGINS',
    default='http://127.0.0.1:8000,http://localhost:8000',
    cast=Csv(),
)

INSTALLED_APPS = [
    'daphne',
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'rest_framework',
    'rest_framework.authtoken',
    'django_filters',
    'corsheaders',
    'drf_spectacular',
    'channels',
    'core',
    'patients',
    'services',
    'appointments',
    'notifications',
    'billing',
    'knowledge',
    'agent',
    'audit',
    'clinical',
    'exports',
    'purchases',
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'corsheaders.middleware.CorsMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    # Después de AuthenticationMiddleware: necesita `request.user`.
    'audit.middleware.AuditContextMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    # Después de Authentication y Messages: cierra la sesión de quien debería
    # haber pasado por la verificación en dos pasos y no la tiene (`core/two_factor.py`).
    'core.middleware.TwoFactorEnforcementMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'config.urls'
WSGI_APPLICATION = 'config.wsgi.application'
ASGI_APPLICATION = 'config.asgi.application'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                'agent.context_processors.chat_unread',
                'notifications.context_processors.notification_unread',
                'core.context_processors.topbar_greeting',
            ],
        },
    }
]

DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.postgresql',
        'NAME': config('POSTGRES_DB', default='clinic'),
        'USER': config('POSTGRES_USER', default='clinic'),
        'PASSWORD': config('POSTGRES_PASSWORD', default='clinic'),
        'HOST': config('POSTGRES_HOST', default='localhost'),
        'PORT': config('POSTGRES_PORT', default='5432'),
    }
}

AUTH_USER_MODEL = 'core.User'
LOGIN_URL = '/login/'
LOGIN_REDIRECT_URL = '/'
LOGOUT_REDIRECT_URL = '/login/'

AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {
        'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator',
        'OPTIONS': {'min_length': 10},
    },
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]

LANGUAGE_CODE = 'es'
TIME_ZONE = 'Europe/Madrid'
USE_I18N = True
USE_TZ = True

STATIC_URL = '/static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'
STATICFILES_DIRS = [BASE_DIR / 'static']
MEDIA_URL = '/media/'
MEDIA_ROOT = BASE_DIR / 'media'

# --- Almacenamiento ---------------------------------------------------------
#
# `default` es el media público de siempre (logos de clínica y poco más).
# `clinical_media` es OTRO backend, deliberadamente separado: guarda fotos de
# lesiones, que son datos de salud. Nunca debe servirse desde MEDIA_URL ni desde
# ninguna ruta pública — se accede solo con una URL firmada de vida corta que
# genera `clinical/attachments.py` tras comprobar permisos.
#
# El bucket es de Cloudflare R2 (S3-compatible) y es PRIVADO: `default_acl=None`
# (jamás `public-read`) y `querystring_auth=True`, de modo que sin firma no hay
# lectura posible ni aunque alguien acierte la clave del objeto.
R2_ACCESS_KEY_ID = config('R2_ACCESS_KEY_ID', default='')
R2_SECRET_ACCESS_KEY = config('R2_SECRET_ACCESS_KEY', default='')
R2_BUCKET_NAME = config('R2_BUCKET_NAME', default='')
R2_ENDPOINT_URL = config('R2_ENDPOINT_URL', default='')

# Fotos y notas de voz de WhatsApp (`agent.ChatAttachment`): mismo bucket
# privado, pero su URL firmada vive menos que la de una foto clínica — se pide
# al abrirla y se usa en el acto. 5 minutos dan margen a una nota de voz larga
# (el navegador pide trozos del audio mientras suena).
CHAT_MEDIA_URL_EXPIRE = config('CHAT_MEDIA_URL_EXPIRE', default=300, cast=int)

STORAGES = {
    'default': {
        'BACKEND': 'django.core.files.storage.FileSystemStorage',
    },
    # Nombres con hash del contenido (`chat_inbox.3f2a….js`): tras un despliegue
    # el HTML nuevo pide el JS nuevo por su nombre nuevo, y ningún navegador ni
    # proxy puede servirle el antiguo de caché. Va aquí y no en `prod.py`
    # porque el `collectstatic` del Dockerfile corre con los settings por
    # defecto: el manifiesto tiene que generarse en el build. Con DEBUG=True
    # (desarrollo) se sirven los nombres sin hash, como siempre.
    'staticfiles': {
        'BACKEND': 'whitenoise.storage.CompressedManifestStaticFilesStorage',
    },
    'clinical_media': {
        'BACKEND': 'storages.backends.s3.S3Storage',
        'OPTIONS': {
            'access_key': R2_ACCESS_KEY_ID,
            'secret_key': R2_SECRET_ACCESS_KEY,
            'bucket_name': R2_BUCKET_NAME,
            'endpoint_url': R2_ENDPOINT_URL,
            # R2 no tiene regiones al estilo de S3; «auto» es lo que espera.
            'region_name': 'auto',
            'signature_version': 's3v4',
            'addressing_style': 'virtual',
            # Privado: sin ACL pública y con firma obligatoria en cada lectura.
            'default_acl': None,
            'querystring_auth': True,
            'querystring_expire': config(
                'CLINICAL_MEDIA_URL_EXPIRE', default=600, cast=int
            ),
            # Una clave nunca se pisa: cada adjunto tiene la suya (un UUID) y
            # sobrescribir una existente sería perder documentación clínica.
            'file_overwrite': False,
        },
    },
}

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

REST_FRAMEWORK = {
    'DEFAULT_AUTHENTICATION_CLASSES': [
        'core.authentication.AgentClinicKeyAuthentication',
        'rest_framework.authentication.TokenAuthentication',
        'rest_framework.authentication.SessionAuthentication',
    ],
    'DEFAULT_PERMISSION_CLASSES': [
        'rest_framework.permissions.IsAuthenticated',
    ],
    'DEFAULT_FILTER_BACKENDS': [
        'django_filters.rest_framework.DjangoFilterBackend',
        'rest_framework.filters.SearchFilter',
        'rest_framework.filters.OrderingFilter',
    ],
    'DEFAULT_PAGINATION_CLASS': 'rest_framework.pagination.PageNumberPagination',
    'PAGE_SIZE': 100,
    'DEFAULT_SCHEMA_CLASS': 'drf_spectacular.openapi.AutoSchema',
}

# CORS — add your n8n instance URL here
CORS_ALLOWED_ORIGINS = config(
    'CORS_ALLOWED_ORIGINS',
    default='http://localhost:5678',
    cast=Csv(),
)
CORS_ALLOW_METHODS = ['GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'OPTIONS']
CORS_ALLOW_HEADERS = ['authorization', 'content-type']

# drf-spectacular
SPECTACULAR_SETTINGS = {
    'TITLE': 'Auto Clinic API',
    'DESCRIPTION': 'REST API for Auto Clinic — compatible with n8n workflows.',
    'VERSION': '1.0.0',
    'SERVE_INCLUDE_SCHEMA': False,
}

REDIS_URL = config('REDIS_URL', default='redis://localhost:6379/0')
CHANNEL_LAYERS = {
    'default': {
        'BACKEND': 'channels_redis.core.RedisChannelLayer',
        'CONFIG': {'hosts': [REDIS_URL]},
    }
}



def _redis_url_with_db(url: str, db: int) -> str:
    """La misma instancia de Redis, en otra base de datos."""
    parts = urlsplit(url)
    return urlunsplit(parts._replace(path=f'/{db}'))


# Caché compartida entre procesos y reinicios. Sin esto Django usa `LocMemCache`,
# que es POR PROCESO: los contadores de intentos (login, 2FA, enlaces públicos)
# se repartirían entre los workers y un reinicio los pondría a cero. Redis DB 3:
# 0 = channels, 1 = broker de Celery, 2 = resultados de Celery.
CACHES = {
    'default': {
        'BACKEND': 'django.core.cache.backends.redis.RedisCache',
        'LOCATION': config('CACHE_REDIS_URL', default=_redis_url_with_db(REDIS_URL, 3)),
        'KEY_PREFIX': 'autoclinic',
    }
}

# Cuántos proxies de confianza hay delante de Django (Traefik → nginx = 2 en
# producción; 0 = sin proxy, se usa `REMOTE_ADDR`). Cada uno añade a
# `X-Forwarded-For` la dirección de quien le habló, así que la del cliente real
# es la N-ésima empezando por el final: lo que haya a la izquierda lo escribió el
# propio cliente y no es de fiar. Ver `audit/context.py`.
TRUSTED_PROXY_COUNT = config('TRUSTED_PROXY_COUNT', default=0, cast=int)

# --- Seguridad del acceso -----------------------------------------------------
# Límite de intentos de login (`core/login_guard.py`). Al llegar al máximo en la
# ventana, se bloquea ese correo / esa IP durante `LOCKOUT`.
LOGIN_MAX_FAILURES_PER_EMAIL = 5
LOGIN_MAX_FAILURES_PER_IP = 20
LOGIN_FAILURE_WINDOW_SECONDS = 15 * 60
LOGIN_LOCKOUT_SECONDS = 15 * 60

# Verificación en dos pasos (`core/two_factor.py`). TOTP estándar (RFC 6238):
# vale cualquier app de autenticación.
#   - Opcional: cada usuario la activa (o desactiva) en «Mi cuenta → Seguridad».
#     Quien la tiene configurada la usa siempre al entrar.
#   - `TWO_FACTOR_REQUIRED_FOR_ROLES=True` (variable de entorno) la vuelve
#     obligatoria para admins y profesionales; por defecto está apagado.
#   - El secreto se guarda cifrado con `TWO_FACTOR_ENCRYPTION_KEY` (una o varias
#     claves Fernet separadas por comas; la primera cifra, todas descifran, para
#     poder rotarla). Sin ella se deriva de `SECRET_KEY`: sirve, pero rotar la
#     `SECRET_KEY` dejaría los secretos ilegibles. En producción, definirla.
TWO_FACTOR_REQUIRED_FOR_ROLES = config('TWO_FACTOR_REQUIRED_FOR_ROLES', default=False, cast=bool)
TWO_FACTOR_ENCRYPTION_KEY = config('TWO_FACTOR_ENCRYPTION_KEY', default='')
TWO_FACTOR_ISSUER = config('TWO_FACTOR_ISSUER', default='Auto Clinic')
# Tiempo que se tiene para meter el código tras acertar la contraseña.
TWO_FACTOR_PENDING_SECONDS = 10 * 60
TWO_FACTOR_MAX_FAILURES = 5
TWO_FACTOR_LOCKOUT_SECONDS = 15 * 60

CELERY_BROKER_URL = config('CELERY_BROKER_URL', default='redis://localhost:6379/1')
CELERY_RESULT_BACKEND = config('CELERY_RESULT_BACKEND', default='redis://localhost:6379/2')
CELERY_ACCEPT_CONTENT = ['json']
CELERY_TASK_SERIALIZER = 'json'
CELERY_RESULT_SERIALIZER = 'json'
CELERY_TIMEZONE = TIME_ZONE
CELERY_BEAT_SCHEDULE = {
    # Libera los huecos de las citas que el staff no validó dentro del plazo.
    # Es lo que impide que una reserva del agente que nadie mira bloquee el hueco
    # para siempre. Lo ejecuta el servicio `celery-beat` del docker-compose.
    'expire-appointment-holds': {
        'task': 'appointments.tasks.expire_appointment_holds',
        'schedule': 600.0,
    },
    # Recordatorio de cita por WhatsApp a las 24 h: lo manda Django con la
    # plantilla aprobada que la clínica marque como «Recordatorio de cita». Cada
    # 15 minutos; la ventana (22-24 h antes) y el flag `reminder_24h_sent`
    # impiden que se mande dos veces. Todos los recordatorios van por Django: los
    # workflows `WA-Reminder-*` de n8n se retiraron y no deben volver (el de 24 h
    # no marcaba el envío y lo repetiría cada hora).
    #
    # El de 3 h sigue pendiente, también en Django.
    # Las tareas `notifications.tasks.dispatch_*_reminders` (email) quedan fuera a
    # propósito, por el mismo motivo.
    'send-whatsapp-reminders-24h': {
        'task': 'notifications.tasks.send_whatsapp_reminders_24h',
        'schedule': 900.0,
    },
    # Retención de chats: borra los mensajes (no las fotos) de los hilos inactivos
    # más allá de `Clinic.conversation_retention_months`. De madrugada, fuera del
    # horario de atención. Ver `agent/retention.py`.
    'purge-old-conversations': {
        'task': 'agent.tasks.purge_old_conversations',
        'schedule': crontab(hour=3, minute=30),
    },
    # Peticiones de atención humana sin atender: avisa a todo el personal una vez pasado
    # `HANDOFF_ESCALATION_MINUTES`. Ver `agent/handoff.py`.
    'escalate-unanswered-handoffs': {
        'task': 'agent.tasks.escalate_unanswered_handoffs',
        'schedule': 300.0,
    },
    # Retención de notificaciones del panel (leídas > 30 días, descartadas > 7).
    'purge-old-notifications': {
        'task': 'notifications.tasks.purge_old_notifications',
        'schedule': crontab(hour=3, minute=45),
    },
    # Caducidad de las exportaciones de datos: borra del bucket los ZIP pasados de
    # `EXPORT_RETENTION_DAYS` y da por fallidas las que se quedaron colgadas.
    'purge-expired-exports': {
        'task': 'exports.tasks.purge_expired_exports',
        'schedule': crontab(hour=4, minute=0),
    },
}

# Minutos que una petición de atención humana (el paciente pide hablar con una persona,
# o parece una urgencia) puede estar sin atender antes de avisar a todo el personal.
# Atender = escribir en el hilo o devolverlo al agente. Claves = `HandoffReason`.
HANDOFF_ESCALATION_MINUTES = {
    'urgent': 10,
    'requested_human': 30,
}
# Minutos, desde que hay alguien para atenderla (fuera de horario: desde la próxima apertura), tras
# los que el paciente recibe un mensaje fijo diciendo que su petición sigue pendiente, si la ventana
# de 24 h sigue abierta. En una petición de persona, solo si nadie ha leído el hilo.
HANDOFF_PATIENT_MESSAGE_MINUTES = {
    'urgent': 20,
    'requested_human': 60,
}

# Web Push (VAPID). Sin claves el push queda desactivado y las notificaciones
# in-app siguen funcionando. `VAPID_CLAIMS_EMAIL`: buzón genérico del servicio, no
# el de ninguna persona. Generar el par con `vapid --gen` (pywebpush).
VAPID_PUBLIC_KEY = config('VAPID_PUBLIC_KEY', default='')
VAPID_PRIVATE_KEY = config('VAPID_PRIVATE_KEY', default='')
VAPID_CLAIMS_EMAIL = config('VAPID_CLAIMS_EMAIL', default='') or 'admin@example.com'

AGENT_MASTER_API_KEY = config('AGENT_MASTER_API_KEY', default='')

# Clave del manejador de errores global de n8n: solo puede hacer POST a
# /api/agent/platform-errors/. Vacía = endpoint cerrado.
AGENT_ERRORS_API_KEY = config('AGENT_ERRORS_API_KEY', default='')

# Base de n8n (sin barra final). De ella salen las tres URLs de abajo; para cambiar
# de dominio basta con `N8N_WEBHOOK_BASE_URL`. Una variable vacía (el compose pasa
# vacías las que no están definidas en Coolify) cuenta como no definida.
N8N_WEBHOOK_BASE_URL = (
    config('N8N_WEBHOOK_BASE_URL', default='') or 'https://n8n.alt4ir.online'
).rstrip('/')

# URL del webhook de n8n donde Meta entrega los mensajes entrantes de WhatsApp.
# Es única y global: n8n resuelve la clínica por el phone_number_id del mensaje.
WHATSAPP_WEBHOOK_URL = f'{N8N_WEBHOOK_BASE_URL}/webhook/whatsapp-inbound'

# Webhook de n8n para probar el agente desde el panel. Recibe {clinic_id, message}
# y responde de forma síncrona con el texto del agente. Separado del flujo real.
WHATSAPP_TEST_WEBHOOK_URL = f'{N8N_WEBHOOK_BASE_URL}/webhook/whatsapp-test'

# Healthcheck de n8n, para el botón «comprobar» junto al estado del agente.
# Solo dice que el proceso de n8n responde, no que un workflow concreto esté activo.
N8N_HEALTHZ_URL = f'{N8N_WEBHOOK_BASE_URL}/healthz'

# Qué hacer si no se puede escribir un registro de auditoría (app `audit`).
#   fail_closed → se aborta la operación auditada. Es el valor por defecto:
#     son datos de salud, y un cambio que después no se puede justificar es peor
#     que una operación que falla ahora y se ve.
#   fail_open   → la operación se completa y el fallo se anota en el logger
#     `audit` a nivel CRITICAL. Válvula de escape para una incidencia.
AUDIT_FAILURE_POLICY = config('AUDIT_FAILURE_POLICY', default='fail_closed')

# Plazo de conservación de la historia clínica, en AÑOS, contado desde el alta
# del episodio. Valor por defecto conservador (por encima del mínimo legal de 5
# años de la Ley 41/2002 art. 17); el aplicable depende de la normativa
# autonómica, pendiente de confirmar. Es solo andamiaje de cálculo: no hay purga
# automática. Ver `clinical/conf.py` y el README de la app `clinical`.
CLINICAL_RETENTION_YEARS = config('CLINICAL_RETENTION_YEARS', default=15, cast=int)

# Días que el ZIP de una exportación de datos (paciente o clínica) se conserva en el
# bucket privado antes de borrarse. Ver `exports/`.
EXPORT_RETENTION_DAYS = config('EXPORT_RETENTION_DAYS', default=7, cast=int)

# Tamaño máximo de una foto clínica, en BYTES. El segundo límite se aplica a lo
# que llega de fuera de la consulta (el paciente por WhatsApp o por la web): esa
# vía es la que no controlamos, así que va más apretada. Ver `clinical/files.py`.
CLINICAL_ATTACHMENT_MAX_BYTES = config(
    'CLINICAL_ATTACHMENT_MAX_BYTES', default=10 * 1024 * 1024, cast=int
)
CLINICAL_ATTACHMENT_MAX_BYTES_EXTERNAL = config(
    'CLINICAL_ATTACHMENT_MAX_BYTES_EXTERNAL', default=5 * 1024 * 1024, cast=int
)

# Ficha desde el móvil del paciente (`clinical/intake.py`): enlace público de un solo
# uso. Valores por defecto en `clinical/conf.py`; aquí solo los que merece la pena
# poder cambiar sin tocar código.
PATIENT_FORM_LINK_TTL_HOURS = config('PATIENT_FORM_LINK_TTL_HOURS', default=48, cast=int)
INTAKE_MINOR_AGE = config('INTAKE_MINOR_AGE', default=16, cast=int)

# Compras (`purchases`): lectura automática de facturas y albaranes de proveedores
# con Claude. Haiku lee; Sonnet entra de respaldo si Haiku falla, duda (confianza
# baja) o lo leído no cuadra. Sin `ANTHROPIC_API_KEY` la subida funciona igual y los
# documentos se rellenan a mano. Mismos valores por defecto que facturia.
ANTHROPIC_API_KEY = config('ANTHROPIC_API_KEY', default='')
EXTRACTION_MODEL = config('EXTRACTION_MODEL', default='claude-haiku-5-5')
EXTRACTION_FALLBACK_MODEL = config('EXTRACTION_FALLBACK_MODEL', default='claude-sonnet-5-5')
EXTRACTION_EFFORT = config('EXTRACTION_EFFORT', default='low')
EXTRACTION_FALLBACK_EFFORT = config('EXTRACTION_FALLBACK_EFFORT', default='medium')
EXTRACTION_MAX_TOKENS = config('EXTRACTION_MAX_TOKENS', default=8192, cast=int)
EXTRACTION_TIMEOUT_SECONDS = config('EXTRACTION_TIMEOUT_SECONDS', default=120.0, cast=float)
EXTRACTION_FALLBACK_CONFIDENCE = config('EXTRACTION_FALLBACK_CONFIDENCE', default=0.80, cast=float)
# Un PDF largo encarece la lectura (Haiku cobra más por encima de 100K tokens de
# entrada) y una factura de proveedor rara vez pasa de unas pocas páginas.
EXTRACTION_MAX_PAGES = config('EXTRACTION_MAX_PAGES', default=20, cast=int)
EXTRACTION_MAX_IMAGE_SIDE = config('EXTRACTION_MAX_IMAGE_SIDE', default=2000, cast=int)   # px, lado mayor
EXTRACTION_MAX_IMAGE_MB = config('EXTRACTION_MAX_IMAGE_MB', default=5, cast=int)          # límite por imagen de la API
PURCHASE_UPLOAD_MAX_MB = config('PURCHASE_UPLOAD_MAX_MB', default=15, cast=int)
PURCHASE_UPLOAD_MAX_FILES = 10

# Facturas a pacientes: el enlace personal para descargarlas (`billing/share.py`) y el
# QR de Verifactu en el PDF (`billing/verifactu.py`). El QR está apagado hasta que se
# envíen los registros a la AEAT: un QR que no se puede validar confunde.
INVOICE_LINK_TTL_DAYS = config('INVOICE_LINK_TTL_DAYS', default=14, cast=int)
VERIFACTU_QR_ENABLED = config('VERIFACTU_QR_ENABLED', default=False, cast=bool)

LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'handlers': {'console': {'class': 'logging.StreamHandler'}},
    'root': {'handlers': ['console'], 'level': 'INFO'},
}
