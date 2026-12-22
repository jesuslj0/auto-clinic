"""Preferencias de avisos de un usuario: leerlas y guardarlas («Mi cuenta → Notificaciones»)."""

from notifications.inbox import ADMIN_ONLY, ESSENTIAL
from notifications.models import Notification, NotificationPreference


def preference_rows(user):
    """Una fila por categoría que este usuario puede recibir. Sin preferencia guardada = activada."""
    saved = {p.kind: p for p in NotificationPreference.objects.filter(user=user)}
    is_admin = user.role == 'admin'
    rows = []
    for value, label in Notification.Kind.choices:
        if value in ADMIN_ONLY and not is_admin:
            continue
        pref = saved.get(value)
        # Las esenciales (un paciente pide una persona) no se pueden silenciar.
        locked = value in ESSENTIAL
        rows.append({
            'kind': value,
            'label': label,
            'locked': locked,
            'in_app': True if locked or pref is None else pref.in_app,
            'push': True if locked or pref is None else pref.push,
        })
    return rows


def save_preferences(user, data):
    """Guarda lo marcado en el formulario; las categorías bloqueadas se ignoran."""
    for row in preference_rows(user):
        if row['locked']:
            continue
        NotificationPreference.objects.update_or_create(
            user=user,
            kind=row['kind'],
            defaults={
                'in_app': f"in_app_{row['kind']}" in data,
                'push': f"push_{row['kind']}" in data,
            },
        )
