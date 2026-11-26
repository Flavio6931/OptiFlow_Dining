"""Mapa térmico: franjas horarias, niveles por zona, subida de vídeos e informe para meseros."""
from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse

from ..models import CameraCalibration, TableState, ThermalAnalysis, Zone
from ..services import ServiceUnavailable
from ..table_occupancy import classify_tables
from ..thermal import CRITICAL_SHARE, MIN_ACTIVITY_PCT, slot_for, summarize, waiter_tips, zone_levels, SLOTS_BY_KEY
from .base import NO_STORAGE, OperationalTestCase

LOCAL = ZoneInfo('America/Guayaquil')
HEATMAP = 'data:image/jpeg;base64,/9j/AA=='
THERMAL_RESULT = {
    'duration_s': 16.5,
    'people_avg': 9.0,
    'people_peak': 13,
    'activity_pct': 44.6,
    'zone_transit': {'A': 2.0, 'B': 49.0, 'C': 49.0},
    'zone_occupancy': {'A': 5.0, 'B': 42.0, 'C': 53.0},
    'hottest_zone': 'B',
    'heat_grid': [[0.0]],
    'heatmap_image': HEATMAP,
    'elapsed_s': 5.7,
    'timeline_step_s': 0.5,
    'heat_timeline': [[[0, 50]], [[10, 100]]],
    # Personas con los pies junto a la Mesa 01 (nodo 1,1: punto aproximado 0,3 · 0,3)
    'people_timeline': [
        {'t': 0.0, 'people': [[0.28, 0.1, 0.04, 0.2], [0.3, 0.12, 0.04, 0.18]]},
        {'t': 0.5, 'people': [[0.28, 0.1, 0.04, 0.2]]},
    ],
}


def _route(path, congested=()):
    return 200, {'path': list(path), 'distance': len(path) - 1, 'congested_nodes': list(congested)}


class SlotAndLevelTests(TestCase):
    """Reglas del informe sin base de datos ni servicios."""

    def test_slot_for_each_hour_range(self):
        cases = {6: 'desayuno', 10: 'desayuno', 11: 'almuerzo', 14: 'almuerzo', 15: 'tarde', 17: 'tarde',
                 18: 'cena', 21: 'cena', 22: None, 2: None, 5: None}
        for hour, slot in cases.items():
            with self.subTest(hour=hour):
                self.assertEqual(slot_for(datetime(2026, 11, 26, hour, 30, tzinfo=LOCAL)), slot)

    def test_zone_levels_use_share_of_transit(self):
        levels = zone_levels({'A': 10, 'B': 40, 'C': CRITICAL_SHARE + 5}, activity_pct=30)
        self.assertEqual(levels, {'A': 'normal', 'B': 'moderada', 'C': 'critica'})

    def test_quiet_video_never_marks_zones(self):
        """Si casi no hay movimiento, un reparto desigual no indica congestión."""
        levels = zone_levels({'A': 0, 'B': 0, 'C': 100}, activity_pct=MIN_ACTIVITY_PCT - 1)
        self.assertEqual(set(levels.values()), {'normal'})


