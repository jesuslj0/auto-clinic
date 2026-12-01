"""`/factura/<token>/`: el enlace personal de la factura. Público, sin sesión (`billing/public_views.py`)."""
from django.urls import path

from billing.public_views import InvoicePublicPdfView, InvoicePublicView

app_name = 'invoice_public'

urlpatterns = [
    path('<str:token>/', InvoicePublicView.as_view(), name='view'),
    path('<str:token>/pdf/', InvoicePublicPdfView.as_view(), name='pdf'),
]
