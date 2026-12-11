import { api, apiPost } from '../api.js';
import { esc, fmtInt, fmtRelative } from '../format.js';
import { route } from '../router.js';
import { state } from '../store.js';
import { $, closeModal, confirmModal, empty, icon, openModal, poster, setHeader, status, toast } from '../ui.js';

export const ROLE_LABELS = {
  all: 'Todo (actor y equipo)',
  cast: 'Solo reparto (actor/actriz)',
  director: 'Solo dirección / creación',
  cast_director: 'Reparto y dirección',
  crew: 'Solo equipo técnico',
};

export const MEDIA_LABELS = {
  both: 'Películas y series',
  movie: 'Solo películas',
  series: 'Solo series',
};

export const IMPORT_MODE_LABELS = {
  all: 'Toda la filmografía (pasada y futura)',
  future: 'Solo próximos estrenos',
};

export const SERIES_PRESET_LABELS = {
  all: 'Todas las temporadas',
  future: 'Solo futuros',
  missing: 'Solo faltantes',
  first_season: 'Primera temporada',
  latest_season: 'Última temporada',
  pilot: 'Solo piloto (S01E01)',
  none: 'Ninguno',
};

const DEPT_ES = {
  Acting: 'Interpretación',
  Directing: 'Dirección',
  Writing: 'Guion',
  Production: 'Producción',
  Creator: 'Creación',
  Sound: 'Sonido',
  Camera: 'Fotografía',
  Editing: 'Montaje',
};

export function departmentLabel(dept) {
  return DEPT_ES[dept] || dept || 'Cine y TV';
}

export function personAvatar(path, name, size = 'w185') {
  if (path) return poster(path, name, { size });
  const initials = String(name || '?')
    .trim()
    .split(/\s+/)
    .slice(0, 2)
    .map((p) => p.slice(0, 1).toUpperCase())
    .join('');
  return `<span class="noimg" aria-hidden="true">${esc(initials || '?')}</span>`;
}

