"""Vistas de la capa clínica: servir un fichero protegido, y nada más.

Esta capa **no tiene API REST** a propósito (ver `clinical/README.md`), y estos
endpoints no la abren: son vistas de sesión del panel, no recursos de DRF, y no
devuelven dato clínico alguno más allá de una redirección al fichero pedido. El
token `Api-Key` del agente no autentica aquí, y aunque autenticara,
`can_view_patient()` lo rechaza explícitamente.
"""
from datetime import timedelta
from decimal import Decimal
from urllib.parse import urlencode

from django.contrib.auth.mixins import LoginRequiredMixin
from django.http import HttpResponseRedirect
from django.shortcuts import get_object_or_404
from django.db.models import Count, Q
from django.urls import reverse
from django.utils import timezone
from django.views import View
from django.views.generic import DetailView, ListView

from appointments.filters import UNRECORDED_WINDOW_DAYS, completed_without_procedure
from appointments.models import Appointment, Professional
from audit.mixins import AccessLogMixin
from billing.filters import scope_to_clinic
from clinical.attachments import log_attachment_download, signed_url_for
from clinical.models import ClinicalNote, LesionAttachment, SignedConsent
from clinical.procedure_list import (
    BILLING_CHOICES,
    ProcedureFilters,
    procedure_totals,
    procedures_for,
)
from clinical.soap import preview_for
from clinical.visit_list import VisitFilters, visits_for
from patients.models import Patient
from services.models import Service


class ProtectedFileRedirectView(LoginRequiredMixin, View):
    """Redirige a la URL firmada de un fichero clínico, tras comprobar el permiso.

    El orden importa y es el único posible: se comprueba quién pide
    (`signed_url_for` lanza `PermissionDenied` → 403), se registra el acceso en
    `AccessLog` y solo entonces se redirige. Django nunca sirve el fichero: lo
    entrega el bucket, contra una URL firmada que caduca en minutos.

    Se identifica por `public_id` (un UUID) y no por la PK: un id secuencial
    invita a tantear el de al lado, y aunque el 403 lo pararía, la existencia de
    la fila es de por sí información sobre un paciente.

    Las subclases solo dicen QUÉ se busca. El control —comprobar, registrar,
    redirigir— vive aquí una sola vez: repartido por vistas, es cuestión de
    tiempo que una se deje un paso.
    """

    def get_queryset(self):
        raise NotImplementedError

    def get(self, request, public_id):
        document = get_object_or_404(self.get_queryset(), public_id=public_id)
        url = signed_url_for(document, request.user)
        log_attachment_download(document, request=request)

        response = HttpResponseRedirect(url)
        # La redirección lleva una URL firmada: ni el navegador ni un proxy
        # intermedio deben quedársela.
        response['Cache-Control'] = 'private, no-store, max-age=0'
        return response


class LesionAttachmentDownloadView(ProtectedFileRedirectView):
    """Foto clínica de una observación de lesión."""

    def get_queryset(self):
        return LesionAttachment.objects.select_related(
            'observation__lesion__episode__history'
        )


class SignedConsentSignatureView(ProtectedFileRedirectView):
    """Firma manuscrita de un consentimiento.

    Una firma es dato personal pegado a un dato de salud, así que se sirve
    exactamente igual que una foto clínica: bucket privado, URL firmada de vida
    corta, permiso comprobado y `AccessLog`.
    """

    def get_queryset(self):
        return SignedConsent.objects.select_related('patient')



