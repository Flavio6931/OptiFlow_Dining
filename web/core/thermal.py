"""Informe térmico por franja horaria: zonas más transitadas y rutas recomendadas para meseros.

Cada vídeo analizado (ThermalAnalysis) aporta el porcentaje del tránsito que pasa por las zonas
A/B/C. Por franja se promedian esos porcentajes (ponderados por duración), se clasifica cada zona
como normal/moderada/crítica y se pide al microservicio de rutas el camino de la cocina a cada
mesa con y sin evitar las zonas críticas, para que el mesero sepa por dónde le conviene ir. El
último vídeo de la franja se analiza además como un partido: sectores, cuellos de botella y
momentos de más presión (ver bottlenecks.py).
"""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional

from django.utils import timezone

from . import bottlenecks
from .layout import get_layout
from .models import ThermalAnalysis, readable_table_name
from .services import ServiceUnavailable, calculate_route

ZONES = ('A', 'B', 'C')
ROUTE_WORKERS = 8  # consultas simultáneas al microservicio de rutas para el informe


@dataclass(frozen=True)
class Slot:
    key: str
    label: str
    hours: str
    start: int  # hora local de inicio (incluida)
    end: int  # hora local de fin (excluida)
    phrase: str  # cómo se nombra en una frase: "en el almuerzo", "por la tarde"


# Franjas seguidas dentro del horario de servicio (06:00 – 22:00): 5, 4, 3 y 4 horas. Fuera de
# ese horario el restaurante está cerrado y un vídeo no pertenece a ninguna franja.
SLOTS = (
    Slot('desayuno', 'Desayuno', '06:00 – 11:00', 6, 11, 'en el desayuno'),
    Slot('almuerzo', 'Almuerzo', '11:00 – 15:00', 11, 15, 'en el almuerzo'),
    Slot('tarde', 'Tarde', '15:00 – 18:00', 15, 18, 'por la tarde'),
    Slot('cena', 'Cena', '18:00 – 22:00', 18, 22, 'en la cena'),
)
SLOTS_BY_KEY = {s.key: s for s in SLOTS}
SERVICE_HOURS = f'{SLOTS[0].start:02d}:00 – {SLOTS[-1].end:02d}:00'

# Con 3 zonas, el reparto equilibrado es ~33 % cada una. Una zona que concentra mucho más que eso
# es un cuello de botella para los meseros.
CRITICAL_SHARE = 45.0
MODERATE_SHARE = 38.0
# Si casi no hay movimiento en el vídeo, ningún reparto es preocupante.
MIN_ACTIVITY_PCT = 3.0


def slot_for(moment: datetime) -> Optional[str]:
    """Franja horaria (clave de SLOTS) de una fecha/hora en la zona horaria del restaurante, o
    None si a esa hora el restaurante está cerrado."""
    hour = timezone.localtime(moment).hour if timezone.is_aware(moment) else moment.hour
    for slot in SLOTS:
        if slot.start <= hour < slot.end:
            return slot.key
    return None


def zone_levels(transit: Dict[str, float], activity_pct: float) -> Dict[str, str]:
    """Nivel de cada zona ('normal', 'moderada', 'critica') según su parte del tránsito."""
    if activity_pct < MIN_ACTIVITY_PCT:
        return {z: 'normal' for z in ZONES}
    levels = {}
    for z in ZONES:
        share = float(transit.get(z, 0))
        levels[z] = 'critica' if share >= CRITICAL_SHARE else 'moderada' if share >= MODERATE_SHARE else 'normal'
    return levels


def _weighted(analyses: List[ThermalAnalysis], field: str) -> Dict[str, float]:
    total = sum(a.duration_s for a in analyses) or 1
    return {
        z: round(sum(float(getattr(a, field).get(z, 0)) * a.duration_s for a in analyses) / total, 1)
        for z in ZONES
    }