export function openPersonMonitorModal(person, existing = null, meta = {}) {
  const tmdbId = Number(person.tmdb_id || person.tmdb || existing?.tmdb_id || 0);
  const name = person.name || existing?.name || `Persona ${tmdbId}`;
  const current = existing || {
    media_scope: 'both',
    role_scope: person.known_for_department === 'Directing' ? 'director' : 'all',
    import_mode: 'all',
    series_monitor_mode: 'all',
    monitor_new: true,
    exclude_talk_shows: true,
    enabled: true,
    quality_profile_id: '',
    root_folder_id: '',
    tag_id: '',
  };
  const profiles = meta.profiles || state.peopleMeta?.profiles || [];
  const rootFolders = meta.root_folders || state.peopleMeta?.root_folders || [];
  const tags = meta.tags || state.peopleMeta?.tags || [];

  const body = `<form id="personMonitorForm" class="stack" style="gap:10px">
    <input type="hidden" name="tmdb_id" value="${tmdbId}">
    <input type="hidden" name="name" value="${esc(name)}">
    <input type="hidden" name="profile_path" value="${esc(person.profile_path || existing?.profile_path || '')}">
    <input type="hidden" name="known_for_department" value="${esc(person.known_for_department || existing?.known_for_department || '')}">
    <div class="form-grid">
      <label class="field"><span>Roles a seguir</span>
        <select name="role_scope" class="input">
          ${Object.entries(ROLE_LABELS).map(([k, v]) => `<option value="${k}" ${current.role_scope === k ? 'selected' : ''}>${esc(v)}</option>`).join('')}
        </select>
      </label>
      <label class="field"><span>Contenido</span>
        <select name="media_scope" class="input">
          ${Object.entries(MEDIA_LABELS).map(([k, v]) => `<option value="${k}" ${current.media_scope === k ? 'selected' : ''}>${esc(v)}</option>`).join('')}
        </select>
      </label>
      <label class="field"><span>Alcance de estrenos</span>
        <select name="import_mode" class="input">
          ${Object.entries(IMPORT_MODE_LABELS).map(([k, v]) => `<option value="${k}" ${current.import_mode === k ? 'selected' : ''}>${esc(v)}</option>`).join('')}
        </select>
      </label>
      <label class="field"><span>Temporadas en series nuevas</span>
        <select name="series_monitor_mode" class="input">
          ${Object.entries(SERIES_PRESET_LABELS).map(([k, v]) => `<option value="${k}" ${(current.series_monitor_mode || 'all') === k ? 'selected' : ''}>${esc(v)}</option>`).join('')}
        </select>
      </label>
      <label class="field"><span>Perfil de calidad</span>
        <select name="quality_profile_id" class="input">
          <option value="">Por defecto</option>
          ${profiles.map((p) => `<option value="${p.id}" ${Number(current.quality_profile_id) === Number(p.id) ? 'selected' : ''}>${esc(p.name)}</option>`).join('')}
        </select>
      </label>
      <label class="field"><span>Carpeta raíz</span>
        <select name="root_folder_id" class="input">
          <option value="">Por defecto</option>
          ${rootFolders.map((r) => `<option value="${r.id}" ${Number(current.root_folder_id) === Number(r.id) ? 'selected' : ''}>${esc(r.name)}</option>`).join('')}
        </select>
      </label>
      <label class="field"><span>Etiqueta</span>
        <select name="tag_id" class="input">
          <option value="">Ninguna</option>
          ${tags.map((t) => `<option value="${t.id}" ${Number(current.tag_id) === Number(t.id) ? 'selected' : ''}>${esc(t.name)}</option>`).join('')}
        </select>
      </label>
    </div>
    <div class="stack" style="gap:6px;margin-top:4px">
      <label class="inline check"><input type="checkbox" name="monitor_new" ${current.monitor_new !== false ? 'checked' : ''}> Monitorizar automáticamente los títulos añadidos</label>
      <label class="inline check"><input type="checkbox" name="exclude_talk_shows" ${current.exclude_talk_shows !== false ? 'checked' : ''}> Excluir programas de entrevistas, tertulias y reality (como invitado)</label>
      <label class="inline check"><input type="checkbox" name="enabled" ${current.enabled !== false ? 'checked' : ''}> Seguimiento automático activo</label>
      <label class="inline check"><input type="checkbox" name="sync_now" checked> Sincronizar ahora al guardar</label>
    </div>
  </form>`;

  openModal(
    existing ? `Configurar seguimiento: ${name}` : `Monitorizar persona: ${name}`,
    body,
    `<button class="btn btn-ghost" data-action="modal-close">Cancelar</button>
     <button class="btn btn-primary" data-action="person-monitor-save" data-tmdb="${tmdbId}">${icon('check', 'sm')} Guardar seguimiento</button>`,
    { wide: true },
  );
}

export async function savePersonMonitorFromModal(tmdbId) {
  const form = $('#personMonitorForm');
  if (!form) return;
  const val = (name) => form.querySelector(`[name="${name}"]`)?.value || '';
  const chk = (name) => Boolean(form.querySelector(`[name="${name}"]`)?.checked);
  const payload = {
    tmdb_id: Number(tmdbId || val('tmdb_id')),
    name: val('name'),
    profile_path: val('profile_path') || null,
    known_for_department: val('known_for_department') || null,
    role_scope: val('role_scope'),
    media_scope: val('media_scope'),
    import_mode: val('import_mode'),
    series_monitor_mode: val('series_monitor_mode'),
    quality_profile_id: val('quality_profile_id') || null,
    root_folder_id: val('root_folder_id') || null,
    tag_id: val('tag_id') || null,
    monitor_new: chk('monitor_new'),
    exclude_talk_shows: chk('exclude_talk_shows'),
    enabled: chk('enabled'),
    sync_now: chk('sync_now'),
  };
  const res = await apiPost(`/api/people/${payload.tmdb_id}/monitor`, payload);
  closeModal();
  toast(
    res.job_id
      ? `${payload.name}: seguimiento guardado y sincronización en cola (#${res.job_id})`
      : `${payload.name}: seguimiento guardado`,
    'ok',
  );
  await route({ preserveScroll: true });
}

