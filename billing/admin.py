from django.contrib import admin

from billing.models import (
    FiscalIssuer,
    InvoiceRecord,
    InvoiceSeries,
    PatientInvoice,
    Payment,
    Product,
    Refund,
    Subscription,
)


@admin.register(Subscription)
class SubscriptionAdmin(admin.ModelAdmin):
    list_display = ('clinic', 'plan_name', 'status', 'starts_at', 'ends_at', 'auto_renew')
    list_filter = ('status', 'auto_renew')
    search_fields = ('clinic__name', 'plan_name')


@admin.register(PatientInvoice)
class PatientInvoiceAdmin(admin.ModelAdmin):
    """Solo lectura sobre lo emitido.

    El admin no es una puerta trasera al documento: lo congelado se mira, no se
    edita. Emitir y anular pasan por `issue()`/`void()`, que es donde están las
    reglas.
    """

    list_display = ('__str__', 'clinic', 'patient', 'status', 'total', 'issued_at')
    list_filter = ('status', 'clinic')
    search_fields = ('number', 'frozen_patient_name')
    readonly_fields = (
        'number', 'issued_at', 'total', 'lines', 'frozen_patient_name',
        'frozen_created_by_name', 'voided_at',
        'issuer', 'series', 'invoice_type', 'issuer_snapshot', 'recipient_snapshot',
        'base_total', 'vat_total', 'tax_breakdown', 'operation_date', 'rectifies',
        'rectification_reason',
        'created_at', 'updated_at', 'deleted_at',
    )
    raw_id_fields = ('patient', 'created_by')

    def get_queryset(self, request):
        return PatientInvoice.all_objects.select_related(
            'clinic', 'patient', 'created_by__user'
        )

    def save_model(self, request, obj, form, change):
        # Mismo gesto que en el admin clínico: quien da de alta desde aquí es
        # quien la registra, salvo que se haya dicho otra cosa.
        if not change and obj.created_by_id is None:
            obj.created_by = getattr(request.user, 'professional_profile', None)
        super().save_model(request, obj, form, change)


@admin.register(Payment)
class PaymentAdmin(admin.ModelAdmin):
    """Solo lectura: un recibo no se corrige ni se borra.

    El alta sí se permite —es la vía de registrar un cobro mientras no haya
    pantalla— y pasa por el `save()` del modelo, que es donde están las reglas.
    """

    list_display = (
        '__str__', 'clinic', 'frozen_invoice_number', 'amount', 'method',
        'paid_at', 'frozen_created_by_name',
    )
    list_filter = ('method', 'clinic')
    search_fields = ('receipt_number', 'frozen_invoice_number', 'frozen_patient_name')
    readonly_fields = (
        'receipt_number', 'frozen_patient_name', 'frozen_invoice_number',
        'frozen_created_by_name', 'created_at', 'updated_at', 'deleted_at',
    )
    raw_id_fields = ('invoice', 'created_by')

    def get_queryset(self, request):
        return Payment.all_objects.select_related(
            'clinic', 'invoice', 'created_by__user'
        )

    def save_model(self, request, obj, form, change):
        if not change and obj.created_by_id is None:
            obj.created_by = getattr(request.user, 'professional_profile', None)
        super().save_model(request, obj, form, change)

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False



@admin.register(FiscalIssuer)
class FiscalIssuerAdmin(admin.ModelAdmin):
    list_display = ('legal_name', 'tax_id', 'clinic', 'is_default', 'deleted_at')
    list_filter = ('clinic',)
    search_fields = ('legal_name', 'tax_id')


@admin.register(InvoiceSeries)
class InvoiceSeriesAdmin(admin.ModelAdmin):
    list_display = ('prefix', 'kind', 'issuer', 'clinic')
    list_filter = ('kind', 'clinic')


@admin.register(Product)
class ProductAdmin(admin.ModelAdmin):
    list_display = ('name', 'price', 'vat_rate', 'vat_exemption', 'clinic', 'is_active')
    list_filter = ('clinic', 'is_active')


@admin.register(Refund)
class RefundAdmin(admin.ModelAdmin):
    """Solo lectura: una devolución nace congelada (`Payment.refund()`)."""

    list_display = ('refund_number', 'frozen_receipt_number', 'amount', 'method', 'refunded_at', 'clinic')
    readonly_fields = [f.name for f in Refund._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(InvoiceRecord)
class InvoiceRecordAdmin(admin.ModelAdmin):
    """La cadena se mira, no se toca (y un trigger de PostgreSQL lo impide igualmente)."""

    list_display = ('issuer', 'sequence', 'record_type', 'invoice_number', 'total', 'hash')
    list_filter = ('record_type', 'clinic')
    readonly_fields = [f.name for f in InvoiceRecord._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
