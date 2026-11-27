"""Cuellos de botella de un vídeo del salón, como el análisis de un partido de fútbol.

En un partido el campo se divide en sectores (carriles × tercios) y se mira por dónde pasa el juego,
dónde se amontonan los jugadores y en qué minutos aprieta más el rival. Aquí igual:

* El encuadre se divide en 9 sectores: las zonas A/B/C (columnas) por fondo, centro y frente
  (filas: lo de arriba de la imagen es lo más alejado de la cámara).
* Tránsito de cada sector: qué parte del movimiento total pasa por él (mapa de MOG2).
* Gente de pie en el pasillo: en cada muestra del vídeo, las personas con los pies fuera de todas
  las mesas (ver table_occupancy) están caminando o esperando, no sentadas. Si en un mismo sector hay
  AISLE_CROWD o más a la vez, se cruzan o esperan: ese sector está saturado en ese momento.
* Un cuello de botella es un sector por el que pasa mucho tránsito, más aún si además se satura a
  menudo. Gente de pie donde casi nadie camina (personal en la barra, por ejemplo) no lo es.
* Línea de tiempo: gente de pie por zona a lo largo del vídeo, con el momento de más presión.
* Cruces entre zonas (como los pases entre carriles): personas de pie que, de una muestra a la
  siguiente, pasan de una zona a otra.

Todo sale de lo que ya se guarda de cada análisis (personas por muestra, mapa de tránsito y mesas
del vídeo), así que también vale para los análisis hechos antes de este informe.
"""
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .layout import get_layout
from .models import ThermalAnalysis, readable_table_name
from .table_occupancy import Box, _table_for, regions_from_layout, regions_from_video

ZONES = ('A', 'B', 'C')
ROWS = ('fondo', 'centro', 'frente')
ROW_PHRASES = {'fondo': 'al fondo', 'centro': 'en el centro', 'frente': 'cerca de la cámara'}
AISLE_CROWD = 2  # personas de pie en el pasillo de un mismo sector a la vez: se cruzan o esperan
# Con 9 sectores, el reparto equilibrado del tránsito es ~11 % cada uno. Crítico: mucho tránsito y
# saturado a menudo, o muchísimo tránsito. Moderado: bastante tránsito, o tránsito normal y saturado.
CRITICAL_TRANSIT_PCT = 22.0
EXTREME_TRANSIT_PCT = 30.0
MODERATE_TRANSIT_PCT = 16.0
MIN_TRANSIT_PCT = 8.0  # por debajo, la gente de pie no está en un paso: espera o trabaja ahí
CROWD_PCT = 12.0  # parte del vídeo con AISLE_CROWD o más personas de pie para considerarlo saturado
MAX_BOTTLENECKS = 3
TIMELINE_BUCKETS = 12
# Para seguir a una persona de una muestra a la siguiente: como mucho se desplaza esta fracción de
# su altura por segundo entre muestras (andar rápido ~1 altura/s), dentro de unos límites.
TRACK_HEIGHTS_PER_S = 1.2
TRACK_MIN_HEIGHTS, TRACK_MAX_HEIGHTS = 0.6, 2.5

Feet = Tuple[float, float, float]  # x, y de los pies y alto de la persona (normalizados 0-1)


def regions_for(analysis: ThermalAnalysis) -> Dict[str, Box]:
    """Mesas del análisis: las del vídeo; si no mostró ninguna, las del plano en posición aproximada."""
    tables = analysis.video_tables or []
    return regions_from_video(tables) if tables else regions_from_layout(get_layout())


def clock(seconds: float) -> str:
    """Segundos → «m:ss»."""
    seconds = max(0, round(seconds))
    return f'{seconds // 60}:{seconds % 60:02d}'


def _sector(x: float, y: float) -> Tuple[int, int]:
    """(columna, fila) 0-2 del punto normalizado."""
    return min(2, max(0, int(x * 3))), min(2, max(0, int(y * 3)))


def _sector_label(col: int, row: int) -> str:
    return f'Zona {ZONES[col]} · {ROWS[row]}'


def _aisle_people(people: Sequence[Sequence[float]], regions: Dict[str, Box]) -> List[Feet]:
    """Pies de las personas que no están en ninguna mesa (caminan o esperan de pie)."""
    aisle = []
    for x, y, w, h in people:
        feet = (x + w / 2, min(1.0, y + h))
        if _table_for(feet, regions) is None:
            aisle.append((feet[0], feet[1], h))
    return aisle


