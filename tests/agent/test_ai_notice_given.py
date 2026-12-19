"""`ai_notice_given` en la API de sesiones: ¿el agente ya contestó con texto en este hilo?"""
import pytest

from agent.models import ChatMessage, ConversationSession

pytestmark = pytest.mark.django_db


@pytest.fixture
def session(clinic_a):
    return ConversationSession.objects.create(clinic=clinic_a, phone='+34600111222')


def _msg(session, **kw):
    data = dict(session=session, clinic=session.clinic, direction='outbound', sender='agent', message_type='text', body='hola')
    data.update(kw)
    return ChatMessage.objects.create(**data)


def _given(admin_client, session):
    response = admin_client.get(f'/api/agent/sessions/{session.pk}/')
    assert response.status_code == 200
    return response.json()['ai_notice_given']


def test_false_for_a_thread_without_agent_text(admin_client, session):
    assert _given(admin_client, session) is False


def test_templates_and_staff_messages_do_not_count(admin_client, session):
    _msg(session, message_type='template')
    _msg(session, sender='staff')
    assert _given(admin_client, session) is False


def test_true_once_the_agent_has_answered_with_text(admin_client, session):
    _msg(session)
    assert _given(admin_client, session) is True
