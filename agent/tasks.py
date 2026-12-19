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
    """Lo periódico de las peticiones de atención humana pendientes (`agent.handoff`).

    Recordatorios a primera hora de las que entraron fuera de horario, aviso a todo el personal
    de las que siguen sin atender y mensaje fijo al paciente. Idempotente: cada paso deja su marca.
    """
    from agent.handoff import process_pending_handoffs

    return process_pending_handoffs()