class ProcedureListView(AccessLogMixin, LoginRequiredMixin, ListView):
    """Listado global de procedimientos: todo lo que se ha hecho en la clínica.

    Es la vista transversal de lo que la ficha de cada paciente ya enseña por
    separado. Sirve para ver qué se hizo en un periodo, quién lo hizo y qué falta
    por facturar, sin entrar paciente a paciente.

    **Lee datos clínicos, así que registra `AccessLog`** (`AccessLogMixin`: un
    listado, o una búsqueda cuando llega `q`), a diferencia del listado de citas,
    que solo enseña información de agenda. Es una vista de sesión del panel, sin
    API y vedada al `Api-Key` del agente como el resto de la capa.

    Lo que se pinta —y se suma— es `frozen_service_name` y `frozen_price`: el
    nombre y el importe del día en que se hizo, nunca el catálogo. Por eso
    `service` no entra en el `select_related`.

    Encima de la tabla, el aviso de las citas completadas que no acabaron en
    ningún procedimiento: trabajo hecho que no se ha anotado y por tanto no se
    puede facturar.
    """

    template_name = 'clinical/procedure_list.html'
    context_object_name = 'procedures'
    paginate_by = 20

    def get_queryset(self):
        self.filters = ProcedureFilters.from_query(self.request.GET)
        self.filtered = self.filters.apply(procedures_for(self.request.user))
        queryset = self.filtered.select_related(
            'visit__episode__history__patient', 'visit__appointment',
            'created_by__user', 'invoice',
        )
        return self.filters.order(queryset)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        filters = self.filters

        professionals = scope_to_clinic(
            Professional.objects.select_related('user'), user
        ).order_by('user__first_name', 'user__last_name')
        services = scope_to_clinic(Service.objects.all(), user).order_by('name')

        # Aviso: citas completadas sin procedimiento anotado.
        since = timezone.now() - timedelta(days=UNRECORDED_WINDOW_DAYS)
        unrecorded = completed_without_procedure(
            scope_to_clinic(Appointment.objects.all(), user), since=since
        ).count()
        unrecorded_url = (
            f"{reverse('appointments:list')}?"
            + urlencode({
                'status': 'completed', 'procedimiento': 'sin', 'desde': since.date().isoformat(),
                'hasta': '', 'profesional': '', 'sort': 'desc',
            })
        )

        # Paciente fijado desde su ficha: se enseña su nombre para poder quitarlo.
        # Sale de los procedimientos que el usuario ya puede ver, no de `Patient`.
        patient = None
        if filters.patient:
            first = procedures_for(user).filter(
                visit__episode__history__patient_id=filters.patient
            ).select_related('visit__episode__history__patient').first()
            patient = first.visit.episode.history.patient if first else None
        clear_patient_query = urlencode({
            key: value for key, value in filters.as_params().items() if key != 'paciente'
        })

        params = filters.as_params()
        context.update({
            'filter_patient': patient,
            'clear_patient_query': clear_patient_query,
            'section': 'procedures',
            'filters': filters,
            'totals': procedure_totals(self.filtered),
            'professionals': professionals,
            'services': services,
            'billing_choices': BILLING_CHOICES,
            'query_base': urlencode(params),
            'sort_query': urlencode(filters.toggled().as_params()),
            'unrecorded_count': unrecorded,
            'unrecorded_days': UNRECORDED_WINDOW_DAYS,
            'unrecorded_url': unrecorded_url,
        })
        return context


