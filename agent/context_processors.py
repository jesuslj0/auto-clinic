from django.utils.functional import SimpleLazyObject


def chat_unread(request):
    """Total de chats sin leer para el contador del menú lateral.

    Perezoso: solo cuesta una consulta si la plantilla lo pinta, y no en las
    respuestas (fragmentos, API) que no llevan menú.
    """
    user = getattr(request, 'user', None)
    if user is None or not user.is_authenticated or not user.clinic_id:
        return {}

    from agent.realtime import clinic_chat_counts

    # Una sola consulta para los dos contadores, y solo si la plantilla pinta alguno.
    cache = []

    def counts():
        if not cache:
            cache.append(clinic_chat_counts(user.clinic_id))
        return cache[0]

    return {
        'chat_unread_total': SimpleLazyObject(lambda: counts()[0]),
        # Peticiones de atención humana sin atender: se enseñan junto a «Chats».
        'chat_handoff_total': SimpleLazyObject(lambda: counts()[1]),
    }
