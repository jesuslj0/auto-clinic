from celery import shared_task
from django.core.management import call_command


@shared_task
def purge_old_conversations():
    """Aplica la retención de conversaciones de cada clínica (`agent.retention`).

    Envuelve el comando `purge_conversations`, como `expire_appointment_holds`.
    Idempotente: sin hilos fuera de plazo no hace nada.
    """
    call_command('purge_conversations')


@shared_task
def escalate_unanswered_handoffs():
    """Avisa a todo el personal de las peticiones de atención humana sin atender a tiempo.

    Idempotente: cada petición se escala una sola vez (`handoff_escalated_at`).
    """
    from agent.handoff import escalate_unanswered_handoffs as run

    return run()