def summarize(analyses: Iterable[ThermalAnalysis]) -> Optional[Dict[str, Any]]:
    """Promedio de los análisis de una franja (ponderado por la duración de cada vídeo)."""
    analyses = list(analyses)
    if not analyses:
        return None
    seconds = sum(a.duration_s for a in analyses) or 1
    transit = _weighted(analyses, 'zone_transit')
    activity = round(sum(a.activity_pct * a.duration_s for a in analyses) / seconds, 1)
    levels = zone_levels(transit, activity)
    hottest = max(transit, key=transit.get)
    return {
        'count': len(analyses),
        'minutes': round(seconds / 60, 1),
        'transit': transit,
        'occupancy': _weighted(analyses, 'zone_occupancy'),
        'activity_pct': activity,
        'people_avg': round(sum(a.people_avg * a.duration_s for a in analyses) / seconds, 1),
        'people_peak': max(a.people_peak for a in analyses),
        'levels': levels,
        'hottest_zone': hottest,
        'hottest_level': levels[hottest],
        'zones': [
            {'code': z, 'transit': transit[z], 'level': levels[z]}
            for z in sorted(ZONES, key=lambda z: -transit[z])
        ],
        'latest': analyses[0],  # el queryset viene ordenado del más reciente al más antiguo
    }


def _zone_of_node(node: str, layout: Dict[str, Any]) -> str:
    col = int(str(node).split(',')[0])
    for zone in layout.get('zones', []):
        if col in [int(c) for c in zone.get('columns', [])]:
            return str(zone.get('id', '')).upper()
    return ''


def _zones_crossed(path: List[str], layout: Dict[str, Any]) -> List[str]:
    zones: List[str] = []
    for node in path:
        z = _zone_of_node(node, layout)
        if z and (not zones or zones[-1] != z):
            zones.append(z)
    return zones


def _corridor(path: List[str], layout: Dict[str, Any]) -> str:
    """Pasillo por el que la ruta hace su recorrido horizontal: central, superior o inferior."""
    aisle_y = min(2, int(layout.get('rows', 5)) - 1)  # misma fila de pasillo que el servicio de rutas
    rows_used: Dict[int, int] = {}
    for a, b in zip(path, path[1:]):
        (ax, ay), (bx, by) = (map(int, str(n).split(',')) for n in (a, b))
        if ay == by and ax != bx:
            rows_used[ay] = rows_used.get(ay, 0) + 1
    if not rows_used:
        return 'directa'
    y = max(rows_used, key=rows_used.get)
    return 'pasillo central' if y == aisle_y else 'pasillo superior' if y < aisle_y else 'pasillo inferior'


def route_recommendations(levels: Dict[str, str]) -> Dict[str, Any]:
    """Ruta de la cocina a cada mesa con los niveles de la franja: la habitual y la recomendada."""
    layout = get_layout()
    origins = {o['id'] for o in layout.get('origins', [])}
    origin = 'cocina' if 'cocina' in origins else next(iter(sorted(origins)), '')
    critical = [z for z, level in levels.items() if level == 'critica']
    tables = layout.get('tables', [])
    payloads = [
        {
            'origin': origin, 'destination': table['id'], 'task_type': 'entrega',
            'zone_levels': levels, 'avoid_congestion': avoid, 'layout': layout,
        }
        for table in tables
        for avoid in ((False, True) if critical else (False,))
    ]
    # Las consultas son independientes: en paralelo, el informe tarda lo que la más lenta.
    try:
        with ThreadPoolExecutor(max_workers=ROUTE_WORKERS) as pool:
            answers = list(pool.map(calculate_route, payloads))
    except ServiceUnavailable:
        return {'available': False, 'origin': origin, 'rows': []}

    per_table = 2 if critical else 1
    rows: List[Dict[str, Any]] = []
    for i, table in enumerate(tables):
        (code_usual, usual), (code_best, best) = answers[i * per_table], answers[i * per_table + per_table - 1]
        if code_usual != 200 or code_best != 200:
            continue
        changed = best['path'] != usual['path']
        # El servicio de rutas marca en congested_nodes los nodos del pasillo de las zonas críticas
        # que cruza la ruta habitual; la recomendada los evita siempre que haya otro camino.
        avoided = [n for n in usual.get('congested_nodes', []) if n not in best['path']]
        rows.append({
            'table': readable_table_name(table['id']),
            'table_zone': table.get('zone', _zone_of_node(table['node'], layout)),
            'usual_distance': usual['distance'],
            'distance': best['distance'],
            'extra': best['distance'] - usual['distance'],
            'changed': changed,
            'zones': _zones_crossed(best['path'], layout),
            'usual_zones': _zones_crossed(usual['path'], layout),
            'corridor': _corridor(best['path'], layout),
            'usual_corridor': _corridor(usual['path'], layout),
            'avoids': sorted({_zone_of_node(n, layout) for n in avoided}),
            'path': best['path'],
        })
    return {'available': True, 'origin': origin, 'rows': rows, 'critical': critical}


