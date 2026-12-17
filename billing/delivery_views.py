"""Facturar en un clic, la factura en PDF y el enlace para el paciente (parte B).

- `InvoiceFromVisitView` / `InvoiceFromAppointmentView`: crean un borrador con los
  procedimientos aún sin facturar de esa visita (o de las visitas de esa cita) y
  llevan a él. Lo puede hacer cualquiera de la clínica, como crear un borrador.
- `InvoicePdfView`: la factura en PDF, en el panel. Deja `AccessLog` (lleva qué se
  le hizo al paciente).
- `InvoiceShareView`: crea el enlace personal y, si la conversación de WhatsApp está
  abierta, lo manda desde el hilo; si no, lo enseña para copiarlo.
- Las públicas (`/factura/<token>/`) están en `billing/public_views.py`.
"""
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views import View
from django.views.generic.detail import SingleObjectMixin

from audit.mixins import log_access
from audit.models import AccessLog
from billing import pdf, share
from billing.models import InvoiceShareLink, PatientInvoice
from billing.views import InvoiceActionMixin, InvoiceScopedMixin, _author_for, _safe_next


def _pending_from_visits(user, visits):
    from billing.forms import pending_for_patient

    out = []
    for visit in visits:
        patient = visit.episode.history.patient
        out += list(pending_for_patient(user, patient).filter(visit=visit))
    return out


def _draft_with(request, patient, procedures):
    """Crea el borrador con esos procedimientos, uno a uno (auditado), y lleva a él."""
    with transaction.atomic():
        invoice = PatientInvoice.objects.create(
            clinic=request.user.clinic, patient=patient, created_by=_author_for(request.user),
        )
        for procedure in procedures:
            invoice.add_procedure(procedure)
    messages.success(
        request,
        f'Borrador creado con {len(procedures)} procedimiento{"s" if len(procedures) != 1 else ""}. '
        f'Revísalo, añade productos si hace falta y emítelo.',
    )
    return redirect('billing:invoice-detail', pk=invoice.pk)


class _ClinicPost(LoginRequiredMixin, View):
    http_method_names = ['post']

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated and getattr(request.user, 'clinic_id', None) is None:
            raise PermissionDenied('Tu usuario no pertenece a ninguna clínica.')
        return super().dispatch(request, *args, **kwargs)


class InvoiceFromVisitView(_ClinicPost):
    def post(self, request, pk):
        from clinical.models import Visit

        visit = get_object_or_404(
            Visit.objects.select_related('episode__history__patient'),
            pk=pk, episode__history__patient__clinic=request.user.clinic,
        )
        procedures = _pending_from_visits(request.user, [visit])
        if not procedures:
            messages.info(request, 'Esta visita no tiene procedimientos pendientes de facturar.')
            return redirect(_safe_next(request, request.POST.get('next')) or 'billing:invoice-list')
        return _draft_with(request, visit.episode.history.patient, procedures)


class InvoiceFromProcedureView(_ClinicPost):
    """Borrador con un solo procedimiento (desde su página de detalle)."""

    def post(self, request, pk):
        from billing.forms import pending_for_patient
        from clinical.models import PerformedProcedure

        procedure = get_object_or_404(
            PerformedProcedure.objects.select_related('visit__episode__history__patient'),
            pk=pk, visit__episode__history__patient__clinic=request.user.clinic,
        )
        patient = procedure.visit.episode.history.patient
        if not pending_for_patient(request.user, patient).filter(pk=procedure.pk).exists():
            messages.info(request, 'Este procedimiento ya está en una factura.')
            return redirect('clinical:procedure-detail', pk=procedure.pk)
        return _draft_with(request, patient, [procedure])


class InvoiceFromAppointmentView(_ClinicPost):
    def post(self, request, pk):
        from appointments.models import Appointment
        from clinical.models import Visit

        appointment = get_object_or_404(Appointment, pk=pk, clinic=request.user.clinic)
        visits = list(Visit.objects.filter(appointment=appointment).select_related('episode__history__patient'))
        procedures = _pending_from_visits(request.user, visits)
        if not procedures:
            messages.info(
                request,
                'Esta cita no tiene procedimientos pendientes de facturar. Regístralos antes desde la cita.',
            )
            return redirect(_safe_next(request, request.POST.get('next')) or 'billing:invoice-list')
        return _draft_with(request, visits[0].episode.history.patient, procedures)


class InvoicePdfView(InvoiceScopedMixin, LoginRequiredMixin, SingleObjectMixin, View):
    """La factura en PDF. Un borrador sale con la marca «BORRADOR»."""

    model = PatientInvoice

    def get(self, request, *args, **kwargs):
        invoice = self.get_object()
        log_access(
            action=AccessLog.Action.PRINT, obj=invoice, patient=invoice.patient if invoice.patient_id else None,
            request=request, description='Factura en PDF',
        )
        response = HttpResponse(pdf.render_invoice_pdf(invoice), content_type='application/pdf')
        disposition = 'attachment' if request.GET.get('descargar') else 'inline'
        response['Content-Disposition'] = f'{disposition}; filename="{pdf.filename_for(invoice)}"'
        response['Cache-Control'] = 'private, no-store'
        return response


class InvoiceShareView(InvoiceActionMixin):
    """Crea el enlace del paciente y lo manda por WhatsApp si se puede. El token se enseña una vez."""

    def perform(self, request):
        from agent.services import WhatsAppError, patient_chat_access, send_staff_message

        invoice = self.object
        if not invoice.is_issued:
            messages.error(request, 'Solo se envía una factura emitida.')
            return self.back(request)
        link, token = share.issue_link(invoice, created_by=request.user)
        url = share.link_url(request, token)

        session, chat_state = (None, 'no_patient')
        if invoice.patient_id:
            session, chat_state = patient_chat_access(invoice.patient)
        sent, send_error = False, ''
        wants_whatsapp = request.POST.get('send') == 'whatsapp'
        if chat_state == 'open' and wants_whatsapp:
            try:
                send_staff_message(session=session, body=share.whatsapp_text(link, url))
            except WhatsAppError as exc:
                send_error = str(exc)
            else:
                sent = True
                share.mark_sent(link, InvoiceShareLink.Channel.WHATSAPP)
        elif chat_state in ('closed', 'never_wrote') and wants_whatsapp:
            # Sin ventana de 24 h solo vale la plantilla «envío de factura» de la clínica.
            from agent.outreach import send_invoice_template

            try:
                send_invoice_template(invoice=invoice, link=link, url=url)
            except (WhatsAppError, ValueError) as exc:
                send_error = str(exc)
            else:
                sent = True
                share.mark_sent(link, InvoiceShareLink.Channel.WHATSAPP)
        return render(request, 'billing/invoice_share.html', {
            'section': 'billing', 'invoice': invoice, 'link': link, 'link_url': url,
            'message_text': share.whatsapp_text(link, url),
            'sent': sent, 'send_error': send_error, 'chat_state': chat_state,
            'expires_at': timezone.localtime(link.expires_at),
        })


class InvoiceShareRevokeView(InvoiceActionMixin):
    def perform(self, request):
        link = get_object_or_404(InvoiceShareLink, pk=self.kwargs['link_id'], invoice=self.object)
        link.revoke()
        messages.success(request, 'Enlace anulado: ya no descarga la factura.')
        return self.back(request)
