"""Atención humana fuera de horario, recordatorio, mensaje fijo al paciente y avisos no silenciables."""
from datetime import datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from django.utils import timezone

from agent.attention import next_attention_start
from agent.handoff import (
    PATIENT_NOTICES, attention_times, process_pending_handoffs, send_deferred_reminders,
    send_patient_notices,
)
from agent.models import ChatMessage, ConversationSession
from appointments.models import ProfessionalSchedule, ProfessionalTimeOff
from core.models import User
from notifications.models import Notification, NotificationPreference

from .test_handoff import PHONE, _professional

pytestmark = pytest.mark.django_db
MADRID = ZoneInfo('Europe/Madrid')


def local(y, m, d, h=0, mi=0):
    return datetime(y, m, d, h, mi, tzinfo=MADRID)


@pytest.fixture
def pro(clinic_a):
    pro = _professional(clinic_a, 'Lucía', 'Pérez')
    # Lunes a viernes de 8:00 a 14:00.
    for day in range(5):
        ProfessionalSchedule.objects.create(
            professional=pro, day_of_week=day, start_time='08:00', end_time='14:00'
        )
    return pro


# 2026-12-21 es lunes.
class TestNextAttentionStart:
    def test_in_hours_is_now(self, clinic_a, pro):
        now = local(2026, 12, 21, 10)
        assert next_attention_start(clinic_a, None, now) == now

    def test_early_morning_waits_for_opening(self, clinic_a, pro):
        assert next_attention_start(clinic_a, None, local(2026, 12, 21, 6, 30)) == local(2026, 12, 21, 8)

    def test_evening_goes_to_next_workday(self, clinic_a, pro):
        assert next_attention_start(clinic_a, None, local(2026, 12, 21, 22)) == local(2026, 12, 22, 8)

    def test_friday_night_waits_for_monday(self, clinic_a, pro):
        assert next_attention_start(clinic_a, None, local(2026, 12, 25, 22)) == local(2026, 12, 28, 8)

    def test_split_shift_between_tramos(self, clinic_a, pro):
        ProfessionalSchedule.objects.create(professional=pro, day_of_week=0, start_time='16:00', end_time='20:00')
        assert next_attention_start(clinic_a, None, local(2026, 12, 21, 15)) == local(2026, 12, 21, 16)

    def test_time_off_is_skipped(self, clinic_a, pro):
        ProfessionalTimeOff.objects.create(
            professional=pro, starts_at=local(2026, 12, 22), ends_at=local(2026, 12, 24, 23, 59),
            reason='holiday',
        )
        assert next_attention_start(clinic_a, None, local(2026, 12, 21, 22)) == local(2026, 12, 25, 8)

    def test_partial_time_off_starts_after_it(self, clinic_a, pro):
        ProfessionalTimeOff.objects.create(
            professional=pro, starts_at=local(2026, 12, 22, 8), ends_at=local(2026, 12, 22, 10), reason='meeting',
        )
        assert next_attention_start(clinic_a, None, local(2026, 12, 21, 22)) == local(2026, 12, 22, 10)

    def test_named_professional_is_not_anyone(self, clinic_a, pro):
        other = _professional(clinic_a, 'Pedro', 'Gil', email='pedro@alpha.test')
        for day in range(5):
            ProfessionalSchedule.objects.create(professional=other, day_of_week=day, start_time='16:00', end_time='20:00')
        now = local(2026, 12, 21, 15)
        assert next_attention_start(clinic_a, None, now) == local(2026, 12, 21, 16)
        assert next_attention_start(clinic_a, pro, now) == local(2026, 12, 22, 8)

    def test_no_schedules_means_no_data(self, clinic_a):
        _professional(clinic_a, 'Ana', 'Sin', email='sin@alpha.test')
        assert next_attention_start(clinic_a, None, local(2026, 12, 21, 22)) is None

    def test_uses_the_clinic_timezone(self, clinic_a, pro):
        # 07:30 UTC del lunes = 08:30 en Madrid: ya se está en horario.
        now = datetime(2026, 12, 21, 7, 30, tzinfo=ZoneInfo('UTC'))
        assert next_attention_start(clinic_a, None, now) == now


