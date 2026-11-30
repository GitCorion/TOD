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

export function sourceLabel(value) {
  const labels = {
    library: 'En Radarr/Sonarr',
    local_seed: 'Local',
    torrent: 'Torrent',
    arr: 'Radarr/Sonarr',
    unavailable: 'Sin fuente',
  };
  return labels[value] || (value ? String(value) : '—');
}

const OUTCOME_LABELS = {
  playing: ['Reproduciendo', 'ok'],
  preparing: ['En preparación', 'info'],
  played: ['Vídeo servido', 'ok'],
  prepared: ['Solo preparado', 'info'],
  failed: ['No llegó a reproducirse', 'warn'],
  unknown: ['Sin confirmación', 'muted'],
  none: ['Sin sesión registrada', 'muted'],
};

export function outcomeLabel(item) {
  if (item?.outcome === 'none' && item?.status?.stream_ready && !item?.status?.error) {
    return 'Disponible';
  }
  return (OUTCOME_LABELS[item?.outcome] || OUTCOME_LABELS.none)[0];
}

/** Un solo estado: «Reproduciendo» exige sesión real; el resto dice qué pasó. */
export function sessionChip(item) {
  const status = item?.status || {};
  if (status.error) return chip('Sin estado', 'warn');
  const activity = item?.activity || 'past';
  if (activity === 'playing') {
    const phase = String(status.playback_state || '').toUpperCase();
    const phases = {
      READY: ['Reproduciendo', 'ok'],
      PREPARING: ['Preparando', 'info'],
      SWITCHING: ['Cambiando fuente', 'warn'],
      BUFFERING: ['Bucleando', 'info'],
      UNAVAILABLE: ['Sin fuente', 'warn'],
    };
    if (phases[phase]) return chip(phases[phase][0], phases[phase][1]);
    const fallback = STATE_LABELS[String(status.state || '').toUpperCase()];
    return chip(fallback ? fallback[0] : 'En curso', fallback ? fallback[1] : 'info');
  }
  if (activity === 'preparing') return chip('Preparando', 'info');
  if (item?.outcome === 'none' && status.stream_ready) {
    return chip('Disponible', 'ok');
  }
  const outcome = OUTCOME_LABELS[item?.outcome] || OUTCOME_LABELS.none;
  return chip(outcome[0], outcome[1]);
}

export function progressLine(status) {
  const progress = Math.max(0, Math.min(100, Math.round((Number(status?.progress) || 0) * 100)));
  const tone = status?.state === 'ERROR' ? 'bad' : status?.stream_ready ? 'green' : '';
  return `<div class="bar ${tone}" role="progressbar" aria-valuenow="${progress}" aria-valuemin="0" aria-valuemax="100" aria-label="Progreso de la descarga"><i style="width:${progress}%"></i></div>`;
}

export function metricRows(status) {
  if (!status) return [];
  const stateLabel = STATE_LABELS[String(status.state || '').toUpperCase()];
  const rows = [
    ['Estado', stateLabel ? stateLabel[0] : String(status.state || '—')],
    ['Fase', String(status.playback_state || '—')],
    ['Fuente', sourceLabel(status.source)],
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
  const header = timeline?.from_history
    ? '<div class="tiny faint" style="margin-bottom:6px">Última intención registrada; esta sesión no pasó por TOD.</div>'
    : '';
  return `${header}<ol class="playback-steps">${items}</ol>`;
}

const ROUTE_LABELS = {
  proxy_tod: ['TOD proxya los bytes', 'ok'],
  direct_local_o_transcode: ['Sin peticiones a TOD: fichero directo o transcode de Jellyfin', 'warn'],
  desconocida: ['Sin datos para decidir la ruta', 'muted'],
};

export function streamSamplesHtml(samples = [], route = 'desconocida') {
  const [routeLabel, routeTone] = ROUTE_LABELS[route] || ROUTE_LABELS.desconocida;
  if (!samples.length) {
    return `<div class="kv"><span>Ruta</span><span>${chip(routeLabel, routeTone)}</span></div>
      <p class="muted tiny" style="margin:8px 0 0">Sin peticiones de vídeo en los últimos 60 s. Si la película está en curso y no aparecen muestras, Jellyfin está sirviendo el fichero por su cuenta (directo o transcode).</p>`;
  }
  const first = samples[0];
  const last = samples[samples.length - 1];
  const seconds = Math.max(0.001, (Date.parse(last.ts) - Date.parse(first.ts)) / 1000);
  const bytes = samples.reduce((sum, item) => sum + (Number(item.bytes_sent) || 0), 0);
  const waited = Math.max(...samples.map((item) => Number(item.piece_wait_ms) || 0));
  const stalls = samples.filter((item) => item.stall).length;
  const calls = samples.reduce((sum, item) => sum + (Number(item.qbit_calls) || 0), 0);
  const rows = samples.slice(-12).reverse().map((item) => `<tr>
    <td data-label="Hora" class="nowrap">${esc(fmtRelative(item.ts))}</td>
    <td data-label="Origen">${esc(item.source || '—')}</td>
    <td data-label="Rango" class="mono tiny">${Number(item.start || 0).toLocaleString()}–${Number(item.end || 0).toLocaleString()}</td>
    <td data-label="Enviado">${esc(fmtBytes(item.bytes_sent))}</td>
    <td data-label="Duración">${Math.round(Number(item.duration_ms) || 0)} ms</td>
    <td data-label="Espera">${Math.round(Number(item.piece_wait_ms) || 0)} ms</td>
    <td data-label="qBit">${Number(item.qbit_calls) || 0}</td>
    <td data-label="Corte">${item.stall ? chip('sí', 'warn') : '—'}</td>
  </tr>`).join('');
  return `<div class="kv"><span>Ruta</span><span>${chip(routeLabel, routeTone)}</span></div>
    <div class="grid grid-2" style="gap:8px;margin:8px 0">
      <div class="kv"><span>Flujo medio</span><span class="mono">${esc(fmtSpeed(bytes / seconds))}</span></div>
      <div class="kv"><span>Bloques enviados</span><span class="mono">${samples.length}</span></div>
      <div class="kv"><span>Máx. espera de piezas</span><span class="mono">${Math.round(waited)} ms</span></div>
      <div class="kv"><span>Cortes / consultas qBit</span><span class="mono">${stalls} / ${calls}</span></div>
    </div>
    <div class="table-wrap"><table class="table--stack">
      <thead><tr><th>Hora</th><th>Origen</th><th>Rango</th><th>Enviado</th><th>Duración</th><th>Espera</th><th>qBit</th><th>Corte</th></tr></thead>
      <tbody>${rows}</tbody>
    </table></div>`;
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