class ProcedurePatientPickerView(AccessLogMixin, LoginRequiredMixin, ListView):
    """Primer paso de «Nuevo procedimiento» desde el listado global.

    Un procedimiento se registra siempre sobre un paciente, y el formulario
    (`patients:procedure-create`) ya existe y ya sabe de episodios, visitas e
    importes congelados: aquí solo se elige a quién. Cada resultado enlaza a ese
    formulario, así que no hay una segunda puerta de alta que mantener.

    Lista pacientes de la clínica del usuario, con búsqueda por nombre, apellidos
    o teléfono. Registra `AccessLog` (un listado, o una búsqueda si llega `q`)
    como el directorio de pacientes. No se ofrece a quien no tenga clínica: el
    paciente tiene que ser de alguna.
    """

    template_name = 'clinical/procedure_patient_picker.html'
    context_object_name = 'patients'
    paginate_by = 10

    #: Lo que cambia entre «Nuevo procedimiento» y «Nueva visita» (ver `VisitPatientPickerView`):
    #: el texto, a dónde lleva cada paciente y de dónde se cancela.
    section = 'procedures'
    page_title = 'Nuevo procedimiento'
    question = '¿A qué paciente se le ha hecho?'
    hint = 'Busca por nombre, apellidos o teléfono. Si viene de una cita, es más cómodo registrarlo desde la propia cita.'
    target_url_name = 'patients:procedure-create'
    cancel_url_name = 'clinical:procedure-list'

    def get_queryset(self):
        self.q = self.request.GET.get('q', '').strip()[:100]
        queryset = scope_to_clinic(Patient.objects.all(), self.request.user)
        for word in self.q.split():
            queryset = queryset.filter(
                Q(first_name__icontains=word)
                | Q(last_name__icontains=word)
                | Q(phone__icontains=word)
            )
        return queryset.order_by('last_name', 'first_name')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update({
            'section': self.section,
            'page_title': self.page_title,
            'question': self.question,
            'hint': self.hint,
            'target_url_name': self.target_url_name,
            'cancel_url': reverse(self.cancel_url_name),
            'q': self.q,
            'query_base': urlencode({'q': self.q}) if self.q else '',
        })
        return context


class VisitPatientPickerView(ProcedurePatientPickerView):
    """Primer paso de «Nueva visita» desde el listado global: elegir paciente.

    El paso 2 es `patients:visit-new`, que pregunta el episodio (uno abierto o uno nuevo),
    quién atendió y cuándo. Misma búsqueda, mismo aislamiento y mismo `AccessLog` que el
    selector de procedimientos.
    """

    section = 'visits'
    page_title = 'Nueva visita'
    question = '¿A qué paciente se le ha atendido?'
    hint = 'Busca por nombre, apellidos o teléfono. Si viene de una cita, es más cómodo abrir la visita desde la propia cita.'
    target_url_name = 'patients:visit-new'
    cancel_url_name = 'clinical:visit-list'


class VisitListView(AccessLogMixin, LoginRequiredMixin, ListView):
    """Listado global de visitas: cada encuentro clínico que ocurrió en la clínica.

    Es la vista transversal de lo que la pestaña «Historia» de cada paciente enseña
    por separado: qué visitas hubo en un periodo, quién las atendió y cuáles quedaron
    sin nota o con la nota por firmar. De cada una se ve cuántos procedimientos tiene
    y por cuánto (el importe congelado, nunca el catálogo).

    **Lee datos clínicos, así que registra `AccessLog`** (un listado, o una búsqueda
    cuando llega `q`). Del contenido de las notas no se enseña nada aquí: solo su
    recuento y si están firmadas. Vista de sesión, sin API y vedada al `Api-Key` del agente.
    """

    template_name = 'clinical/visit_list.html'
    context_object_name = 'visits'
    paginate_by = 20

    def get_queryset(self):
        self.filters = VisitFilters.from_query(self.request.GET)
        queryset = self.filters.apply(visits_for(self.request.user)).select_related(
            'episode__history__patient', 'professional__user', 'appointment',
        )
        return self.filters.order(queryset)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        filters = self.filters

        professionals = scope_to_clinic(
            Professional.objects.select_related('user'), user
        ).order_by('user__first_name', 'user__last_name')

        # Paciente fijado: se enseña su nombre para poder quitarlo. Sale de las
        # visitas que el usuario ya puede ver, no de `Patient`.
        patient = None
        if filters.patient:
            first = visits_for(user).filter(
                episode__history__patient_id=filters.patient
            ).select_related('episode__history__patient').first()
            patient = first.episode.history.patient if first else None
        clear_patient_query = urlencode({
            key: value for key, value in filters.as_params().items() if key != 'paciente'
        })

        context.update({
            'section': 'visits',
            'filters': filters,
            'filter_patient': patient,
            'clear_patient_query': clear_patient_query,
            'professionals': professionals,
            'query_base': urlencode(filters.as_params()),
            'sort_query': urlencode(filters.toggled().as_params()),
        })
        return context


