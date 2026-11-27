"""Mapa térmico de tránsito a partir de un vídeo del salón (solo OpenCV y numpy).

Para cada vídeo se acumulan dos mapas:

* Tránsito: dónde hay movimiento. Se obtiene con sustracción de fondo (MOG2), que marca los
  píxeles que cambian respecto al fondo aprendido; el paso de meseros y clientes deja rastro,
  mientras que mesas, sillas y paredes no.
* Ocupación: dónde hay personas. Cada pocos fotogramas se detectan personas con YOLOX y se
  marca el punto de sus pies (base de la caja), que es su posición en el suelo.
* Mesas: en unos 10 fotogramas repartidos por el vídeo se buscan mesas de comedor con YOLOX y se
  juntan las que se repiten: salen las mesas que se ven en el vídeo, sin depender del plano.

El resultado se reparte en las zonas A/B/C (tercios horizontales de la imagen, la misma
convención que el resto del análisis). La imagen del informe es térmica de punta a punta, como el
mapa de calor de un partido de fútbol: todo el encuadre se tiñe según el tránsito (verde = poco,
rojo = mucho) y del salón solo quedan el relieve y las líneas (paredes, mesas, sillas) en blanco,
como las líneas del campo. Así nadie es reconocible y no hace falta pixelar a nadie.

Para que el análisis sea rápido, MOG2 trabaja a ~10 fotogramas por segundo (los demás solo se
saltan) y las personas se buscan en como mucho 60 fotogramas del vídeo.
"""
import base64
import math
import os
import tempfile
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

import cv2
import numpy as np

Person = Tuple[float, float, float, float, float]  # x, y, w, h, score
DetectPeople = Callable[[np.ndarray], List[Person]]
DetectTables = Callable[[np.ndarray], List[Person]]  # mismas cajas (x, y, w, h, score)

THERMAL_MAX_SIZE: int = 60 * 1024 * 1024  # 60 MB por vídeo
THERMAL_MAX_SECONDS: float = 180.0  # solo se analizan los primeros 3 minutos
THERMAL_WIDTH: int = 640  # ancho de trabajo y de la imagen del informe
THERMAL_DETECT_EVERY_S: float = 0.5  # una detección de personas cada medio segundo de vídeo...
THERMAL_MAX_SAMPLES: int = 60  # ...pero como mucho 60 por vídeo (~0,3 s cada una)
# MOG2 no necesita todos los fotogramas: a 10 por segundo el paso de una persona deja el mismo rastro
# y un vídeo de 30 fps se procesa 3 veces más rápido (los fotogramas intermedios solo se saltan).
PROCESS_FPS: float = 10.0
THERMAL_GRID: Tuple[int, int] = (36, 64)  # filas × columnas del mapa guardado para comparar
# Línea de tiempo para el reproductor: el calor acumulado hasta cada muestra, en enteros 0-100.
# 45 × 80 celdas (8 px a 640 de ancho): bastante detalle para que no se vea borroso al ampliarlo.
TIMELINE_GRID: Tuple[int, int] = (45, 80)
MOTION_SIGMA: float = 5.0  # suavizado del mapa de tránsito (px a 640 de ancho): poco, para que se vea nítido
TABLE_CHECKS: int = 8  # fotogramas en los que se buscan mesas (las mesas no se mueven)
TABLE_MERGE_IOU: float = 0.3  # dos detecciones con este solape son la misma mesa
TABLE_MIN_SEEN: float = 0.3  # una mesa debe verse en al menos el 30 % de esos fotogramas...
TABLE_SURE_SCORE: float = 0.5  # ...salvo que alguna vez se haya detectado con mucha confianza
TABLE_NESTED: float = 0.7  # parte de una caja dentro de otra para tomarlas por la misma mesa
PRESENCE_SIGMA: float = 18.0
VIDEO_SUFFIXES = {'.mp4', '.webm', '.mov', '.avi', '.mkv', '.m4v'}
ZONES = ('A', 'B', 'C')


