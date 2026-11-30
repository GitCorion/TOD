import { api } from '../api.js';
import { esc, fmtBytes, fmtDate, fmtRelative } from '../format.js';
import { eventLabel } from '../labels.js';
import { navigate } from '../router.js';
import {
  logRows, metricRows, outcomeLabel, progressLine, sessionChip, sourceLabel,
  streamSamplesHtml, timelineHtml,
} from '../playback_ui.js';
import { $, empty, icon, setHeader, thumb } from '../ui.js';

let detailTimer = null;
let logsTimer = null;
let lastDetail = null;
let timerGeneration = 0;

function stopTimers() {
  timerGeneration += 1;
  if (detailTimer) { clearTimeout(detailTimer); detailTimer = null; }
  if (logsTimer) { clearInterval(logsTimer); logsTimer = null; }
  lastDetail = null;
}

/** Actualiza solo lo que cambió: así no se pierden los <details> abiertos ni el scroll. */
function updateBody(data) {
  const current = $('#playbackBody');
  if (!current) return;
  if (!current.querySelector('#playbackFlow')) {
    current.innerHTML = bodyHtml(data);
    return;
  }
  const template = document.createElement('template');
  template.innerHTML = bodyHtml(data);
  for (const id of [
    'playbackSummary', 'playbackStart', 'playbackLive', 'playbackFlow',
    'playbackSessions', 'playbackEvents', 'playbackFailures',
  ]) {
    const next = template.content.querySelector(`#${id}`);
    const old = current.querySelector(`#${id}`);
    if (next && old && next.innerHTML !== old.innerHTML) old.innerHTML = next.innerHTML;
  }
}

function detailUrl(key, level = '', q = '') {
  const params = new URLSearchParams({ key });
  if (level) params.set('level', level);
  if (q) params.set('q', q);
  return `/api/playback/detail?${params}`;
}

function titleFor(item) {
  if (item.kind === 'series' && item.season && item.episode) {
    return `T${String(item.season).padStart(2, '0')}E${String(item.episode).padStart(2, '0')}`;
  }
  return item.year ? String(item.year) : '—';
}

function eventsHtml(events) {
  if (!events || !events.length) return empty('Sin eventos', 'Las acciones sobre este título aparecerán aquí.');
  return `<div class="table-wrap"><table class="table--stack">
    <thead><tr><th>Cuándo</th><th>Evento</th><th>Datos</th></tr></thead>
    <tbody>${events.map((event) => `<tr>
      <td data-label="Cuándo" class="nowrap"><span title="${esc(fmtDate(event.ts))}">${esc(fmtRelative(event.ts))}</span></td>
      <td data-label="Evento">${esc(eventLabel(event.kind))}</td>
      <td data-label="Datos"><details class="event-payload"><summary>ver datos</summary><pre>${esc(event.payload || '')}</pre></details></td>
    </tr>`).join('')}</tbody>
  </table></div>`;
}

function failuresHtml(failures) {
  if (!failures || !failures.length) return '<p class="muted tiny" style="margin:0">Sin fallos registrados por el guard de streaming.</p>';
  return `<div class="table-wrap"><table class="table--stack">
    <thead><tr><th>Motivo</th><th>Release</th><th>Registrado</th><th>Hasta</th></tr></thead>
    <tbody>${failures.map((failure) => `<tr>
      <td data-label="Motivo">${esc(failure.reason || '—')}</td>
      <td data-label="Release">${failure.release_id ? `#${failure.release_id}` : '—'}</td>
      <td data-label="Registrado">${esc(fmtRelative(failure.created_at))}</td>
      <td data-label="Hasta">${esc(fmtRelative(failure.until))}</td>
    </tr>`).join('')}</tbody>
  </table></div>`;
}

function sessionsHtml(data) {
  const sessions = data.jellyfin_sessions || [];
  const leases = data.leases || [];
  if (!sessions.length && !leases.length) {
    return '<p class="muted tiny" style="margin:0">Ninguna sesión ni lease reciente para este título.</p>';
  }
  const rows = [
    ...sessions.map((session) => ({
      session: session.session_id, ip: session.remote, agent: session.client,
      seen: session.last_activity, extra: session.item_name || '', kind: 'Jellyfin',
      result: session.position?.rate !== null && session.position?.rate !== undefined
        ? `${session.position.rate}× · ${session.position.stalls} parones`
        : '—',
    })),
    ...leases.map((lease) => ({
      session: lease.session_id, ip: lease.client_ip, agent: lease.user_agent,
      seen: lease.last_seen, extra: '', kind: 'Reproductor', result: '—',
    })),
    ...(data.intents || []).map((intent) => ({
      session: `intención #${intent.id}`, ip: intent.client_ip, agent: intent.user_agent,
      seen: intent.created_at, extra: intent.source || '', kind: 'Intento',
      result: intent.first_byte_at ? 'Vídeo servido'
        : intent.ready_at ? 'Solo preparado' : 'Sin primer byte',
    })),
  ];
  return `<div class="table-wrap"><table class="table--stack">
    <thead><tr><th>Tipo</th><th>Sesión</th><th>Origen</th><th>Agente</th><th>Resultado</th><th>Visto</th></tr></thead>
    <tbody>${rows.map((row) => `<tr>
      <td data-label="Tipo">${esc(row.kind)}</td>
      <td data-label="Sesión">${esc(row.session || '—')}${row.extra ? `<small class="tiny faint">${esc(row.extra)}</small>` : ''}</td>
      <td data-label="Origen">${esc(row.ip || '—')}</td>
      <td data-label="Agente">${esc(row.agent || '—')}</td>
      <td data-label="Resultado">${esc(row.result || '—')}</td>
      <td data-label="Visto" class="nowrap">${esc(fmtRelative(row.seen))}</td>
    </tr>`).join('')}</tbody>
  </table></div>`;
}

