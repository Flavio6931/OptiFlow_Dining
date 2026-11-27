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
convención que el resto del análisis) y se dibuja sobre el fondo aprendido por MOG2. Ese fondo
quita a quien camina, pero no a los clientes que siguen sentados: el salón se deja nítido y solo se
pixelan las personas detectadas al final del vídeo, para que nadie sea reconocible en el informe.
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
THERMAL_MAX_SAMPLES: int = 90  # ...pero como mucho 90 por vídeo (~0,45 s cada una en modo preciso)
THERMAL_GRID: Tuple[int, int] = (36, 64)  # filas × columnas del mapa guardado para comparar
# Línea de tiempo para el reproductor: el calor acumulado hasta cada muestra, en enteros 0-100.
# 45 × 80 celdas (8 px a 640 de ancho): bastante detalle para que no se vea borroso al ampliarlo.
TIMELINE_GRID: Tuple[int, int] = (45, 80)
MOTION_SIGMA: float = 5.0  # suavizado del mapa de tránsito (px a 640 de ancho): poco, para que se vea nítido
TABLE_CHECKS: int = 10  # fotogramas en los que se buscan mesas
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


# Privacidad sin emborronar el salón: el fondo se ve nítido y solo se pixelan las personas que
# siguen en él al final del vídeo (el fondo de MOG2 recuerda los últimos ~10 s).
PRIVACY_BLOCK: int = 10  # tamaño (px) de los bloques con que se pixela a cada persona
PRIVACY_MARGIN: float = 0.15  # la caja de cada persona se amplía un 15 % para tapar bien
BACKGROUND_MEMORY_S: float = 10.0
HEAT_MIN: float = 0.04  # por debajo de este calor no se tiñe el salón


def _pixelate(image: np.ndarray, boxes: List[Person]) -> np.ndarray:
    """Copia de `image` con cada caja (x, y, ancho, alto en px) pixelada: no se reconoce a nadie."""
    out = image.copy()
    h, w = out.shape[:2]
    for x, y, bw, bh, *_ in boxes:
        mx, my = bw * PRIVACY_MARGIN, bh * PRIVACY_MARGIN
        x0, y0 = max(0, int(x - mx)), max(0, int(y - my))
        x1, y1 = min(w, int(x + bw + mx)), min(h, int(y + bh + my))
        if x1 - x0 < 2 or y1 - y0 < 2:
            continue
        region = out[y0:y1, x0:x1]
        small = cv2.resize(region, (max(1, (x1 - x0) // PRIVACY_BLOCK), max(1, (y1 - y0) // PRIVACY_BLOCK)),
                           interpolation=cv2.INTER_AREA)
        out[y0:y1, x0:x1] = cv2.resize(small, (x1 - x0, y1 - y0), interpolation=cv2.INTER_NEAREST)
    return out


def _render(background: np.ndarray, heat: np.ndarray, shares: Dict[str, float], people: Optional[List[Person]] = None) -> bytes:
    """Mapa térmico (escala JET: azul = poco tránsito, rojo = mucho) sobre el salón, con las personas pixeladas."""
    h, w = heat.shape
    background = _pixelate(background, people or [])
    color = cv2.applyColorMap((heat * 255).astype(np.uint8), cv2.COLORMAP_JET)
    # Opacidad según el calor: las zonas sin tránsito dejan ver el salón nítido.
    alpha = np.where(heat >= HEAT_MIN, 0.25 + 0.6 * np.power(heat, 0.7), 0)[..., None]
    image = (background * (1 - alpha) + color * alpha).astype(np.uint8)
    # Franja oscura bajo las etiquetas (los vídeos de cámaras suelen llevar texto en esa zona)
    image[:38] = (image[:38] * 0.35).astype(np.uint8)

    hottest = max(shares, key=shares.get) if any(shares.values()) else None
    for x in (w // 3, 2 * w // 3):
        cv2.line(image, (x, 0), (x, h), (255, 255, 255), 1, cv2.LINE_AA)
    for i, zone in enumerate(ZONES):
        label = f'ZONA {zone}  {shares[zone]:.0f}%'
        org = (10 + i * (w // 3), 26)
        cv2.putText(image, label, org, cv2.FONT_HERSHEY_SIMPLEX, 0.62, (0, 0, 0), 4, cv2.LINE_AA)
        text_color = (61, 123, 255) if zone == hottest else (255, 255, 255)
        cv2.putText(image, label, org, cv2.FONT_HERSHEY_SIMPLEX, 0.62, text_color, 2, cv2.LINE_AA)

    ok, encoded = cv2.imencode('.jpg', image, [int(cv2.IMWRITE_JPEG_QUALITY), 85])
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
    # En vídeos largos las muestras se espacian para que el análisis no pase de ~1 minuto.
    step_s = max(THERMAL_DETECT_EVERY_S, seconds / THERMAL_MAX_SAMPLES)
    detect_every = max(1, round(step_s * fps))
    expected_samples = max(1, int(seconds / step_s))
    table_every = max(1, expected_samples // TABLE_CHECKS)  # cada cuántas muestras se buscan mesas
    table_detections: List[List[Person]] = []

    subtractor = cv2.createBackgroundSubtractorMOG2(history=int(fps * 10), varThreshold=32, detectShadows=True)
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
    motion = None
    presence = None
    counts: List[int] = []
    snapshots: List[np.ndarray] = []  # calor acumulado (sin normalizar) en cada muestra
    people_timeline: List[Dict[str, Any]] = []
    recent_people: List[List[Person]] = []  # personas de las últimas muestras, para pixelarlas
    memory = max(1, math.ceil(BACKGROUND_MEMORY_S / step_s))
    frames = 0

    while frames < max_frames:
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

        if frames % detect_every == 0:
            people = detect_people(frame)
            counts.append(len(people))
            recent_people = [*recent_people[-(memory - 1):], people] if memory > 1 else [people]
            fh, fw = frame.shape[:2]
            for x, y, bw, bh, _score in people:
                feet = (int(x + bw / 2), int(min(fh - 1, y + bh)))
                cv2.circle(presence, feet, max(4, int(bw * 0.35)), 1.0, -1)
            if detect_tables is not None and len(counts) % table_every == 1 % table_every:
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

    motion = cv2.GaussianBlur(motion / frames, (0, 0), MOTION_SIGMA)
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
        'tables': merge_tables(table_detections, motion.shape[1], motion.shape[0]),
        'tables_checked': len(table_detections),
        'heatmap_image': 'data:image/jpeg;base64,' + base64.b64encode(_render(background, heat, transit, [p for sample in recent_people for p in sample])).decode('ascii'),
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
        'OpenCV: sustracción de fondo MOG2 (tránsito) + YOLOX-S en modo preciso '
        '(fotograma ampliado a 960 px + mosaico) para la ocupación'
    )
    return result