def _zone_shares(heat: np.ndarray) -> Dict[str, float]:
    """Porcentaje del total de `heat` que cae en cada tercio horizontal (A, B, C)."""
    w = heat.shape[1]
    bounds = [0, w // 3, 2 * w // 3, w]
    sums = [float(heat[:, bounds[i]:bounds[i + 1]].sum()) for i in range(3)]
    total = sum(sums)
    if total <= 0:
        return {z: 0.0 for z in ZONES}
    return {z: round(100 * s / total, 1) for z, s in zip(ZONES, sums)}


def _normalize(heat: np.ndarray) -> np.ndarray:
    peak = float(heat.max())
    return heat / peak if peak > 0 else heat


# Imagen térmica completa, como el mapa de calor de un partido: escala de verde (poco tránsito) a
# amarillo, naranja y rojo (mucho tránsito), en RGB.
THERMAL_STOPS: Tuple[Tuple[float, Tuple[int, int, int]], ...] = (
    (0.00, (22, 102, 54)),
    (0.22, (52, 158, 64)),
    (0.42, (168, 210, 52)),
    (0.58, (250, 226, 58)),
    (0.74, (250, 150, 40)),
    (0.88, (232, 64, 34)),
    (1.00, (156, 14, 26)),
)
RENDER_WIDTH: int = 1280  # el informe se dibuja al doble del ancho de trabajo: líneas y texto nítidos
RENDER_SIGMA: float = 6.0  # suavizado extra del calor para la imagen (px a 640): manchas continuas
HEAT_PERCENTILE: float = 99.5  # el calor se escala con este percentil: un solo punto no apaga el resto
HEAT_GAMMA: float = 0.75  # realza el tránsito medio para que se vea color en todo el recorrido
SHADE_BASE, SHADE_RANGE = 0.74, 0.36  # relieve del salón: el color se aclara u oscurece con el fondo
EDGE_ALPHA: float = 0.38  # opacidad de las líneas del salón (paredes, mesas, sillas)
EDGE_MIN_PIXELS: int = 30  # trazos más cortos son textura (suelo, ropa) y solo ensucian la imagen


def _palette() -> np.ndarray:
    """Tabla de 256 colores (BGR) para cv2.applyColorMap a partir de THERMAL_STOPS."""
    positions = [p for p, _ in THERMAL_STOPS]
    levels = np.linspace(0, 1, 256)
    rgb = np.stack([np.interp(levels, positions, [c[i] for _, c in THERMAL_STOPS]) for i in range(3)], axis=1)
    return np.round(rgb[:, ::-1]).astype(np.uint8).reshape(256, 1, 3)


PALETTE = _palette()


def _thermal_layer(heat: np.ndarray, size: Tuple[int, int]) -> np.ndarray:
    """Calor (cualquier escala) → imagen de color del tamaño `size` (ancho, alto), sin huecos."""
    smooth = cv2.GaussianBlur(heat.astype(np.float32), (0, 0), RENDER_SIGMA)
    peak = float(np.percentile(smooth, HEAT_PERCENTILE)) or float(smooth.max())
    level = np.clip(smooth / peak, 0, 1) if peak > 0 else np.zeros_like(smooth)
    level = np.clip(cv2.resize(level, size, interpolation=cv2.INTER_CUBIC), 0, 1)
    return cv2.applyColorMap(np.round(np.power(level, HEAT_GAMMA) * 255).astype(np.uint8), PALETTE)


def _salon_lines(gray: np.ndarray) -> np.ndarray:
    """Bordes del salón (Canny) sin los trazos cortos: quedan paredes, mesas y sillas."""
    edges = cv2.Canny(cv2.GaussianBlur(gray, (0, 0), 1.5), 50, 140)
    count, labels, stats, _ = cv2.connectedComponentsWithStats(edges, connectivity=8)
    keep = np.zeros(count, bool)
    keep[1:] = stats[1:, cv2.CC_STAT_AREA] >= EDGE_MIN_PIXELS
    return np.where(keep[labels], 255, 0).astype(np.uint8)


def _render(
    background: np.ndarray, heat: np.ndarray, shares: Dict[str, float], tables: Optional[List[Dict[str, Any]]] = None
) -> bytes:
    """Mapa térmico de todo el encuadre con el relieve y las líneas del salón, las mesas y las zonas."""
    h0, w0 = heat.shape
    w, h = RENDER_WIDTH, round(h0 * RENDER_WIDTH / w0)
    k = w / 640  # escala de líneas y textos respecto al ancho de trabajo
    color = _thermal_layer(heat, (w, h)).astype(np.float32)

    gray = cv2.cvtColor(background, cv2.COLOR_BGR2GRAY)
    relief = cv2.resize(cv2.GaussianBlur(gray, (0, 0), 1.5), (w, h), interpolation=cv2.INTER_CUBIC)
    image = color * (SHADE_BASE + SHADE_RANGE * relief.astype(np.float32)[..., None] / 255)
    edges = _salon_lines(gray)
    edges = cv2.resize(edges, (w, h), interpolation=cv2.INTER_LINEAR).astype(np.float32)[..., None] / 255 * EDGE_ALPHA
    image = np.clip(image * (1 - edges) + 255 * edges, 0, 255).astype(np.uint8)

    for i, table in enumerate(tables or [], 1):
        x, y, bw, bh = table['box']
        p0, p1 = (round(x * w), round(y * h)), (round((x + bw) * w), round((y + bh) * h))
        cv2.rectangle(image, p0, p1, (255, 255, 255), max(1, round(k)), cv2.LINE_AA)
        label = f'M{i:02d}'
        org = (p0[0] + round(4 * k), p0[1] + round(14 * k))
        cv2.putText(image, label, org, cv2.FONT_HERSHEY_SIMPLEX, 0.42 * k, (0, 0, 0), round(3 * k), cv2.LINE_AA)
        cv2.putText(image, label, org, cv2.FONT_HERSHEY_SIMPLEX, 0.42 * k, (255, 255, 255), max(1, round(k)), cv2.LINE_AA)

    # Franja oscura bajo las etiquetas (los vídeos de cámaras suelen llevar texto en esa zona)
    band = round(38 * k)
    image[:band] = (image[:band] * 0.35).astype(np.uint8)
    hottest = max(shares, key=shares.get) if any(shares.values()) else None
    for x in (w // 3, 2 * w // 3):
        cv2.line(image, (x, 0), (x, h), (255, 255, 255), max(1, round(k)), cv2.LINE_AA)
    for i, zone in enumerate(ZONES):
        label = f'ZONA {zone}  {shares[zone]:.0f}%'
        org = (round(10 * k) + i * (w // 3), round(26 * k))
        cv2.putText(image, label, org, cv2.FONT_HERSHEY_SIMPLEX, 0.62 * k, (0, 0, 0), round(4 * k), cv2.LINE_AA)
        text_color = (61, 123, 255) if zone == hottest else (255, 255, 255)
        cv2.putText(image, label, org, cv2.FONT_HERSHEY_SIMPLEX, 0.62 * k, text_color, round(2 * k), cv2.LINE_AA)

    ok, encoded = cv2.imencode('.jpg', image, [int(cv2.IMWRITE_JPEG_QUALITY), 84])
    if not ok:
        raise ValueError('No se pudo codificar el mapa térmico.')
    return encoded.tobytes()


def _iou(a: List[float], b: List[float]) -> float:
    ax2, ay2, bx2, by2 = a[0] + a[2], a[1] + a[3], b[0] + b[2], b[1] + b[3]
    iw = max(0.0, min(ax2, bx2) - max(a[0], b[0]))
    ih = max(0.0, min(ay2, by2) - max(a[1], b[1]))
    inter = iw * ih
    union = a[2] * a[3] + b[2] * b[3] - inter
    return inter / union if union > 0 else 0.0


def _inside(a: List[float], b: List[float]) -> float:
    """Parte del área de `a` que queda dentro de `b`."""
    iw = max(0.0, min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0]))
    ih = max(0.0, min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1]))
    return iw * ih / (a[2] * a[3]) if a[2] * a[3] > 0 else 0.0


