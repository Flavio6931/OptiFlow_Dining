"""Pruebas unitarias del microservicio de visión (YOLOX con mosaico de recortes)."""
import unittest
from unittest.mock import patch

import cv2
import numpy as np

from services.vision import main
from services.vision.main import _drop_partial_duplicates, _tile_origins, analyze_bytes, detect_bytes


def _jpeg(image: np.ndarray) -> bytes:
    ok, encoded = cv2.imencode('.jpg', image)
    assert ok
    return encoded.tobytes()


class VisionServiceTests(unittest.TestCase):
    """Pruebas unitarias del microservicio de visión."""

    def test_yolox_model_is_loaded(self):
        """El modelo YOLOX del repositorio debe cargarse; si no, se usaría el detector antiguo."""
        self.assertIsNotNone(main.YOLOX_NET)
        self.assertEqual(main.health()['dnn_model'], 'YOLOX-S')

    def test_tiles_cover_axis_with_overlap(self):
        """Los recortes cubren todo el eje y vecinos se solapan al menos TILE_OVERLAP."""
        for length in (1280, 1600, 2000):
            for size, overlap in main.TILE_LEVELS:
                starts = _tile_origins(length, size, overlap)
                self.assertEqual(starts[0], 0)
                self.assertEqual(starts[-1] + size, length)
                for a, b in zip(starts, starts[1:]):
                    self.assertGreaterEqual(a + size - b, overlap)

    def test_small_axis_uses_single_tile(self):
        self.assertEqual(_tile_origins(500, 640, 160), [0])

    def test_partial_duplicate_is_dropped(self):
        """Un trozo de la misma persona (anchura parecida) dentro de su caja no cuenta dos veces."""
        boxes = [[100, 100, 80, 200], [102, 100, 76, 90]]
        self.assertEqual(_drop_partial_duplicates(boxes, [0.9, 0.6], np.array([0, 1])), [0])

    def test_narrow_person_behind_is_kept(self):
        """Una persona lejana dentro de la caja de otra cercana, pero mucho más estrecha, se conserva."""
        boxes = [[100, 100, 200, 300], [150, 110, 40, 90]]
        kept = _drop_partial_duplicates(boxes, [0.9, 0.6], np.array([0, 1]))
        self.assertEqual(sorted(kept), [0, 1])

    def test_invalid_image_raises(self):
        with self.assertRaises(ValueError):
            analyze_bytes(b'no es una imagen')

    def test_empty_scene_keeps_response_contract(self):
        """Una foto sin personas devuelve 0 y la misma estructura que espera Django."""
        result = analyze_bytes(_jpeg(np.full((900, 1600, 3), 200, dtype=np.uint8)))
        self.assertEqual(result['people_count'], 0)
        self.assertEqual(result['zone_counts'], {'A': 0, 'B': 0, 'C': 0})
        self.assertTrue(result['annotated_image'].startswith('data:image/jpeg;base64,'))
        self.assertIn('YOLOX', result['method'])
        # La imagen anotada se devuelve como máximo a MAX_DIMENSION de lado.
        import base64
        annotated = cv2.imdecode(
            np.frombuffer(base64.b64decode(result['annotated_image'].split(',', 1)[1]), np.uint8),
            cv2.IMREAD_COLOR,
        )
        self.assertEqual(max(annotated.shape[:2]), main.MAX_DIMENSION)