class TestAttentionTimes:
    def test_in_hours_has_no_reminder(self, clinic_a, pro):
        now = local(2026, 12, 21, 10)
        assert attention_times(clinic_a, None, now) == (now, None)

    def test_night_reminds_at_opening(self, clinic_a, pro):
        now = local(2026, 12, 21, 23)
        assert attention_times(clinic_a, None, now) == (local(2026, 12, 22, 8), local(2026, 12, 22, 8))

    def test_named_professional_away_is_reminded_later_but_anyone_covers_sooner(self, clinic_a, pro):
        other = _professional(clinic_a, 'Pedro', 'Gil', email='pedro@alpha.test')
        for day in range(5):
            ProfessionalSchedule.objects.create(professional=other, day_of_week=day, start_time='16:00', end_time='20:00')
        now = local(2026, 12, 21, 15)
        attend_from, remind_at = attention_times(clinic_a, pro, now)
        assert attend_from == local(2026, 12, 21, 16)
        assert remind_at == local(2026, 12, 22, 8)

    def test_no_schedules_is_treated_as_in_hours(self, clinic_a):
        now = local(2026, 12, 21, 23)
        assert attention_times(clinic_a, None, now) == (now, None)


def _pending(clinic, reason='urgent', **extra):
    now = timezone.now()
    fields = dict(
        clinic=clinic, phone=PHONE, agent_paused=True, handoff_reason=reason,
        handoff_requested_at=now, handoff_attend_from=now, last_interaction=now, unread_count=1,
    )
    fields.update(extra)
    return ConversationSession.objects.create(**fields)


class TestDeferredReminder:
    def test_reminder_goes_out_when_due_and_only_once(self, clinic_a, admin_user, django_capture_on_commit_callbacks):
        session = _pending(clinic_a, handoff_remind_at=timezone.now() - timedelta(minutes=1))

        with django_capture_on_commit_callbacks(execute=True):
            assert send_deferred_reminders() == 1
        with django_capture_on_commit_callbacks(execute=True):
            assert send_deferred_reminders() == 0

        note = Notification.objects.get(user=admin_user, kind='handoff_requested')
        assert note.detail.startswith('Recordatorio:')
        session.refresh_from_db()
        assert session.handoff_remind_at is None

    def test_not_yet_due_or_attended_sends_nothing(self, clinic_a, admin_user, django_capture_on_commit_callbacks):
        _pending(clinic_a, handoff_remind_at=timezone.now() + timedelta(hours=5))
        attended = _pending(clinic_a, phone='+34600000001', handoff_remind_at=timezone.now() - timedelta(minutes=1))
        ConversationSession.objects.filter(pk=attended.pk).update(handoff_requested_at=None, handoff_reason='')

        with django_capture_on_commit_callbacks(execute=True):
            assert send_deferred_reminders() == 0

    def test_reminder_goes_only_to_the_named_professional(self, clinic_a, admin_user, django_capture_on_commit_callbacks):
        pro = _professional(clinic_a, 'Lucía', 'Pérez')
        _pending(clinic_a, handoff_professional=pro, handoff_remind_at=timezone.now() - timedelta(minutes=1))

        with django_capture_on_commit_callbacks(execute=True):
            send_deferred_reminders()

        assert Notification.objects.filter(user=pro.user).count() == 1
        assert Notification.objects.filter(user=admin_user).count() == 0


class TestEscalationCountsFromAttendFrom:
    def test_night_request_is_not_escalated_until_after_opening(self, clinic_a, admin_user, django_capture_on_commit_callbacks):
        from agent.handoff import escalate_unanswered_handoffs

        now = timezone.now()
        _pending(clinic_a, handoff_requested_at=now - timedelta(hours=9), handoff_attend_from=now + timedelta(hours=1))
        with django_capture_on_commit_callbacks(execute=True):
            assert escalate_unanswered_handoffs(now) == 0

        with django_capture_on_commit_callbacks(execute=True):
            assert escalate_unanswered_handoffs(now + timedelta(hours=1, minutes=11)) == 1


@pytest.fixture
def sent():
    with patch('agent.services.send_text', return_value='wamid.NOTICE') as send:
        yield send


