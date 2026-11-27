"""Mapa térmico: franjas horarias, niveles por zona, subida de vídeos, mesas del vídeo e informe."""
import shutil
import tempfile
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from .. import bottlenecks, layout as layout_module
from ..models import TableState, ThermalAnalysis, Zone
from ..services import ServiceUnavailable
from ..table_occupancy import classify_tables, layout_from_video, regions_from_video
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


VIDEO_TABLES = [
    {'box': [0.25 + 0.14 * (i % 5), 0.2 + 0.4 * (i // 5), 0.1, 0.1], 'score': 0.6, 'seen_pct': 80}
    for i in range(10)
]


class TempLayoutMixin:
    """Las pruebas que cambian el plano trabajan sobre una copia: config/salon.json no se toca."""

    def setUp(self):
        super().setUp()
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        copy = tmp / 'salon.json'
        shutil.copyfile(layout_module.LAYOUT_PATH, copy)
        patcher = patch.object(layout_module, 'LAYOUT_PATH', copy)
        patcher.start()
        self.addCleanup(patcher.stop)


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
        # Dos subidas: el vídeo (en paralelo con el análisis, para volver a verlo) y la imagen del mapa
        self.assertEqual(mocked_s3.call_count, 2)
        by_mime = {c.args[2]: c for c in mocked_s3.call_args_list}
        self.assertEqual(set(by_mime), {'image/jpeg', 'video/mp4'})
        self.assertEqual(by_mime['video/mp4'].args[1:4], ('salon.mp4', 'video/mp4', 'analisis/videos'))
        self.assertEqual(analysis.video_key, 'optiflow/analisis/x.jpg')  # el simulacro devuelve la misma clave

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


class SlotAndTableUploadTests(TempLayoutMixin, OperationalTestCase):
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

    @patch('core.views.optional_upload_s3', return_value=NO_STORAGE)
    @patch('core.views.analyze_thermal_video', return_value=(200, {**THERMAL_RESULT, 'tables': VIDEO_TABLES}))
    def test_tables_come_from_the_video_and_rebuild_the_floor_plan(self, _thermal, _s3):
        plan_before = layout_module.get_layout()
        self.assertEqual(len(plan_before['tables']), 8)
        response = self._post(fecha='2026-11-26', hora='13:00', aplicar='1')
        self.assertEqual(response.status_code, 201)
        data = response.json()
        # El plano tenía 8 mesas y el vídeo muestra 10: ahora hay 10
        self.assertTrue(data['tables_from_video'])
        self.assertEqual(data['tables_count'], 10)
        self.assertEqual(len(data['regions']), 10)
        plan = layout_module.get_layout()
        self.assertEqual([t['id'] for t in plan['tables']], [f'mesa{i:02d}' for i in range(1, 11)])
        self.assertEqual(TableState.objects.get(code='mesa01').state, 'ocupada')
        self.assertEqual(TableState.objects.get(code='mesa10').state, 'disponible')
        self.assertEqual(TableState.objects.count(), 10)
        analysis = ThermalAnalysis.objects.get()
        self.assertEqual(len(analysis.layout_before['tables']), 8)
        self.assertTrue(data['can_restore'])

        restored = self.client.post(reverse('api_thermal_restore', args=[analysis.pk]))
        self.assertEqual(restored.status_code, 200)
        self.assertEqual(restored.json()['tables_count'], 8)
        self.assertEqual(layout_module.get_layout(), plan_before)
        # Las mesas 09 y 10 desaparecen y las demás recuperan su estado anterior
        self.assertEqual(TableState.objects.count(), 8)
        self.assertEqual(TableState.objects.get(code='mesa01').state, 'disponible')

    def test_restore_without_previous_plan_is_rejected(self):
        analysis = self._saved_analysis()
        self.client.force_login(self.manager)
        response = self.client.post(reverse('api_thermal_restore', args=[analysis.pk]))
        self.assertEqual(response.status_code, 400)

    def _saved_analysis(self, **extra):
        return ThermalAnalysis.objects.create(
            user=self.manager, filename='v.mp4', slot='almuerzo', duration_s=10, activity_pct=30,
            recorded_at=datetime(2026, 11, 26, 13, 0, tzinfo=LOCAL), zone_transit={'A': 30, 'B': 35, 'C': 35},
            people_timeline=THERMAL_RESULT['people_timeline'], heat_timeline=THERMAL_RESULT['heat_timeline'],
            **extra,
        )

    def test_old_analysis_without_timeline_shows_its_final_map(self):
        analysis = ThermalAnalysis.objects.create(
            user=self.manager, filename='v.mp4', slot='tarde', heat_grid=[[0.0, 0.5], [1.0, 0.25]],
            recorded_at=datetime(2026, 11, 26, 16, 0, tzinfo=LOCAL),
        )
        self.client.force_login(self.waiter)
        data = self.client.get(reverse('api_thermal_detail', args=[analysis.pk])).json()
        self.assertEqual(data['heat_timeline'], [[[0, 50], [100, 25]]])
        self.assertEqual(data['video_url'], '')
        self.assertFalse(data['tables_from_video'])
        self.assertEqual(data['tables_count'], 8)  # las del plano, en posición aproximada

    def test_apply_later_uses_the_tables_of_that_video(self):
        analysis = self._saved_analysis(video_tables=VIDEO_TABLES)
        self.client.force_login(self.manager)
        response = self.client.post(reverse('api_thermal_apply', args=[analysis.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(layout_module.get_layout()['tables']), 10)
        self.assertEqual(TableState.objects.get(code='mesa01').state, 'ocupada')
        analysis.refresh_from_db()
        self.assertTrue(analysis.applied_to_floor)
        self.assertEqual(len(analysis.layout_before['tables']), 8)

    def test_apply_rejects_more_tables_than_the_plan_allows(self):
        too_many = [{'box': [0.01 * i, 0.1, 0.01, 0.01], 'score': 0.9, 'seen_pct': 100} for i in range(70)]
        analysis = self._saved_analysis(video_tables=too_many)
        self.client.force_login(self.manager)
        response = self.client.post(reverse('api_thermal_apply', args=[analysis.pk]))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(len(layout_module.get_layout()['tables']), 8)

    def test_waiter_can_replay_but_not_change_the_plan(self):
        analysis = self._saved_analysis(video_tables=VIDEO_TABLES, video_key='local:optiflow/videos/x.mp4')
        self.client.force_login(self.waiter)
        detail = self.client.get(reverse('api_thermal_detail', args=[analysis.pk]))
        self.assertEqual(detail.status_code, 200)
        data = detail.json()
        self.assertEqual(data['video_url'], reverse('thermal_video', args=[analysis.pk]))
        self.assertEqual(data['heat_timeline'], THERMAL_RESULT['heat_timeline'])
        self.assertEqual(data['regions'][0], {'table': 'mesa01', 'label': 'Mesa 01', 'box': VIDEO_TABLES[0]['box']})
        self.assertEqual(self.client.post(reverse('api_thermal_apply', args=[analysis.pk])).status_code, 403)
        self.assertEqual(self.client.post(reverse('api_thermal_restore', args=[analysis.pk])).status_code, 403)


class ThermalVideoTests(OperationalTestCase):
    """El vídeo de cada análisis se guarda y se puede volver a ver."""

    def setUp(self):
        self.media = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.media, ignore_errors=True)
        override = override_settings(MEDIA_ROOT=self.media)
        override.enable()
        self.addCleanup(override.disable)

    def _analysis(self, key):
        return ThermalAnalysis.objects.create(
            user=self.manager, filename='v.mp4', slot='almuerzo', video_key=key,
            recorded_at=datetime(2026, 11, 26, 13, 0, tzinfo=LOCAL),
        )

    @patch('core.views.analyze_thermal_video', return_value=(200, THERMAL_RESULT))
    def test_upload_keeps_the_video_in_the_local_copy(self, _thermal):
        with patch('core.services._bucket_name', return_value=''):
            self.client.force_login(self.manager)
            video = SimpleUploadedFile('salon.mp4', b'contenido-del-video', content_type='video/mp4')
            response = self.client.post(reverse('api_thermal'), {'file': video, 'fecha': '2026-11-26', 'hora': '13:00'})
        self.assertEqual(response.status_code, 201)
        analysis = ThermalAnalysis.objects.get()
        self.assertTrue(analysis.video_key.startswith('local:optiflow/analisis/videos/'))
        self.assertTrue(analysis.video_key.endswith('.mp4'))
        self.assertEqual(response.json()['video_url'], reverse('thermal_video', args=[analysis.pk]))
        served = self.client.get(response.json()['video_url'])
        self.assertEqual(served.status_code, 200)
        self.assertEqual(b''.join(served.streaming_content), b'contenido-del-video')

    @patch('core.views.analyze_thermal_video', return_value=(400, {'detail': 'El archivo no contiene un vídeo legible.'}))
    def test_failed_analysis_does_not_keep_the_local_copy(self, _thermal):
        with patch('core.services._bucket_name', return_value=''):
            self.client.force_login(self.manager)
            video = SimpleUploadedFile('salon.mp4', b'roto', content_type='video/mp4')
            response = self.client.post(reverse('api_thermal'), {'file': video, 'fecha': '2026-11-26', 'hora': '13:00'})
        self.assertEqual(response.status_code, 400)
        self.assertFalse(ThermalAnalysis.objects.exists())
        self.assertEqual(list((self.media / 'cloud_s3').rglob('*.mp4')), [])

    def test_local_video_supports_range_requests(self):
        path = self.media / 'cloud_s3' / 'optiflow' / 'videos' / 'a.mp4'
        path.parent.mkdir(parents=True)
        path.write_bytes(b'0123456789')
        analysis = self._analysis('local:optiflow/videos/a.mp4')
        self.client.force_login(self.waiter)
        url = reverse('thermal_video', args=[analysis.pk])
        partial = self.client.get(url, HTTP_RANGE='bytes=2-5')
        self.assertEqual(partial.status_code, 206)
        self.assertEqual(partial['Content-Range'], 'bytes 2-5/10')
        self.assertEqual(b''.join(partial.streaming_content), b'2345')
        tail = self.client.get(url, HTTP_RANGE='bytes=7-')
        self.assertEqual(b''.join(tail.streaming_content), b'789')
        self.assertEqual(self.client.get(url, HTTP_RANGE='bytes=20-').status_code, 416)

    def test_video_path_cannot_escape_the_media_folder(self):
        analysis = self._analysis('local:../../settings.py')
        self.client.force_login(self.manager)
        self.assertEqual(self.client.get(reverse('thermal_video', args=[analysis.pk])).status_code, 404)

    @patch('core.views.get_s3_presigned_url', return_value='https://s3.example/v.mp4?firma')
    def test_s3_video_redirects_to_a_temporary_url(self, _presigned):
        analysis = self._analysis('optiflow/videos/a.mp4')
        self.client.force_login(self.waiter)
        response = self.client.get(reverse('thermal_video', args=[analysis.pk]))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], 'https://s3.example/v.mp4?firma')

    def test_analysis_without_video_returns_404_and_needs_login(self):
        analysis = self._analysis('')
        url = reverse('thermal_video', args=[analysis.pk])
        self.assertEqual(self.client.get(url).status_code, 302)  # al login
        self.client.force_login(self.waiter)
        self.assertEqual(self.client.get(url).status_code, 404)


class TableOccupancyTests(TestCase):
    """Reglas de ocupación por mesa y paso de las mesas del vídeo al plano, sin servicios."""

    REGIONS = {'m1': [0.15, 0.4, 0.1, 0.1], 'm2': [0.75, 0.4, 0.1, 0.1]}

    @staticmethod
    def _sample(*feet):
        # caja de 0,04 × 0,2 cuyos pies quedan en el punto dado
        return {'people': [[x - 0.02, y - 0.2, 0.04, 0.2] for x, y in feet]}

    def test_presence_decides_occupied_active_or_available(self):
        timeline = [
            self._sample((0.2, 0.5)),
            self._sample((0.2, 0.5), (0.8, 0.5)),
            self._sample((0.21, 0.52)),  # sentado: los pies algo fuera de la mesa
            self._sample(),
        ]
        states = classify_tables(timeline, self.REGIONS)
        self.assertEqual(states['m1']['state'], 'ocupada')  # 3 de 4 muestras
        self.assertEqual(states['m2']['state'], 'activa')  # 1 de 4: alguien pasó o atendió
        self.assertEqual(classify_tables([self._sample()], self.REGIONS)['m1']['state'], 'disponible')

    def test_people_far_from_every_table_are_not_assigned(self):
        states = classify_tables([self._sample((0.5, 0.05))], self.REGIONS)
        self.assertEqual({s['state'] for s in states.values()}, {'disponible'})

    def test_video_tables_become_numbered_regions(self):
        regions = regions_from_video(VIDEO_TABLES[:2])
        self.assertEqual(list(regions), ['mesa01', 'mesa02'])
        self.assertEqual(regions['mesa02'], VIDEO_TABLES[1]['box'])

    def test_layout_places_every_video_table_and_widens_the_plan(self):
        base = {'columns': 5, 'rows': 5, 'zones': [], 'tables': []}
        layout = layout_from_video(VIDEO_TABLES, base)
        self.assertEqual(len(layout['tables']), 10)
        self.assertEqual(layout['columns'], 6)  # 5 mesas por fila + la columna de la cocina
        nodes = [t['node'] for t in layout['tables']]
        self.assertEqual(len(set(nodes)), 10)
        self.assertTrue(all(int(n.split(',')[0]) >= 1 for n in nodes))  # la columna 0 queda libre
        self.assertEqual({int(n.split(',')[1]) for n in nodes}, {1, 3})  # filas pares = pasillos
        self.assertEqual(layout['tables'][0]['label'], 'Mesa 01')


def _person(feet_x, feet_y, height=0.15):
    """Caja (x, y, ancho, alto) de una persona con los pies en (feet_x, feet_y)."""
    return [feet_x - 0.02, feet_y - height, 0.04, height]


# Dos mesas lejos del pasillo central; el mapa de tránsito se concentra en el centro de la imagen.
BN_REGIONS = {'mesa01': [0.40, 0.20, 0.08, 0.06], 'mesa02': [0.55, 0.56, 0.08, 0.06]}
BN_HEAT = [[10 if 3 <= r <= 5 and 3 <= c <= 5 else 1 for c in range(9)] for r in range(9)]
BN_TIMELINE = [
    {'t': i * 0.5, 'people': [
        _person(0.49, 0.5), _person(0.53, 0.52),  # dos personas de pie en el pasillo central
        _person(0.44, 0.27),  # sentada en la Mesa 01: no cuenta
        _person(0.08, 0.1), _person(0.12, 0.12),  # personal de pie al fondo, donde casi nadie camina
    ]}
    for i in range(10)
]


class BottleneckTests(TestCase):
    """Cuellos de botella al estilo de un partido: sectores, saturación, presión y cruces."""

    def _report(self, timeline=BN_TIMELINE, heat=BN_HEAT):
        return bottlenecks.analyze(timeline, heat, BN_REGIONS, step_s=0.5, aspect=16 / 9, duration=5.0)

    def test_busy_crowded_aisle_is_the_bottleneck(self):
        report = self._report()
        self.assertEqual(len(report['bottlenecks']), 1)
        top = report['bottlenecks'][0]
        self.assertEqual((top['label'], top['level'], top['rank']), ('Zona B · centro', 'critica', 1))
        self.assertEqual(top['crowd_pct'], 100.0)
        self.assertEqual(top['peak_people'], 2)
        self.assertEqual(sorted(top['near']), ['Mesa 01', 'Mesa 02'])
        self.assertGreater(top['transit'], 50)
        self.assertIn('Mesa', report['tips'][0])

    def test_people_standing_where_nobody_walks_are_not_a_bottleneck(self):
        corner = self._report()['sectors'][0][0]  # Zona A · fondo
        self.assertEqual(corner['crowd_pct'], 100.0)
        self.assertEqual(corner['level'], 'normal')
        self.assertEqual(corner['rank'], 0)

    def test_people_at_tables_are_not_counted_as_standing(self):
        report = self._report()
        self.assertEqual(report['standing_avg'], 4.0)  # 5 personas, 1 sentada

    def test_timeline_marks_the_moment_of_most_pressure(self):
        timeline = [dict(s) for s in BN_TIMELINE]
        timeline[7] = {'t': 3.5, 'people': [*BN_TIMELINE[7]['people'], _person(0.8, 0.85), _person(0.85, 0.9), _person(0.9, 0.8)]}
        report = self._report(timeline)
        self.assertEqual(len(report['timeline']), bottlenecks.TIMELINE_BUCKETS)
        self.assertEqual(report['peak'], {'at': '0:04', 'people': 7, 'zone': 'C'})
        peaks = [b for b in report['timeline'] if b['peak']]
        self.assertEqual(len(peaks), 1)
        self.assertAlmostEqual(sum(peaks[0]['heights'].values()), 100.0, delta=0.2)

    def test_walker_crossing_from_zone_a_to_b_is_counted(self):
        walk = [{'t': i * 0.5, 'people': [_person(0.25 + 0.04 * i, 0.8)]} for i in range(5)]
        report = self._report(walk)
        self.assertEqual(report['crossings'], [{'pair': 'A ⇄ B', 'zones': ['A', 'B'], 'count': 1}])

    def test_quiet_video_has_no_bottlenecks(self):
        flat = [[1] * 9 for _ in range(9)]
        report = self._report([{'t': 0.0, 'people': []}, {'t': 0.5, 'people': []}], flat)
        self.assertEqual(report['bottlenecks'], [])
        self.assertIsNone(report['peak'])
        self.assertIn('No se ven cuellos de botella', report['tips'][0])

    def test_old_analyses_without_people_have_no_report(self):
        self.assertIsNone(bottlenecks.analyze([], BN_HEAT, BN_REGIONS))


class BottleneckReportPageTests(OperationalTestCase):
    def _analysis(self, **extra):
        return ThermalAnalysis.objects.create(
            user=self.manager, filename='v.mp4', slot='almuerzo', duration_s=5.0, activity_pct=40.0,
            recorded_at=datetime(2026, 11, 26, 13, 0, tzinfo=LOCAL),
            zone_transit={'A': 10, 'B': 60, 'C': 30}, zone_occupancy={'A': 30, 'B': 40, 'C': 30},
            hottest_zone='B', heatmap_data=HEATMAP, **extra,
        )

    @patch('core.thermal.calculate_route', side_effect=ServiceUnavailable('caído'))
    def test_report_shows_bottlenecks_of_the_latest_video(self, _route):
        self._analysis(people_timeline=BN_TIMELINE, heat_timeline=[BN_HEAT],
                       video_tables=[{'box': box, 'score': 0.6, 'seen_pct': 80} for box in BN_REGIONS.values()])
        self.client.force_login(self.waiter)
        response = self.client.get(reverse('thermal'), {'franja': 'almuerzo'})
        self.assertContains(response, 'Cuellos de botella')
        self.assertContains(response, 'Zona B · centro')
        self.assertContains(response, 'Presión a lo largo del vídeo')
        self.assertContains(response, 'thermal-pitch-cell level-critica is-bottleneck')

    @patch('core.thermal.calculate_route', side_effect=ServiceUnavailable('caído'))
    def test_old_analysis_hides_the_section(self, _route):
        self._analysis()
        self.client.force_login(self.waiter)
        response = self.client.get(reverse('thermal'), {'franja': 'almuerzo'})
        self.assertNotContains(response, 'thermal-bn-title')

    def test_replay_payload_includes_bottlenecks(self):
        analysis = self._analysis(people_timeline=BN_TIMELINE, heat_timeline=[BN_HEAT])
        self.client.force_login(self.waiter)
        data = self.client.get(reverse('api_thermal_detail', args=[analysis.pk])).json()
        self.assertEqual(data['bottlenecks']['bottlenecks'][0]['label'], 'Zona B · centro')
