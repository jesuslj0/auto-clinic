"""Rutas del panel de facturación.

Cada estado de la pantalla es una URL real —los filtros van en la query string,
no en la sesión ni en un POST—, así que se puede compartir, marcar como favorita
y recargar. htmx pide exactamente estas mismas direcciones y solo cambia la
plantilla que devuelve la vista.
"""
from django.urls import path

from billing import delivery_views, fiscal_views

from billing.views import (
    InvoiceDeleteView,
    InvoiceIssueView,
    InvoicePaymentCreateView,
    InvoicePaymentFormView,
    InvoicePendingProceduresView,
    InvoiceProcedureView,
    InvoiceVoidView,
    PatientInvoiceCreateView,
    PatientInvoiceDetailView,
    PatientInvoiceListView,
)

app_name = 'billing'

urlpatterns = [
    path('', PatientInvoiceListView.as_view(), name='invoice-list'),
    # Alta a mano. Admite `?patient=<id>` para llegar desde la ficha de alguien
    # con el destinatario ya fijado.
    path('nueva/', PatientInvoiceCreateView.as_view(), name='invoice-create'),
    # Fragmento del formulario: lo que se le puede facturar a un paciente. Es
    # una URL propia porque la lista la decide el servidor, no el navegador.
    path(
        'pendientes/',
        InvoicePendingProceduresView.as_view(),
        name='invoice-pending-procedures',
    ),
    path('<int:pk>/', PatientInvoiceDetailView.as_view(), name='invoice-detail'),
    # Todo lo que cambia el documento va por POST: emitir gasta un número de la
    # serie y anular deja una factura sin efecto para siempre.
    path('<int:pk>/emitir/', InvoiceIssueView.as_view(), name='invoice-issue'),
    path('<int:pk>/anular/', InvoiceVoidView.as_view(), name='invoice-void'),
    # Cobrar también: gasta un número de la serie de recibos y no se deshace
    # (la devolución será un documento propio, todavía no implementado).
    path(
        '<int:pk>/cobrar/',
        InvoicePaymentCreateView.as_view(),
        name='invoice-payment',
    ),
    # Fragmento: el modal de cobro de una factura, para pedirlo desde el listado
    # sin dejar veinte formularios escritos en la tabla. Solo pinta; el POST que
    # mueve el dinero sigue siendo el de arriba.
    path(
        '<int:pk>/cobrar/formulario/',
        InvoicePaymentFormView.as_view(),
        name='invoice-payment-form',
    ),
    path(
        '<int:pk>/procedimientos/',
        InvoiceProcedureView.as_view(),
        name='invoice-procedure',
    ),
    path('<int:pk>/eliminar/', InvoiceDeleteView.as_view(), name='invoice-delete'),
    # Base fiscal (ver `billing/fiscal_views.py`).
    path('<int:pk>/emisor/', fiscal_views.InvoiceIssuerView.as_view(), name='invoice-issuer'),
    path('<int:pk>/lineas/', fiscal_views.InvoiceItemAddView.as_view(), name='invoice-item-add'),
    path(
        '<int:pk>/lineas/<int:item_id>/quitar/',
        fiscal_views.InvoiceItemRemoveView.as_view(), name='invoice-item-remove',
    ),
    path('<int:pk>/rectificar/', fiscal_views.InvoiceRectifyView.as_view(), name='invoice-rectify'),
    path(
        '<int:pk>/cobros/<int:payment_id>/devolver/',
        fiscal_views.PaymentRefundView.as_view(), name='payment-refund',
    ),
    # Parte B: PDF, enlace del paciente y facturar desde la visita o la cita.
    path('<int:pk>/pdf/', delivery_views.InvoicePdfView.as_view(), name='invoice-pdf'),
    path('<int:pk>/enviar/', delivery_views.InvoiceShareView.as_view(), name='invoice-share'),
    path(
        '<int:pk>/enlaces/<int:link_id>/anular/',
        delivery_views.InvoiceShareRevokeView.as_view(), name='invoice-share-revoke',
    ),
    path(
        'desde-procedimiento/<int:pk>/',
        delivery_views.InvoiceFromProcedureView.as_view(), name='invoice-from-procedure',
    ),
    path('desde-visita/<int:pk>/', delivery_views.InvoiceFromVisitView.as_view(), name='invoice-from-visit'),
    path('desde-cita/<uuid:pk>/', delivery_views.InvoiceFromAppointmentView.as_view(), name='invoice-from-appointment'),
    path('libro/', fiscal_views.IssuedLedgerView.as_view(), name='ledger'),
    path('libro/csv/', fiscal_views.IssuedLedgerCsvView.as_view(), name='ledger-csv'),
    path('datos-fiscales/', fiscal_views.FiscalSettingsView.as_view(), name='fiscal-settings'),
    path('datos-fiscales/nuevo/', fiscal_views.FiscalIssuerFormView.as_view(), name='fiscal-issuer-create'),
    path('datos-fiscales/<int:pk>/', fiscal_views.FiscalIssuerFormView.as_view(), name='fiscal-issuer-update'),
    path(
        'datos-fiscales/<int:pk>/por-defecto/',
        fiscal_views.FiscalIssuerDefaultView.as_view(), name='fiscal-issuer-default',
    ),
    path('productos/', fiscal_views.ProductListView.as_view(), name='product-list'),
    path('productos/nuevo/', fiscal_views.ProductFormView.as_view(), name='product-create'),
    path('productos/<int:pk>/', fiscal_views.ProductFormView.as_view(), name='product-update'),
    path('productos/<int:pk>/eliminar/', fiscal_views.ProductDeleteView.as_view(), name='product-delete'),
]