class TestPatientNotice:
    def _age(self, session, minutes):
        then = timezone.now() - timedelta(minutes=minutes)
        ConversationSession.objects.filter(pk=session.pk).update(handoff_attend_from=then)

    def test_urgent_gets_the_112_message_once_and_stays_pending(self, clinic_a, sent):
        session = _pending(clinic_a, 'urgent')
        self._age(session, 21)

        assert send_patient_notices() == 1
        assert send_patient_notices() == 0

        message = ChatMessage.objects.get(session=session, sender='agent', direction='outbound')
        assert '112' in message.body and message.raw == {'handoff_notice': True}
        sent.assert_called_once()
        session.refresh_from_db()
        assert session.has_pending_handoff and session.agent_paused
        assert session.handoff_patient_notified_at is not None

    def test_nothing_before_the_deadline(self, clinic_a, sent):
        session = _pending(clinic_a, 'urgent')
        self._age(session, 15)
        assert send_patient_notices() == 0
        sent.assert_not_called()

    def test_requested_human_waits_sixty_minutes_and_needs_nobody_reading(self, clinic_a, sent):
        session = _pending(clinic_a, 'requested_human')
        self._age(session, 50)
        assert send_patient_notices() == 0

        self._age(session, 61)
        ConversationSession.objects.filter(pk=session.pk).update(unread_count=0)
        assert send_patient_notices() == 0  # alguien ya lo leyó

        ConversationSession.objects.filter(pk=session.pk).update(unread_count=2)
        assert send_patient_notices() == 1
        assert '112' not in ChatMessage.objects.get(session=session).body

    def test_urgent_is_sent_even_if_somebody_read_it(self, clinic_a, sent):
        session = _pending(clinic_a, 'urgent', unread_count=0)
        self._age(session, 21)
        assert send_patient_notices() == 1

    def test_closed_window_sends_nothing(self, clinic_a, sent):
        session = _pending(clinic_a, 'urgent', last_interaction=timezone.now() - timedelta(hours=30))
        self._age(session, 21)
        assert send_patient_notices() == 0
        sent.assert_not_called()

    def test_attended_thread_gets_nothing(self, clinic_a, sent):
        from agent.services import record_message

        session = _pending(clinic_a, 'urgent')
        self._age(session, 21)
        record_message(clinic=clinic_a, session=session, direction='outbound', sender='staff', body='Ya voy')

        assert send_patient_notices() == 0

    def test_usted_wording(self, clinic_a, sent):
        from agent.models import AgentProfile

        AgentProfile.objects.create(clinic=clinic_a, address_form='usted')
        session = _pending(clinic_a, 'urgent')
        self._age(session, 21)
        send_patient_notices()
        assert 'llame al 112' in ChatMessage.objects.get(session=session).body

    def test_failed_send_leaves_a_failed_message_and_does_not_loop(self, clinic_a):
        from agent.whatsapp import WhatsAppError

        session = _pending(clinic_a, 'urgent')
        self._age(session, 21)
        with patch('agent.services.send_text', side_effect=WhatsAppError('caído')):
            assert send_patient_notices() == 1
            assert send_patient_notices() == 0
        assert ChatMessage.objects.get(session=session).status == 'failed'

    def test_notice_does_not_count_as_the_ai_notice(self, clinic_a, admin_client, sent):
        session = _pending(clinic_a, 'urgent')
        self._age(session, 21)
        send_patient_notices()

        assert admin_client.get(f'/api/agent/sessions/{session.pk}/').json()['ai_notice_given'] is False

    def test_all_wordings_exist_and_have_no_phone_numbers(self):
        for text in PATIENT_NOTICES.values():
            assert not any(ch.isdigit() for ch in text.replace('112', ''))


def test_process_returns_the_three_counts(clinic_a):
    assert process_pending_handoffs() == {'reminded': 0, 'escalated': 0, 'patients_told': 0}


