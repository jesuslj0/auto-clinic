"""Filtro `whatsapp_format`: el hilo del panel pinta el texto como lo vería WhatsApp."""
import pytest

from agent.templatetags.agent_extras import whatsapp_format as fmt


@pytest.mark.parametrize('raw, html', [
    ('*hola*', '<strong>hola</strong>'),
    ('_hola_', '<em>hola</em>'),
    ('~hola~', '<s>hola</s>'),
    ('*hola _mundo_*', '<strong>hola <em>mundo</em></strong>'),
    ('Hola *Ana*, ¿qué tal?', 'Hola <strong>Ana</strong>, ¿qué tal?'),
    ('línea 1\n*línea 2*', 'línea 1\n<strong>línea 2</strong>'),
    ('👋 *Clínica* 🦶', '👋 <strong>Clínica</strong> 🦶'),
])
def test_marks_become_tags(raw, html):
    assert fmt(raw) == html


@pytest.mark.parametrize('raw', [
    '2*3*4', 'snake_case_name', '* a *', '**', '5 * 3 = 15', 'a~b', '_solo',
    '*abre\ny cierra*',
])
def test_what_whatsapp_does_not_format_stays_literal(raw):
    assert fmt(raw) == raw


def test_html_is_escaped_before_anything_else():
    out = fmt('<script>alert(1)</script> *<b>x</b>*')
    assert '<script>' not in out and '&lt;script&gt;' in out
    assert '<strong>&lt;b&gt;x&lt;/b&gt;</strong>' in out


def test_code_is_not_formatted_inside():
    assert fmt('`*no*`') == '<span class="rounded bg-black/20 px-1 font-mono text-[13px]">*no*</span>'
    assert '<strong>' not in fmt('```*no* _no_```')


def test_links_are_safe_and_keep_their_underscores():
    out = fmt('Mira https://ejemplo.com/a_b_c?x=1. Gracias')
    assert '<a href="https://ejemplo.com/a_b_c?x=1" target="_blank" rel="noopener noreferrer nofollow"' in out
    assert '<em>' not in out and out.endswith('. Gracias')


def test_only_http_links_and_quotes_cannot_break_the_attribute():
    assert '<a ' not in fmt('javascript:alert(1) ftp://x.com')
    out = fmt('https://x.com/"onmouseover="alert(1)')
    assert 'onmouseover="' not in out.replace('&quot;', '')


def test_empty_and_none():
    assert fmt('') == '' and fmt(None) == ''