def merge_tables(detections: List[List[Person]], width: int, height: int) -> List[Dict[str, Any]]:
    """Junta las mesas detectadas en varios fotogramas: las que se solapan son la misma mesa.

    Se queda con las que aparecen en al menos TABLE_MIN_SEEN de los fotogramas (o alguna vez con
    mucha confianza) y las ordena por filas de la imagen, de arriba abajo y de izquierda a derecha.
    Cajas normalizadas 0-1.
    """
    clusters: List[Dict[str, Any]] = []
    flat = sorted(((d, i) for i, frame in enumerate(detections) for d in frame), key=lambda di: -di[0][4])
    for (x, y, w, h, score), frame_index in flat:
        box = [x / width, y / height, w / width, h / height]
        match = max(clusters, key=lambda c: _iou(c['box'], box), default=None)
        if match is not None and _iou(match['box'], box) >= TABLE_MERGE_IOU:
            n = len(match['boxes'])
            match['box'] = [(m * n + v) / (n + 1) for m, v in zip(match['box'], box)]
            match['boxes'].append(box)
            match['frames'].add(frame_index)
            match['score'] = max(match['score'], score)
        else:
            clusters.append({'box': box, 'boxes': [box], 'frames': {frame_index}, 'score': score})

    checks = max(1, len(detections))
    found = [
        c for c in clusters
        if len(c['frames']) / checks >= TABLE_MIN_SEEN or c['score'] >= TABLE_SURE_SCORE
    ]
    # Una caja casi entera dentro de otra es la misma mesa vista a otra escala (el mosaico la corta
    # o la ve entera): se conserva la que aparece en más fotogramas.
    found.sort(key=lambda c: (-len(c['frames']), -c['box'][2] * c['box'][3]))
    tables: List[Dict[str, Any]] = []
    for c in found:
        if not any(_inside(c['box'], k['box']) >= TABLE_NESTED or _inside(k['box'], c['box']) >= TABLE_NESTED for k in tables):
            tables.append(c)
    # Filas: mesas cuyo centro vertical está a menos de media altura de mesa se consideran de la misma fila.
    tables.sort(key=lambda c: c['box'][1] + c['box'][3] / 2)
    rows: List[List[Dict[str, Any]]] = []
    for c in tables:
        cy = c['box'][1] + c['box'][3] / 2
        if rows and abs(cy - rows[-1][-1]['box'][1] - rows[-1][-1]['box'][3] / 2) < c['box'][3] / 2:
            rows[-1].append(c)
        else:
            rows.append([c])
    ordered = [c for row in rows for c in sorted(row, key=lambda c: c['box'][0])]
    return [
        {'box': [round(v, 4) for v in c['box']], 'score': round(c['score'], 2), 'seen_pct': round(100 * len(c['frames']) / checks)}
        for c in ordered
    ]


