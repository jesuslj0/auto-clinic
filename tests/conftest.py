"""
Root conftest.py: shared fixtures and factories for the entire test suite.
"""
import uuid
from datetime import time, timedelta
from decimal import Decimal

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from appointments.models import Appointment, Professional, ProfessionalSchedule
from billing.models import PatientInvoice, Payment, Subscription
from clinical.models import (
    ClinicalNote,
    Episode,
    PerformedProcedure,
    Question,
    QuestionnaireTemplate,
    TemplateVersion,
    Visit,
)
from core.models import Clinic, User
from notifications.models import Reminder
from patients.models import Patient
from services.models import Service


# ---------------------------------------------------------------------------
# Clinic fixtures
# ---------------------------------------------------------------------------

# Con datos fiscales completos (NIF, dirección): sin ellos no se puede emitir una
# factura (`FiscalIssuer.missing_fields`), y la mayoría de pruebas de facturación emiten.
@pytest.fixture
def clinic_a(db):
    return Clinic.objects.create(
        clinic_id="clinic-alpha",
        name="Clinic Alpha",
        nif="B11111119",
        address="Calle Mayor 1",
        postal_code="28001",
        city="Madrid",
    )


@pytest.fixture
def clinic_b(db):
    return Clinic.objects.create(
        clinic_id="clinic-beta",
        name="Clinic Beta",
        nif="B22222228",
        address="Calle Real 2",
        postal_code="08001",
        city="Barcelona",
    )


# ---------------------------------------------------------------------------
# User fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def admin_user(db, clinic_a):
    return User.objects.create_user(
        email="admin@alpha.test",
        password="testpass123",
        clinic=clinic_a,
        role=User.Role.ADMIN,
        first_name="Admin",
        last_name="Alpha",
    )


@pytest.fixture
def staff_user(db, clinic_a):
    return User.objects.create_user(
        email="staff@alpha.test",
        password="testpass123",
        clinic=clinic_a,
        role=User.Role.STAFF,
        first_name="Staff",
        last_name="Alpha",
    )


@pytest.fixture
def admin_user_b(db, clinic_b):
    return User.objects.create_user(
        email="admin@beta.test",
        password="testpass123",
        clinic=clinic_b,
        role=User.Role.ADMIN,
    )


@pytest.fixture
def superuser(db):
    return User.objects.create_superuser(
        email="super@admin.test",
        password="testpass123",
    )


# ---------------------------------------------------------------------------
# API clients
# ---------------------------------------------------------------------------

@pytest.fixture
def api_client():
    return APIClient()


@pytest.fixture
def admin_client(api_client, admin_user):
    api_client.force_authenticate(user=admin_user)
    return api_client


@pytest.fixture
def staff_client(api_client, staff_user):
    api_client.force_authenticate(user=staff_user)
    return api_client


@pytest.fixture
def superuser_client(api_client, superuser):
    api_client.force_authenticate(user=superuser)
    return api_client


@pytest.fixture
def client_b(api_client, admin_user_b):
    api_client.force_authenticate(user=admin_user_b)
    return api_client


# ---------------------------------------------------------------------------
# Domain object fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def patient_a(db, clinic_a):
    return Patient.objects.create(
        clinic=clinic_a,
        first_name="John",
        last_name="Doe",
        email="john.doe@example.com",
        phone="555-0001",
    )


@pytest.fixture
def patient_b(db, clinic_b):
    return Patient.objects.create(
        clinic=clinic_b,
        first_name="Jane",
        last_name="Smith",
        email="jane.smith@example.com",
        phone="555-0002",
    )


@pytest.fixture
def service_a(db, clinic_a):
    return Service.objects.create(
        clinic=clinic_a,
        name="Consultation",
        duration_minutes=30,
        price="50.00",
        is_active=True,
    )


@pytest.fixture
def service_b(db, clinic_b):
    return Service.objects.create(
        clinic=clinic_b,
        name="Checkup",
        duration_minutes=60,
        price="80.00",
        is_active=True,
    )


@pytest.fixture
def admin_site_client(client, superuser):
    """Cliente autenticado contra el admin de Django (/admin/)."""
    client.force_login(superuser)
    return client


@pytest.fixture
def professional_a(db, admin_user, service_a):
    """Profesional de clinic_a disponible a cualquier hora de cualquier día.

    Toda cita nace ligada a un profesional, y el serializer exige que la hora
    caiga dentro de su horario. Esta fixture da horario completo para que los
    tests que no van sobre disponibilidad no tengan que montarlo.
    """
    professional = admin_user.professional_profile
    professional.services.add(service_a)
    for day in range(7):
        ProfessionalSchedule.objects.create(
            professional=professional,
            day_of_week=day,
            start_time=time(0, 0),
            end_time=time(23, 59),
            is_active=True,
        )
    return professional