def _sector_transit(heat: List[List[float]]) -> List[List[float]]:
    """Porcentaje del tránsito total en cada sector [fila][columna], a partir del mapa acumulado."""
    rows, cols = len(heat), len(heat[0]) if heat else 0
    sums = [[0.0] * 3 for _ in range(3)]
    for r, line in enumerate(heat):
        for c, value in enumerate(line):
            sums[min(2, r * 3 // rows)][min(2, c * 3 // cols)] += float(value)
    total = sum(map(sum, sums))
    return [[round(100 * v / total, 1) if total else 0.0 for v in line] for line in sums]


def _crossings(samples: List[List[Feet]], step_s: float, aspect: float) -> Dict[str, int]:
    """Personas de pie que pasan de una zona a otra entre dos muestras seguidas (emparejadas por cercanía)."""
    counts = {'A-B': 0, 'B-C': 0, 'A-C': 0}
    reach = min(TRACK_MAX_HEIGHTS, max(TRACK_MIN_HEIGHTS, TRACK_HEIGHTS_PER_S * step_s))
    for before, after in zip(samples, samples[1:]):
        pairs = sorted(
            (((a[0] - b[0]) * aspect) ** 2 + (a[1] - b[1]) ** 2, i, j)
            for i, a in enumerate(before) for j, b in enumerate(after)
        )
        used_a, used_b = set(), set()
        for dist2, i, j in pairs:
            a, b = before[i], after[j]
            if i in used_a or j in used_b or dist2 > (reach * max(a[2], b[2])) ** 2:
                continue
            used_a.add(i)
            used_b.add(j)
            za, zb = _sector(a[0], a[1])[0], _sector(b[0], b[1])[0]
            if za != zb:
                counts['-'.join(ZONES[z] for z in sorted((za, zb)))] += 1
    return counts


def _level(transit: float, crowd_pct: float) -> str:
    crowded = crowd_pct >= CROWD_PCT
    if transit >= EXTREME_TRANSIT_PCT or (transit >= CRITICAL_TRANSIT_PCT and crowded):
        return 'critica'
    if transit >= MODERATE_TRANSIT_PCT or (transit >= MIN_TRANSIT_PCT and crowded):
        return 'moderada'
    return 'normal'


def _score(transit: float, crowd_pct: float) -> float:
    """Presión del sector: su tránsito, aumentado cuanto más tiempo pasa saturado."""
    return round(transit / 100 * (1 + crowd_pct / 100), 4)


def _near_tables(point: Tuple[float, float], regions: Dict[str, Box], aspect: float, count: int = 2) -> List[str]:
    """Nombres de las `count` mesas con el centro más cerca del punto."""
    def dist(box: Box) -> float:
        cx, cy = box[0] + box[2] / 2, box[1] + box[3] / 2
        return ((cx - point[0]) * aspect) ** 2 + (cy - point[1]) ** 2
    nearest = sorted(regions.items(), key=lambda item: dist(item[1]))[:count]
    return [readable_table_name(code) for code, _box in nearest]


def _timeline(times: List[float], per_zone: List[List[int]], duration: float) -> List[Dict[str, Any]]:
    """Gente de pie por zona en TIMELINE_BUCKETS tramos del vídeo (media de cada tramo)."""
    span = max(duration, times[-1] if times else 0, 1e-6)
    buckets: List[List[List[int]]] = [[] for _ in range(TIMELINE_BUCKETS)]
    for t, zones in zip(times, per_zone):
        buckets[min(TIMELINE_BUCKETS - 1, int(t / span * TIMELINE_BUCKETS))].append(zones)
    rows = []
    for i, items in enumerate(buckets):
        avg = [round(sum(z[k] for z in items) / len(items), 1) if items else 0.0 for k in range(3)]
        rows.append({'start': clock(i * span / TIMELINE_BUCKETS), 'zones': dict(zip(ZONES, avg)), 'total': round(sum(avg), 1)})
    top = max((r['total'] for r in rows), default=0)
    for r in rows:
        # Alto de cada tramo de la barra (porcentaje del tramo más alto) para dibujarla con CSS
        r['heights'] = {z: round(100 * r['zones'][z] / top, 1) if top else 0.0 for z in ZONES}
        r['peak'] = bool(top) and r['total'] == top
    return rows


def analyze(
    people_timeline: List[Dict[str, Any]],
    heat: List[List[float]],
    regions: Dict[str, Box],
    step_s: float = 0.5,
    aspect: float = 16 / 9,
    duration: float = 0.0,
) -> Optional[Dict[str, Any]]:
    """Informe de cuellos de botella de un vídeo; None si no hay personas por muestra (análisis antiguos)."""
    if not people_timeline:
        return None
    transit = _sector_transit(heat) if heat else [[0.0] * 3 for _ in range(3)]
    samples = [_aisle_people(s.get('people', []), regions) for s in people_timeline]
    times = [float(s.get('t', i * step_s)) for i, s in enumerate(people_timeline)]
    n = len(samples)

    crowded = [[0] * 3 for _ in range(3)]
    standing = [[0] * 3 for _ in range(3)]
    peak_in = [[(0, 0.0)] * 3 for _ in range(3)]  # (personas, segundo) del peor momento de cada sector
    spots: List[List[List[Tuple[float, float]]]] = [[[] for _ in range(3)] for _ in range(3)]
    per_zone: List[List[int]] = []
    for t, feet in zip(times, samples):
        here = [[0] * 3 for _ in range(3)]
        for x, y, _h in feet:
            col, row = _sector(x, y)
            here[row][col] += 1
            spots[row][col].append((x, y))
        for row in range(3):
            for col in range(3):
                standing[row][col] += here[row][col]
                crowded[row][col] += here[row][col] >= AISLE_CROWD
                if here[row][col] > peak_in[row][col][0]:
                    peak_in[row][col] = (here[row][col], t)
        per_zone.append([sum(here[r][c] for r in range(3)) for c in range(3)])

    sectors = []
    for row in range(3):
        line = []
        for col in range(3):
            crowd_pct = round(100 * crowded[row][col] / n, 1)
            cell_transit = transit[row][col]
            pts = spots[row][col]
            center = (
                (sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts)) if pts
                else ((col + 0.5) / 3, (row + 0.5) / 3)
            )
            line.append({
                'zone': ZONES[col], 'row': ROWS[row], 'label': _sector_label(col, row),
                'phrase': f'Zona {ZONES[col]}, {ROW_PHRASES[ROWS[row]]}',
                'transit': cell_transit, 'crowd_pct': crowd_pct,
                'standing_avg': round(standing[row][col] / n, 1),
                'peak_people': peak_in[row][col][0], 'peak_at': clock(peak_in[row][col][1]),
                'level': _level(cell_transit, crowd_pct),
                'score': _score(cell_transit, crowd_pct),
                'near': _near_tables(center, regions, aspect) if regions else [],
                'rank': 0,
            })
        sectors.append(line)

    ranked = sorted((c for line in sectors for c in line if c['level'] != 'normal'), key=lambda c: -c['score'])
    bottlenecks = ranked[:MAX_BOTTLENECKS]
    for i, cell in enumerate(bottlenecks, 1):
        cell['rank'] = i

    totals = [sum(z) for z in per_zone]
    peak = None
    if totals and max(totals) > 0:
        i = max(range(n), key=lambda k: totals[k])
        zone = ZONES[max(range(3), key=lambda c: per_zone[i][c])]
        peak = {'at': clock(times[i]), 'people': totals[i], 'zone': zone}

    crossings = _crossings(samples, step_s, aspect)
    cross_rows = [
        {'pair': pair.replace('-', ' ⇄ '), 'zones': pair.split('-'), 'count': count}
        for pair, count in sorted(crossings.items(), key=lambda item: -item[1]) if count
    ]
    report = {
        'sectors': sectors,
        'bottlenecks': bottlenecks,
        'peak': peak,
        'timeline': _timeline(times, per_zone, duration),
        'crossings': cross_rows,
        'standing_avg': round(sum(totals) / n, 1),
        'samples': n,
        'crowd_threshold': AISLE_CROWD,
        'step_s': step_s,
    }
    report['tips'] = coach_tips(report)
    return report


def coach_tips(report: Dict[str, Any]) -> List[str]:
    """Indicaciones breves para el turno, como las de un entrenador tras ver el partido."""
    tips = []
    for cell in report['bottlenecks']:
        near = ' y '.join(cell['near']) if cell['near'] else 'ese paso'
        tip = f'{cell["phrase"]}: mantén despejado el paso junto a {near}; concentra el {cell["transit"]:.0f} % del tránsito'
        if cell['crowd_pct'] >= CROWD_PCT:
            tip += (
                f' y en el {cell["crowd_pct"]:.0f} % del vídeo había {report["crowd_threshold"]} o más personas '
                f'de pie a la vez (pico de {cell["peak_people"]} en el {cell["peak_at"]}).'
            )
        else:
            tip += ', aunque la gente circula sin quedarse parada.'
        tips.append(tip)
    if not report['bottlenecks']:
        tips.append('No se ven cuellos de botella: ningún sector junta gente de pie en el pasillo durante mucho tiempo.')
    peak = report['peak']
    if peak and peak['people'] >= report['crowd_threshold']:
        tips.append(
            f'El momento de más presión fue en el {peak["at"]}: {peak["people"]} personas de pie en los pasillos, '
            f'sobre todo en la Zona {peak["zone"]}. En esos picos conviene escalonar las salidas de cocina.'
        )
    if report['crossings']:
        top = report['crossings'][0]
        a, b = top['zones']
        if top['count'] >= 3:
            tips.append(
                f'La mayoría de los cruces son entre la Zona {a} y la Zona {b} ({top["count"]} en el vídeo): '
                f'si cada mesero atiende un lado, se evita atravesar ese paso.'
            )
    return tips


def for_analysis(analysis: ThermalAnalysis) -> Optional[Dict[str, Any]]:
    """Informe de cuellos de botella de un análisis guardado (None si es anterior a guardar personas)."""
    heat = analysis.heat_timeline[-1] if analysis.heat_timeline else analysis.heat_grid
    return analyze(
        analysis.people_timeline, heat, regions_for(analysis),
        analysis.timeline_step_s, analysis.frame_aspect, analysis.duration_s,
    )