class VisitDetailView(AccessLogMixin, LoginRequiredMixin, DetailView):
    """Una visita: de quién, cuándo, con qué nota y qué procedimientos.

    Acotada a la clínica del usuario por `visits_for` (otra clínica, 404). Del texto
    de cada nota solo se enseña una línea —la nota entera se lee en su pantalla, con
    su propio `AccessLog`—, igual que la pestaña «Historia». La lectura se registra a
    nombre del paciente.
    """

    template_name = 'clinical/visit_detail.html'
    context_object_name = 'visit'

    def get_queryset(self):
        return visits_for(self.request.user).select_related(
            'episode__history__patient', 'episode__responsible_professional__user',
            'professional__user', 'appointment__service',
        )

    def get_access_patient(self):
        return self.object.episode.history.patient

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        visit = self.object
        patient = visit.episode.history.patient

        notes = list(
            visit.notes.select_related('signed_by__user')
            .annotate(addenda_count=Count('addenda'))
            .order_by('created_at', 'id')
        )
        for note in notes:
            note.preview = preview_for(note)
        procedures = list(visit.procedures.select_related('invoice').order_by('performed_at', 'id'))

        context.update({
            'section': 'visits',
            'patient': patient,
            'episode': visit.episode,
            'notes': notes,
            'has_signed': any(n.status == ClinicalNote.Status.SIGNED for n in notes),
            'procedures': procedures,
            'procedures_total': sum((p.frozen_price for p in procedures), Decimal('0.00')),
            'unbilled_count': sum(1 for p in procedures if p.invoice_id is None),
        })
        return context


class ProcedureDetailView(AccessLogMixin, LoginRequiredMixin, DetailView):
    """Un procedimiento realizado, con lo que quedó congelado el día que se hizo.

    Se enseña el nombre y el importe **congelados**, nunca el catálogo (que puede
    haber cambiado o haberse retirado). Solo lectura: un importe registrado no se
    corrige, se da de baja el procedimiento y se registra otro. Acotado a la clínica
    del usuario por `procedures_for` (otra clínica, o dado de baja, 404). La lectura
    se registra a nombre del paciente.
    """

    template_name = 'clinical/procedure_detail.html'
    context_object_name = 'procedure'

    def get_queryset(self):
        return procedures_for(self.request.user).select_related(
            'visit__episode__history__patient', 'visit__professional__user',
            'visit__appointment', 'created_by__user', 'invoice',
        )

    def get_access_patient(self):
        return self.object.visit.episode.history.patient

    def get_context_data(self, **kwargs):
        from billing.filters import invoices_for
        from billing.models import PatientInvoice

        context = super().get_context_data(**kwargs)
        procedure = self.object
        patient = procedure.visit.episode.history.patient
        # Los demás procedimientos de la misma visita: decidir si se factura este
        # suelto o la visita entera es la pregunta que se hace aquí.
        siblings = list(
            procedures_for(self.request.user)
            .filter(visit=procedure.visit).exclude(pk=procedure.pk)
            .select_related('invoice').order_by('performed_at', 'id')
        )
        invoice = None
        if procedure.invoice_id:
            invoice = invoices_for(self.request.user).with_collection().filter(pk=procedure.invoice_id).first()
        drafts = []
        if procedure.invoice_id is None:
            drafts = list(
                invoices_for(self.request.user)
                .filter(patient=patient, status=PatientInvoice.Status.DRAFT).order_by('-created_at')[:5]
            )
        context.update({
            'section': 'procedures',
            'patient': patient,
            'visit': procedure.visit,
            'siblings': siblings,
            'visit_unbilled': sum(1 for p in siblings if p.invoice_id is None) + (procedure.invoice_id is None),
            'invoice': invoice,
            'drafts': drafts,
        })
        return context
