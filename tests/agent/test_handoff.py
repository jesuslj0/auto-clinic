"""Petición de atención humana: el paciente pide una persona, o parece una urgencia."""
from datetime import timedelta

import pytest
from django.utils import timezone

from agent.handoff import escalate_unanswered_handoffs, resolve_professional
from agent.models import ChatMessage, ConversationSession
from agent.services import record_message
from core.models import User
from notifications.models import Notification

PHONE = '+34600111222'
URL = '/api/agent/sessions/handoff/'
Kind = Notification.Kind


def _run(callbacks, fn):
    with callbacks(execute=True):
        return fn()


@pytest.fixture
def agent(api_client, clinic_a):
    api_client.credentials(HTTP_AUTHORIZATION=f'Api-Key {clinic_a.agent_api_key}')
    return api_client


@pytest.fixture
def session(clinic_a):
    return ConversationSession.objects.create(clinic=clinic_a, phone=PHONE)


def _professional(clinic, first, last, title='dra', email=None):
    user = User.objects.create_user(
        email=email or f'{first.lower()}.{last.lower()}@alpha.test'.replace('é', 'e'),
        password='x', clinic=clinic, role=User.Role.STAFF, first_name=first, last_name=last,
    )
    # Un usuario con clínica ya trae su perfil profesional (señal): solo se le pone tratamiento.
    professional = user.professional_profile
    professional.title = title
    professional.save(update_fields=['title'])
    return professional


@pytest.fixture
def perez(clinic_a):
    return _professional(clinic_a, 'Lucía', 'Pérez')


def _post(agent, callbacks, **body):
    with callbacks(execute=True):
        return agent.post(URL, {'phone': PHONE, **body}, format='json')


class TestEndpoint:
    def test_pauses_thread_and_records_reason(self, agent, session, django_capture_on_commit_callbacks):
        response = _post(agent, django_capture_on_commit_callbacks, reason='requested_human')

        assert response.status_code == 200
        assert response.json()['already_pending'] is False
        session.refresh_from_db()
        assert session.agent_paused is True
        assert session.agent_should_reply is False
        assert session.handoff_reason == 'requested_human'
        assert session.handoff_requested_at is not None

    def test_without_a_name_everybody_is_notified_with_generic_push_text(
        self, agent, session, admin_user, staff_user, django_capture_on_commit_callbacks
    ):
        _post(agent, django_capture_on_commit_callbacks, reason='requested_human')

        notes = Notification.objects.filter(kind=Kind.HANDOFF_REQUESTED)
        assert set(notes.values_list('user_id', flat=True)) == {admin_user.pk, staff_user.pk}
        note = notes.first()
        assert note.title == 'Un paciente necesita hablar contigo'
        assert '600 11 12 22' in note.detail and 'necesita hablar contigo' in note.detail
        # El push no lleva nombre ni teléfono ni motivo.
        assert PHONE not in note.title + note.body
        assert note.url.endswith(f'/chats/{session.pk}/')

    def test_named_professional_is_the_only_one_notified(
        self, agent, session, perez, admin_user, staff_user, django_capture_on_commit_callbacks
    ):
        response = _post(
            agent, django_capture_on_commit_callbacks,
            reason='requested_human', professional_name='la doctora Perez',
        )

        assert response.json()['professional_name'] == 'Dra. Lucía Pérez'
        notes = Notification.objects.filter(kind=Kind.HANDOFF_REQUESTED)
        assert [n.user_id for n in notes] == [perez.user_id]
        assert 'pide hablar con Dra. Lucía Pérez' in notes[0].detail
        session.refresh_from_db()
        assert session.handoff_professional == perez

    def test_unknown_or_ambiguous_name_falls_back_to_everybody(
        self, agent, session, perez, clinic_a, admin_user, django_capture_on_commit_callbacks
    ):
        _professional(clinic_a, 'Ana', 'Pérez')
        _post(agent, django_capture_on_commit_callbacks, reason='requested_human', professional_name='Pérez')

        assert Notification.objects.filter(kind=Kind.HANDOFF_REQUESTED, user=admin_user).exists()
        assert Notification.objects.filter(kind=Kind.HANDOFF_REQUESTED).count() >= 3
        session.refresh_from_db()
        assert session.handoff_professional is None

    def test_urgent_detail_says_so(self, agent, session, admin_user, django_capture_on_commit_callbacks):
        _post(agent, django_capture_on_commit_callbacks, reason='urgent')

        assert Notification.objects.filter(kind=Kind.HANDOFF_REQUESTED, detail__startswith='Posible urgencia').exists()

    def test_second_request_does_not_notify_again(
        self, agent, session, admin_user, django_capture_on_commit_callbacks
    ):
        _post(agent, django_capture_on_commit_callbacks, reason='requested_human')
        response = _post(agent, django_capture_on_commit_callbacks, reason='requested_human')

        assert response.json()['already_pending'] is True
        assert Notification.objects.filter(kind=Kind.HANDOFF_REQUESTED, user=admin_user).get().count == 1

    def test_it_can_be_upgraded_to_urgent(self, agent, session, django_capture_on_commit_callbacks):
        _post(agent, django_capture_on_commit_callbacks, reason='requested_human')
        response = _post(agent, django_capture_on_commit_callbacks, reason='urgent')

        assert response.json()['already_pending'] is False
        session.refresh_from_db()
        assert session.handoff_reason == 'urgent'

    def test_creates_the_thread_when_it_does_not_exist(self, agent, clinic_a, django_capture_on_commit_callbacks):
        response = _post(agent, django_capture_on_commit_callbacks, reason='urgent')

        assert response.status_code == 200
        assert ConversationSession.objects.get(clinic=clinic_a, phone=PHONE).agent_paused is True

    def test_validates_input(self, agent, session):
        assert agent.post(URL, {'phone': PHONE, 'reason': 'x'}, format='json').status_code == 400
        assert agent.post(URL, {'reason': 'urgent'}, format='json').status_code == 400

    def test_test_thread_notifies_nobody(self, agent, clinic_a, admin_user, django_capture_on_commit_callbacks):
        ConversationSession.objects.create(clinic=clinic_a, phone=PHONE, is_test=True)
        _post(agent, django_capture_on_commit_callbacks, reason='urgent')

        assert not Notification.objects.filter(kind=Kind.HANDOFF_REQUESTED).exists()

    def test_staff_session_and_anonymous_are_refused(self, api_client, session, staff_user):
        assert api_client.post(URL, {'phone': PHONE, 'reason': 'urgent'}, format='json').status_code in (401, 403)
        api_client.force_authenticate(user=staff_user)
        assert api_client.post(URL, {'phone': PHONE, 'reason': 'urgent'}, format='json').status_code == 403

    def test_other_clinics_thread_is_untouched(
        self, agent, clinic_b, django_capture_on_commit_callbacks
    ):
        other = ConversationSession.objects.create(clinic=clinic_b, phone=PHONE)
        _post(agent, django_capture_on_commit_callbacks, reason='urgent')

        other.refresh_from_db()
        assert other.agent_paused is False and other.handoff_reason == ''

    def test_api_cannot_write_the_handoff_fields(self, admin_client, session):
        response = admin_client.patch(
            f'/api/agent/sessions/{session.pk}/', {'handoff_reason': 'urgent'}, format='json'
        )

        session.refresh_from_db()
        assert session.handoff_reason == ''
        assert response.status_code in (200, 400)


