"""Páginas públicas del enlace de factura (`/factura/<token>/`). **Sin sesión.**

Las mismas cabeceras y la misma plantilla base que la ficha del paciente
(`clinical/public_views.py`): nada de terceros, CSP estricta, sin caché, sin
indexar. La página enseña la clínica, el número, la fecha y el importe; el PDF
(los servicios) solo al pulsar descargar, y cada descarga deja `AccessLog`.
"""
from django.http import HttpResponse
from django.shortcuts import render
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.cache import never_cache
from django.views.decorators.clickjacking import xframe_options_deny

from audit.mixins import log_access
from audit.models import AccessLog
from billing import pdf, share
from clinical.public_views import _client_ip, _secure


def _invalid(request, status=404):
    return render(request, 'billing/public/invalid.html', status=status)


def _load(request, token):
    ip = _client_ip()
    if share.throttled(ip):
        response = _invalid(request, status=429)
        response['Retry-After'] = '900'
        return None, response
    link = share.find_link(token)
    if link is None:
        share.register_unknown_token(ip)
    if not share.link_is_openable(link):
        return None, _invalid(request)
    return link, None


@method_decorator([_secure, never_cache, xframe_options_deny], name='dispatch')
class InvoicePublicView(View):
    def get(self, request, token):
        link, error = _load(request, token)
        if error:
            return error
        return render(request, 'billing/public/invoice.html', {'link': link, 'invoice': link.invoice, 'token': token})


@method_decorator([_secure, never_cache, xframe_options_deny], name='dispatch')
class InvoicePublicPdfView(View):
    def get(self, request, token):
        link, error = _load(request, token)
        if error:
            return error
        invoice = link.invoice
        log_access(
            action=AccessLog.Action.PRINT, obj=invoice,
            patient=invoice.patient if invoice.patient_id else None,
            request=request, description='Factura descargada por el paciente (enlace)',
        )
        share.register_download(link)
        response = HttpResponse(pdf.render_invoice_pdf(invoice), content_type='application/pdf')
        response['Content-Disposition'] = f'attachment; filename="{pdf.filename_for(invoice)}"'
        return response
