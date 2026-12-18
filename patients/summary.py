"""Resumen del paciente: lo que pinta la pestaña «Perfil».

Solo lee. La vista que lo usa (`PatientDetailView`) deja el `AccessLog`.

El borrado lógico de episodio, historia y visita se filtra a mano: un JOIN no
pasa por el manager del otro modelo.
"""
from datetime import timedelta
from decimal import Decimal

from django.db.models import Prefetch
from django.urls import reverse
from django.utils import timezone

from appointments.filters import completed_without_procedure
from appointments.models import Appointment
from billing.models import PatientInvoice
from clinical.models import (
    ClinicalNote,
    Episode,
    Lesion,
    PerformedProcedure,
    QuestionnaireResponse,
    SignedConsent,
    Visit,
)
from patients.services import upcoming_appointments

#: Ventana del aviso «cita completada sin procedimiento», como el listado global.
UNRECORDED_DAYS = 90


def build_summary(patient, appointments):
    """Contexto del resumen. `appointments`: las citas del paciente, recientes primero."""
    now = timezone.now()
    visits = list(
        Visit.objects
        .filter(
            episode__history__patient=patient,
            episode__deleted_at__isnull=True,
            episode__history__deleted_at__isnull=True,
        )
        .select_related('professional__user')
        .prefetch_related(Prefetch('procedures', queryset=PerformedProcedure.objects.order_by('id')))
        .order_by('-occurred_at', '-id')
    )
    invoices = list(
        PatientInvoice.objects.for_patient(patient).with_collection().order_by('-created_at', '-id')
    )
    owing = [
        invoice for invoice in invoices
        if invoice.status == PatientInvoice.Status.ISSUED
        and invoice.payment_state != PatientInvoice.PaymentState.PAID
    ]
    attended = sum(1 for a in appointments if a.status == Appointment.Status.COMPLETED)
    missed = sum(1 for a in appointments if a.status == Appointment.Status.NO_SHOW)

    return {
        'next_appointment': upcoming_appointments(patient).first(),
        'last_visit': next((v for v in visits if v.occurred_at <= now), None),
        'pending_amount': sum((i.total - i.amount_collected for i in owing), Decimal('0.00')),
        'pending_invoices': len(owing),
        'pending_invoice': owing[0] if len(owing) == 1 else None,
        'attended': attended,
        'attendance_total': attended + missed,
        'missed': missed,
        'todos': [] if patient.is_archived else _todos(patient, now),
        'open_episodes': list(
            Episode.objects
            .filter(
                history__patient=patient,
                history__deleted_at__isnull=True,
                status=Episode.Status.OPEN,
            )
            .order_by('-opened_at', '-id')
        ),
        'active_lesions': list(
            Lesion.objects.active()
            .filter(
                episode__history__patient=patient,
                episode__deleted_at__isnull=True,
                episode__history__deleted_at__isnull=True,
            )
            .order_by('-detected_at', '-id')
        ),
        'timeline': _timeline(appointments, visits, invoices),
    }


def _todos(patient, now):
    """Lo que falta por hacer. Cada entrada: texto, ayuda, botón y destino."""
    todos = []

    def add(text, hint, action, url):
        todos.append({'text': text, 'hint': hint, 'action': action, 'url': url})

    kwargs = {'id': patient.pk}
    if not QuestionnaireResponse.objects.filter(patient=patient).exists():
        add('Falta la anamnesis', 'Sin antecedentes ni alergias registrados por cuestionario.',
            'Rellenar', reverse('patients:anamnesis-create', kwargs=kwargs))
    if not SignedConsent.objects.filter(patient=patient).exists():
        add('Sin consentimiento firmado', 'No consta ninguno en la ficha.',
            'Firmar', reverse('patients:consent-sign', kwargs=kwargs))

    drafts = list(
        ClinicalNote.objects
        .filter(
            visit__episode__history__patient=patient,
            visit__deleted_at__isnull=True,
            visit__episode__deleted_at__isnull=True,
            status=ClinicalNote.Status.DRAFT,
        )
        .order_by('-created_at', '-id')
    )
    if drafts:
        add(_count(len(drafts), 'nota sin firmar', 'notas sin firmar'), 'Un borrador no forma parte de la historia.',
            'Revisar', reverse('patients:note-detail', kwargs={**kwargs, 'note_id': drafts[0].pk}))

    unrecorded = list(
        completed_without_procedure(
            Appointment.objects.filter(patient=patient), since=now - timedelta(days=UNRECORDED_DAYS),
        ).order_by('-scheduled_at')
    )
    if unrecorded:
        add(_count(len(unrecorded), 'cita completada sin procedimiento', 'citas completadas sin procedimiento'),
            'Lo que no se anota no se factura.',
            'Anotar', reverse('core:dashboard-manage-appointment', args=[unrecorded[0].pk]))

    unbilled = PerformedProcedure.objects.filter(
        visit__episode__history__patient=patient,
        visit__deleted_at__isnull=True,
        visit__episode__deleted_at__isnull=True,
        invoice__isnull=True,
    ).count()
    if unbilled:
        add(_count(unbilled, 'procedimiento sin facturar', 'procedimientos sin facturar'), '',
            'Ver', reverse('patients:tab-procedures', kwargs=kwargs))
    return todos


def _count(number, singular, plural):
    return f'{number} {singular if number == 1 else plural}'


def _timeline(appointments, visits, invoices):
    """Citas, visitas y facturas en una sola cronología, lo más reciente primero."""
    events = [{'kind': 'appointment', 'at': a.scheduled_at, 'item': a} for a in appointments]
    for visit in visits:
        procedures = list(visit.procedures.all())
        events.append({
            'kind': 'visit',
            'at': visit.occurred_at,
            'item': visit,
            'procedures': procedures,
            'total': sum((p.frozen_price for p in procedures), Decimal('0.00')),
        })
    events += [
        {'kind': 'invoice', 'at': i.issued_at or i.created_at, 'item': i}
        for i in invoices
    ]
    return sorted(events, key=lambda event: event['at'], reverse=True)


def procedure_stats(procedures):
    """Cifras de la pestaña «Procedimientos». `procedures`: recientes primero.

    Solo campos congelados: el catálogo no se lee.
    """
    services, zones = {}, {}
    for procedure in procedures:
        entry = services.setdefault(
            procedure.frozen_service_name, {'name': procedure.frozen_service_name, 'count': 0, 'total': Decimal('0.00')},
        )
        entry['count'] += 1
        entry['total'] += procedure.frozen_price
        if procedure.affected_zone:
            label = procedure.get_affected_zone_display()
            if procedure.laterality:
                label = f'{label} · {procedure.get_laterality_display().lower()}'
            zones[label] = zones.get(label, 0) + 1

    top = sorted(services.values(), key=lambda s: (-s['count'], -s['total'], s['name']))[:5]
    for entry in top:
        entry['percent'] = round(100 * entry['count'] / top[0]['count'])
    unbilled = [p for p in procedures if p.invoice_id is None]
    return {
        'top_services': top,
        'treated_zones': sorted(zones.items(), key=lambda z: (-z[1], z[0]))[:8],
        'unbilled_total': sum((p.frozen_price for p in unbilled), Decimal('0.00')),
        'last_procedure': procedures[0] if procedures else None,
    }