class TestResolveProfessional:
    def test_ignores_titles_and_accents(self, clinic_a, perez):
        assert resolve_professional(clinic_a, 'con el Dr. lucia perez') == perez
        assert resolve_professional(clinic_a, 'la doctora Pérez') == perez

    def test_inactive_professional_is_not_resolved(self, clinic_a, perez):
        perez.user.is_active = False
        perez.user.save()
        assert resolve_professional(clinic_a, 'Pérez') is None

    def test_other_clinics_professionals_are_not_resolved(self, clinic_a, clinic_b):
        _professional(clinic_b, 'Lucía', 'Pérez', email='l@beta.test')
        assert resolve_professional(clinic_a, 'Pérez') is None

    def test_empty_or_noise_only_is_none(self, clinic_a, perez):
        assert resolve_professional(clinic_a, '') is None
        assert resolve_professional(clinic_a, 'la doctora') is None


class TestAttended:
    @pytest.fixture
    def pending(self, agent, session, django_capture_on_commit_callbacks):
        _post(agent, django_capture_on_commit_callbacks, reason='urgent')
        session.refresh_from_db()
        return session

    def test_staff_reply_clears_it_and_reads_the_notifications(self, pending, admin_user):
        record_message(
            clinic=pending.clinic, session=pending, direction=ChatMessage.Direction.OUTBOUND,
            sender=ChatMessage.Sender.STAFF, body='Hola, ¿qué ocurre?',
        )

        pending.refresh_from_db()
        assert pending.handoff_reason == '' and pending.handoff_requested_at is None
        assert Notification.objects.filter(kind=Kind.HANDOFF_REQUESTED, read_at__isnull=True).count() == 0

    def test_agent_message_does_not_clear_it(self, pending):
        record_message(
            clinic=pending.clinic, session=pending, direction=ChatMessage.Direction.OUTBOUND,
            sender=ChatMessage.Sender.AGENT, body='He avisado al equipo.',
        )

        pending.refresh_from_db()
        assert pending.handoff_reason == 'urgent'

    def test_returning_the_thread_to_the_agent_clears_it(self, pending, admin_client, admin_user):
        from django.test import Client

        client = Client()
        client.force_login(admin_user)
        response = client.post(f'/chats/{pending.pk}/modo/')

        assert response.status_code == 302
        pending.refresh_from_db()
        assert pending.agent_paused is False and pending.handoff_reason == ''

    def test_patch_unpausing_clears_it(self, pending, admin_client):
        admin_client.patch(f'/api/agent/sessions/{pending.pk}/', {'agent_paused': False}, format='json')

        pending.refresh_from_db()
        assert pending.handoff_reason == ''

    def test_opening_the_thread_is_not_attending_it(self, pending, admin_user):
        from django.test import Client

        client = Client()
        client.force_login(admin_user)
        client.get(f'/chats/{pending.pk}/')

        pending.refresh_from_db()
        assert pending.handoff_reason == 'urgent'


