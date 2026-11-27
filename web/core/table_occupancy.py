"""Mesas vistas en un vídeo del salón: su ocupación y su paso al plano de mesas.

Las mesas salen del propio vídeo (YOLOX las detecta en varios fotogramas; ver
services/vision/thermal.py), así que no dependen del plano: si en el vídeo se ven 10 mesas, hay 10.
Si el vídeo no muestra ninguna, se usan las del plano en una posición aproximada.

En cada muestra del vídeo, cada persona se asigna a la mesa que tiene alrededor de los pies. La parte
del vídeo con alguien en la mesa decide su estado:

* ocupada    → hay gente en la mesa durante la mitad del vídeo o más (clientes sentados);
* activa     → alguien pasa por ella un rato (un mesero atendiendo, gente que llega o se va);
* disponible → nadie en todo el vídeo.
"""
import math
from statistics import median
from typing import Any, Dict, List, Optional

from django.db import transaction

from .layout import compute_zones_for_columns, get_layout, save_layout
from .models import TableState, Zone, readable_table_name

Box = List[float]  # x, y, ancho, alto normalizados 0-1 sobre el fotograma

OCCUPIED_PRESENCE = 0.5  # parte de las muestras con alguien en la mesa para considerarla ocupada
# Quien está sentado tiene los pies fuera de la caja de la mesa: se amplía un 35 % por cada lado.
TABLE_MARGIN = 0.35
FALLBACK_SIZE = 0.12  # tamaño de la caja aproximada de una mesa del plano cuando el vídeo no muestra mesas
STATE_LABELS = {'disponible': 'Disponible', 'activa': 'Activa', 'ocupada': 'Ocupada'}
MAX_COLUMNS = 30  # límite del plano CAD (layout.update_dimensions)


def table_code(index: int) -> str:
    """Código de la mesa número `index` (desde 1) detectada en el vídeo: mesa01, mesa02…"""
    return f'mesa{index:02d}'


def regions_from_video(tables: List[Dict[str, Any]]) -> Dict[str, Box]:
    """Caja de cada mesa detectada en el vídeo, con el código que tendrá en el plano."""
    return {table_code(i): t['box'] for i, t in enumerate(tables, 1)}


def regions_from_layout(layout: Dict[str, Any]) -> Dict[str, Box]:
    """Caja aproximada de cada mesa del plano, como si la cámara viera el plano entero desde arriba."""
    cols, rows = int(layout.get('columns', 5)), int(layout.get('rows', 5))
    regions = {}
    for table in layout.get('tables', []):
        col, row = (int(v) for v in str(table['node']).split(','))
        cx, cy = (col + 0.5) / cols, (row + 0.5) / rows
        regions[table['id']] = [cx - FALLBACK_SIZE / 2, cy - FALLBACK_SIZE / 2, FALLBACK_SIZE, FALLBACK_SIZE]
    return regions


def _table_for(feet, regions: Dict[str, Box]) -> Optional[str]:
    """Mesa (ampliada con TABLE_MARGIN) que rodea los pies; si son varias, la de centro más cercano."""
    candidates = []
    for code, (x, y, w, h) in regions.items():
        mx, my = w * TABLE_MARGIN, h * TABLE_MARGIN
        if x - mx <= feet[0] <= x + w + mx and y - my <= feet[1] <= y + h + my:
            # distancia relativa al tamaño de la mesa: una mesa grande no "roba" a las vecinas pequeñas
            candidates.append((math.hypot((feet[0] - x - w / 2) / w, (feet[1] - y - h / 2) / h), code))
    return min(candidates)[1] if candidates else None


def classify_tables(people_timeline: List[Dict[str, Any]], regions: Dict[str, Box]) -> Dict[str, Dict[str, Any]]:
    """Estado de cada mesa: {'state', 'presence' (0-1), 'people' (mediana cuando hay alguien)}."""
    samples = max(1, len(people_timeline))
    counts: Dict[str, List[int]] = {code: [] for code in regions}
    for sample in people_timeline:
        per_table = {code: 0 for code in regions}
        for x, y, w, h in sample.get('people', []):
            code = _table_for((x + w / 2, y + h), regions)
            if code is not None:
                per_table[code] += 1
        for code, n in per_table.items():
            counts[code].append(n)

    result = {}
    for code, series in counts.items():
        present = [n for n in series if n > 0]
        presence = len(present) / samples
        state = 'ocupada' if presence >= OCCUPIED_PRESENCE else 'activa' if present else 'disponible'
        result[code] = {'state': state, 'presence': round(presence, 2), 'people': int(median(present)) if present else 0}
    return result


