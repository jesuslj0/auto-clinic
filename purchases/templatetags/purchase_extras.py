from django import template

register = template.Library()

_STATUS_BADGES = {
    'uploaded': 'bg-info-soft text-info ring-1 ring-info-line',
    'processing': 'bg-info-soft text-info ring-1 ring-info-line',
    'review': 'bg-warning-soft text-warning ring-1 ring-warning-line',
    'failed': 'bg-danger-soft text-danger ring-1 ring-danger-line',
    'confirmed': 'bg-success-soft text-success ring-1 ring-success-line',
}

_PAYMENT = {
    'paid': ('Pagado', 'bg-success-soft text-success ring-1 ring-success-line'),
    'due': ('Pendiente de pago', 'bg-muted-strong text-content-muted'),
    'overdue': ('Vencido', 'bg-danger-soft text-danger ring-1 ring-danger-line'),
}

_SEVERITY = {
    'error': 'bg-danger-soft text-danger ring-1 ring-danger-line',
    'warning': 'bg-warning-soft text-warning ring-1 ring-warning-line',
    'info': 'bg-info-soft text-info ring-1 ring-info-line',
}


@register.filter
def purchase_status_badge(status):
    return _STATUS_BADGES.get(status, 'bg-muted-strong text-content-muted')


@register.filter
def payment_badge(state):
    return _PAYMENT.get(state, ('', ''))[1]


@register.filter
def payment_label(state):
    return _PAYMENT.get(state, ('', ''))[0]


@register.filter
def severity_badge(severity):
    return _SEVERITY.get(severity, _SEVERITY['info'])


@register.filter
def confidence_level(value):
    """`low` | `mid` | `high` para colorear lo que el OCR leyó con dudas."""
    try:
        value = float(value)
    except (TypeError, ValueError):
        return ''
    if value < 0.6:
        return 'low'
    if value < 0.85:
        return 'mid'
    return 'high'


@register.filter
def get_item(mapping, key):
    try:
        return mapping.get(key)
    except AttributeError:
        return None


@register.filter
def percent(value):
    try:
        return f'{round(float(value) * 100)} %'
    except (TypeError, ValueError):
        return '—'