export async function loadTitleCredits(kind, tmdb, signal) {
  const host = $('#creditsSection');
  if (!host || !tmdb) return;
  try {
    const data = await api(`/api/tmdb/credits/${kind}/${tmdb}`, { signal });
    const crew = data.crew || [];
    const cast = data.cast || [];
    if (!crew.length && !cast.length) {
      host.classList.add('hidden');
      return;
    }
    const entries = [...crew, ...cast].slice(0, 18);
    host.classList.remove('hidden');
    host.innerHTML = `
      <div class="panel-head">
        <h2>Reparto y dirección</h2>
        <span class="right tiny faint">Pulsa una persona para ver su filmografía o monitorizarla</span>
      </div>
      <div class="panel-body">
        <div class="credits-strip">
          ${entries.map((c) => `
            <a class="credit-chip" href="#/person/${c.tmdb_id}" title="${esc(c.name)} — ${esc(c.role)}">
              <span class="credit-avatar">${personAvatar(c.profile_path, c.name, 'w92')}</span>
              <span class="credit-info">
                <strong>${esc(c.name)}</strong>
                <small>${esc(c.role || departmentLabel(c.department))}</small>
              </span>
            </a>`).join('')}
        </div>
      </div>`;
  } catch (_) {
    host.classList.add('hidden');
  }
}

function searchResultsHtml(items) {
  if (!items.length) {
    return `<div class="pad">${empty('Sin resultados', 'Prueba con otro nombre o apellido.')}</div>`;
  }
  return `<div class="add-results">${items.map((p, index) => {
    const known = (p.known_for || []).slice(0, 3).map((k) => k.title).filter(Boolean).join(', ');
    const meta = [departmentLabel(p.known_for_department), known].filter(Boolean).join(' · ');
    return `<div class="add-result" style="grid-template-columns:46px minmax(0,1fr) auto">
      <a class="add-result-poster person-avatar-sm" href="#/person/${p.tmdb_id}">${personAvatar(p.profile_path, p.name, 'w185')}</a>
      <a class="add-result-main" href="#/person/${p.tmdb_id}" style="text-decoration:none;color:inherit">
        <strong>${esc(p.name)} ${p.monitored ? status('Monitorizada', 'ok') : ''}</strong>
        <small>${esc(meta || 'Persona en TMDB')}</small>
      </a>
      <div class="row" style="gap:6px">
        <a class="btn btn-sm btn-ghost" href="#/person/${p.tmdb_id}">Ver filmografía</a>
        <button class="btn btn-sm ${p.monitored ? 'btn-ghost' : 'btn-primary'}" type="button" data-action="person-monitor-open" data-source="search" data-index="${index}">
          ${p.monitored ? 'Configurar' : `${icon('plus', 'sm')} Monitorizar`}
        </button>
      </div>
    </div>`;
  }).join('')}</div>`;
}

export async function runInlinePeopleSearch(query) {
  const host = $('#peopleSearchResult');
  if (!host) return;
  const text = String(query || '').trim();
  if (!text) {
    host.innerHTML = '';
    host.classList.add('hidden');
    return;
  }
  host.classList.remove('hidden');
  host.innerHTML = '<div class="pad tiny faint">Buscando en TMDB…</div>';
  try {
    const data = await api(`/api/people/search?q=${encodeURIComponent(text)}`);
    state.peopleSearchResults = data.results || [];
    host.innerHTML = searchResultsHtml(state.peopleSearchResults.slice(0, 10));
  } catch (error) {
    host.innerHTML = `<div class="pad">${empty('Error al buscar', error.message)}</div>`;
  }
}

