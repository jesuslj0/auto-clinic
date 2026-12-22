"""«Mi cuenta → Personalización»: tema (navegador) y barra superior (por usuario)."""
from datetime import date

import pytest
from django.template.loader import render_to_string
from django.urls import reverse

from core.models import PanelPreference

pytestmark = pytest.mark.django_db

URL = reverse('core:account-personalization')


def payload(**changes):
    return {
        'greeting': 'time_of_day', 'greeting_text': '', 'greeting_with_name': 'on',
        'date_format': 'long', 'profile': 'full', **changes,
    }


def topbar(client):
    html = client.get(URL).content.decode()
    return html[html.index('data-app-topbar'):html.index('data-app-pageheader')]


def test_requires_login(client):
    assert client.get(URL).status_code == 302


def test_theme_and_topbar_are_separate_cards(client, staff_user):
    client.force_login(staff_user)
    html = client.get(URL).content.decode()
    form = html[html.index(f'action="{URL}"'):]
    assert html.count('data-palette-set="') == 2 and 'data-palette-set="' not in form
    assert html.count('data-theme-set="') == 3 and 'data-theme-set="' not in form


def test_the_sidebar_keeps_only_the_dark_mode_switch(client, staff_user):
    client.force_login(staff_user)
    html = client.get(reverse('core:account')).content.decode()
    assert html.count('data-theme-toggle\n') == 2
    assert 'data-palette-' not in html[html.index('<body'):]


def test_looking_does_not_create_a_row(client, staff_user):
    client.force_login(staff_user)
    client.get(URL)
    assert not PanelPreference.objects.exists()


def test_custom_greeting_is_escaped_and_reaches_the_topbar(client, staff_user):
    client.force_login(staff_user)
    data = payload(greeting='custom', greeting_text='<b>Ánimo', date_format='none')
    assert client.post(URL, data).status_code == 302
    bar = topbar(client)
    assert f'&lt;b&gt;Ánimo, {staff_user.first_name}</span>' in bar
    # Guardar dos veces actualiza la misma fila.
    client.post(URL, payload(greeting='hello', greeting_with_name=''))
    assert '>Hola</span>' in topbar(client)
    assert PanelPreference.objects.count() == 1


def test_custom_greeting_needs_text(client, staff_user):
    client.force_login(staff_user)
    response = client.post(URL, payload(greeting='custom', greeting_text='  '))
    assert response.status_code == 200
    assert 'greeting_text' in response.context['form'].errors
    assert not PanelPreference.objects.exists()


def test_without_greeting_or_date_there_is_no_link(client, staff_user):
    client.force_login(staff_user)
    client.post(URL, payload(greeting='none', date_format='none'))
    assert 'title="Ir al Panel"' not in topbar(client)


@pytest.mark.parametrize('profile, name, profession', [
    ('full', True, True), ('photo_name', True, False), ('photo', False, False), ('name', True, False),
])
def test_profile_block(client, staff_user, profile, name, profession):
    client.force_login(staff_user)
    client.post(URL, payload(profile=profile))
    bar = topbar(client)
    block = bar[bar.index('title="Ver mi cuenta"'):]
    assert (f'>{staff_user.get_full_name()}</p>' in block) is name
    assert (f'>{staff_user.professional_profile.get_professional_type_display()}</p>' in block) is profession


def test_profile_can_be_hidden(client, staff_user):
    client.force_login(staff_user)
    client.post(URL, payload(profile='hidden'))
    assert 'title="Ver mi cuenta"' not in topbar(client)


def test_preferences_belong_to_each_user(client, staff_user, admin_user):
    PanelPreference.objects.create(user=admin_user, profile='hidden')
    client.force_login(staff_user)
    assert 'title="Ver mi cuenta"' in topbar(client)


@pytest.mark.parametrize('value, expected', [
    ('long', 'Miércoles, 30 de septiembre'), ('medium', 'Miércoles, 30 sep 2026'),
    ('short', 'Mié, 30 sep'), ('numeric', '30/09/2026'), ('none', ''),
])
def test_date_formats(value, expected):
    line = PanelPreference(date_format=value).date_line(date(2026, 9, 30))
    assert line == expected


def test_theme_script_offers_the_system_mode():
    html = render_to_string('partials/_head_theme.html')
    assert "localStorage.removeItem(KEY)" in html
    assert 'htmx:afterSwap' in html