class TestUrgentNeverMuted:
    def _mute(self, user):
        NotificationPreference.objects.create(user=user, kind='handoff_requested', in_app=False, push=False)

    def test_muted_user_still_gets_the_handoff_notice(self, clinic_a, admin_user, staff_user, django_capture_on_commit_callbacks):
        from notifications.inbox import notify

        self._mute(staff_user)
        with django_capture_on_commit_callbacks(execute=True):
            notify(clinic_a, 'handoff_requested', object_id='x')

        assert Notification.objects.filter(user=staff_user, kind='handoff_requested').count() == 1
        assert Notification.objects.filter(user=admin_user, kind='handoff_requested').count() == 1

    def test_other_kinds_can_still_be_muted(self, clinic_a, staff_user, django_capture_on_commit_callbacks):
        from notifications.inbox import notify

        NotificationPreference.objects.create(user=staff_user, kind='chat_new', in_app=False)
        with django_capture_on_commit_callbacks(execute=True):
            notify(clinic_a, 'chat_new', object_id='y')
        assert Notification.objects.filter(user=staff_user, kind='chat_new').count() == 0

    def test_preferences_page_locks_it_and_ignores_attempts_to_change_it(self, client, staff_user):
        client.force_login(staff_user)
        html = client.get('/notificaciones/preferencias/').content.decode()
        assert 'no se puede desactivar' in html

        client.post('/notificaciones/preferencias/', {})  # todo desmarcado
        assert not NotificationPreference.objects.filter(user=staff_user, kind='handoff_requested').exists()

    def test_push_ignores_the_preference(self, clinic_a, staff_user):
        from notifications import push

        self._mute(staff_user)
        note = Notification.objects.create(
            clinic=clinic_a, user=staff_user, kind='handoff_requested', title='t', body='b',
        )
        with patch.object(push, '_webpush') as webpush, patch.object(push.settings, 'VAPID_PRIVATE_KEY', 'k'), \
                patch.object(push.settings, 'VAPID_PUBLIC_KEY', 'k'):
            from notifications.models import PushSubscription

            PushSubscription.objects.create(user=staff_user, endpoint='https://push.example/1', p256dh='a', auth='b')
            push.deliver([note.pk])
        webpush.assert_called_once()


class TestVisiblePending:
    def test_pending_threads_come_first_urgent_before_the_rest(self, clinic_a, admin_client):
        from agent.views import inbox_sessions

        now = timezone.now()
        recent = ConversationSession.objects.create(clinic=clinic_a, phone='+34600000010', last_message_at=now)
        asked = _pending(clinic_a, 'requested_human', phone='+34600000011', last_message_at=now - timedelta(hours=3),
                         handoff_requested_at=now - timedelta(minutes=40))
        urgent = _pending(clinic_a, 'urgent', phone='+34600000012', last_message_at=now - timedelta(hours=5),
                          handoff_requested_at=now - timedelta(minutes=5))

        admin = User.objects.filter(clinic=clinic_a, role=User.Role.ADMIN).first()
        assert list(inbox_sessions(admin)) == [urgent, asked, recent]

    def test_counts_exclude_test_threads_and_attended_ones(self, clinic_a):
        from agent.realtime import clinic_handoff_total

        _pending(clinic_a, 'urgent', phone='+34600000020')
        _pending(clinic_a, 'urgent', phone='+34600000021', is_test=True)
        ConversationSession.objects.create(clinic=clinic_a, phone='+34600000022', agent_paused=True)

        assert clinic_handoff_total(clinic_a.pk) == 1

    def test_sidebar_and_inbox_show_the_counter_and_the_fragment_header_carries_it(self, clinic_a, client, admin_user):
        client.force_login(admin_user)
        _pending(clinic_a, 'urgent', phone='+34600000030')
        _pending(clinic_a, 'requested_human', phone='+34600000031')

        html = client.get('/chats/').content.decode()
        assert 'data-chat-handoff-count>2<' in html
        assert 'esperando a una persona' in html

        response = client.head('/chats/lista/')
        assert response['X-Total-Handoff'] == '2'

    def test_counter_is_hidden_when_nobody_waits(self, clinic_a, client, admin_user):
        client.force_login(admin_user)
        html = client.get('/chats/').content.decode()
        marker = 'data-chat-handoff title'
        assert marker in html
        assert 'hidden' in html[html.index(marker): html.index(marker) + 400]


