"""Ocupación de cada mesa a partir de las personas detectadas en un vídeo del salón.

Cada mesa tiene un punto en la imagen de la cámara: el que el gerente marcó con un clic
(CameraCalibration) o, si aún no lo hizo, uno aproximado a partir de su nodo en el plano. En cada
muestra del vídeo, cada persona se asigna a la mesa más cercana a sus pies (dentro de un radio).
La parte del vídeo con alguien en la mesa decide su estado:

* ocupada    → hay gente en la mesa durante la mitad del vídeo o más (clientes sentados);
* activa     → alguien pasa por ella un rato (un mesero atendiendo, gente que llega o se va);
* disponible → nadie en todo el vídeo.
"""
import math
from statistics import median
from typing import Any, Dict, List, Optional, Tuple

from .models import CameraCalibration, TableState, Zone, readable_table_name

Point = Tuple[float, float]

OCCUPIED_PRESENCE = 0.5  # parte de las muestras con alguien en la mesa para considerarla ocupada
# Radio de asignación: una fracción de la distancia a la mesa vecina más próxima, entre estos límites
# (en unidades del ancho/alto del fotograma).
RADIUS_FACTOR = 0.6
MIN_RADIUS = 0.05
MAX_RADIUS = 0.2
STATE_LABELS = {'disponible': 'Disponible', 'activa': 'Activa', 'ocupada': 'Ocupada'}


def grid_point(node: str, layout: Dict[str, Any]) -> Point:
    """Posición aproximada de un nodo del plano en la imagen, si la cámara viera el plano entero."""
    col, row = (int(v) for v in str(node).split(','))
    cols, rows = int(layout.get('columns', 5)), int(layout.get('rows', 5))
    return ((col + 0.5) / cols, (row + 0.5) / rows)


def table_points(layout: Dict[str, Any], calibration: Optional[Dict[str, List[float]]] = None) -> Dict[str, Point]:
    """Punto de cada mesa del plano en la imagen: el calibrado si existe, si no el aproximado."""
    calibration = CameraCalibration.current().points if calibration is None else calibration
    points: Dict[str, Point] = {}
    for table in layout.get('tables', []):
        marked = calibration.get(table['id'])
        points[table['id']] = (float(marked[0]), float(marked[1])) if marked else grid_point(table['node'], layout)
    return points


def _radius(points: Dict[str, Point]) -> float:
    coords = list(points.values())
    nearest = [
        min((math.dist(p, q) for j, q in enumerate(coords) if j != i), default=MAX_RADIUS / RADIUS_FACTOR)
        for i, p in enumerate(coords)
    ]
    if not nearest:
        return MAX_RADIUS
    return max(MIN_RADIUS, min(MAX_RADIUS, RADIUS_FACTOR * min(nearest)))


def classify_tables(people_timeline: List[Dict[str, Any]], points: Dict[str, Point]) -> Dict[str, Dict[str, Any]]:
    """Estado de cada mesa: {'state', 'presence' (0-1), 'people' (mediana cuando hay alguien)}."""
    radius = _radius(points)
    samples = max(1, len(people_timeline))
    counts: Dict[str, List[int]] = {table: [] for table in points}
    for sample in people_timeline:
        per_table = {table: 0 for table in points}
        for x, y, w, h in sample.get('people', []):
            feet = (x + w / 2, y + h)
            table, dist = min(((t, math.dist(feet, p)) for t, p in points.items()), key=lambda td: td[1], default=(None, 0))
            if table is not None and dist <= radius:
                per_table[table] += 1
        for table, n in per_table.items():
            counts[table].append(n)

    result = {}
    for table, series in counts.items():
        present = [n for n in series if n > 0]
        presence = len(present) / samples
        state = 'ocupada' if presence >= OCCUPIED_PRESENCE else 'activa' if present else 'disponible'
        result[table] = {'state': state, 'presence': round(presence, 2), 'people': int(median(present)) if present else 0}
    return result


def apply_zone_level(zone: Zone, level: str) -> None:
    """Pone el nivel de la zona y ajusta la permanencia al rango del semáforo de saturación
    (normal ≤ 2 min, moderada 2,1-4 min, crítica > 4 min), como hace el análisis de fotos."""
    zone.level = level
    if level == 'critica':
        zone.dwell_minutes = max(zone.dwell_minutes, 4.5)
    elif level == 'moderada':
        zone.dwell_minutes = min(max(zone.dwell_minutes, 2.5), 4.0)
    else:
        zone.dwell_minutes = min(zone.dwell_minutes, 2.0)
    zone.save(update_fields=['level', 'dwell_minutes', 'updated_at'])


def apply_to_floor(table_states: Dict[str, Dict[str, Any]], levels: Dict[str, str]) -> List[Dict[str, Any]]:
    """Actualiza el plano de mesas y la saturación de zonas. Devuelve el cambio de cada mesa."""
    changes = []
    for code, info in table_states.items():
        table, _ = TableState.objects.get_or_create(code=code)
        previous = table.state
        if previous != info['state']:
            table.state = info['state']
            table.save(update_fields=['state', 'updated_at'])
        changes.append({
            'table': code,
            'label': readable_table_name(code),
            'state': info['state'],
            'state_label': STATE_LABELS[info['state']],
            'previous': previous,
            'changed': previous != info['state'],
            'people': info['people'],
            'presence_pct': round(info['presence'] * 100),
        })
    for code, level in levels.items():
        zone = Zone.objects.filter(code=code).first()
        if zone:
            apply_zone_level(zone, level)
    return sorted(changes, key=lambda c: c['table'])
