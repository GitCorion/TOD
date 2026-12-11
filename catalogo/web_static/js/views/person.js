import { api } from '../api.js';
import { esc, fmtInt, fmtShortDate } from '../format.js';
import { updateQuery } from '../router.js';
import { state } from '../store.js';
import { $, badge, empty, icon, poster, setHeader, status } from '../ui.js';
import { departmentLabel, IMPORT_MODE_LABELS, MEDIA_LABELS, personAvatar, ROLE_LABELS } from './people.js';

function creditState(item) {
  if (item.published) return status('Disponible', 'ok');
  if (item.downloaded) return status('Descargado', 'ok');
  if (item.library_added && item.monitored && item.available === false) return status('Sin estrenar', 'muted');
  if (item.library_added && item.monitored) return `${status('En biblioteca', 'info')} ${status('Monitorizada', 'info')}`;
  if (item.library_added) return status('En biblioteca', 'info');
  if (item.monitored) return status('Monitorizada', 'info');
  if (!item.in_catalog) return status(item.available === false ? 'Próximo estreno' : 'Sin añadir', 'muted');
  if (item.publication === 'pendiente') return status('Pendiente', 'warn');
  return status('Sin fuente', 'muted');
}

function matchesRole(credit, role) {
  if (role === 'cast') return Boolean(credit.is_cast);
  if (role === 'director') return Boolean(credit.is_director);
  if (role === 'crew') return Boolean(credit.is_crew);
  return true;
}

function matchesState(credit, stateFilter) {
  if (stateFilter === 'available') return Boolean(credit.published || credit.downloaded);
  if (stateFilter === 'monitored') return Boolean(credit.monitored && !credit.published);
  if (stateFilter === 'missing') return !credit.in_catalog;
  return true;
}