def waiter_tips(summary: Optional[Dict[str, Any]], routes: Dict[str, Any], slot: Slot) -> List[str]:
    """Consejos breves en lenguaje de sala a partir del resumen y las rutas de la franja."""
    if not summary:
        return []
    tips: List[str] = []
    hot = summary['hottest_zone']
    share = summary['transit'][hot]
    if summary['hottest_level'] == 'critica':
        tips.append(f'{slot.phrase.capitalize()} la Zona {hot} concentra el {share:.0f} % del tránsito: es la zona más afectada.')
    elif summary['hottest_level'] == 'moderada':
        tips.append(f'{slot.phrase.capitalize()} la Zona {hot} es la más transitada ({share:.0f} %), sin llegar a bloquearse.')
    else:
        tips.append(f'{slot.phrase.capitalize()} el tránsito está repartido: ninguna zona supera el {MODERATE_SHARE:.0f} %.')

    detours = [r for r in routes.get('rows', []) if r['changed']]
    # Un consejo por cada desvío distinto, con todas las mesas que lo comparten.
    groups: Dict[tuple, List[str]] = {}
    for r in detours:
        groups.setdefault((tuple(r['avoids']), r['extra']), []).append(r['table'])
    for (avoids, extra_steps), tables in groups.items():
        extra = f'{extra_steps} tramo{"s" if extra_steps != 1 else ""} más' if extra_steps > 0 else 'misma distancia'
        if len(avoids) > 1:
            avoid = f'el pasillo central de las Zonas {", ".join(avoids[:-1])} y {avoids[-1]}'
        else:
            avoid = f'el pasillo central de la Zona {avoids[0]}' if avoids else 'el pasillo congestionado'
        if len(tables) > 1:
            numbers = [t.replace('Mesa ', '') for t in tables]
            who = f'Mesas {", ".join(numbers[:-1])} y {numbers[-1]}'
        else:
            who = tables[0]
        tips.append(f'{who}: toma la ruta alternativa que evita {avoid} ({extra}).')
    if routes.get('available') and summary['hottest_level'] == 'critica' and not detours:
        tips.append('Ninguna mesa necesita desvío: las rutas habituales ya no cruzan el pasillo crítico.')

    calm = sorted(z['code'] for z in summary['zones'] if z['level'] == 'normal')
    if calm and len(calm) < len(ZONES):
        tips.append(f'Zonas con paso libre: {", ".join("Zona " + z for z in calm)}. Úsalas para ir y volver de la cocina.')
    return tips


def default_slot(now: Optional[datetime] = None) -> str:
    """Franja actual si tiene datos; si no, la del análisis más reciente; si no, la actual."""
    current = slot_for(now or timezone.now())
    if current and ThermalAnalysis.objects.filter(slot=current).exists():
        return current
    latest = ThermalAnalysis.objects.first()
    return latest.slot if latest else current or SLOTS[0].key


def build_report(slot_key: str) -> Dict[str, Any]:
    """Todo lo que muestra la página del informe térmico para una franja."""
    slot = SLOTS_BY_KEY.get(slot_key) or SLOTS_BY_KEY[default_slot()]
    summary = summarize(ThermalAnalysis.objects.filter(slot=slot.key))
    routes = route_recommendations(summary['levels']) if summary else {'available': True, 'rows': []}
    counts = {s.key: ThermalAnalysis.objects.filter(slot=s.key).count() for s in SLOTS}
    overview = []
    for s in SLOTS:
        s_summary = summarize(ThermalAnalysis.objects.filter(slot=s.key)) if counts[s.key] else None
        overview.append({'slot': s, 'count': counts[s.key], 'summary': s_summary})
    return {
        'slot': slot,
        'slots': overview,
        'summary': summary,
        'routes': routes,
        'tips': waiter_tips(summary, routes, slot),
        'bottlenecks': bottlenecks.for_analysis(summary['latest']) if summary else None,
        'thresholds': {'critical': CRITICAL_SHARE, 'moderate': MODERATE_SHARE},
    }
