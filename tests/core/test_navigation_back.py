"""«Volver» en los formularios de alta: a la página anterior de la app, nunca fuera."""
import pytest
from django.urls import reverse


@pytest.mark.django_db
class TestVolver:
    @pytest.fixture(autouse=True)
    def login(self, client, admin_user):
        client.force_login(admin_user)

    @pytest.mark.parametrize('url_name, fallback', [
        ('appointments:create', 'appointments:calendar'),
        ('patients:create', 'patients:list'),
    ])
    def test_sin_pagina_anterior_va_al_sitio_por_defecto(self, client, url_name, fallback):
        response = client.get(reverse(url_name))
        assert response.context['back_url'] == reverse(fallback)
        assert 'aria-label="Volver"' in response.content.decode()

    @pytest.mark.parametrize('url_name', ['appointments:create', 'patients:create'])
    def test_vuelve_a_la_pagina_de_la_que_se_vino(self, client, url_name):
        origin = reverse('billing:invoice-list') + '?status=issued'
        response = client.get(reverse(url_name), HTTP_REFERER=f'http://testserver{origin}')
        assert response.context['back_url'] == origin

    @pytest.mark.parametrize('url_name', ['appointments:create', 'patients:create'])
    def test_nunca_a_otro_dominio(self, client, url_name):
        response = client.get(reverse(url_name), HTTP_REFERER='https://malo.example/robar')
        assert 'malo.example' not in response.context['back_url']

    def test_tras_un_envio_con_errores_sigue_volviendo_al_origen(self, client):
        """El Referer de un POST es el propio formulario: manda el campo oculto."""
        origin = reverse('patients:list')
        url = reverse('patients:create')
        response = client.post(url, {'volver': origin}, HTTP_REFERER=f'http://testserver{url}')
        assert response.status_code == 200  # formulario vacío: no valida
        assert response.context['back_url'] == origin