export async function renderPeople({ query, signal }) {
  setHeader('Personas');
  const data = await api('/api/people', { signal });
  const items = data.items || [];
  state.peopleList = items;
  state.peopleMeta = {
    profiles: data.profiles || [],
    root_folders: data.root_folders || [],
    tags: data.tags || [],
  };
  const q = query.get('q') || '';

  const rows = items.map((p, index) => {
    const scope = [
      ROLE_LABELS[p.role_scope] || p.role_scope,
      MEDIA_LABELS[p.media_scope] || p.media_scope,
      p.import_mode === 'future' ? 'Solo próximos estrenos' : 'Toda la filmografía',
    ].join(' · ');
    return `<tr>
      <td data-label="Persona">
        <a class="episode-title-cell" href="#/person/${p.tmdb_id}">
          <span class="person-thumb">${personAvatar(p.profile_path, p.name, 'w92')}</span>
          <div class="cell-title">
            <strong>${esc(p.name)}</strong>
            <small>${esc(departmentLabel(p.known_for_department))}</small>
          </div>
        </a>
      </td>
      <td data-label="Estado">${p.enabled ? status('Activa', 'ok') : status('Pausada', 'muted')}</td>
      <td data-label="Reglas"><span class="tiny">${esc(scope)}</span></td>
      <td data-label="Perfil / Etiqueta">
        <span class="tiny">${esc(p.profile_name || 'Por defecto')}</span>
        ${p.tag_name ? ` <span class="badge" style="border-color:${esc(p.tag_color || '#6b7280')}">${esc(p.tag_name)}</span>` : ''}
      </td>
      <td data-label="Importados" class="num">${fmtInt(p.imported_count || 0)}</td>
      <td data-label="Último sync">
        <div class="cell-title">
          <span>${p.last_sync_at ? esc(fmtRelative(p.last_sync_at)) : '<span class="faint">Nunca</span>'}</span>
          ${p.last_status ? `<small>${esc(p.last_status)}</small>` : ''}
        </div>
      </td>
      <td class="actions" data-label="">
        <button class="btn btn-sm btn-ghost" data-action="person-sync" data-tmdb="${p.tmdb_id}" title="Sincronizar ahora">${icon('refresh', 'sm')} Sync</button>
        <button class="btn btn-sm btn-ghost" data-action="person-monitor-open" data-source="list" data-index="${index}">Configurar</button>
        <button class="btn btn-sm btn-ghost danger-action" data-action="person-unmonitor" data-tmdb="${p.tmdb_id}" data-name="${esc(p.name)}">Quitar</button>
      </td>
    </tr>`;
  }).join('');

  $('#view').innerHTML = `
    <div class="breadcrumb"><a href="#/downloads">Descargas</a>${icon('chevron')}<span>Personas</span></div>

    <div class="panel pad section" style="margin-top:0">
      <form class="row" data-form="people-search" style="gap:10px;flex-wrap:wrap">
        <label class="field grow" style="margin:0">
          <span class="sr-only">Buscar persona en TMDB</span>
          <input id="peopleSearchInput" class="input" value="${esc(q)}" placeholder="Buscar actor, director, guionista en TMDB…" autocomplete="off">
        </label>
        <button type="submit" class="btn btn-primary">${icon('search', 'sm')} Buscar persona</button>
        ${items.length ? `<button type="button" class="btn" data-action="people-sync-all">${icon('refresh', 'sm')} Sincronizar todas</button>` : ''}
      </form>
      <div id="peopleSearchResult" class="section ${q ? '' : 'hidden'}" style="margin-top:12px"></div>
    </div>

    <div class="panel flush section">
      <div class="panel-head">
        <h2>Personas monitorizadas</h2>
        <span class="right tiny faint">${fmtInt(items.length)} ${items.length === 1 ? 'persona' : 'personas'} · Sync diario 04:00</span>
      </div>
      ${rows ? `<div class="table-wrap"><table class="table--stack">
        <thead><tr><th>Persona</th><th>Estado</th><th>Alcance</th><th>Perfil / Etiqueta</th><th class="num">Importados</th><th>Última sincronización</th><th></th></tr></thead>
        <tbody>${rows}</tbody>
      </table></div>` : `<div class="pad">${empty(
        'Sin personas monitorizadas',
        'Busca un actor o director arriba, o entra en Añadir → Personas para seguir su filmografía y próximos estrenos.',
        '<a class="btn btn-primary btn-sm" href="#/add?mode=person">Buscar en Añadir</a>',
      )}</div>`}
    </div>
  `;

  if (q) {
    await runInlinePeopleSearch(q);
  }
}
