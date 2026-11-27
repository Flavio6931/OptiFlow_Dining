"""Mapa térmico del salón: subida de vídeos (gerente), reproducción e informe por franja (todo el personal)."""
import base64
import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.http import FileResponse, Http404, HttpResponse, HttpResponseRedirect, StreamingHttpResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime, parse_time
from rest_framework import status
from rest_framework.decorators import api_view, parser_classes
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.response import Response

import core.views as views_pkg

from .. import bottlenecks
from ..layout import get_layout
from ..models import ThermalAnalysis, readable_table_name
from ..services import LOCAL_KEY_PREFIX, VIDEO_SUFFIXES
from ..table_occupancy import (
    apply_to_floor,
    classify_tables,
    regions_from_layout,
    regions_from_video,
    restore_floor,
    table_rows,
)
from ..thermal import SERVICE_HOURS, SLOTS, SLOTS_BY_KEY, build_report, slot_for, zone_levels
from .helpers import drf_role_required, page_context

logger = logging.getLogger(__name__)

THERMAL_MAX_BYTES = 60 * 1024 * 1024  # igual que el microservicio
RECENT_ANALYSES = 8
TRUE_VALUES = {'1', 'true', 'on', 'si', 'sí'}
VIDEO_TYPES = {'.mp4': 'video/mp4', '.webm': 'video/webm', '.mov': 'video/quicktime', '.m4v': 'video/mp4',
               '.avi': 'video/x-msvideo', '.mkv': 'video/x-matroska'}
RANGE_RE = re.compile(r'bytes=(\d*)-(\d*)')
CHUNK = 512 * 1024
VIDEO_FOLDER = 'analisis/videos'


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
    """(mensaje, código) si el archivo no sirve; None si es un vídeo aceptable."""
    if video is None:
        return 'Selecciona un vídeo del salón.', status.HTTP_400_BAD_REQUEST
    if os.path.splitext(video.name)[1].lower() not in VIDEO_SUFFIXES:
        return 'Formato no permitido: usa un vídeo MP4, WebM, MOV, AVI o MKV.', status.HTTP_400_BAD_REQUEST
    if video.size > THERMAL_MAX_BYTES:
        return 'El vídeo supera 60 MB.', status.HTTP_413_REQUEST_ENTITY_TOO_LARGE
    return None


def _regions(analysis_tables):
    """Mesas con las que se calcula la ocupación: las del vídeo; si no mostró ninguna, las del plano."""
    return regions_from_video(analysis_tables) if analysis_tables else regions_from_layout(get_layout())


def _payload(analysis, rows=None):
    """Lo que necesita el reproductor para mostrar (o volver a mostrar) un análisis."""
    tables = analysis.video_tables or []
    regions = _regions(tables)
    return {
        'id': analysis.pk,
        'filename': analysis.filename,
        'recorded_at': timezone.localtime(analysis.recorded_at).strftime('%d/%m/%Y %H:%M'),
        'slot': analysis.slot,
        'slot_label': SLOTS_BY_KEY[analysis.slot].label,
        'hottest_zone': analysis.hottest_zone,
        'zone_transit': analysis.zone_transit,
        'zone_levels': zone_levels(analysis.zone_transit, analysis.activity_pct),
        'duration_s': analysis.duration_s,
        'people_avg': analysis.people_avg,
        'people_peak': analysis.people_peak,
        'video_url': reverse('thermal_video', args=[analysis.pk]) if analysis.video_key else '',
        'timeline_step_s': analysis.timeline_step_s,
        # Los análisis anteriores a la línea de tiempo muestran su mapa final (heat_grid, 0-1).
        'heat_timeline': analysis.heat_timeline or (
            [[[round(v * 100) for v in row] for row in analysis.heat_grid]] if analysis.heat_grid else []
        ),
        'people_timeline': analysis.people_timeline,
        'frame_aspect': analysis.frame_aspect,
        # Mesas a dibujar sobre el vídeo: código, nombre y caja normalizada
        'regions': [{'table': code, 'label': readable_table_name(code), 'box': box} for code, box in regions.items()],
        'tables_from_video': bool(tables),
        'tables_count': len(regions),
        'plan_tables_count': len(get_layout().get('tables', [])),
        'applied': analysis.applied_to_floor,
        'can_restore': analysis.layout_before is not None,
        'tables': rows if rows is not None else table_rows(analysis.table_states),
        'bottlenecks': bottlenecks.for_analysis(analysis),
    }


