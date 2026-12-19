"""¿Cuándo hay alguien para atender una petición de atención humana?

Una petición que llega de noche, en domingo o con el profesional de vacaciones no puede
contar su plazo de escalada desde que entra: nadie la va a ver hasta que abra la clínica.
Aquí se calcula el próximo instante en que alguien atiende, con lo que ya hay en la agenda:
el horario semanal de cada profesional (`ProfessionalSchedule`, hora local de la clínica)
menos sus ausencias (`ProfessionalTimeOff`: vacaciones, festivos, bajas).

Se mira solo a profesionales activos con usuario activo. Una clínica sin horarios
cargados devuelve `None`: sin datos no se inventa un horario y se trata como «en horario».
"""

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from django.utils import timezone

#: Hasta dónde se busca el próximo día con alguien. Más allá se da por «sin datos».
HORIZON_DAYS = 14


def _subtract(windows, blocked):
    """Tramos `windows` sin los intervalos `blocked` (todo son pares de datetimes aware)."""
    result = []
    for start, end in windows:
        pieces = [(start, end)]
        for b_start, b_end in blocked:
            next_pieces = []
            for p_start, p_end in pieces:
                if b_end <= p_start or b_start >= p_end:
                    next_pieces.append((p_start, p_end))
                    continue
                if b_start > p_start:
                    next_pieces.append((p_start, b_start))
                if b_end < p_end:
                    next_pieces.append((b_end, p_end))
            pieces = next_pieces
        result.extend(pieces)
    return result


def _professionals(clinic, professional):
    from appointments.models import Professional

    if professional is not None:
        return [professional]
    return list(
        Professional.objects.filter(clinic=clinic, is_active=True, user__is_active=True)
    )


def next_attention_start(clinic, professional=None, now=None, horizon_days=HORIZON_DAYS):
    """Primer instante, desde `now`, en que `professional` (o, sin él, cualquiera) atiende.

    Devuelve `now` si ya se está en horario, la próxima apertura si no, o `None` si no hay
    horarios cargados o no hay ninguna apertura dentro del horizonte.
    """
    from appointments.models import ProfessionalSchedule, ProfessionalTimeOff

    now = now or timezone.now()
    professionals = _professionals(clinic, professional)
    if not professionals:
        return None
    tz = ZoneInfo(getattr(clinic, 'timezone', None) or 'Europe/Madrid')

    schedules = {}
    for schedule in ProfessionalSchedule.objects.filter(professional__in=professionals, is_active=True):
        schedules.setdefault(schedule.professional_id, {}).setdefault(schedule.day_of_week, []).append(schedule)
    if not schedules:
        return None

    horizon = now + timedelta(days=horizon_days + 1)
    time_off = {}
    for off in ProfessionalTimeOff.objects.filter(
        professional__in=professionals, ends_at__gt=now, starts_at__lt=horizon
    ):
        time_off.setdefault(off.professional_id, []).append((off.starts_at, off.ends_at))

    today: date = now.astimezone(tz).date()
    for offset in range(horizon_days + 1):
        day = today + timedelta(days=offset)
        windows = []
        for pro in professionals:
            for schedule in schedules.get(pro.pk, {}).get(day.weekday(), []):
                window = (
                    datetime.combine(day, schedule.start_time, tzinfo=tz),
                    datetime.combine(day, schedule.end_time, tzinfo=tz),
                )
                windows.extend(_subtract([window], time_off.get(pro.pk, [])))
        for start, end in sorted(windows):
            if end > now:
                return max(start, now)
    return None
