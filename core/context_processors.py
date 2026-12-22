from django.utils import timezone
from django.utils.functional import SimpleLazyObject

from core.dashboard import greeting
from core.models import PanelPreference


def _topbar(user):
    now = timezone.now()
    preference = PanelPreference.for_user(user)
    return {
        'greeting': preference.greeting_line(greeting(now)),
        'date': preference.date_line(timezone.localdate(now)),
        'profile': preference.profile,
    }


def topbar(request):
    """Saludo, fecha y perfil de la barra superior, según las preferencias del usuario.

    La barra sale en todas las páginas del panel, así que se calcula aquí y no en una
    vista. Perezoso: los fragmentos de htmx no pintan la barra y no pagan la consulta.
    Misma hora local que el dashboard (`timezone.localdate()`, la zona del proyecto).
    """
    user = getattr(request, 'user', None)
    if user is None or not user.is_authenticated:
        return {}
    return {'topbar': SimpleLazyObject(lambda: _topbar(user))}