def _analyze_capture(
    capture: cv2.VideoCapture, detect_people: DetectPeople, detect_tables: Optional[DetectTables] = None
) -> Dict[str, Any]:
    fps = capture.get(cv2.CAP_PROP_FPS) or 0
    if not 1 <= fps <= 240:
        fps = 30.0  # algunos contenedores no informan los fps
    max_frames = int(THERMAL_MAX_SECONDS * fps)
    total = int(capture.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    seconds = min(total, max_frames) / fps if total > 0 else THERMAL_MAX_SECONDS
    # MOG2 ve ~PROCESS_FPS fotogramas por segundo; las muestras (personas) caen siempre en uno de ellos.
    process_every = max(1, round(fps / PROCESS_FPS))
    # En vídeos largos las muestras se espacian para que no pasen de THERMAL_MAX_SAMPLES.
    step_s = max(THERMAL_DETECT_EVERY_S, seconds / THERMAL_MAX_SAMPLES)
    detect_every = process_every * max(1, round(step_s * fps / process_every))
    expected_samples = max(1, math.ceil(seconds * fps / detect_every))
    # Muestras en las que se buscan mesas, repartidas por todo el vídeo
    table_samples = {round(i * (expected_samples - 1) / max(1, TABLE_CHECKS - 1)) for i in range(TABLE_CHECKS)}
    table_detections: List[List[Person]] = []

    history = int(PROCESS_FPS * 10)  # el fondo recuerda los últimos ~10 s
    subtractor = cv2.createBackgroundSubtractorMOG2(history=history, varThreshold=32, detectShadows=True)
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
    motion = None
    presence = None
    counts: List[int] = []
    snapshots: List[np.ndarray] = []  # calor acumulado (sin normalizar) en cada muestra
    people_timeline: List[Dict[str, Any]] = []
    frames = 0
    motion_frames = 0  # fotogramas sumados al mapa de tránsito

    while frames < max_frames:
        if frames % process_every:
            # grab() avanza sin convertir ni copiar el fotograma: saltarlo cuesta muy poco.
            if not capture.grab():
                break
            frames += 1
            continue
        ok, frame = capture.read()
        if not ok:
            break
        if frame.shape[1] != THERMAL_WIDTH:
            frame = cv2.resize(frame, (THERMAL_WIDTH, round(frame.shape[0] * THERMAL_WIDTH / frame.shape[1])))
        if motion is None:
            motion = np.zeros(frame.shape[:2], np.float32)
            presence = np.zeros(frame.shape[:2], np.float32)

        mask = subtractor.apply(frame)
        # MOG2 marca las sombras con 127: solo cuenta el movimiento real (255).
        mask = cv2.morphologyEx((mask == 255).astype(np.uint8), cv2.MORPH_OPEN, kernel)
        if frames >= fps:  # el primer segundo el fondo aún se está aprendiendo
            motion += mask
            motion_frames += 1

        if frames % detect_every == 0:
            people = detect_people(frame)
            counts.append(len(people))
            fh, fw = frame.shape[:2]
            for x, y, bw, bh, _score in people:
                feet = (int(x + bw / 2), int(min(fh - 1, y + bh)))
                cv2.circle(presence, feet, max(4, int(bw * 0.35)), 1.0, -1)
            if detect_tables is not None and len(counts) - 1 in table_samples:
                table_detections.append(detect_tables(frame))
            snapshots.append(cv2.resize(motion, TIMELINE_GRID[::-1], interpolation=cv2.INTER_AREA))
            people_timeline.append({
                't': round(frames / fps, 2),
                # Cajas normalizadas 0-1 (x, y, ancho, alto): los pies están en (x + w/2, y + h).
                'people': [[round(x / fw, 3), round(y / fh, 3), round(bw / fw, 3), round(bh / fh, 3)]
                           for x, y, bw, bh, _score in people],
            })
        frames += 1

    if motion is None:
        raise ValueError('El archivo no contiene un vídeo legible.')
    if frames < fps * 2:
        raise ValueError('El vídeo es demasiado corto: se necesitan al menos 2 segundos.')

    motion = cv2.GaussianBlur(motion / max(1, motion_frames), (0, 0), MOTION_SIGMA)
    presence = cv2.GaussianBlur(presence / max(1, len(counts)), (0, 0), PRESENCE_SIGMA)
    transit = _zone_shares(motion)
    occupancy = _zone_shares(presence)
    heat = _normalize(motion)
    # Cada instantánea se escala con el máximo de la última: el calor crece durante la reproducción.
    final_peak = float(cv2.GaussianBlur(snapshots[-1], (0, 0), 0.8).max()) if snapshots else 0.0
    heat_timeline = [
        np.clip(np.round(cv2.GaussianBlur(snap, (0, 0), 0.8) / final_peak * 100), 0, 100).astype(int).tolist()
        if final_peak > 0 else np.zeros(TIMELINE_GRID, int).tolist()
        for snap in snapshots
    ]
    background = subtractor.getBackgroundImage()
    if background is None or background.shape != (*heat.shape, 3):
        background = np.zeros((*heat.shape, 3), np.uint8)

    tables = merge_tables(table_detections, motion.shape[1], motion.shape[0])
    image = _render(background, motion, transit, tables)

    return {
        'duration_s': round(frames / fps, 1),
        'frames_analyzed': frames,
        'samples': len(counts),
        'people_avg': round(float(np.mean(counts)), 1) if counts else 0.0,
        'people_peak': max(counts, default=0),
        # Porcentaje medio del encuadre en movimiento: distingue un salón tranquilo de uno con mucho paso.
        'activity_pct': round(float((motion > 0.02).mean()) * 100, 1),
        'zone_transit': transit,
        'zone_occupancy': occupancy,
        'hottest_zone': max(transit, key=transit.get) if any(transit.values()) else '',
        'heat_grid': np.round(cv2.resize(heat, THERMAL_GRID[::-1], interpolation=cv2.INTER_AREA), 3).tolist(),
        'timeline_step_s': round(detect_every / fps, 3),
        'heat_timeline': heat_timeline,
        'people_timeline': people_timeline,
        'frame_aspect': round(motion.shape[1] / motion.shape[0], 4),
        'tables': tables,
        'tables_checked': len(table_detections),
        'heatmap_image': 'data:image/jpeg;base64,' + base64.b64encode(image).decode('ascii'),
    }


def thermal_bytes(
    raw: bytes, filename: str, detect_people: DetectPeople, detect_tables: Optional[DetectTables] = None
) -> Dict[str, Any]:
    """Analiza un vídeo y devuelve el reparto de tránsito/ocupación por zona y el mapa térmico.

    `detect_people(frame)` / `detect_tables(frame)` devuelven las personas / mesas de un fotograma
    (las aporta main.py con YOLOX); sin `detect_tables` no se buscan mesas.

    Raises:
        ValueError: si el formato no es de vídeo, el archivo no se puede leer o es muy corto.
    """
    suffix = os.path.splitext(filename or '')[1].lower()
    if suffix not in VIDEO_SUFFIXES:
        raise ValueError('Formato no permitido: usa un vídeo MP4, WebM, MOV, AVI o MKV.')

    started = time.perf_counter()
    # OpenCV lee vídeos desde un archivo, no desde memoria.
    handle, path = tempfile.mkstemp(suffix=suffix)
    try:
        with os.fdopen(handle, 'wb') as tmp:
            tmp.write(raw)
        capture = cv2.VideoCapture(path)
        try:
            if not capture.isOpened():
                raise ValueError('No se pudo abrir el vídeo: el archivo está dañado o el códec no es compatible.')
            result = _analyze_capture(capture, detect_people, detect_tables)
        finally:
            capture.release()
    finally:
        os.remove(path)

    result['elapsed_s'] = round(time.perf_counter() - started, 1)
    result['method'] = (
        f'OpenCV: sustracción de fondo MOG2 a {PROCESS_FPS:.0f} fps (tránsito) + YOLOX-S '
        '(fotograma ampliado a 960 px: foto completa a 416 px + mosaico) para la ocupación'
    )
    return result
