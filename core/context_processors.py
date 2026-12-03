from django.utils import timezone

from core.dashboard import greeting


def topbar_greeting(request):
    """Saludo y fecha de hoy para la barra superior, en todas las páginas del panel.

    Antes iban bajo el título del Panel; la barra sale en todas las páginas, así que
    se calculan aquí y no en una vista. Misma hora local que el dashboard
    (`timezone.localdate()`, la zona del proyecto). Sin consultas: no hace falta
    que sea perezoso.
    """
    user = getattr(request, 'user', None)
    if user is None or not user.is_authenticated:
        return {}
    now = timezone.now()
    return {'topbar_greeting': greeting(now), 'topbar_today': timezone.localdate(now)}