class LiveDetectionTests(unittest.TestCase):
    """Detección rápida de la cámara en vivo (POST /detect)."""

    def test_live_frame_returns_normalized_boxes_without_image(self):
        result = detect_bytes(_jpeg(np.full((540, 960, 3), 200, dtype=np.uint8)))
        self.assertEqual(result['people_count'], 0)
        self.assertEqual(result['boxes'], [])
        self.assertEqual(result['zone_counts'], {'A': 0, 'B': 0, 'C': 0})
        self.assertNotIn('annotated_image', result)
        self.assertIn('en vivo', result['method'])
        self.assertEqual(result['mode'], main.LIVE_DEFAULT_MODE)
        self.assertIsInstance(result['elapsed_ms'], int)

    def test_live_mode_uses_fewer_tiles(self):
        """En vivo solo hay un nivel de mosaico y no se amplía el fotograma."""
        self.assertEqual(len(main.LIVE_TILE_LEVELS), 1)
        self.assertLess(len(main.LIVE_TILE_LEVELS), len(main.TILE_LEVELS))
        self.assertLessEqual(main.LIVE_MAX_DIMENSION, main.DETECT_MAX_DIMENSION)

    def test_each_live_mode_uses_its_input_size_and_tiles(self):
        calls = []
        original = main._detect_yolox
        main._detect_yolox = lambda image, levels, input_size: calls.append((input_size, levels)) or ([], [])
        try:
            frame = _jpeg(np.zeros((540, 960, 3), dtype=np.uint8))
            for mode in ('rapido', 'normal', 'preciso'):
                self.assertEqual(detect_bytes(frame, mode)['mode'], mode)
            # Un modo desconocido no falla: usa el de por defecto
            self.assertEqual(detect_bytes(frame, 'turbo')['mode'], main.LIVE_DEFAULT_MODE)
        finally:
            main._detect_yolox = original
        self.assertEqual(calls[:3], [main.LIVE_MODES[m] for m in ('rapido', 'normal', 'preciso')])
        self.assertLess(main.LIVE_MODES['rapido'][0], main.YOLOX_INPUT)

    def test_smaller_input_size_still_decodes_boxes(self):
        """La red acepta entradas menores que 640; la rejilla debe coincidir con su salida."""
        region = np.full((416, 416, 3), 114, dtype=np.uint8)
        boxes, scores = main._yolox_people(region, 416)
        self.assertEqual(boxes.shape[1] if len(boxes) else 4, 4)
        self.assertEqual(len(main._yolox_grid(416)[0]), sum((416 // s) ** 2 for s in main.YOLOX_STRIDES))

    def test_live_boxes_are_normalized(self):
        """Las cajas que se devuelven quedan dentro de 0-1 aunque la detección se salga del borde."""
        fake = [(950.0, 530.0, 40.0, 40.0, 0.9)]
        original = main._detect_people
        main._detect_people = lambda image, **_kwargs: (fake, 'prueba en vivo')
        try:
            result = detect_bytes(_jpeg(np.zeros((540, 960, 3), dtype=np.uint8)))
        finally:
            main._detect_people = original
        x, y, w, h, score = result['boxes'][0]
        self.assertAlmostEqual(x, 950 / 960, places=3)
        self.assertAlmostEqual(y, 530 / 540, places=3)
        self.assertEqual(score, 0.9)
        self.assertEqual(result['zone_counts']['C'], 1)



class ThermalMapTests(unittest.TestCase):
    """Mapa térmico de vídeos (thermal.py) con un vídeo sintético y sin detector real."""

    @staticmethod
    def _video(seconds=4, fps=15, x_range=(470, 600)) -> bytes:
        """Fondo fijo con un rectángulo que va y viene dentro de x_range (tercio derecho = Zona C)."""
        import os
        import tempfile

        handle, path = tempfile.mkstemp(suffix='.avi')
        os.close(handle)
        writer = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*'MJPG'), fps, (640, 360))
        span = x_range[1] - x_range[0] - 30
        for i in range(seconds * fps):
            frame = np.full((360, 640, 3), 90, np.uint8)
            cv2.rectangle(frame, (0, 300), (640, 360), (60, 60, 60), -1)
            x = x_range[0] + abs((i * 8) % (2 * span) - span)
            cv2.rectangle(frame, (x, 150), (x + 30, 280), (240, 240, 240), -1)
            writer.write(frame)
        writer.release()
        with open(path, 'rb') as fh:
            raw = fh.read()
        os.remove(path)
        return raw

    def test_movement_in_right_third_makes_zone_c_hottest(self):
        from services.vision.thermal import thermal_bytes

        result = thermal_bytes(self._video(), 'salon.avi', lambda frame: [])
        self.assertEqual(result['hottest_zone'], 'C')
        self.assertGreater(result['zone_transit']['C'], 60)
        self.assertLess(result['zone_transit']['A'], 10)
        self.assertTrue(result['heatmap_image'].startswith('data:image/jpeg;base64,'))
        self.assertEqual(len(result['heat_grid']), 36)
        self.assertEqual(result['people_peak'], 0)
        # Línea de tiempo para el reproductor: una instantánea por muestra y el calor solo crece
        self.assertEqual(len(result['heat_timeline']), result['samples'])
        self.assertEqual((len(result['heat_timeline'][0]), len(result['heat_timeline'][0][0])), (45, 80))
        totals = [sum(map(sum, frame)) for frame in result['heat_timeline']]
        self.assertEqual(totals, sorted(totals))
        self.assertEqual(max(map(max, result['heat_timeline'][-1])), 100)

    def test_people_feet_feed_occupancy(self):
        from services.vision.thermal import thermal_bytes

        person = (40.0, 100.0, 40.0, 120.0, 0.9)  # pies en x=60: tercio izquierdo (Zona A)
        result = thermal_bytes(self._video(), 'salon.avi', lambda frame: [person])
        self.assertEqual(result['people_peak'], 1)
        self.assertGreater(result['zone_occupancy']['A'], 90)
        x, y, w, h = result['people_timeline'][0]['people'][0]
        self.assertAlmostEqual(x + w / 2, 60 / 640, places=2)  # pies normalizados al ancho del fotograma
        self.assertAlmostEqual(y + h, 220 / 360, places=2)

    def test_rejects_non_video_short_and_broken_files(self):
        from services.vision.thermal import thermal_bytes

        with self.assertRaises(ValueError):
            thermal_bytes(b'x', 'foto.jpg', lambda frame: [])
        with self.assertRaises(ValueError):
            thermal_bytes(b'no es un video', 'roto.mp4', lambda frame: [])
        with self.assertRaises(ValueError):
            thermal_bytes(self._video(seconds=1), 'corto.avi', lambda frame: [])

class TableMergeTests(unittest.TestCase):
    """Mesas detectadas en varios fotogramas: se juntan, se filtran y se ordenan."""

    def test_repeated_tables_merge_and_rare_ones_are_dropped(self):
        from services.vision.thermal import merge_tables

        left = (100.0, 100.0, 80.0, 60.0, 0.4)
        right = (400.0, 100.0, 80.0, 60.0, 0.35)
        ghost = (300.0, 300.0, 50.0, 50.0, 0.25)  # aparece una vez y con poca confianza
        frames = [[left, right], [right, (102.0, 98.0, 80.0, 60.0, 0.38)], [left, right, ghost], [left]]
        tables = merge_tables(frames, 640, 360)
        self.assertEqual(len(tables), 2)
        self.assertLess(tables[0]['box'][0], tables[1]['box'][0])  # misma fila: de izquierda a derecha
        self.assertEqual(tables[0]['seen_pct'], 100)

    def test_box_inside_another_is_the_same_table(self):
        from services.vision.thermal import merge_tables

        whole = (100.0, 100.0, 120.0, 80.0, 0.5)
        half = (100.0, 100.0, 60.0, 80.0, 0.45)  # el mosaico cortó la mesa
        tables = merge_tables([[whole], [whole, half], [whole]], 640, 360)
        self.assertEqual(len(tables), 1)

    def test_tables_are_ordered_by_rows(self):
        from services.vision.thermal import merge_tables

        bottom_left = (50.0, 250.0, 80.0, 60.0, 0.6)
        top_right = (450.0, 50.0, 80.0, 60.0, 0.6)
        top_left = (50.0, 55.0, 80.0, 60.0, 0.6)
        tables = merge_tables([[bottom_left, top_right, top_left]], 640, 360)
        xs_ys = [(round(t['box'][0], 2), round(t['box'][1], 2)) for t in tables]
        self.assertEqual(xs_ys, [(0.08, 0.15), (0.7, 0.14), (0.08, 0.69)])


class ThermalImageTests(unittest.TestCase):
    """Imagen del informe: térmica de punta a punta, como el mapa de calor de un partido."""

    @staticmethod
    def _decode(jpeg: bytes) -> np.ndarray:
        return cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)

    def _hot_spot(self) -> np.ndarray:
        heat = np.zeros((360, 640), np.float32)
        cv2.circle(heat, (500, 250), 25, 1.0, -1)
        return heat

    def test_whole_frame_is_thermal_with_a_red_hot_spot(self):
        from services.vision.thermal import RENDER_WIDTH, _render

        background = np.full((360, 640, 3), 128, np.uint8)
        image = self._decode(_render(background, self._hot_spot(), {'A': 10.0, 'B': 20.0, 'C': 70.0}))
        self.assertEqual(image.shape[1], RENDER_WIDTH)
        cold = image[400:, 40:200].reshape(-1, 3).mean(axis=0)  # sin tránsito: verde (BGR)
        self.assertGreater(cold[1], cold[2])
        self.assertGreater(cold[1], cold[0])
        hot = image[500, 1000]  # (500, 250) a 640 px de ancho → (1000, 500) a 1280
        self.assertGreater(int(hot[2]), int(hot[1]))  # mucho tránsito: rojo

    def test_salon_colors_are_replaced_by_the_thermal_scale(self):
        from services.vision.thermal import _render

        background = np.zeros((360, 640, 3), np.uint8)
        background[:, :] = (255, 0, 0)  # salón azul: en la imagen no debe quedar nada azul
        image = self._decode(_render(background, self._hot_spot(), {'A': 33.0, 'B': 33.0, 'C': 34.0}))
        below_band = image[90:].reshape(-1, 3).astype(int)
        self.assertFalse(np.any((below_band[:, 0] > below_band[:, 1] + 40) & (below_band[:, 0] > below_band[:, 2] + 40)))

    def test_detections_are_sampled_and_tables_checked_a_few_times(self):
        from services.vision import thermal

        calls = {'people': 0, 'tables': 0}

        def people(frame):
            calls['people'] += 1
            return []

        def tables(frame):
            calls['tables'] += 1
            return []

        with patch.object(thermal, 'THERMAL_MAX_SAMPLES', 4):
            result = thermal.thermal_bytes(ThermalMapTests._video(seconds=6), 'salon.avi', people, tables)
        self.assertLessEqual(result['samples'], 5)
        self.assertEqual(calls['people'], result['samples'])
        self.assertLessEqual(calls['tables'], thermal.TABLE_CHECKS)
        self.assertGreaterEqual(calls['tables'], 2)


if __name__ == '__main__':
    unittest.main()