@api_view(['POST'])
@drf_role_required('gerente')
@parser_classes([MultiPartParser, FormParser])
def api_thermal(request):
    """Analiza un vídeo del salón, lo guarda (S3 o local) en la franja de su hora de grabación y, si se
    pide, rehace el plano con las mesas que se ven en el vídeo y actualiza su estado y la saturación."""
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

    raw = video.read()
    # El vídeo se guarda para poder volver a verlo con su mapa de calor (dentro de optiflow/analisis/,
    # el prefijo en el que la política IAM del bucket permite escribir). La subida a S3 va en paralelo
    # con el análisis: el gerente espera lo que tarde la más lenta de las dos, no la suma.
    with ThreadPoolExecutor(max_workers=1) as pool:
        video_upload = pool.submit(
            views_pkg.optional_upload_s3, raw, video.name, video.content_type, VIDEO_FOLDER, VIDEO_SUFFIXES
        )
        try:
            http_code, result = views_pkg.analyze_thermal_video(video.name, raw, video.content_type)
        except views_pkg.ServiceUnavailable as exc:
            http_code, result = status.HTTP_503_SERVICE_UNAVAILABLE, {'detail': str(exc)}
        video_storage = video_upload.result()
    if http_code != 200:
        # Un vídeo que no se pudo analizar no se queda guardado como copia local.
        _discard_local(video_storage['key'])
        return Response({'error': result.get('detail', 'No se pudo analizar el vídeo.')}, status=http_code)

    heatmap_data = result.get('heatmap_image', '')
    storage = {'storage': 'none', 'key': '', 'error': ''}
    if heatmap_data.startswith('data:image/jpeg;base64,'):
        image = base64.b64decode(heatmap_data.split(',', 1)[1])
        storage = views_pkg.optional_upload_s3(image, 'mapa_termico.jpg', 'image/jpeg')

    people_timeline = result.get('people_timeline', [])
    video_tables = result.get('tables', [])
    table_states = classify_tables(people_timeline, _regions(video_tables))
    levels = zone_levels(result.get('zone_transit', {}), result.get('activity_pct', 0))
    apply = str(request.data.get('aplicar', '')).lower() in TRUE_VALUES
    applied = None
    if apply:
        try:
            applied = apply_to_floor(table_states, levels, video_tables)
        except ValueError as exc:  # más mesas de las que caben en el plano
            apply = False
            slot_note = f'{slot_note} {exc} El plano no se modificó.'.strip()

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
        video_key=video_storage['key'],
        heat_timeline=result.get('heat_timeline', []),
        timeline_step_s=result.get('timeline_step_s', 0.5),
        frame_aspect=result.get('frame_aspect') or 16 / 9,
        video_tables=video_tables,
        layout_before=applied['layout_before'] if applied else None,
        table_states_before=applied['states_before'] if applied else None,
    )
    logger.info('Mapa térmico %s guardado en la franja %s (zona %s, %s mesas en el vídeo).',
                analysis.pk, slot, analysis.hottest_zone, len(video_tables))
    payload = _payload(analysis, applied['rows'] if applied else None)
    payload.update({
        'slot_note': slot_note,
        'elapsed_s': result.get('elapsed_s'),
        'storage': storage['storage'],
        'aws_saved': storage['storage'] == 's3',
        'video_storage': video_storage['storage'],
    })
    return Response(payload, status=status.HTTP_201_CREATED)


@api_view(['GET'])
@drf_role_required('mesero', 'capitan', 'gerente')
def api_thermal_detail(request, pk):
    """Datos de un análisis para volver a verlo en el reproductor."""
    return Response(_payload(get_object_or_404(ThermalAnalysis, pk=pk)))