function bodyHtml(data) {
  const status = data.status || {};
  const metrics = [['Resultado', outcomeLabel(data)], ...metricRows(status)];
  if (data.playback_file) {
    const file = data.playback_file;
    metrics.splice(
      1, 0,
      ['Fichero', file.name || '—'],
      ['Ruta', file.path || '—'],
      ['Almacenamiento', file.storage || '—'],
      ['Tamaño', fmtBytes(file.size_bytes)],
    );
  }
  const noDetection = data.jellyfin_detection === false;
  return `
    <div class="panel section" id="playbackSummary" style="margin-top:0">
      <div class="panel-body">
        <div class="row" style="gap:12px;flex-wrap:nowrap">
          ${thumb(data.poster_path, data.title)}
          <div class="info">
            <h2 style="margin:0;font-size:17px">${esc(data.title || data.key)}</h2>
            <div class="tiny faint">${esc(titleFor(data))} · <span class="mono">${esc(data.key)}</span></div>
            <div class="row" style="gap:6px;margin-top:6px;flex-wrap:wrap">
              ${sessionChip(data)}
              ${data.asset_id ? `<a class="btn btn-sm btn-ghost" href="#/title/${data.asset_id}">Abrir ficha</a>` : ''}
            </div>
            ${noDetection ? `<div class="tiny faint" style="margin-top:4px">Sin datos de Jellyfin: la sesión se infiere de los leases activos.</div>` : ''}
            ${data.playback_note ? `<div class="tiny faint" style="margin-top:4px">${esc(data.playback_note)}</div>` : ''}
            ${data.selected_release_id ? `<div class="tiny faint" style="margin-top:4px">Versión servida: <span class="mono">#${data.selected_release_id}</span>${data.status?.selection ? ` · ${esc(data.status.selection.reason || '—')}` : ''}${data.status?.recommended_release_id && data.status.recommended_release_id !== data.selected_release_id ? ` · recomendada #${data.status.recommended_release_id}` : ''}</div>` : ''}
          </div>
        </div>
      </div>
    </div>

    <div class="grid grid-2 section">
      <div class="panel flush" id="playbackStart">
        <div class="panel-head"><h2>${icon('play', 'sm')} Cómo arrancó</h2></div>
        <div class="panel-body" style="padding-top:6px">
          ${timelineHtml(data.timeline)}
          ${progressLine(status)}
          <div class="tiny faint">Actualizado ${esc(fmtRelative(data.generated_at))}${data.qbit_error ? ` · qBittorrent: ${esc(data.qbit_error)}` : ''}</div>
        </div>
      </div>
      <div class="panel flush" id="playbackLive">
        <div class="panel-head"><h2>Estado en vivo</h2></div>
        <div class="panel-body" style="padding-top:6px">
          ${metrics.length ? metrics.map(([label, value]) => `<div class="kv"><span>${esc(label)}</span><span class="mono">${esc(value)}</span></div>`).join('') : '<p class="muted tiny">Sin estado disponible.</p>'}
        </div>
      </div>
    </div>

    <div class="panel flush section" id="playbackFlow">
      <div class="panel-head"><h2>Flujo de vídeo (últimos 60 s)</h2></div>
      <div class="panel-body" style="padding-top:6px">${streamSamplesHtml(data.stream_samples, data.playback_route)}</div>
    </div>

    <div class="panel flush section" id="playbackSessions">
      <div class="panel-head"><h2>Sesiones e intentos</h2>${data.jellyfin_error ? `<span class="right tiny faint">Jellyfin: ${esc(data.jellyfin_error)}</span>` : ''}</div>
      <div class="panel-body" style="padding:0">${sessionsHtml(data)}</div>
    </div>

    <div class="grid grid-2 section">
      <div class="panel flush" id="playbackEvents">
        <div class="panel-head"><h2>Eventos del título</h2></div>
        <div class="panel-body" style="padding:0">${eventsHtml(data.events)}</div>
      </div>
      <div class="panel flush" id="playbackFailures">
        <div class="panel-head"><h2>Fallos del guard</h2></div>
        <div class="panel-body" style="padding:0">${failuresHtml(data.stream_failures)}</div>
      </div>
    </div>`;
}

function logsHtml(data, level, q) {
  return `<div class="panel flush">
    <div class="panel-head">
      <h2>${icon('terminal', 'sm')} Registros</h2>
      <a class="right tiny faint" href="#/logs?q=${encodeURIComponent(data.key)}">Ver todos</a>
    </div>
    <div class="log-toolbar">
      <div class="seg seg-quiet" role="group" aria-label="Nivel de registro">
        ${[
          ['', 'Todos'], ['INFO', 'Info'], ['WARNING', 'Avisos'], ['ERROR', 'Errores'],
        ].map(([value, label]) => `<button class="seg-item ${level === value ? 'active' : ''}" data-action="playback-logs-level" data-level="${value}">${label}</button>`).join('')}
      </div>
      <label class="library-search" style="flex:1 1 220px;max-width:340px;height:30px">
        ${icon('search')}
        <input id="playbackLogsQuery" value="${esc(q)}" placeholder="Filtrar registros…" autocomplete="off" aria-label="Filtrar registros">
      </label>
      <div class="row" style="margin-left:auto">
        <label class="inline check tiny"><input type="checkbox" id="playbackLogsAuto" checked> Auto (5s)</label>
        <button class="btn btn-sm btn-ghost" data-action="playback-logs-refresh">${icon('refresh', 'sm')} Actualizar</button>
      </div>
    </div>
    <div class="log-viewer" id="playbackLogViewer">${logRows(data.logs)}</div>
    <div class="panel-body" style="padding-top:8px">
      <span class="tiny faint">Filtrados por título, hash y release.</span>
    </div>
  </div>`;
}

function startTimers(key, level, q, firstData = null) {
  stopTimers();
  lastDetail = firstData;
  // 2 s mientras hay reproducción (un tirón de 2 s debe verse), 5 s en reposo.
  const scheduleDetail = () => {
    const generation = timerGeneration;
    const active = lastDetail && ['playing', 'preparing'].includes(lastDetail.activity);
    detailTimer = setTimeout(async () => {
      detailTimer = null;
      if (generation !== timerGeneration) return;
      if (!$('#playbackBody')) { stopTimers(); return; }
      if (!document.hidden) {
        try {
          const data = await api(detailUrl(key));
          if (generation !== timerGeneration) return;
          lastDetail = data;
          updateBody(data);
        } catch (_) { /* polling no debe romper la vista */ }
      }
      if (generation === timerGeneration) scheduleDetail();
    }, active ? 2000 : 5000);
  };
  scheduleDetail();

  const syncLogs = () => {
    if (logsTimer) clearInterval(logsTimer);
    logsTimer = null;
    if ($('#playbackLogsAuto')?.checked) {
      logsTimer = setInterval(async () => {
        const viewer = $('#playbackLogViewer');
        if (!viewer) { stopTimers(); return; }
        if (document.hidden) return;
        try {
          const data = await api(detailUrl(key, level, q));
          const current = $('#playbackLogViewer');
          if (current) current.innerHTML = logRows(data.logs);
        } catch (_) { /* polling no debe romper la vista */ }
      }, 5000);
    }
  };
  $('#playbackLogsAuto')?.addEventListener('change', syncLogs);
  $('#playbackLogsQuery')?.addEventListener('keydown', (event) => {
    if (event.key === 'Enter') {
      event.preventDefault();
      navigate('playback', [], { key, level, q: event.target.value.trim() }, { replace: true });
    }
  });
  syncLogs();
}

async function renderIndex({ signal }) {
  const data = await api('/api/playback/now?limit=20&recent=1', { signal });
  const items = data.items || [];
  const rows = items.length ? `<div class="media-rows">${items.map((item) => {
    const status = item.status || {};
    return `<a class="media-row" href="#/playback?key=${encodeURIComponent(item.key)}">
      ${thumb(item.poster_path, item.title)}
      <div class="info"><strong>${esc(item.title || item.key)}</strong><small>${esc(titleFor(item))} · ${esc(sourceLabel(status.source))}</small></div>
      ${sessionChip(item)}
      ${icon('chevron', 'sm')}
    </a>`;
  }).join('')}</div>` : empty(
    'Sin reproducciones',
    'Abre un .strm en Jellyfin para ver aquí el estado, el arranque y los registros.',
  );
  $('#view').innerHTML = `
    <div class="panel section" style="margin-top:0">
      <div class="panel-head"><h2>Sesiones de reproducción</h2><a class="right tiny faint" href="#/dashboard">Inicio</a></div>
      <div class="panel-body" style="padding:0">${rows}</div>
    </div>`;
}

export async function renderPlayback({ query, signal }) {
  stopTimers();
  const key = String(query.get('key') || '').trim();
  const level = String(query.get('level') || '').trim();
  const q = String(query.get('q') || '').trim();
  setHeader('Reproducción');
  if (!key) {
    await renderIndex({ signal });
    return;
  }
  const data = await api(detailUrl(key, level, q), { signal });
  $('#view').innerHTML = `
    <div id="playbackBody">${bodyHtml(data)}</div>
    <div class="section">${logsHtml(data, level, q)}</div>`;
  startTimers(key, level, q, data);
}