def layout_from_video(tables: List[Dict[str, Any]], layout: Dict[str, Any]) -> Dict[str, Any]:
    """Plano con las mesas del vídeo: tantas mesas como se ven, en el orden en que aparecen.

    Las mesas van en las filas impares de la cuadrícula (las pares quedan como pasillos, como en el
    plano original) y desde la columna 1 (la 0 es de la cocina y la entrada). Las mesas de la mitad
    superior de la imagen ocupan las primeras filas; si no caben, el plano se ensancha.
    """
    rows = int(layout.get('rows', 5))
    table_rows = [r for r in range(1, rows - 1) if r % 2 == 1] or [1]
    per_row = math.ceil(len(tables) / len(table_rows))
    columns = max(int(layout.get('columns', 5)), min(MAX_COLUMNS, per_row + 1))
    if per_row > columns - 1:
        raise ValueError(f'El vídeo muestra {len(tables)} mesas y el plano admite como máximo {(columns - 1) * len(table_rows)}.')

    # Las mesas ya vienen ordenadas por filas de la imagen; se reparten por filas del plano en ese orden.
    zones = compute_zones_for_columns(columns)
    zone_of = {col: z['id'] for z in zones for col in z['columns']}
    placed = []
    for i, _table in enumerate(tables):
        row = table_rows[min(i // per_row, len(table_rows) - 1)]
        col = 1 + i % per_row
        code = table_code(i + 1)
        placed.append({'id': code, 'label': readable_table_name(code), 'node': f'{col},{row}', 'seats': 4,
                       'zone': zone_of.get(col, 'C')})
    return {**layout, 'columns': columns, 'zones': zones, 'tables': placed}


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


def table_rows(table_states: Dict[str, Dict[str, Any]], previous: Optional[Dict[str, str]] = None) -> List[Dict[str, Any]]:
    """Filas para mostrar el estado de cada mesa (y si cambió respecto a `previous`)."""
    previous = previous or {}
    return [
        {'table': code, 'label': readable_table_name(code), 'state': info['state'],
         'state_label': STATE_LABELS[info['state']], 'people': info['people'],
         'presence_pct': round(info['presence'] * 100),
         'changed': code in previous and previous[code] != info['state']}
        for code, info in sorted(table_states.items())
    ]


def apply_to_floor(
    table_states: Dict[str, Dict[str, Any]], levels: Dict[str, str], video_tables: Optional[List[Dict[str, Any]]] = None
) -> Dict[str, Any]:
    """Actualiza el plano: sus mesas (si el vídeo las muestra), el estado de cada una y la saturación.

    Devuelve el plano y los estados anteriores (para poder restaurarlos) y las filas de estado de
    cada mesa. Las mesas que dejan de estar en el plano pierden también su estado (el panel cuenta
    los estados), como cuando se borra una mesa a mano.
    """
    before = get_layout()
    states_before = {t.code: t.state for t in TableState.objects.all()}
    with transaction.atomic():
        if video_tables:
            layout = layout_from_video(video_tables, before)
            TableState.objects.exclude(code__in=[t['id'] for t in layout['tables']]).delete()
            save_layout(layout)
        for code, info in table_states.items():
            TableState.objects.update_or_create(code=code, defaults={'state': info['state']})
        for code, level in levels.items():
            zone = Zone.objects.filter(code=code).first()
            if zone:
                apply_zone_level(zone, level)
    return {
        'layout_before': before,
        'states_before': states_before,
        'rows': table_rows(table_states, states_before),
    }


def restore_floor(layout: Dict[str, Any], states: Optional[Dict[str, str]]) -> None:
    """Vuelve a dejar el plano y el estado de sus mesas como estaban (ver apply_to_floor)."""
    states = states or {}
    codes = [t['id'] for t in layout.get('tables', [])]
    with transaction.atomic():
        TableState.objects.exclude(code__in=codes).delete()
        for code in codes:
            TableState.objects.update_or_create(code=code, defaults={'state': states.get(code, 'disponible')})
        save_layout(layout)