@api_view(['POST'])
@drf_role_required('gerente')
def api_thermal_apply(request, pk):
    """Aplica al plano un análisis ya hecho: sus mesas, el estado de cada una y la saturación."""
    analysis = get_object_or_404(ThermalAnalysis, pk=pk)
    table_states = classify_tables(analysis.people_timeline, _regions(analysis.video_tables))
    try:
        applied = apply_to_floor(table_states, zone_levels(analysis.zone_transit, analysis.activity_pct), analysis.video_tables)
    except ValueError as exc:  # más mesas de las que caben en el plano
        return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    analysis.table_states = table_states
    analysis.applied_to_floor = True
    analysis.layout_before = applied['layout_before']
    analysis.table_states_before = applied['states_before']
    analysis.save(update_fields=['table_states', 'applied_to_floor', 'layout_before', 'table_states_before'])
    return Response(_payload(analysis, applied['rows']))


@api_view(['POST'])
@drf_role_required('gerente')
def api_thermal_restore(request, pk):
    """Vuelve a dejar el plano y el estado de sus mesas como estaban antes de aplicar este análisis."""
    analysis = get_object_or_404(ThermalAnalysis, pk=pk)
    if analysis.layout_before is None:
        return Response({'error': 'Este análisis no cambió el plano.'}, status=status.HTTP_400_BAD_REQUEST)
    restore_floor(analysis.layout_before, analysis.table_states_before)
    return Response({'restored': True, 'tables_count': len(analysis.layout_before.get('tables', []))})


def _discard_local(key):
    """Borra la copia local de un vídeo (las de S3 no: la política IAM no permite borrar)."""
    if not key.startswith(LOCAL_KEY_PREFIX):
        return
    try:
        _local_video_path(key).unlink()
    except (Http404, OSError):
        logger.warning('No se pudo borrar la copia local %s del vídeo no analizado.', key, exc_info=True)


def _local_video_path(key):
    path = (settings.MEDIA_ROOT / 'cloud_s3' / key[len(LOCAL_KEY_PREFIX):]).resolve()
    root = (settings.MEDIA_ROOT / 'cloud_s3').resolve()
    if root not in path.parents or not path.is_file():
        raise Http404('Vídeo no disponible.')
    return path


@login_required
def thermal_video(request, pk):
    """Sirve el vídeo de un análisis: desde S3 con una URL temporal o desde la copia local.

    La copia local admite peticiones parciales (Range) para que el navegador pueda saltar a
    cualquier punto del vídeo.
    """
    analysis = get_object_or_404(ThermalAnalysis, pk=pk)
    if not analysis.video_key:
        raise Http404('Este análisis no guardó el vídeo.')
    if not analysis.video_key.startswith(LOCAL_KEY_PREFIX):
        url = views_pkg.get_s3_presigned_url(analysis.video_key)
        if not url:
            raise Http404('El vídeo no está disponible en S3.')
        return HttpResponseRedirect(url)

    path = _local_video_path(analysis.video_key)
    size = path.stat().st_size
    content_type = VIDEO_TYPES.get(path.suffix.lower(), 'application/octet-stream')
    match = RANGE_RE.match(request.headers.get('Range', ''))
    if not match:
        response = FileResponse(open(path, 'rb'), content_type=content_type)
        response['Accept-Ranges'] = 'bytes'
        return response

    start = int(match.group(1)) if match.group(1) else max(0, size - int(match.group(2) or 0))
    end = min(int(match.group(2)), size - 1) if match.group(1) and match.group(2) else size - 1
    if start >= size or start > end:
        response = HttpResponse(status=416)
        response['Content-Range'] = f'bytes */{size}'
        return response

    def chunks():
        with open(path, 'rb') as fh:
            fh.seek(start)
            remaining = end - start + 1
            while remaining > 0:
                data = fh.read(min(CHUNK, remaining))
                if not data:
                    break
                remaining -= len(data)
                yield data

    response = StreamingHttpResponse(chunks(), status=206, content_type=content_type)
    response['Content-Range'] = f'bytes {start}-{end}/{size}'
    response['Content-Length'] = str(end - start + 1)
    response['Accept-Ranges'] = 'bytes'
    return response