export async function renderPerson({ params, query, signal }) {
  const tmdbId = Number(params[0] || 0);
  if (!tmdbId) { location.hash = '#/people'; return; }

  const data = await api(`/api/people/${tmdbId}`, { signal });
  state.personDetail = data;
  state.peopleMeta = {
    profiles: data.profiles || [],
    root_folders: data.root_folders || [],
    tags: data.tags || [],
  };

  const person = data.person || {};
  const monitored = data.monitored || null;
  const allCredits = data.credits || [];
  const counts = data.counts || {};

  const role = query.get('role') || 'all';
  const media = query.get('media') || 'both';
  const stateFilter = query.get('state') || 'all';
  const sort = query.get('sort') || 'date';

  let filtered = allCredits.filter((c) => (
    (media === 'both' || c.kind === media)
    && matchesRole(c, role)
    && matchesState(c, stateFilter)
  ));
  filtered = [...filtered].sort((a, b) => {
    if (sort === 'popularity') return (Number(b.popularity) || 0) - (Number(a.popularity) || 0);
    if (sort === 'title') return String(a.title || '').localeCompare(String(b.title || ''), 'es');
    const da = a.release_date || '0000-00-00';
    const db = b.release_date || '0000-00-00';
    if (da !== db) return db.localeCompare(da);
    return (Number(b.popularity) || 0) - (Number(a.popularity) || 0);
  });

  setHeader(person.name || 'Persona');
  document.title = `${person.name || 'Persona'}, TOD`;

  const roleChips = [
    ['all', 'Todo', counts.total || allCredits.length],
    ['cast', 'Reparto', counts.cast || 0],
    ['director', 'Dirección', counts.director || 0],
    ['crew', 'Equipo', counts.crew || 0],
  ];

  const cards = filtered.map((c) => {
    const href = c.in_catalog
      ? (c.kind === 'series' ? `#/series/${c.tmdb}` : `#/title/${c.asset_id}`)
      : '';
    const roleTxt = (c.roles || []).slice(0, 2).join(', ');
    let action;
    if (!c.in_catalog) {
      if (c.quality && c.quality.allowed === false) {
        action = `<span class="tiny faint" title="${esc(c.quality.message || 'No supera el filtro de calidad')}">Filtrada por calidad</span>`;
      } else {
        action = c.kind === 'series'
          ? `<button class="btn btn-sm btn-primary" data-action="add-series" data-tmdb="${c.tmdb}" data-title="${esc(c.title)}">${icon('plus', 'sm')} Añadir</button>`
          : `<button class="btn btn-sm btn-primary" data-action="add-movie" data-tmdb="${c.tmdb}" data-title="${esc(c.title)}">${icon('plus', 'sm')} Añadir</button>`;
      }
    } else if (c.published) {
      action = `<a class="btn btn-sm btn-ghost" href="${href}">Abrir</a>`;
    } else if (c.kind === 'series') {
      action = `<a class="btn btn-sm btn-ghost" href="${href}">Ver serie</a>`;
    } else if (c.library_added || c.monitored) {
      action = `<button class="btn btn-sm" data-action="manual-search" data-id="${c.asset_id}" data-title="${esc(c.title)}">${icon('search', 'sm')} Fuentes</button>
                <a class="btn btn-sm btn-ghost" href="${href}">Abrir</a>`;
    } else {
      action = `<button class="btn btn-sm btn-primary" data-action="library-title" data-id="${c.asset_id}" data-key="${esc(c.key)}" data-title="${esc(c.title)}" data-releases="${c.publication === 'pendiente' ? 1 : 0}">${icon('plus', 'sm')} Añadir</button>
                <a class="btn btn-sm btn-ghost" href="${href}">Abrir</a>`;
    }

    return `<article class="media-card" ${href ? `data-href="${href}" tabindex="0" role="link"` : ''}>
      <div class="poster">${poster(c.poster_path, c.title)}</div>
      <div class="poster-progress ${c.published || c.library_added ? 'done' : c.in_catalog ? 'partial' : 'none'}"><i style="width:${c.published || c.library_added ? 100 : 0}%"></i></div>
      <div class="meta">
        <strong>${esc(c.title || '—')}</strong>
        <small>${c.year || '—'} · ${c.kind === 'series' ? 'Serie' : 'Película'}${roleTxt ? ` · ${esc(roleTxt)}` : ''}</small>
        ${creditState(c)}
        <div class="row" style="margin-top:auto;padding-top:4px;gap:4px"><span style="margin-left:auto">${action}</span></div>
      </div>
    </article>`;
  }).join('');

  const bio = person.biography || '';
  const bioHtml = bio
    ? (bio.length > 320
      ? `<p class="overview">${esc(bio.slice(0, 320))}…</p><details class="tiny faint"><summary style="cursor:pointer">Leer biografía completa</summary><p class="overview" style="margin-top:6px">${esc(bio)}</p></details>`
      : `<p class="overview">${esc(bio)}</p>`)
    : '';

  const monitorRuleSummary = monitored
    ? `${ROLE_LABELS[monitored.role_scope] || monitored.role_scope} · ${MEDIA_LABELS[monitored.media_scope] || monitored.media_scope} · ${IMPORT_MODE_LABELS[monitored.import_mode] || monitored.import_mode}`
    : '';

  $('#view').innerHTML = `
    <div class="breadcrumb"><a href="#/people">Personas</a>${icon('chevron')}<span>${esc(person.name || 'Persona')}</span></div>

    <div class="detail-hero">
      <div class="poster person-hero-avatar">${personAvatar(person.profile_path, person.name, 'w342')}</div>
      <div class="info">
        <h2>${esc(person.name || 'Persona')}</h2>
        <div class="row" style="flex-wrap:wrap;gap:6px">
          ${badge(departmentLabel(person.known_for_department), 'mono')}
          ${monitored ? status(monitored.enabled ? 'Monitorizada' : 'Seguimiento pausado', monitored.enabled ? 'ok' : 'muted') : ''}
          ${status(`${fmtInt(counts.movies || 0)} películas`, 'muted')}
          ${status(`${fmtInt(counts.series || 0)} series`, 'muted')}
          ${counts.in_catalog ? status(`${fmtInt(counts.in_catalog)} en catálogo`, 'info') : ''}
        </div>
        ${person.birthday || person.place_of_birth ? `<div class="tiny faint">${[person.birthday ? `Nacimiento: ${fmtShortDate(person.birthday)}` : '', person.place_of_birth || ''].filter(Boolean).join(' · ')}</div>` : ''}
        ${monitorRuleSummary ? `<div class="tiny muted">${esc(monitorRuleSummary)}</div>` : ''}
        ${bioHtml}
        <div class="detail-actions">
          ${monitored
            ? `<button class="btn btn-primary" data-action="person-sync" data-tmdb="${tmdbId}">${icon('refresh', 'sm')} Sincronizar ahora</button>
               <button class="btn" data-action="person-monitor-open" data-source="detail">${icon('sliders', 'sm')} Configurar seguimiento</button>
               <button class="btn btn-ghost danger-action" data-action="person-unmonitor" data-tmdb="${tmdbId}" data-name="${esc(person.name || '')}">Dejar de monitorizar</button>`
            : `<button class="btn btn-primary" data-action="person-monitor-open" data-source="detail">${icon('plus', 'sm')} Monitorizar persona</button>`}
          <button class="btn" data-action="person-add-filtered" data-tmdb="${tmdbId}" data-media="${esc(media)}" data-role="${esc(role)}">${icon('plus', 'sm')} Añadir filmografía visible</button>
          <a class="btn btn-ghost" href="https://www.themoviedb.org/person/${tmdbId}" target="_blank" rel="noreferrer">${icon('external', 'sm')} TMDB</a>
        </div>
      </div>
    </div>

    <div class="toolbar section">
      <div class="chips" role="tablist" aria-label="Filtrar por rol">
        ${roleChips.map(([val, label, count]) => `<button class="chip ${role === val ? 'active' : ''}" data-action="person-filter" data-key="role" data-value="${val}">${esc(label)} <b>${fmtInt(count)}</b></button>`).join('')}
      </div>
      <label class="field">
        <span>Tipo</span>
        <select data-change="person-select-filter" data-key="media">
          <option value="both" ${media === 'both' ? 'selected' : ''}>Todo (${fmtInt(allCredits.length)})</option>
          <option value="movie" ${media === 'movie' ? 'selected' : ''}>Películas (${fmtInt(counts.movies || 0)})</option>
          <option value="series" ${media === 'series' ? 'selected' : ''}>Series (${fmtInt(counts.series || 0)})</option>
        </select>
      </label>
      <label class="field">
        <span>Estado</span>
        <select data-change="person-select-filter" data-key="state">
          <option value="all" ${stateFilter === 'all' ? 'selected' : ''}>Todos</option>
          <option value="available" ${stateFilter === 'available' ? 'selected' : ''}>Disponibles</option>
          <option value="monitored" ${stateFilter === 'monitored' ? 'selected' : ''}>Monitorizados</option>
          <option value="missing" ${stateFilter === 'missing' ? 'selected' : ''}>Sin añadir</option>
        </select>
      </label>
      <label class="field">
        <span>Orden</span>
        <select data-change="person-select-filter" data-key="sort">
          <option value="date" ${sort === 'date' ? 'selected' : ''}>Más recientes</option>
          <option value="popularity" ${sort === 'popularity' ? 'selected' : ''}>Popularidad</option>
          <option value="title" ${sort === 'title' ? 'selected' : ''}>Título</option>
        </select>
      </label>
      <span class="tiny faint" style="margin-left:auto">${fmtInt(filtered.length)} de ${fmtInt(allCredits.length)} créditos</span>
    </div>

    ${filtered.length
      ? `<div class="poster-grid section">${cards}</div>`
      : `<div class="panel section">${empty('Sin créditos con estos filtros', 'Prueba cambiando el rol, el tipo o el estado.')}</div>`}
  `;
}
