"""Mapa térmico del salón: subida de vídeos (gerente) e informe por franja horaria (todo el personal)."""
import base64
import logging
import os
from datetime import datetime

from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime, parse_time
from rest_framework import status
from rest_framework.decorators import api_view, parser_classes
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response

import core.views as views_pkg

from ..layout import get_layout
from ..models import CameraCalibration, ThermalAnalysis, readable_table_name
from ..table_occupancy import STATE_LABELS, apply_to_floor, classify_tables, table_points
from ..thermal import SERVICE_HOURS, SLOTS, SLOTS_BY_KEY, build_report, slot_for, zone_levels
from .helpers import drf_role_required, page_context

logger = logging.getLogger(__name__)

THERMAL_MAX_BYTES = 60 * 1024 * 1024  # igual que el microservicio
VIDEO_EXTENSIONS = {'.mp4', '.webm', '.mov', '.avi', '.mkv', '.m4v'}
RECENT_ANALYSES = 8
TRUE_VALUES = {'1', 'true', 'on', 'si', 'sí'}


@login_required
def thermal_view(request):
    """Informe térmico: zona más transitada y rutas recomendadas para la franja elegida."""
    context = page_context(request, 'Mapa térmico', 'thermal')
    context.update(build_report(request.GET.get('franja', '')))
    context['recent'] = list(ThermalAnalysis.objects.select_related('user')[:RECENT_ANALYSES])
    now = timezone.localtime()
    context['today_local'] = now.strftime('%Y-%m-%d')
    context['service_hours'] = SERVICE_HOURS
    # Hora sugerida: la actual si cae dentro de la franja abierta; si no, el inicio de esa franja.
    slot = context['slot']
    context['suggested_time'] = now.strftime('%H:%M') if slot.start <= now.hour < slot.end else f'{slot.start:02d}:00'
    context['slot_ranges'] = [{'key': s.key, 'label': s.label, 'start': s.start, 'end': s.end} for s in SLOTS]
    context['can_upload'] = context['role'] in ('gerente', 'admin')
    layout = get_layout()
    context['camera_tables'] = [
        {'id': t['id'], 'label': readable_table_name(t['id']), 'point': p}
        for t, p in zip(layout.get('tables', []), table_points(layout).values())
    ]
    context['calibrated'] = bool(CameraCalibration.current().points)
    return render(request, 'pages/thermal.html', context)


def _recorded_at(data):
    """Fecha y hora de grabación (hora local del restaurante) enviadas por el formulario.

    Acepta `fecha` + `hora` (formulario actual) o `recorded_at` (fecha y hora juntas); sin ninguno,
    ahora mismo.
    """
    if data.get('fecha') or data.get('hora'):
        day = parse_date(data.get('fecha', '')) if data.get('fecha') else timezone.localdate()
        hour = parse_time(data.get('hora', ''))
        if day is None or hour is None:
            raise ValueError('La fecha u hora de grabación no es válida.')
        return timezone.make_aware(datetime.combine(day, hour))
    value = data.get('recorded_at', '')
    if not value:
        return timezone.now()
    parsed = parse_datetime(value)
    if parsed is None:
        raise ValueError('La fecha y hora de grabación no es válida.')
    return timezone.make_aware(parsed) if timezone.is_naive(parsed) else parsed


def _validate_video(video):
    """Mensaje de error si el archivo no sirve; None si es un vídeo aceptable."""
    if video is None:
        return 'Selecciona un vídeo del salón.', status.HTTP_400_BAD_REQUEST
    if os.path.splitext(video.name)[1].lower() not in VIDEO_EXTENSIONS:
        return 'Formato no permitido: usa un vídeo MP4, WebM, MOV, AVI o MKV.', status.HTTP_400_BAD_REQUEST
    if video.size > THERMAL_MAX_BYTES:
        return 'El vídeo supera 60 MB.', status.HTTP_413_REQUEST_ENTITY_TOO_LARGE
    return None


