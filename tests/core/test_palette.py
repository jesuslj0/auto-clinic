"""Paleta de la aplicación (lila / azul): variables y ausencia de colores fijos."""
import re

import pytest
from django.template.loader import render_to_string
from django.urls import reverse


def css_block(html, selector):
    """Nombres de las variables que declara la primera regla con ese selector."""
    start = html.index(f'\n    {selector} {{')
    return set(re.findall(r'^\s+(--[\w-]+):', html[start:html.index('\n    }', start)], re.M))


def test_dark_azul_redefines_everything_mode_dependent():
    """Lo que cambia con el modo y fija la azul clara tiene que repetirse en la oscura:
    si no, la clara se cuela en oscuro (empata con `.dark` y va después)."""
    html = render_to_string('partials/_head_theme.html')
    dark = css_block(html, '.dark')
    light_azul = css_block(html, '[data-palette="azul"]')
    dark_azul = css_block(html, '.dark[data-palette="azul"]')
    assert light_azul & dark
    assert (light_azul & dark) <= dark_azul


def test_azul_replaces_the_whole_identity_scale():
    html = render_to_string('partials/_head_theme.html')
    scale = re.compile(r'--(c-(brand|accent|tertiary)-(\d+|end)|(brand|login)-gradient)$')
    identity = {name for name in css_block(html, ':root') if scale.match(name)}
    assert identity
    assert identity <= css_block(html, '[data-palette="azul"]')


@pytest.mark.django_db
def test_login_follows_the_palette(client):
    html = client.get(reverse('core:login')).content.decode()
    assert 'bg-[image:var(--login-gradient)]' in html