class TestUrgentLooksUrgent:
    def test_urgent_request_has_the_loud_generic_text_and_a_normal_one_does_not(
        self, clinic_a, admin_user, django_capture_on_commit_callbacks
    ):
        from agent.handoff import request_human_handoff

        urgent = ConversationSession.objects.create(clinic=clinic_a, phone='+34600000040')
        normal = ConversationSession.objects.create(clinic=clinic_a, phone='+34600000041')
        with django_capture_on_commit_callbacks(execute=True):
            request_human_handoff(urgent, 'urgent')
            request_human_handoff(normal, 'requested_human')

        loud = Notification.objects.get(user=admin_user, object_id=str(urgent.pk))
        calm = Notification.objects.get(user=admin_user, object_id=str(normal.pk))
        assert loud.title == '🚨 Aviso urgente' and loud.is_urgent
        assert calm.title == 'Un paciente necesita hablar contigo' and not calm.is_urgent
        # Genérico: nada de nombres, teléfonos ni motivo clínico en lo que viaja por el push.
        assert '+34' not in loud.title + loud.body and 'urgencia' not in (loud.title + loud.body).lower()

    def test_an_urgency_upgrades_an_open_notice_of_the_same_chat(self, clinic_a, admin_user, django_capture_on_commit_callbacks):
        from agent.handoff import request_human_handoff

        session = ConversationSession.objects.create(clinic=clinic_a, phone='+34600000042')
        with django_capture_on_commit_callbacks(execute=True):
            request_human_handoff(session, 'requested_human')
        with django_capture_on_commit_callbacks(execute=True):
            request_human_handoff(session, 'urgent')

        note = Notification.objects.get(user=admin_user, object_id=str(session.pk))
        assert note.is_urgent and note.count == 2

    def test_push_payload_and_priority_header(self, clinic_a, staff_user):
        from notifications import push
        from notifications.models import PushSubscription

        loud = Notification.objects.create(
            clinic=clinic_a, user=staff_user, kind='handoff_requested', title='🚨 Aviso urgente', body='b',
        )
        assert push.build_payload(loud)['urgent'] is True
        PushSubscription.objects.create(user=staff_user, endpoint='https://push.example/2', p256dh='a', auth='b')
        with patch.object(push, '_webpush') as webpush, patch.object(push.settings, 'VAPID_PRIVATE_KEY', 'k'), \
                patch.object(push.settings, 'VAPID_PUBLIC_KEY', 'k'):
            push.deliver([loud.pk])
        assert webpush.call_args.kwargs['headers'] == {'Urgency': 'high'}


class TestBellShowsOnlyUnread:
    def _make(self, clinic, user, n, **extra):
        return [
            Notification.objects.create(clinic=clinic, user=user, kind='chat_message', title=f't{i}', body='b', **extra)
            for i in range(n)
        ]

    def test_read_ones_stay_out_of_the_bell_but_in_the_full_list(self, clinic_a, client, admin_user):
        unread = self._make(clinic_a, admin_user, 2)
        read = self._make(clinic_a, admin_user, 1, read_at=timezone.now())
        client.force_login(admin_user)

        bell = client.get('/notificaciones/recientes/').content.decode()
        full = client.get('/notificaciones/').content.decode()

        for note in unread:
            assert f'/notificaciones/{note.pk}/abrir/' in bell
        assert f'/notificaciones/{read[0].pk}/abrir/' not in bell
        assert f'/notificaciones/{read[0].pk}/abrir/' in full or 't0' in full
        assert 'Ver todas' in bell

    def test_many_unread_are_all_there_and_the_list_scrolls(self, clinic_a, client, admin_user):
        self._make(clinic_a, admin_user, 12)
        client.force_login(admin_user)

        bell = client.get('/notificaciones/recientes/').content.decode()

        assert bell.count('/abrir/') == 12
        assert 'overflow-y-auto' in bell and 'max-h-80' in bell

    def test_empty_message_says_no_unread(self, client, admin_user):
        client.force_login(admin_user)
        assert 'No tienes notificaciones sin leer' in client.get('/notificaciones/recientes/').content.decode()
