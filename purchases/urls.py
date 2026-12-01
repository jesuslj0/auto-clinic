from django.urls import path

from purchases import views

app_name = 'purchases'

urlpatterns = [
    path('', views.DocumentListView.as_view(), name='document-list'),
    path('subir/', views.DocumentUploadView.as_view(), name='document-upload'),
    path('<int:pk>/', views.DocumentDetailView.as_view(), name='document-detail'),
    path('<int:pk>/archivo/', views.DocumentFileView.as_view(), name='document-file'),
    path('<int:pk>/releer/', views.DocumentReprocessView.as_view(), name='document-reprocess'),
    path('<int:pk>/reabrir/', views.DocumentReopenView.as_view(), name='document-reopen'),
    path('<int:pk>/eliminar/', views.DocumentDeleteView.as_view(), name='document-delete'),
    path('pedidos/', views.OrderListView.as_view(), name='order-list'),
    path('pedidos/nuevo/', views.OrderFormView.as_view(), name='order-create'),
    path('pedidos/<int:pk>/', views.OrderDetailView.as_view(), name='order-detail'),
    path('pedidos/<int:pk>/editar/', views.OrderFormView.as_view(), name='order-update'),
    path('pedidos/<int:pk>/imprimir/', views.OrderPrintView.as_view(), name='order-print'),
    # enviado/ recibido/ reabrir/ cancelar/ eliminar/ (todas por POST)
    path(
        'pedidos/<int:pk>/<slug:action>/', views.OrderActionView.as_view(), name='order-action',
    ),
    path('libro/', views.LedgerView.as_view(), name='ledger'),
    path('libro/csv/', views.LedgerCsvView.as_view(), name='ledger-csv'),
    path('proveedores/', views.SupplierListView.as_view(), name='supplier-list'),
    path('proveedores/nuevo/', views.SupplierFormView.as_view(), name='supplier-create'),
    path('proveedores/<int:pk>/editar/', views.SupplierFormView.as_view(), name='supplier-update'),
    path('proveedores/<int:pk>/eliminar/', views.SupplierDeleteView.as_view(), name='supplier-delete'),
]