class ThermalReportTests(OperationalTestCase):
    """Subida de vídeos (gerente) e informe por franja (todo el personal)."""

    def _upload(self, user, name='salon.mp4', recorded_at='2026-11-26T13:30', **extra):
        self.client.force_login(user)
        video = SimpleUploadedFile(name, b'video', content_type='video/mp4')
        return self.client.post(reverse('api_thermal'), {'file': video, 'recorded_at': recorded_at, **extra})

    def _analysis(self, slot='almuerzo', transit=None, duration=10.0, activity=40.0):
        return ThermalAnalysis.objects.create(
            user=self.manager, filename='v.mp4', slot=slot, duration_s=duration, activity_pct=activity,
            recorded_at=datetime(2026, 11, 26, 13, 0, tzinfo=LOCAL),
            zone_transit=transit or {'A': 10, 'B': 60, 'C': 30}, zone_occupancy={'A': 30, 'B': 40, 'C': 30},
            hottest_zone='B', heatmap_data=HEATMAP,
        )

    @patch('core.views.optional_upload_s3', return_value={**NO_STORAGE, 'storage': 's3', 'key': 'optiflow/analisis/x.jpg'})
    @patch('core.views.analyze_thermal_video', return_value=(200, THERMAL_RESULT))
    def test_manager_upload_saves_analysis_in_its_slot_and_archives_heatmap(self, mocked_thermal, mocked_s3):
        response = self._upload(self.manager)
        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertEqual(data['slot'], 'almuerzo')
        self.assertTrue(data['aws_saved'])
        analysis = ThermalAnalysis.objects.get()
        self.assertEqual(analysis.slot, 'almuerzo')
        self.assertEqual(analysis.hottest_zone, 'B')
        self.assertEqual(analysis.s3_key, 'optiflow/analisis/x.jpg')
        self.assertEqual(mocked_thermal.call_args.args[0], 'salon.mp4')
        mocked_s3.assert_called_once()
        self.assertEqual(mocked_s3.call_args.args[2], 'image/jpeg')

    def test_waiter_cannot_upload_videos(self):
        self.assertEqual(self._upload(self.waiter).status_code, 403)
        self.assertFalse(ThermalAnalysis.objects.exists())

    def test_rejects_non_video_and_bad_date(self):
        self.assertEqual(self._upload(self.manager, name='foto.jpg').status_code, 400)
        self.assertEqual(self._upload(self.manager, recorded_at='ayer').status_code, 400)

    @patch('core.views.analyze_thermal_video', side_effect=ServiceUnavailable('caído'))
    def test_vision_service_down_returns_503(self, _mocked):
        self.assertEqual(self._upload(self.manager).status_code, 503)

    def test_summary_weights_by_video_duration(self):
        self._analysis(transit={'A': 0, 'B': 100, 'C': 0}, duration=30)
        self._analysis(transit={'A': 100, 'B': 0, 'C': 0}, duration=10)
        summary = summarize(ThermalAnalysis.objects.filter(slot='almuerzo'))
        self.assertEqual(summary['transit']['B'], 75.0)
        self.assertEqual(summary['hottest_zone'], 'B')
        self.assertEqual(summary['hottest_level'], 'critica')
        self.assertEqual(summary['count'], 2)

    @patch('core.thermal.calculate_route')
    def test_waiter_sees_report_with_detours_for_hot_zone(self, mocked_route):
        """La zona crítica se pide como 'critica' al servicio de rutas y aparece el desvío recomendado."""
        self._analysis()

        def fake_route(payload):
            if payload['destination'] == 'mesa06' and payload['avoid_congestion']:
                return _route(['0,2', '0,3', '1,3', '2,3'])
            if payload['destination'] == 'mesa06':
                return _route(['0,2', '1,2', '2,2', '2,3'], congested=['2,2'])
            return _route(['0,2', '1,2'])

        mocked_route.side_effect = fake_route
        self.client.force_login(self.waiter)
        response = self.client.get(reverse('thermal'), {'franja': 'almuerzo'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(mocked_route.call_args.args[0]['zone_levels']['B'], 'critica')
        self.assertContains(response, 'Zona más transitada')
        self.assertContains(response, 'Mesa 06: toma la ruta alternativa que evita el pasillo central de la Zona B')
        self.assertNotContains(response, 'thermal-upload-form')  # solo el gerente sube vídeos

    @patch('core.thermal.calculate_route', side_effect=ServiceUnavailable('caído'))
    def test_report_still_renders_if_routing_is_down(self, _mocked):
        self._analysis()
        self.client.force_login(self.manager)
        response = self.client.get(reverse('thermal'), {'franja': 'almuerzo'})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'El microservicio de rutas no responde')
        self.assertContains(response, 'thermal-upload-form')

    def test_empty_slot_shows_guidance(self):
        self.client.force_login(self.manager)
        response = self.client.get(reverse('thermal'), {'franja': 'desayuno'})
        self.assertContains(response, 'Aún no hay vídeos analizados en el desayuno')

    def test_tips_name_hot_zone_and_calm_zones(self):
        self._analysis()
        summary = summarize(ThermalAnalysis.objects.filter(slot='almuerzo'))
        tips = waiter_tips(summary, {'available': True, 'rows': []}, SLOTS_BY_KEY['almuerzo'])
        self.assertEqual(tips[0], 'En el almuerzo la Zona B concentra el 60 % del tránsito: es la zona más afectada.')
        self.assertTrue(any('Zona A, Zona C' in t for t in tips))

    def test_tips_group_tables_with_the_same_detour(self):
        self._analysis()
        summary = summarize(ThermalAnalysis.objects.filter(slot='almuerzo'))
        row = {'changed': True, 'extra': 2, 'avoids': ['B', 'C']}
        routes = {'available': True, 'rows': [{**row, 'table': 'Mesa 03'}, {**row, 'table': 'Mesa 07'}]}
        tips = waiter_tips(summary, routes, SLOTS_BY_KEY['almuerzo'])
        self.assertIn(
            'Mesas 03 y 07: toma la ruta alternativa que evita el pasillo central de las Zonas B y C (2 tramos más).',
            tips,
        )

    def test_corridor_names_the_aisle_used(self):
        from ..thermal import _corridor

        layout = {'rows': 5}
        self.assertEqual(_corridor(['0,2', '1,2', '2,2', '2,3'], layout), 'pasillo central')
        self.assertEqual(_corridor(['0,2', '0,1', '0,0', '1,0', '2,0', '2,1'], layout), 'pasillo superior')
        self.assertEqual(_corridor(['0,2', '0,3', '0,4', '1,4', '2,4', '2,3'], layout), 'pasillo inferior')


class SlotAndTableUploadTests(OperationalTestCase):
    """Franja según la hora, horario de servicio y actualización del plano de mesas."""

    def _post(self, **data):
        self.client.force_login(self.manager)
        video = SimpleUploadedFile('salon.mp4', b'video', content_type='video/mp4')
        return self.client.post(reverse('api_thermal'), {'file': video, **data})

    @patch('core.views.optional_upload_s3', return_value=NO_STORAGE)
    @patch('core.views.analyze_thermal_video', return_value=(200, THERMAL_RESULT))
    def test_hour_outside_chosen_slot_goes_to_its_own_slot(self, _thermal, _s3):
        response = self._post(fecha='2026-11-26', hora='16:30', franja='almuerzo')
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()['slot'], 'tarde')
        self.assertIn('pertenece a tarde', response.json()['slot_note'])
        self.assertEqual(ThermalAnalysis.objects.get().slot, 'tarde')

    @patch('core.views.analyze_thermal_video')
    def test_closed_hours_are_rejected_before_analyzing(self, mocked_thermal):
        response = self._post(fecha='2026-11-26', hora='23:15', franja='cena')
        self.assertEqual(response.status_code, 400)
        self.assertIn('el restaurante está cerrado', response.json()['error'])
        mocked_thermal.assert_not_called()

    @patch('core.views.optional_upload_s3', return_value=NO_STORAGE)
    @patch('core.views.analyze_thermal_video', return_value=(200, THERMAL_RESULT))
    def test_upload_with_apply_updates_tables_and_zones(self, _thermal, _s3):
        response = self._post(fecha='2026-11-26', hora='13:00', franja='almuerzo', aplicar='1')
        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertTrue(data['applied'])
        self.assertEqual(len(data['heat_timeline']), 2)
        mesa01 = next(t for t in data['tables'] if t['table'] == 'mesa01')
        self.assertEqual(mesa01['state'], 'ocupada')
        self.assertEqual(TableState.objects.get(code='mesa01').state, 'ocupada')
        self.assertEqual(TableState.objects.get(code='mesa08').state, 'disponible')
        # B y C tienen el 49 % del tránsito: críticas; A (2 %) vuelve a normal
        self.assertEqual(Zone.objects.get(code='B').level, 'critica')
        self.assertEqual(Zone.objects.get(code='A').level, 'normal')

    @patch('core.views.optional_upload_s3', return_value=NO_STORAGE)
    @patch('core.views.analyze_thermal_video', return_value=(200, THERMAL_RESULT))
    def test_upload_without_apply_leaves_the_floor_alone(self, _thermal, _s3):
        TableState.objects.filter(code='mesa01').update(state='disponible')
        response = self._post(fecha='2026-11-26', hora='13:00')
        self.assertFalse(response.json()['applied'])
        self.assertEqual(TableState.objects.get(code='mesa01').state, 'disponible')
        self.assertEqual(ThermalAnalysis.objects.get().table_states['mesa01']['state'], 'ocupada')

    def test_calibration_validates_and_merges_points(self):
        self.client.force_login(self.manager)
        url = reverse('api_thermal_calibration')
        bad_table = self.client.post(url, {'points': {'mesa99': [0.5, 0.5]}}, content_type='application/json')
        self.assertEqual(bad_table.status_code, 400)
        outside = self.client.post(url, {'points': {'mesa01': [1.5, 0.5]}}, content_type='application/json')
        self.assertEqual(outside.status_code, 400)
        ok = self.client.post(url, {'points': {'mesa01': [0.7, 0.8]}}, content_type='application/json')
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(CameraCalibration.current().points, {'mesa01': [0.7, 0.8]})
        self.client.force_login(self.waiter)
        denied = self.client.post(url, {'points': {'mesa01': [0.1, 0.1]}}, content_type='application/json')
        self.assertEqual(denied.status_code, 403)

    def test_apply_recomputes_tables_with_new_calibration(self):
        analysis = ThermalAnalysis.objects.create(
            user=self.manager, filename='v.mp4', slot='almuerzo', duration_s=10, activity_pct=30,
            recorded_at=datetime(2026, 11, 26, 13, 0, tzinfo=LOCAL), zone_transit={'A': 30, 'B': 35, 'C': 35},
            people_timeline=THERMAL_RESULT['people_timeline'],
        )
        # La Mesa 05 se ubica justo donde están las personas: ella queda ocupada y la 01, libre
        CameraCalibration.objects.create(pk=1, points={'mesa05': [0.3, 0.3], 'mesa01': [0.9, 0.9]})
        self.client.force_login(self.manager)
        response = self.client.post(reverse('api_thermal_apply', args=[analysis.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(TableState.objects.get(code='mesa05').state, 'ocupada')
        self.assertEqual(TableState.objects.get(code='mesa01').state, 'disponible')
        analysis.refresh_from_db()
        self.assertTrue(analysis.applied_to_floor)


class TableOccupancyTests(TestCase):
    """Reglas de ocupación por mesa sin servicios."""

    POINTS = {'m1': (0.2, 0.5), 'm2': (0.8, 0.5)}

    @staticmethod
    def _sample(*feet):
        # caja de 0,04 × 0,2 cuyos pies quedan en el punto dado
        return {'people': [[x - 0.02, y - 0.2, 0.04, 0.2] for x, y in feet]}

    def test_presence_decides_occupied_active_or_available(self):
        timeline = [
            self._sample((0.2, 0.5)),
            self._sample((0.2, 0.5), (0.8, 0.5)),
            self._sample((0.21, 0.5)),
            self._sample(),
        ]
        states = classify_tables(timeline, self.POINTS)
        self.assertEqual(states['m1']['state'], 'ocupada')  # 3 de 4 muestras
        self.assertEqual(states['m2']['state'], 'activa')  # 1 de 4: alguien pasó o atendió
        self.assertEqual(classify_tables([self._sample()], self.POINTS)['m1']['state'], 'disponible')

    def test_people_far_from_every_table_are_not_assigned(self):
        states = classify_tables([self._sample((0.5, 0.05))], self.POINTS)
        self.assertEqual({s['state'] for s in states.values()}, {'disponible'})
