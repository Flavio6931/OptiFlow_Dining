"""Modelos de datos para perfiles, mesas, zonas, consultas de ruta y visión."""
from django.conf import settings
from django.db import models


class Profile(models.Model):
    """Perfil operativo asociado a un usuario del sistema."""
    ROLE_CHOICES = [
        ('mesero', 'Mesero / Runner'),
        ('capitan', 'Jefe de meseros (Capitán)'),
        ('gerente', 'Gerente general'),
    ]
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='profile',
    )
    role = models.CharField(max_length=12, choices=ROLE_CHOICES, default='mesero')
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f'{self.user.username} ({self.get_role_display()})'


class TableState(models.Model):
    """Estado operativo y asignación de mesas en el salón."""
    STATE_CHOICES = [
        ('disponible', 'Disponible'),
        ('activa', 'Activa'),
        ('ocupada', 'Ocupada'),
    ]
    code = models.CharField(max_length=12, unique=True)
    state = models.CharField(max_length=12, choices=STATE_CHOICES, default='disponible')
    assigned_to = models.CharField(max_length=80, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f'{self.code} {self.state}'


def readable_table_name(code: str) -> str:
    """Convierte códigos como 'mesa08' o 'mesa_01_02' en 'Mesa 08' o 'Mesa 01+02'."""
    parts = code.lower().replace('mesa', '', 1).strip('_').split('_')
    return f"Mesa {'+'.join(parts)}" if code.lower().startswith('mesa') else code.title()


class Zone(models.Model):
    """Nivel de saturación y tiempo de permanencia por zona del salón."""
    LEVEL_CHOICES = [
        ('normal', 'Normal'),
        ('moderada', 'Moderada'),
        ('critica', 'Crítica'),
    ]
    code = models.CharField(max_length=1, unique=True)
    level = models.CharField(max_length=12, choices=LEVEL_CHOICES, default='normal')
    dwell_minutes = models.FloatField(default=0)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f'Zona {self.code}: {self.level}'


class RouteConsultation(models.Model):
    """Registro histórico de solicitudes de ruta calculadas por meseros."""
    TASK_TYPES = [
        ('entrega', 'Entrega de comida'),
        ('retiro', 'Retiro de vajilla'),
    ]
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='requested_routes',
    )
    assigned_waiter = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='assigned_routes',
    )
    origin = models.CharField(max_length=20)
    destination = models.CharField(max_length=20)
    task_type = models.CharField(max_length=12, choices=TASK_TYPES, default='entrega')
    path = models.JSONField(default=list)
    distance = models.PositiveIntegerField(default=0)
    recalculated = models.BooleanField(default=False)
    congested = models.BooleanField(default=False)
    completed = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    @property
    def origin_label(self):
        return self.origin.title()

    @property
    def destination_label(self):
        return readable_table_name(self.destination)

    def __str__(self):
        return f'{self.origin} → {self.destination}'


class VisionAnalysis(models.Model):
    """Resultado de procesamiento fotográfico con conteo de personas y distribución."""
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    filename = models.CharField(max_length=180)
    people_count = models.PositiveIntegerField(default=0)
    zone_counts = models.JSONField(default=dict)
    s3_key = models.CharField(max_length=300, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f'{self.filename}: {self.people_count} detecciones'


class AdminNotification(models.Model):
    """Notificaciones y avisos operativos para capitanes, gerentes y administradores."""
    recipient = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='notifications',
    )
    title = models.CharField(max_length=140)
    message = models.TextField()
    read = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.title} ({"Leída" if self.read else "Pendiente"})'



class ThermalAnalysis(models.Model):
    """Mapa térmico de un vídeo del salón: reparto de tránsito y ocupación por zona en una franja."""
    SLOT_CHOICES = [
        ('desayuno', 'Desayuno'),
        ('almuerzo', 'Almuerzo'),
        ('tarde', 'Tarde'),
        ('cena', 'Cena'),
    ]
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    filename = models.CharField(max_length=180)
    recorded_at = models.DateTimeField(help_text='Fecha y hora en que se grabó el vídeo.')
    slot = models.CharField(max_length=12, choices=SLOT_CHOICES)
    duration_s = models.FloatField(default=0)
    people_avg = models.FloatField(default=0)
    people_peak = models.PositiveIntegerField(default=0)
    activity_pct = models.FloatField(default=0)
    zone_transit = models.JSONField(default=dict)
    zone_occupancy = models.JSONField(default=dict)
    hottest_zone = models.CharField(max_length=1, blank=True)
    heat_grid = models.JSONField(default=list)
    # Imagen del mapa térmico con las personas pixeladas (nadie reconocible), para mostrarla siempre en el
    # informe; la copia de archivo va a S3 (s3_key) cuando está configurado.
    heatmap_data = models.TextField(blank=True)
    s3_key = models.CharField(max_length=300, blank=True)
    # Personas detectadas en cada muestra del vídeo (cajas normalizadas 0-1): permiten recalcular
    # la ocupación de cada mesa si después se corrige la posición de las mesas en la imagen.
    people_timeline = models.JSONField(default=list)
    table_states = models.JSONField(default=dict)  # mesa -> {state, presence, people}
    applied_to_floor = models.BooleanField(default=False)
    # Para volver a ver el análisis: el vídeo (S3 o copia local), el calor acumulado en cada muestra
    # y las mesas que se vieron en el vídeo (cajas normalizadas 0-1).
    video_key = models.CharField(max_length=300, blank=True)
    heat_timeline = models.JSONField(default=list)
    timeline_step_s = models.FloatField(default=0.5)
    frame_aspect = models.FloatField(default=16 / 9)
    video_tables = models.JSONField(default=list)
    # Plano y estado de cada mesa tal como estaban antes de aplicar este vídeo, para poder restaurarlos.
    layout_before = models.JSONField(null=True, blank=True)
    table_states_before = models.JSONField(null=True, blank=True)  # mesa -> estado
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-recorded_at']

    def __str__(self):
        return f'{self.filename} ({self.get_slot_display()}): zona {self.hottest_zone or "-"}'
