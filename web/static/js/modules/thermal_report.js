/* OptiFlow Dining · Mapa térmico: subida de vídeos, reproductor con calor en vivo (también de vídeos
   anteriores), mesas detectadas en el vídeo, actualización y restauración del plano, impresión. */
(() => {
  'use strict';

  const OptiFlow = (window.OptiFlow = window.OptiFlow || {});
  const { $, csrf, toast, escapeHtml } = OptiFlow;

  const STATE_COLORS = { disponible: '#10b981', activa: '#3b82f6', ocupada: '#ff7b3d' };
  // Como la imagen del informe, todo el encuadre se tiñe (verde = poco tránsito, rojo = mucho); el vídeo
  // se sigue viendo debajo porque la capa es semitransparente.
  const THERMAL_STOPS = [
    [0, [22, 102, 54]], [0.22, [52, 158, 64]], [0.42, [168, 210, 52]], [0.58, [250, 226, 58]],
    [0.74, [250, 150, 40]], [0.88, [232, 64, 34]], [1, [156, 14, 26]],
  ]; // los mismos que THERMAL_STOPS en services/vision/thermal.py
  const HEAT_BASE_ALPHA = 0.5;
  const HEAT_EXTRA_ALPHA = 0.38;

  let result = null; // datos del análisis que se está viendo (recién enviado o del historial)
  let videoUrl = ''; // URL de objeto del vídeo recién enviado (se libera al cambiar de vídeo)
  let drawFrame = 0;
  let heatCanvas = null;

  function setText(id, text, state = '') {
    const el = $(id);
    if (!el) return;
    el.textContent = text;
    el.dataset.state = state;
  }

  async function postJSON(url, body) {
    const r = await fetch(url, {
      method: 'POST',
      body: body ? JSON.stringify(body) : undefined,
      headers: { 'X-CSRFToken': csrf(), 'Content-Type': 'application/json' },
      credentials: 'same-origin',
    });
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(data.error || data.detail || `Error ${r.status}`);
    return data;
  }

  // --- Franja y hora: la hora manda; si no encaja con la franja elegida, se avisa y se cambia ---
  function slotOptions() {
    return [...($('#thermal-slot')?.options || [])].map((o) => ({
      option: o,
      start: Number(o.dataset.start),
      end: Number(o.dataset.end),
    }));
  }

  function onSlotChange() {
    const select = $('#thermal-slot');
    const hour = $('#thermal-hour');
    const chosen = slotOptions().find((s) => s.option === select.selectedOptions[0]);
    if (!chosen || !hour) return;
    hour.min = `${String(chosen.start).padStart(2, '0')}:00`;
    hour.max = `${String(chosen.end - 1).padStart(2, '0')}:59`;
    const h = Number((hour.value || '0').split(':')[0]);
    if (!(h >= chosen.start && h < chosen.end)) hour.value = hour.min;
    setText('#thermal-hour-note', '');
  }

  function onHourChange() {
    const hour = $('#thermal-hour');
    const select = $('#thermal-slot');
    if (!hour?.value || !select) return;
    const h = Number(hour.value.split(':')[0]);
    const match = slotOptions().find((s) => h >= s.start && h < s.end);
    if (!match) {
      setText('#thermal-hour-note', 'A esa hora el restaurante está cerrado: elige una hora dentro del horario de servicio.', 'error');
      return;
    }
    if (match.option !== select.selectedOptions[0]) {
      select.value = match.option.value;
      onSlotChange();
      hour.value = `${String(h).padStart(2, '0')}:${hour.value.split(':')[1] || '00'}`;
      setText('#thermal-hour-note', `Esa hora pertenece a ${match.option.textContent.trim()}: el análisis se guardará en esa franja.`, 'busy');
    } else {
      setText('#thermal-hour-note', '');
    }
  }

  // --- Dibujo sobre el vídeo ---------------------------------------------------------------
  /** Rectángulo donde se ve el vídeo dentro del elemento (object-fit: contain deja franjas). */
  function contentRect(video) {
    const w = video.clientWidth;
    const h = video.clientHeight;
    const ratio = video.videoWidth && video.videoHeight ? video.videoWidth / video.videoHeight : result?.frame_aspect || 16 / 9;
    const shownW = Math.min(w, h * ratio);
    const shownH = shownW / ratio;
    return { x: (w - shownW) / 2, y: (h - shownH) / 2, w: shownW, h: shownH };
  }

  /** Color térmico (RGB) del valor v (0-1), interpolado entre THERMAL_STOPS. */
  function thermalColor(v) {
    const x = Math.min(1, Math.max(0, v));
    const k = THERMAL_STOPS.findIndex(([pos]) => pos >= x);
    if (k <= 0) return THERMAL_STOPS[0][1];
    const [p0, c0] = THERMAL_STOPS[k - 1];
    const [p1, c1] = THERMAL_STOPS[k];
    const f = (x - p0) / (p1 - p0);
    return c0.map((c, i) => Math.round(c + (c1[i] - c) * f));
  }

  /** Calor acumulado en el segundo t, interpolado entre las dos muestras más cercanas. */
  function heatAt(t) {
    const frames = result.heat_timeline || [];
    if (!frames.length) return null;
    const pos = Math.max(0, t / (result.timeline_step_s || 0.5));
    const i = Math.min(frames.length - 1, Math.floor(pos));
    const j = Math.min(frames.length - 1, i + 1);
    const f = pos - i;
    return frames[i].map((row, r) => row.map((v, c) => v + (frames[j][r][c] - v) * f));
  }

  function drawHeat(ctx, rect, t) {
    const grid = heatAt(t);
    if (!grid) return;
    const rows = grid.length;
    const cols = grid[0].length;
    heatCanvas = heatCanvas || document.createElement('canvas');
    heatCanvas.width = cols;
    heatCanvas.height = rows;
    const hctx = heatCanvas.getContext('2d');
    const img = hctx.createImageData(cols, rows);
    grid.forEach((row, r) => row.forEach((v, c) => {
      const value = v / 100;
      const [red, green, blue] = thermalColor(value);
      const k = (r * cols + c) * 4;
      img.data[k] = red;
      img.data[k + 1] = green;
      img.data[k + 2] = blue;
      img.data[k + 3] = Math.round(255 * (HEAT_BASE_ALPHA + HEAT_EXTRA_ALPHA * Math.pow(value, 0.7)));
    }));
    hctx.putImageData(img, 0, 0);
    ctx.imageSmoothingEnabled = true; // la rejilla se amplía suavizada
    ctx.drawImage(heatCanvas, rect.x, rect.y, rect.w, rect.h);
  }

  function drawPeople(ctx, rect, t) {
    const samples = result.people_timeline || [];
    if (!samples.length) return;
    const i = Math.min(samples.length - 1, Math.max(0, Math.round(t / (result.timeline_step_s || 0.5))));
    ctx.lineWidth = 1.5;
    ctx.strokeStyle = 'rgba(255, 255, 255, 0.85)';
    ctx.fillStyle = '#ffffff';
    samples[i].people.forEach(([x, y, w, h]) => {
      ctx.strokeRect(rect.x + x * rect.w, rect.y + y * rect.h, w * rect.w, h * rect.h);
      ctx.beginPath();
      ctx.arc(rect.x + (x + w / 2) * rect.w, rect.y + (y + h) * rect.h, 2.5, 0, Math.PI * 2);
      ctx.fill();
    });
  }

  /** Mesas detectadas en el vídeo: un recuadro del color de su estado con su nombre. */
  function drawTables(ctx, rect) {
    const rows = Object.fromEntries((result?.tables || []).map((t) => [t.table, t]));
    ctx.font = '600 11px Inter, system-ui, sans-serif';
    (result?.regions || []).forEach(({ table, label: name, box }) => {
      const [x, y, w, h] = box;
      const left = rect.x + x * rect.w;
      const top = rect.y + y * rect.h;
      const color = STATE_COLORS[rows[table]?.state] || '#94a3b8';
      ctx.lineWidth = 2;
      ctx.strokeStyle = color;
      ctx.strokeRect(left, top, w * rect.w, h * rect.h);
      const label = (rows[table]?.label || name || table).replace('Mesa ', 'M');
      const labelW = ctx.measureText(label).width + 10;
      const labelTop = Math.max(rect.y, top - 18);
      ctx.fillStyle = color;
      ctx.fillRect(left, labelTop, labelW, 18);
      ctx.fillStyle = '#0a162a';
      ctx.fillText(label, left + 5, labelTop + 13);
    });
  }

  function hasVideo() {
    return Boolean(videoUrl || result?.video_url);
  }

  function draw() {
    const video = $('#thermal-video');
    const canvas = $('#thermal-overlay');
    if (!video || !canvas || !result) return;
    const dpr = window.devicePixelRatio || 1;
    const w = video.clientWidth;
    const h = video.clientHeight;
    if (canvas.width !== Math.round(w * dpr) || canvas.height !== Math.round(h * dpr)) {
      canvas.width = Math.round(w * dpr);
      canvas.height = Math.round(h * dpr);
    }
    const ctx = canvas.getContext('2d');
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);
    const rect = contentRect(video);
    // Sin vídeo guardado se muestra el resultado final (todo el calor acumulado).
    const t = hasVideo() ? video.currentTime || 0 : Number.MAX_SAFE_INTEGER;
    if ($('#thermal-show-heat')?.checked) drawHeat(ctx, rect, t);
    if ($('#thermal-show-people')?.checked) drawPeople(ctx, rect, t);
    if ($('#thermal-show-tables')?.checked) drawTables(ctx, rect);
  }

  function loop() {
    draw();
    const video = $('#thermal-video');
    if (video && !video.paused && !video.ended) drawFrame = requestAnimationFrame(loop);
  }

  // --- Resultado y mesas ------------------------------------------------------------------
  function tablesNote() {
    if (!result.tables_from_video) {
      return `El vídeo no muestra mesas reconocibles: se usan las ${result.tables_count} mesas del plano en una posición aproximada.`;
    }
    const plan = result.plan_tables_count;
    const diff = plan === result.tables_count ? ', las mismas que tiene el plano' : ` (el plano tiene ${plan})`;
    return `Se identificaron ${result.tables_count} mesas en el vídeo${diff}.`;
  }

  function renderResult() {
    const box = $('#thermal-result');
    if (!box || !result) return;
    const zones = Object.entries(result.zone_transit || {})
      .map(([z, pct]) => `<span class="badge-tag thermal-tag-${escapeHtml(result.zone_levels?.[z] || 'normal')}">Zona ${escapeHtml(z)} · ${Math.round(pct)} %</span>`)
      .join(' ');
    const rows = (result.tables || []).map((t) => `
      <li>
        <span class="thermal-state-dot" style="background:${STATE_COLORS[t.state] || '#94a3b8'}"></span>
        <strong>${escapeHtml(t.label)}</strong>
        <span>${escapeHtml(t.state_label)}${t.people ? ` · ${t.people} persona${t.people === 1 ? '' : 's'}` : ''}</span>
        <small>${t.presence_pct} % del vídeo${t.changed ? ' · actualizada en el plano' : ''}</small>
      </li>`).join('');
    const elapsed = result.elapsed_s ? ` analizados en ${result.elapsed_s} s` : '';
    const bn = result.bottlenecks;
    const bnItems = (bn?.bottlenecks || []).map((c) => `
      <li><strong>${escapeHtml(c.label)}</strong>${c.near?.length ? ` (junto a ${escapeHtml(c.near.join(' y '))})` : ''}:
        ${Math.round(c.transit)} % del tránsito, ${c.crowd_pct > 0 ? `saturado el ${Math.round(c.crowd_pct)} % del vídeo` : 'sin gente parada'}.</li>`).join('');
    const bnBlock = bn ? `
      <h3 class="thermal-bn-subtitle">Cuellos de botella</h3>
      ${bnItems ? `<ol class="thermal-result-bn">${bnItems}</ol>` : '<p class="thermal-note">No se ven cuellos de botella en este vídeo.</p>'}
      ${bn.peak ? `<p class="thermal-note">Momento de más presión: ${escapeHtml(bn.peak.at)}, con ${bn.peak.people} personas de pie en los pasillos (sobre todo en la Zona ${escapeHtml(bn.peak.zone)}).</p>` : ''}` : '';
    box.innerHTML = `
      <div class="thermal-result-zones"><span>Tránsito:</span> ${zones}</div>
      <p class="thermal-note">Grabado el ${escapeHtml(result.recorded_at)} · ${result.people_avg} personas de media (pico ${result.people_peak}) · ${result.duration_s} s de vídeo${elapsed}.
      ${result.applied ? 'El plano de mesas y la saturación de zonas se actualizaron con este vídeo.' : 'Este vídeo no ha modificado el plano de mesas.'}</p>
      <ul class="thermal-table-states">${rows}</ul>${bnBlock}`;
    setText('#thermal-tables-note', tablesNote());

    const apply = $('#thermal-apply');
    if (apply) {
      // Sin personas detectadas (análisis antiguos) no hay estado de mesas que aplicar.
      apply.hidden = !(result.people_timeline || []).length;
      apply.textContent = result.tables_from_video
        ? `Actualizar el plano con estas ${result.tables_count} mesas`
        : 'Aplicar el estado de las mesas al plano';
    }
    const restore = $('#thermal-restore');
    if (restore) restore.hidden = !result.can_restore;
  }

  /** Muestra un análisis en el reproductor. `file` es el vídeo recién enviado (se ve sin descargarlo). */
  function showPlayer(data, file = null) {
    const player = $('#thermal-player');
    const video = $('#thermal-video');
    if (!player || !video) return;
    result = data;
    cancelAnimationFrame(drawFrame);
    if (videoUrl) URL.revokeObjectURL(videoUrl);
    videoUrl = file ? URL.createObjectURL(file) : '';
    const src = videoUrl || data.video_url;
    $('#thermal-stage').classList.toggle('no-video', !src);
    $('#thermal-no-video').hidden = Boolean(src);
    video.controls = Boolean(src);
    video.style.aspectRatio = src ? '' : String(data.frame_aspect || 16 / 9);
    if (src) video.src = src;
    else video.removeAttribute('src');
    video.load();
    player.hidden = false;
    $('#thermal-open-report').href = `?franja=${encodeURIComponent(data.slot)}`;
    $('#thermal-player-subtitle').textContent =
      `${data.filename} · ${data.slot_label} · Zona ${data.hottest_zone} la más transitada.` +
      (src ? ' Reproduce el vídeo: el calor se acumula con el movimiento.' : '');
    renderResult();
    player.scrollIntoView({ behavior: 'smooth', block: 'start' });
    video.addEventListener('loadeddata', draw, { once: true });
    requestAnimationFrame(draw);
  }

  async function openAnalysis(id, button) {
    if (button) button.disabled = true;
    try {
      const r = await fetch(`/api/vision/termico/${encodeURIComponent(id)}/`, { credentials: 'same-origin' });
      const data = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(data.error || data.detail || `Error ${r.status}`);
      showPlayer(data);
    } catch (err) {
      toast?.(err.message || 'No se pudo abrir el análisis.', 'error');
    } finally {
      if (button) button.disabled = false;
    }
  }

  async function applyToFloor() {
    const button = $('#thermal-apply');
    button.disabled = true;
    try {
      const data = await postJSON(`/api/vision/termico/${result.id}/aplicar/`);
      result = { ...result, ...data };
      renderResult();
      draw();
      toast?.(`Plano actualizado: ${data.tables_count} mesas.`, 'success');
    } catch (err) {
      setText('#thermal-tables-note', err.message || 'No se pudo actualizar el plano.', 'error');
    } finally {
      button.disabled = false;
    }
  }

  async function restoreFloor() {
    const button = $('#thermal-restore');
    button.disabled = true;
    try {
      const data = await postJSON(`/api/vision/termico/${result.id}/restaurar-plano/`);
      result = { ...result, plan_tables_count: data.tables_count };
      setText('#thermal-tables-note', `Plano restaurado: vuelve a tener ${data.tables_count} mesas.`, 'ok');
      toast?.('Plano anterior restaurado.', 'success');
    } catch (err) {
      setText('#thermal-tables-note', err.message || 'No se pudo restaurar el plano.', 'error');
    } finally {
      button.disabled = false;
    }
  }

  async function uploadVideo(event) {
    event.preventDefault();
    const form = event.currentTarget;
    const button = $('#thermal-submit');
    const file = form.elements.file.files[0];
    if (!file) return;

    button.disabled = true;
    // Un vídeo de 3 minutos (lo máximo que se analiza) tarda ~30 s: se avisa para que nadie recargue la página.
    setText('#thermal-status', `Analizando «${file.name}» con OpenCV… suele tardar menos de medio minuto.`, 'busy');
    try {
      const r = await fetch('/api/vision/termico/', {
        method: 'POST',
        body: new FormData(form),
        headers: { 'X-CSRFToken': csrf() },
        credentials: 'same-origin',
      });
      const data = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(data.error || `Error ${r.status}`);
      const where = data.aws_saved ? ' · mapa archivado en AWS S3' : '';
      setText('#thermal-status', `Listo: ${data.slot_label.toLowerCase()}, Zona ${data.hottest_zone} la más transitada${where}. ${data.slot_note || ''}`, data.slot_note ? 'busy' : 'ok');
      toast?.('Mapa térmico generado.', 'success');
      showPlayer(data, file);
    } catch (err) {
      setText('#thermal-status', err.message || 'No se pudo analizar el vídeo.', 'error');
    } finally {
      button.disabled = false;
    }
  }

  function initThermalReport() {
    $('#thermal-print')?.addEventListener('click', () => window.print());
    const form = $('#thermal-upload-form');
    if (form) {
      form.addEventListener('submit', uploadVideo);
      $('#thermal-slot')?.addEventListener('change', onSlotChange);
      $('#thermal-hour')?.addEventListener('change', onHourChange);
      onSlotChange();
    }

    const video = $('#thermal-video');
    if (!video) return;
    video.addEventListener('play', () => {
      cancelAnimationFrame(drawFrame);
      drawFrame = requestAnimationFrame(loop);
    });
    ['pause', 'seeked', 'timeupdate'].forEach((ev) => video.addEventListener(ev, () => video.paused && draw()));
    window.addEventListener('resize', draw);
    ['#thermal-show-heat', '#thermal-show-people', '#thermal-show-tables'].forEach((id) => $(id)?.addEventListener('change', draw));
    $('#thermal-apply')?.addEventListener('click', applyToFloor);
    $('#thermal-restore')?.addEventListener('click', restoreFloor);
    document.querySelectorAll('[data-thermal-open]').forEach((button) => {
      button.addEventListener('click', () => openAnalysis(button.dataset.thermalOpen, button));
    });
  }

  Object.assign(OptiFlow, { initThermalReport });
})();
