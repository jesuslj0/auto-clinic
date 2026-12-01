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
    path('proveedores/', views.SupplierListView.as_view(), name='supplier-list'),
    path('proveedores/nuevo/', views.SupplierFormView.as_view(), name='supplier-create'),
    path('proveedores/<int:pk>/editar/', views.SupplierFormView.as_view(), name='supplier-update'),
    path('proveedores/<int:pk>/eliminar/', views.SupplierDeleteView.as_view(), name='supplier-delete'),
]
