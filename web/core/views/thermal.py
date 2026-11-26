"""Mapa térmico del salón: subida de vídeos (gerente) e informe por franja horaria (todo el personal)."""
import base64
import logging
import os

from django.contrib.auth.decorators import login_required
from django.shortcuts import render
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework import status
from rest_framework.decorators import api_view, parser_classes
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.response import Response

import core.views as views_pkg

from ..models import ThermalAnalysis
from ..thermal import SLOTS_BY_KEY, build_report, slot_for
from .helpers import drf_role_required, page_context

logger = logging.getLogger(__name__)

THERMAL_MAX_BYTES = 60 * 1024 * 1024  # igual que el microservicio
VIDEO_EXTENSIONS = {'.mp4', '.webm', '.mov', '.avi', '.mkv', '.m4v'}
RECENT_ANALYSES = 8


@login_required
def thermal_view(request):
    """Informe térmico: zona más transitada y rutas recomendadas para la franja elegida."""
    context = page_context(request, 'Mapa térmico', 'thermal')
    context.update(build_report(request.GET.get('franja', '')))
    context['recent'] = list(ThermalAnalysis.objects.select_related('user')[:RECENT_ANALYSES])
    context['now_local'] = timezone.localtime().strftime('%Y-%m-%dT%H:%M')
    context['can_upload'] = context['role'] in ('gerente', 'admin')
    return render(request, 'pages/thermal.html', context)


def _recorded_at(value: str):
    """Fecha/hora de grabación enviada por el formulario (hora local); ahora si no se indica."""
    if not value:
        return timezone.now()
    parsed = parse_datetime(value)
    if parsed is None:
        raise ValueError('La fecha y hora de grabación no es válida.')
    return timezone.make_aware(parsed) if timezone.is_naive(parsed) else parsed


@api_view(['POST'])
@drf_role_required('gerente')
@parser_classes([MultiPartParser, FormParser])
def api_thermal(request):
    """Analiza un vídeo del salón, guarda el resultado en su franja horaria y archiva el mapa en S3."""
    video = request.FILES.get('file')
    if video is None:
        return Response({'error': 'Selecciona un vídeo del salón.'}, status=status.HTTP_400_BAD_REQUEST)
    if os.path.splitext(video.name)[1].lower() not in VIDEO_EXTENSIONS:
        return Response(
            {'error': 'Formato no permitido: usa un vídeo MP4, WebM, MOV, AVI o MKV.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if video.size > THERMAL_MAX_BYTES:
        return Response({'error': 'El vídeo supera 60 MB.'}, status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE)
    try:
        recorded_at = _recorded_at(request.data.get('recorded_at', ''))
    except ValueError as exc:
        return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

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

    slot = slot_for(recorded_at)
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
    )
    logger.info('Mapa térmico %s guardado en la franja %s (zona %s).', analysis.pk, slot, analysis.hottest_zone)
    return Response({
        'id': analysis.pk,
        'slot': slot,
        'slot_label': SLOTS_BY_KEY[slot].label,
        'hottest_zone': analysis.hottest_zone,
        'zone_transit': analysis.zone_transit,
        'duration_s': analysis.duration_s,
        'elapsed_s': result.get('elapsed_s'),
        'storage': storage['storage'],
        'aws_saved': storage['storage'] == 's3',
    }, status=status.HTTP_201_CREATED)
