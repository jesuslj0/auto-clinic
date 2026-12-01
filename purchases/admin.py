from django.contrib import admin

from purchases.models import ExtractionRun, PurchaseDocument, Supplier


@admin.register(Supplier)
class SupplierAdmin(admin.ModelAdmin):
    list_display = ('name', 'tax_id', 'clinic', 'deleted_at')
    list_filter = ('clinic',)
    search_fields = ('name', 'tax_id')


@admin.register(PurchaseDocument)
class PurchaseDocumentAdmin(admin.ModelAdmin):
    list_display = ('pk', 'clinic', 'kind', 'status', 'supplier_name', 'document_number', 'issue_date', 'total_amount')
    list_filter = ('status', 'kind', 'clinic')
    search_fields = ('document_number', 'supplier_name', 'supplier_tax_id')
    # Se ve, no se edita aquí: los cambios van por el panel (revalida y deja rastro coherente).
    readonly_fields = [f.name for f in PurchaseDocument._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(ExtractionRun)
class ExtractionRunAdmin(admin.ModelAdmin):
    """Gasto y fiabilidad de la lectura automática por clínica."""

    list_display = ('started_at', 'clinic', 'document', 'model', 'is_fallback', 'status', 'confidence', 'cost_usd')
    list_filter = ('status', 'is_fallback', 'model', 'clinic')
    readonly_fields = [f.name for f in ExtractionRun._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False
