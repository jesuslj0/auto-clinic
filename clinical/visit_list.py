"""Filtrado del listado global de visitas del panel.

Mismo planteamiento que `clinical.procedure_list`: los parámetros del GET se
normalizan UNA vez en un objeto inmutable, y de ahí salen el queryset y las URLs
de orden y paginación (`as_params()`). Mismos convenios: sin `desde`/`hasta` en la
dirección se entiende «el mes en curso»; con ellos vacíos, «cualquier fecha».

Los recuentos y el importe de cada visita se calculan con subconsultas, no con
`Count`/`Sum` sobre los `JOIN`: notas y procedimientos son dos relaciones hijas
distintas, y cruzarlas en una misma consulta multiplicaría el importe.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal

from django.db.models import Count, DecimalField, IntegerField, OuterRef, Q, Subquery, Sum, Value
from django.db.models.functions import Coalesce
from django.utils import timezone

from appointments.filters import _date_or_none, _int_or_none, month_bounds
from billing.filters import scope_to_clinic

DEFAULT_SORT = 'desc'

_ZERO = Decimal('0.00')


def _per_visit(queryset, aggregate, output, default):
    """Subconsulta «agregado de lo que cuelga de la visita» (`default` si no cuelga nada)."""
    return Coalesce(
        Subquery(
            queryset.filter(visit=OuterRef('pk')).order_by().values('visit').annotate(v=aggregate).values('v'),
            output_field=output,
        ),
        Value(default, output_field=output),
    )


def visits_for(user):
    """Visitas que `user` puede ver, con sus recuentos, sin filtrar todavía.

    El borrado lógico se pone a mano en episodio e historia (un JOIN no pasa por el
    manager del otro modelo) y `...patient__clinic__isnull=False` fuerza el JOIN con
    el paciente, por lo mismo que en `procedures_for`: la historia apunta a él con
    `db_constraint=False` y una fila con el paciente ya inexistente no se podría pintar.
    """
    from clinical.models import ClinicalNote, PerformedProcedure, Visit

    queryset = (
        Visit.objects
        .filter(
            episode__deleted_at__isnull=True,
            episode__history__deleted_at__isnull=True,
            episode__history__patient__clinic__isnull=False,
        )
        .annotate(
            procedure_count=_per_visit(PerformedProcedure.objects, Count('pk'), IntegerField(), 0),
            procedure_total=_per_visit(
                PerformedProcedure.objects, Sum('frozen_price'),
                DecimalField(max_digits=12, decimal_places=2), _ZERO,
            ),
            note_count=_per_visit(ClinicalNote.objects, Count('pk'), IntegerField(), 0),
            signed_count=_per_visit(
                ClinicalNote.objects.filter(status=ClinicalNote.Status.SIGNED),
                Count('pk'), IntegerField(), 0,
            ),
        )
    )
    return scope_to_clinic(queryset, user, 'episode__history__patient__clinic')


@dataclass(frozen=True)
class VisitFilters:
    date_from: object = None
    date_to: object = None
    #: `None` es «todos»; un id, el profesional que atendió.
    professional: int | None = None
    #: `None` es «todos»; un id, las visitas de ese paciente.
    patient: int | None = None
    q: str = ''
    sort: str = DEFAULT_SORT

    @classmethod
    def from_query(cls, params, *, today=None) -> 'VisitFilters':
        today = today or timezone.localdate()
        month_start, month_end = month_bounds(today)

        date_from = _date_or_none(params.get('desde')) if 'desde' in params else month_start
        date_to = _date_or_none(params.get('hasta')) if 'hasta' in params else month_end
        if date_from and date_to and date_from > date_to:
            date_from, date_to = date_to, date_from

        sort = (params.get('sort') or '').strip()
        if sort not in ('asc', 'desc'):
            sort = DEFAULT_SORT

        return cls(
            date_from=date_from,
            date_to=date_to,
            professional=_int_or_none(params.get('profesional')),
            patient=_int_or_none(params.get('paciente')),
            q=(params.get('q') or '').strip()[:100],
            sort=sort,
        )

    def apply(self, queryset):
        if self.date_from:
            queryset = queryset.filter(occurred_at__date__gte=self.date_from)
        if self.date_to:
            queryset = queryset.filter(occurred_at__date__lte=self.date_to)
        if self.professional:
            queryset = queryset.filter(professional_id=self.professional)
        if self.patient:
            queryset = queryset.filter(episode__history__patient_id=self.patient)
        # Cada palabra tiene que aparecer en el nombre o apellidos del paciente.
        for word in self.q.split():
            queryset = queryset.filter(
                Q(episode__history__patient__first_name__icontains=word)
                | Q(episode__history__patient__last_name__icontains=word)
            )
        return queryset

    def order(self, queryset):
        if self.sort == 'asc':
            return queryset.order_by('occurred_at', 'id')
        return queryset.order_by('-occurred_at', '-id')

    def as_params(self) -> dict:
        """Los filtros ya normalizados, listos para `urlencode`.

        `desde`/`hasta` van siempre (vacíos si no hay límite): omitirlos
        significaría «el mes en curso», que no es lo que se está viendo.
        """
        params = {
            'desde': self.date_from.isoformat() if self.date_from else '',
            'hasta': self.date_to.isoformat() if self.date_to else '',
        }
        if self.professional:
            params['profesional'] = self.professional
        if self.patient:
            params['paciente'] = self.patient
        if self.q:
            params['q'] = self.q
        if self.sort != DEFAULT_SORT:
            params['sort'] = self.sort
        return params

    def toggled(self) -> 'VisitFilters':
        return replace(self, sort='asc' if self.sort == 'desc' else 'desc')
