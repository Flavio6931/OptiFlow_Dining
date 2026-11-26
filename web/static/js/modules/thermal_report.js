/* OptiFlow Dining · Mapa térmico: subida de vídeos para el análisis por franja e impresión del informe. */
(() => {
  'use strict';

  const OptiFlow = (window.OptiFlow = window.OptiFlow || {});
  const { $, csrf, toast } = OptiFlow;

  function setStatus(text, state = '') {
    const status = $('#thermal-status');
    if (!status) return;
    status.textContent = text;
    status.dataset.state = state;
  }

  /** Envía el vídeo a /api/vision/termico/ y abre el informe de la franja en la que se guardó. */
  async function uploadVideo(event) {
    event.preventDefault();
    const form = event.currentTarget;
    const button = $('#thermal-submit');
    const file = form.elements.file.files[0];
    if (!file) return;

    button.disabled = true;
    // El análisis tarda ~6 s por cada 15 s de vídeo: se avisa para que nadie recargue la página.
    setStatus(`Analizando «${file.name}» con OpenCV… puede tardar hasta un minuto, no cierres la página.`, 'busy');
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
      setStatus(`Listo: en ${data.slot_label.toLowerCase()} la Zona ${data.hottest_zone} es la más transitada${where}.`, 'ok');
      toast?.('Mapa térmico generado.', 'success');
      window.location.href = `?franja=${encodeURIComponent(data.slot)}`;
    } catch (err) {
      setStatus(err.message || 'No se pudo analizar el vídeo.', 'error');
      button.disabled = false;
    }
  }

  function initThermalReport() {
    $('#thermal-upload-form')?.addEventListener('submit', uploadVideo);
    $('#thermal-print')?.addEventListener('click', () => window.print());
  }

  Object.assign(OptiFlow, { initThermalReport });
})();
