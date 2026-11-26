/* OptiFlow Dining · Mapa térmico: subida de vídeos, reproductor con calor en vivo, mesas e impresión. */
(() => {
  'use strict';

  const OptiFlow = (window.OptiFlow = window.OptiFlow || {});
  const { $, csrf, toast, escapeHtml } = OptiFlow;

  const STATE_COLORS = { disponible: '#10b981', activa: '#3b82f6', ocupada: '#ff7b3d' };
  const HEAT_MAX_ALPHA = 0.72;

  let result = null; // respuesta de /api/vision/termico/ del último vídeo enviado
  let videoUrl = '';
  let tables = []; // [{id, label, point:[x, y]}] — posición de cada mesa en la imagen
  let calibrating = -1; // índice de la mesa que se está marcando, -1 = sin calibrar
  let marked = {};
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
    if (!r.ok) throw new Error(data.error || `Error ${r.status}`);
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

  /** Escala de color JET (la misma del mapa térmico de OpenCV): azul → cian → amarillo → rojo. */
  function jet(v) {
    const c = (x) => Math.round(255 * Math.min(1, Math.max(0, x)));
    return [c(1.5 - Math.abs(4 * v - 3)), c(1.5 - Math.abs(4 * v - 2)), c(1.5 - Math.abs(4 * v - 1))];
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
      const [red, green, blue] = jet(value);
      const k = (r * cols + c) * 4;
      img.data[k] = red;
      img.data[k + 1] = green;
      img.data[k + 2] = blue;
      img.data[k + 3] = Math.round(255 * HEAT_MAX_ALPHA * Math.pow(value, 0.6));
    }));
    hctx.putImageData(img, 0, 0);
    ctx.imageSmoothingEnabled = true; // la rejilla pequeña se amplía suavizada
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

  function drawTables(ctx, rect) {
    const states = Object.fromEntries((result?.tables || []).map((t) => [t.table, t.state]));
    ctx.font = '600 11px Inter, system-ui, sans-serif';
    tables.forEach((t, i) => {
      const point = marked[t.id] || t.point;
      const x = rect.x + point[0] * rect.w;
      const y = rect.y + point[1] * rect.h;
      const color = calibrating === i ? '#ffffff' : STATE_COLORS[states[t.id]] || '#94a3b8';
      ctx.beginPath();
      ctx.arc(x, y, 9, 0, Math.PI * 2);
      ctx.fillStyle = color;
      ctx.globalAlpha = calibrating >= 0 && !marked[t.id] && calibrating !== i ? 0.35 : 0.9;
      ctx.fill();
      ctx.globalAlpha = 1;
      ctx.strokeStyle = '#0a162a';
      ctx.lineWidth = 2;
      ctx.stroke();
      const label = t.label.replace('Mesa ', 'M');
      ctx.fillStyle = 'rgba(10, 22, 42, 0.85)';
      const w = ctx.measureText(label).width + 8;
      ctx.fillRect(x + 11, y - 9, w, 18);
      ctx.fillStyle = '#ffffff';
      ctx.fillText(label, x + 15, y + 4);
    });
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
    const t = video.currentTime || 0;
    if ($('#thermal-show-heat')?.checked) drawHeat(ctx, rect, t);
    if ($('#thermal-show-people')?.checked && calibrating < 0) drawPeople(ctx, rect, t);
    if ($('#thermal-show-tables')?.checked || calibrating >= 0) drawTables(ctx, rect);
  }

  function loop() {
    draw();
    const video = $('#thermal-video');
    if (video && !video.paused && !video.ended) drawFrame = requestAnimationFrame(loop);
  }

  // --- Resultado y mesas ------------------------------------------------------------------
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
    box.innerHTML = `
      <div class="thermal-result-zones"><span>Tránsito:</span> ${zones}</div>
      <p class="thermal-note">${result.people_avg} personas de media (pico ${result.people_peak}) · ${result.duration_s} s de vídeo analizados en ${result.elapsed_s} s.
      ${result.applied ? 'El plano de mesas y la saturación de zonas ya se actualizaron.' : 'El plano de mesas no se modificó (opción desactivada).'}</p>
      <ul class="thermal-table-states">${rows}</ul>`;
  }

  function showPlayer(file) {
    const player = $('#thermal-player');
    const video = $('#thermal-video');
    if (!player || !video) return;
    if (videoUrl) URL.revokeObjectURL(videoUrl);
    videoUrl = URL.createObjectURL(file); // el vídeo se queda en el navegador: no se sube a ningún sitio más
    video.src = videoUrl;
    player.hidden = false;
    $('#thermal-open-report').href = `?franja=${encodeURIComponent(result.slot)}`;
    $('#thermal-player-subtitle').textContent =
      `${file.name} · ${result.slot_label} · Zona ${result.hottest_zone} la más transitada. Reproduce el vídeo: el calor se acumula con el movimiento.`;
    renderResult();
    player.scrollIntoView({ behavior: 'smooth', block: 'start' });
    video.addEventListener('loadeddata', draw, { once: true });
  }

  async function uploadVideo(event) {
    event.preventDefault();
    const form = event.currentTarget;
    const button = $('#thermal-submit');
    const file = form.elements.file.files[0];
    if (!file) return;

    button.disabled = true;
    // El análisis tarda ~1 s por cada segundo de vídeo: se avisa para que nadie recargue la página.
    setText('#thermal-status', `Analizando «${file.name}» con OpenCV… puede tardar alrededor de un segundo por cada segundo de vídeo.`, 'busy');
    try {
      const r = await fetch('/api/vision/termico/', {
        method: 'POST',
        body: new FormData(form),
        headers: { 'X-CSRFToken': csrf() },
        credentials: 'same-origin',
      });
      const data = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(data.error || `Error ${r.status}`);
      result = data;
      const where = data.aws_saved ? ' · mapa archivado en AWS S3' : '';
      setText('#thermal-status', `Listo: ${data.slot_label.toLowerCase()}, Zona ${data.hottest_zone} la más transitada${where}. ${data.slot_note}`, data.slot_note ? 'busy' : 'ok');
      toast?.('Mapa térmico generado.', 'success');
      showPlayer(file);
    } catch (err) {
      setText('#thermal-status', err.message || 'No se pudo analizar el vídeo.', 'error');
    } finally {
      button.disabled = false;
    }
  }

  // --- Ubicar las mesas en la imagen con un clic cada una -----------------------------------
  function calibrationHint() {
    const t = tables[calibrating];
    setText('#thermal-calibrate-hint', `Haz clic en la imagen donde está ${t.label} (${calibrating + 1} de ${tables.length}).`, 'busy');
  }

  function startCalibration() {
    if (!tables.length) return;
    $('#thermal-video')?.pause();
    marked = {};
    calibrating = 0;
    $('#thermal-stage').classList.add('is-calibrating');
    $('#thermal-calibrate-cancel').hidden = false;
    $('#thermal-calibrate').disabled = true;
    calibrationHint();
    draw();
  }

  function stopCalibration(message = '', state = '') {
    calibrating = -1;
    $('#thermal-stage').classList.remove('is-calibrating');
    $('#thermal-calibrate-cancel').hidden = true;
    $('#thermal-calibrate').disabled = false;
    setText('#thermal-calibrate-hint', message, state);
    draw();
  }

  async function onStageClick(event) {
    if (calibrating < 0) return;
    const video = $('#thermal-video');
    const bounds = video.getBoundingClientRect();
    const rect = contentRect(video);
    const x = (event.clientX - bounds.left - rect.x) / rect.w;
    const y = (event.clientY - bounds.top - rect.y) / rect.h;
    if (x < 0 || x > 1 || y < 0 || y > 1) return; // clic en la franja negra, fuera de la imagen
    marked[tables[calibrating].id] = [Number(x.toFixed(4)), Number(y.toFixed(4))];
    calibrating += 1;
    if (calibrating < tables.length) {
      calibrationHint();
      draw();
      return;
    }
    try {
      await postJSON('/api/vision/termico/mesas/', { points: marked });
      tables = tables.map((t) => ({ ...t, point: marked[t.id] || t.point }));
      const applied = await postJSON(`/api/vision/termico/${result.id}/aplicar/`);
      result = { ...result, tables: applied.tables, applied: true };
      renderResult();
      stopCalibration('Mesas ubicadas: se recalculó la ocupación con su posición real y se actualizó el plano.', 'ok');
    } catch (err) {
      stopCalibration(err.message || 'No se pudo guardar la posición de las mesas.', 'error');
    }
  }

  function initThermalReport() {
    $('#thermal-print')?.addEventListener('click', () => window.print());
    const form = $('#thermal-upload-form');
    if (!form) return;
    try {
      tables = JSON.parse($('#thermal-camera-tables')?.textContent || '[]');
    } catch (_) {
      tables = [];
    }
    form.addEventListener('submit', uploadVideo);
    $('#thermal-slot')?.addEventListener('change', onSlotChange);
    $('#thermal-hour')?.addEventListener('change', onHourChange);
    onSlotChange();

    const video = $('#thermal-video');
    video?.addEventListener('play', () => {
      cancelAnimationFrame(drawFrame);
      drawFrame = requestAnimationFrame(loop);
    });
    ['pause', 'seeked', 'timeupdate'].forEach((ev) => video?.addEventListener(ev, () => video.paused && draw()));
    window.addEventListener('resize', draw);
    ['#thermal-show-heat', '#thermal-show-people', '#thermal-show-tables'].forEach((id) => $(id)?.addEventListener('change', draw));
    $('#thermal-calibrate')?.addEventListener('click', startCalibration);
    $('#thermal-calibrate-cancel')?.addEventListener('click', () => stopCalibration('Ubicación de mesas cancelada: no se guardó nada.'));
    $('#thermal-overlay')?.addEventListener('click', onStageClick);
  }

  Object.assign(OptiFlow, { initThermalReport });
})();