@pytest.fixture
def appointment_a(db, clinic_a, patient_a, service_a, admin_user):
    professional = admin_user.professional_profile
    professional.services.add(service_a)
    now = timezone.now() + timedelta(hours=25)
    return Appointment.objects.create(
        clinic=clinic_a,
        patient=patient_a,
        service=service_a,
        professional=professional,
        scheduled_at=now,
        end_at=now + timedelta(minutes=30),
        status=Appointment.Status.PENDING,
    )


@pytest.fixture
def appointment_b(db, clinic_b, patient_b, service_b):
    now = timezone.now() + timedelta(hours=25)
    return Appointment.objects.create(
        clinic=clinic_b,
        patient=patient_b,
        service=service_b,
        scheduled_at=now,
        end_at=now + timedelta(minutes=60),
        status=Appointment.Status.PENDING,
    )


# ---------------------------------------------------------------------------
# Clinical layer fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def history_a(db, patient_a):
    """Historia clínica de patient_a (creada automáticamente al alta)."""
    return patient_a.medical_history


@pytest.fixture
def episode_a(db, history_a, professional_a):
    return Episode.objects.create(
        history=history_a,
        reason="Dolor en el talón derecho",
        responsible_professional=professional_a,
    )


@pytest.fixture
def visit_a(db, episode_a, professional_a):
    return Visit.objects.create(episode=episode_a, professional=professional_a)


@pytest.fixture
def draft_note_a(db, visit_a):
    return ClinicalNote.objects.create(
        visit=visit_a,
        subjective="Refiere dolor al caminar",
        objective="Hiperqueratosis en zona de apoyo",
        assessment="Callosidad plantar",
        plan="Deslaminado y revisión en 4 semanas",
    )


@pytest.fixture
def questionnaire_template_a(db, clinic_a):
    return QuestionnaireTemplate.objects.create(
        clinic=clinic_a,
        name="Anamnesis podológica",
        specialty="podología general",
    )


@pytest.fixture
def draft_version_a(db, questionnaire_template_a):
    """v1 en borrador, con las tres preguntas puestas pero sin publicar."""
    version = TemplateVersion.objects.create(template=questionnaire_template_a)
    Question.objects.create(
        version=version,
        text="¿Es usted diabético?",
        answer_type=Question.AnswerType.BOOLEAN,
        order=1,
        is_required=True,
    )
    Question.objects.create(
        version=version,
        text="¿Qué medicación toma actualmente?",
        answer_type=Question.AnswerType.TEXT,
        order=2,
    )
    Question.objects.create(
        version=version,
        text="¿Qué calzado usa habitualmente?",
        answer_type=Question.AnswerType.SINGLE_CHOICE,
        order=3,
        options=["Deportivo", "De vestir", "Sanitario"],
    )
    return version


@pytest.fixture
def published_version_a(db, draft_version_a):
    """v1 publicada y vigente: es la que se puede responder."""
    draft_version_a.publish()
    return draft_version_a


@pytest.fixture
def subscription_a(db, clinic_a):
    return Subscription.objects.create(
        clinic=clinic_a,
        plan_name="Basic",
        status=Subscription.Status.ACTIVE,
        starts_at=timezone.now(),
    )


# ---------------------------------------------------------------------------
# Billing fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def procedure_a(db, visit_a, service_a):
    """Procedimiento de patient_a pendiente de facturar (50.00 congelados)."""
    return PerformedProcedure.objects.create(visit=visit_a, service=service_a)


@pytest.fixture
def draft_invoice_a(db, clinic_a, patient_a):
    """Factura de patient_a en borrador, todavía sin líneas."""
    return PatientInvoice.objects.create(clinic=clinic_a, patient=patient_a)


@pytest.fixture
def issued_invoice_a(db, draft_invoice_a, procedure_a):
    """La misma factura, con un procedimiento dentro y ya emitida."""
    draft_invoice_a.add_procedure(procedure_a)
    return draft_invoice_a.issue()


@pytest.fixture
def payment_a(db, issued_invoice_a):
    """Cobro parcial de 20.00 sobre una factura de 50.00.

    Parcial a propósito: deja la factura con saldo, que es el caso que distingue
    a los tres estados de cobro y el que más se equivoca al agregarlo.
    """
    return Payment.objects.create(
        invoice=issued_invoice_a,
        amount=Decimal('20.00'),
        method=Payment.Method.CARD,
    )


@pytest.fixture
def reminder_a(db, clinic_a, appointment_a):
    return Reminder.objects.create(
        clinic=clinic_a,
        appointment=appointment_a,
        reminder_type=Reminder.ReminderType.H24,
        scheduled_for=appointment_a.scheduled_at - timedelta(hours=24),
    )


@pytest.fixture(autouse=True)
def _clear_cache():
    """Los contadores de intentos viven en la caché: que no pasen de un test a otro."""
    from django.core.cache import cache

    cache.clear()
    yield
    cache.clear()
