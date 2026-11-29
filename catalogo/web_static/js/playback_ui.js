import { esc, fmtBytes, fmtDate, fmtDuration, fmtEta, fmtRelative, fmtSpeed } from './format.js';

const STATE_LABELS = {
  COLD: ['Frío', 'muted'],
  AVAILABLE: ['Disponible', 'ok'],
  ACTIVATING: ['Activando', 'info'],
  DOWNLOADING_LOCAL: ['Descargando', 'info'],
  DOWNLOADING: ['Descargando', 'info'],
  QUEUED: ['En cola', 'warn'],
  PREPARING: ['Preparando', 'info'],
  BUFFERING: ['Bucleando', 'info'],
  STREAMING: ['Reproduciendo', 'ok'],
  SEEDING: ['Sembrando', 'ok'],
  PAUSED: ['Pausado', 'warn'],
  ERROR: ['Error', 'bad'],
  UNAVAILABLE: ['Sin fuente', 'warn'],
  SWITCHING: ['Cambiando fuente', 'warn'],
};

export function chip(label, tone = 'muted') {
  return `<span class="status ${tone}">${esc(label)}</span>`;
}

export function playbackChip(status) {
  if (!status) return chip('Sin estado', 'muted');
  if (status.error) return chip('Sin estado', 'warn');
  const playback = String(status.playback_state || '').toUpperCase();
  if (playback === 'READY') return chip('Reproduciendo', 'ok');
  if (playback === 'PREPARING') return chip('Preparando', 'info');
  if (playback === 'SWITCHING') return chip('Cambiando fuente', 'warn');
  if (playback === 'BUFFERING') return chip('Bucleando', 'info');
  const label = STATE_LABELS[String(status.state || '').toUpperCase()];
  if (label) return chip(label[0], label[1]);
  return chip(status.state || 'Desconocido', 'muted');
}

export function activityChip(activity) {
  if (activity === 'playing') return chip('En reproducción', 'ok');
  if (activity === 'preparing') return chip('Preparando', 'info');
  return chip('Reciente', 'muted');
}

export function progressLine(status) {
  const progress = Math.max(0, Math.min(100, Math.round((Number(status?.progress) || 0) * 100)));
  const tone = status?.state === 'ERROR' ? 'bad' : status?.stream_ready ? 'green' : '';
  return `<div class="bar ${tone}" role="progressbar" aria-valuenow="${progress}" aria-valuemin="0" aria-valuemax="100" aria-label="Progreso de la descarga"><i style="width:${progress}%"></i></div>`;
}

export function metricRows(status) {
  if (!status) return [];
  const rows = [
    ['Estado', String(status.state || '—')],
    ['Fase', String(status.playback_state || '—')],
    ['Fuente', String(status.source || '—')],
  ];
  if (status.waiting_reason) rows.push(['Esperando', String(status.waiting_reason)]);
  rows.push(['Progreso', `${Math.round((Number(status.progress) || 0) * 100)} %`]);
  if (status.buffer_bytes !== null && status.buffer_bytes !== undefined) {
    rows.push(['Buffer', `${fmtBytes(status.buffer_bytes)} / ${fmtBytes(status.buffer_required)}${status.buffer_stalled ? ' (estancado)' : ''}`]);
  }
  if (status.buffer_eta_seconds) rows.push(['ETA de buffer', fmtEta(status.buffer_eta_seconds)]);
  if (status.speed_bps) rows.push(['Velocidad', fmtSpeed(status.speed_bps)]);
  if (status.eta_seconds) rows.push(['ETA', fmtEta(status.eta_seconds)]);
  if (status.seeds !== undefined || status.peers !== undefined) {
    rows.push(['Semillas / pares', `${status.seeds ?? 0} / ${status.peers ?? 0}`]);
  }
  if (status.swarm_connected_seeds !== undefined || status.swarm_speed_bps) {
    rows.push(['Swarm', `${status.swarm_connected_seeds ?? '—'} semillas · ${status.swarm_speed_bps ? fmtSpeed(status.swarm_speed_bps) : '—'}`]);
  }
  if (status.quality) rows.push(['Calidad', String(status.quality)]);
  if (status.audio) rows.push(['Audio', String(status.audio)]);
  if (status.tracker) rows.push(['Tracker', String(status.tracker)]);
  if (status.privacy) rows.push(['Privacidad', String(status.privacy)]);
  if (status.release_id) rows.push(['Release', `#${status.release_id}`]);
  if (status.file_index !== undefined && status.file_index !== null) rows.push(['Índice de fichero', String(status.file_index)]);
  if (status.info_hash) rows.push(['Info hash', String(status.info_hash)]);
  if (status.prepare_ms !== undefined && status.prepare_ms !== null) rows.push(['Arranque', `${status.prepare_ms} ms hasta listo`]);
  if (status.first_byte_ms !== undefined && status.first_byte_ms !== null) rows.push(['Primer byte', `${status.first_byte_ms} ms`]);
  if (status.stream_switch_reason) rows.push(['Último cambio', String(status.stream_switch_reason)]);
  return rows;
}

export function timelineHtml(timeline) {
  const steps = timeline?.steps || [];
  if (!steps.length) return '<p class="muted tiny">Sin datos de arranque.</p>';
  let previous = null;
  const items = steps.map((step, index) => {
    const reached = Boolean(step.at);
    const optional = index >= 3;
    const cls = reached ? 'done' : optional ? 'idle' : 'pending';
    const delta = reached && previous ? fmtDuration(previous, step.at) : null;
    if (reached) previous = step.at;
    const detail = [step.detail, delta ? `+${delta}` : ''].filter(Boolean).join(' · ');
    return `<li class="playback-step ${cls}">
      <span class="playback-step-mark" aria-hidden="true"></span>
      <div class="info">
        <strong>${esc(step.label)}</strong>
        <small>${esc(detail || (reached ? fmtRelative(step.at) : 'sin alcanzar'))}</small>
      </div>
      <span class="tiny faint nowrap" title="${esc(fmtDate(step.at))}">${reached ? esc(fmtRelative(step.at)) : '—'}</span>
    </li>`;
  }).join('');
  return `<ol class="playback-steps">${items}</ol>`;
}

export function logRows(items) {
  if (!items || !items.length) {
    return '<div class="pad muted tiny">No hay registros que coincidan con este título.</div>';
  }
  return items.map((entry) => `<div class="log-row">
    <span class="log-ts">${esc(entry.ts || '')}</span>
    <span class="log-lvl ${esc(entry.level || 'INFO')}">${esc(entry.level || 'INFO')}</span>
    <span class="log-logger" title="${esc(entry.logger || '')}">${esc(entry.logger || '')}</span>
    <span class="log-msg">${esc(entry.message || '')}</span>
  </div>`).join('');
}