@api_view(['POST'])
@drf_role_required('gerente')
@parser_classes([MultiPartParser, FormParser])
def api_thermal(request):
    """Analiza un vídeo del salón, lo guarda en la franja de su hora de grabación, archiva el mapa
    en S3 y (si se pide) actualiza el plano de mesas y la saturación de zonas."""
    video = request.FILES.get('file')
    error = _validate_video(video)
    if error:
        return Response({'error': error[0]}, status=error[1])
    try:
        recorded_at = _recorded_at(request.data)
    except ValueError as exc:
        return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

    # La franja la decide la hora: si no coincide con la elegida, se usa la que le corresponde.
    slot = slot_for(recorded_at)
    if slot is None:
        hour = timezone.localtime(recorded_at).strftime('%H:%M')
        return Response(
            {'error': f'A las {hour} el restaurante está cerrado: el horario de servicio es {SERVICE_HOURS}.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    chosen = request.data.get('franja', '')
    slot_note = ''
    if chosen in SLOTS_BY_KEY and chosen != slot:
        slot_note = (
            f'La hora indicada pertenece a {SLOTS_BY_KEY[slot].label.lower()} '
            f'({SLOTS_BY_KEY[slot].hours}), no a {SLOTS_BY_KEY[chosen].label.lower()}: se guardó ahí.'
        )

    try:
        http_code, result = views_pkg.analyze_thermal_video(video.name, video.read(), video.content_type)
    except views_pkg.ServiceUnavailable as exc:
        return Response({'error': str(exc)}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
    if http_code != 200:
        return Response({'error': result.get('detail', 'No se pudo analizar el vídeo.')}, status=http_code)

    heatmap_data = result.get('heatmap_image', '')
    storage = {'storage': 'none', 'key': '', 'error': ''}
    if heatmap_data.startswith('data:image/jpeg;base64,'):
        image = base64.b64decode(heatmap_data.split(',', 1)[1])
        storage = views_pkg.optional_upload_s3(image, 'mapa_termico.jpg', 'image/jpeg')

    people_timeline = result.get('people_timeline', [])
    table_states = classify_tables(people_timeline, table_points(get_layout()))
    levels = zone_levels(result.get('zone_transit', {}), result.get('activity_pct', 0))
    apply = str(request.data.get('aplicar', '')).lower() in TRUE_VALUES
    changes = apply_to_floor(table_states, levels) if apply else []

    analysis = ThermalAnalysis.objects.create(
        user=request.user,
        filename=video.name[:180],
        recorded_at=recorded_at,
        slot=slot,
        duration_s=result.get('duration_s', 0),
        people_avg=result.get('people_avg', 0),
        people_peak=result.get('people_peak', 0),
        activity_pct=result.get('activity_pct', 0),
        zone_transit=result.get('zone_transit', {}),
        zone_occupancy=result.get('zone_occupancy', {}),
        hottest_zone=result.get('hottest_zone', ''),
        heat_grid=result.get('heat_grid', []),
        heatmap_data=heatmap_data,
        s3_key=storage['key'],
        people_timeline=people_timeline,
        table_states=table_states,
        applied_to_floor=apply,
    )
    logger.info('Mapa térmico %s guardado en la franja %s (zona %s).', analysis.pk, slot, analysis.hottest_zone)
    return Response({
        'id': analysis.pk,
        'slot': slot,
        'slot_label': SLOTS_BY_KEY[slot].label,
        'slot_note': slot_note,
        'hottest_zone': analysis.hottest_zone,
        'zone_transit': analysis.zone_transit,
        'zone_levels': levels,
        'duration_s': analysis.duration_s,
        'people_avg': analysis.people_avg,
        'people_peak': analysis.people_peak,
        'elapsed_s': result.get('elapsed_s'),
        'storage': storage['storage'],
        'aws_saved': storage['storage'] == 's3',
        # Para el reproductor: calor acumulado y personas en cada muestra del vídeo
        'timeline_step_s': result.get('timeline_step_s', 0.5),
        'heat_timeline': result.get('heat_timeline', []),
        'people_timeline': people_timeline,
        'frame_aspect': result.get('frame_aspect'),
        'applied': apply,
        'tables': changes or _table_rows(table_states),
    }, status=status.HTTP_201_CREATED)


def _table_rows(table_states):
    """Estado calculado de cada mesa sin aplicarlo al plano (mismo formato que apply_to_floor)."""
    return [
        {'table': code, 'label': readable_table_name(code), 'state': info['state'],
         'state_label': STATE_LABELS[info['state']], 'previous': None, 'changed': False,
         'people': info['people'], 'presence_pct': round(info['presence'] * 100)}
        for code, info in sorted(table_states.items())
    ]


@api_view(['POST'])
@drf_role_required('gerente')
@parser_classes([JSONParser])
def api_thermal_calibration(request):
    """Guarda dónde aparece cada mesa en la imagen de la cámara: {"points": {"mesa01": [x, y]}}."""
    points = request.data.get('points')
    if not isinstance(points, dict) or not points:
        return Response({'error': 'Marca al menos una mesa en la imagen.'}, status=status.HTTP_400_BAD_REQUEST)
    tables = {t['id'] for t in get_layout().get('tables', [])}
    clean = {}
    for code, point in points.items():
        if code not in tables:
            return Response({'error': f'La mesa {code} no existe en el plano.'}, status=status.HTTP_400_BAD_REQUEST)
        try:
            x, y = float(point[0]), float(point[1])
        except (TypeError, ValueError, IndexError):
            return Response({'error': f'Posición no válida para {code}.'}, status=status.HTTP_400_BAD_REQUEST)
        if not (0 <= x <= 1 and 0 <= y <= 1):
            return Response({'error': f'La posición de {code} está fuera de la imagen.'}, status=status.HTTP_400_BAD_REQUEST)
        clean[code] = [round(x, 4), round(y, 4)]
    calibration = CameraCalibration.current()
    calibration.points = {**calibration.points, **clean}
    calibration.updated_by = request.user
    calibration.save()
    return Response({'points': calibration.points})


@api_view(['POST'])
@drf_role_required('gerente')
def api_thermal_apply(request, pk):
    """Recalcula la ocupación de las mesas de un análisis con la calibración actual y la aplica."""
    analysis = get_object_or_404(ThermalAnalysis, pk=pk)
    table_states = classify_tables(analysis.people_timeline, table_points(get_layout()))
    changes = apply_to_floor(table_states, zone_levels(analysis.zone_transit, analysis.activity_pct))
    analysis.table_states = table_states
    analysis.applied_to_floor = True
    analysis.save(update_fields=['table_states', 'applied_to_floor'])
    return Response({'id': analysis.pk, 'applied': True, 'tables': changes})