class TestEscalation:
    def _make(self, agent, callbacks, reason, **body):
        _post(agent, callbacks, reason=reason, **body)

    def _age(self, session, minutes):
        then = timezone.now() - timedelta(minutes=minutes)
        ConversationSession.objects.filter(pk=session.pk).update(
            handoff_requested_at=then, handoff_attend_from=then
        )

    def test_urgent_escalates_after_ten_minutes_to_everybody(
        self, agent, session, perez, admin_user, staff_user, django_capture_on_commit_callbacks
    ):
        self._make(agent, django_capture_on_commit_callbacks, 'urgent', professional_name='Pérez')
        assert Notification.objects.filter(kind=Kind.HANDOFF_REQUESTED, user=admin_user).count() == 0

        self._age(session, 11)
        escalated = _run(django_capture_on_commit_callbacks, escalate_unanswered_handoffs)

        assert escalated == 1
        for user in (admin_user, staff_user):
            note = Notification.objects.get(kind=Kind.HANDOFF_REQUESTED, user=user)
            assert 'Posible urgencia sin atender desde hace 11 min' in note.detail
        session.refresh_from_db()
        assert session.handoff_escalated_at is not None

    def test_requested_human_waits_thirty_minutes(
        self, agent, session, admin_user, django_capture_on_commit_callbacks
    ):
        self._make(agent, django_capture_on_commit_callbacks, 'requested_human')

        self._age(session, 29)
        assert _run(django_capture_on_commit_callbacks, escalate_unanswered_handoffs) == 0
        self._age(session, 31)
        assert _run(django_capture_on_commit_callbacks, escalate_unanswered_handoffs) == 1

    def test_escalates_only_once(self, agent, session, django_capture_on_commit_callbacks):
        self._make(agent, django_capture_on_commit_callbacks, 'urgent')
        self._age(session, 60)

        assert _run(django_capture_on_commit_callbacks, escalate_unanswered_handoffs) == 1
        assert _run(django_capture_on_commit_callbacks, escalate_unanswered_handoffs) == 0

    def test_attended_thread_is_not_escalated(self, agent, session, django_capture_on_commit_callbacks):
        self._make(agent, django_capture_on_commit_callbacks, 'urgent')
        session.refresh_from_db()
        record_message(
            clinic=session.clinic, session=session, direction=ChatMessage.Direction.OUTBOUND,
            sender=ChatMessage.Sender.STAFF, body='Voy.',
        )
        self._age(session, 60)

        assert _run(django_capture_on_commit_callbacks, escalate_unanswered_handoffs) == 0

    def test_celery_task_runs_it(self, agent, session, django_capture_on_commit_callbacks):
        from agent.tasks import escalate_unanswered_handoffs as task

        self._make(agent, django_capture_on_commit_callbacks, 'urgent')
        self._age(session, 60)

        assert _run(django_capture_on_commit_callbacks, task)['escalated'] == 1


class TestPanel:
    def test_thread_and_list_show_the_reason(self, session, admin_user):
        from django.test import Client

        ConversationSession.objects.filter(pk=session.pk).update(
            agent_paused=True, handoff_reason='urgent', handoff_requested_at=timezone.now()
        )
        record_message(
            clinic=session.clinic, session=session, direction=ChatMessage.Direction.INBOUND,
            sender=ChatMessage.Sender.PATIENT, body='Me duele mucho',
        )
        client = Client()
        client.force_login(admin_user)

        html = client.get(f'/chats/{session.pk}/').content.decode()

        assert 'Posible urgencia' in html
        assert 'Urgencia' in html  # etiqueta de la lista
