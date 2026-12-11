-- Monitorización de personas (actores, directores, equipo) vía TMDB.

CREATE TABLE IF NOT EXISTS monitored_people (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tmdb_id INTEGER NOT NULL UNIQUE,
    name TEXT NOT NULL,
    profile_path TEXT,
    known_for_department TEXT,
    biography TEXT,
    birthday TEXT,
    place_of_birth TEXT,
    media_scope TEXT NOT NULL DEFAULT 'both'
        CHECK (media_scope IN ('movie', 'series', 'both')),
    role_scope TEXT NOT NULL DEFAULT 'all'
        CHECK (role_scope IN ('all', 'cast', 'director', 'cast_director', 'crew')),
    import_mode TEXT NOT NULL DEFAULT 'all'
        CHECK (import_mode IN ('all', 'future')),
    series_monitor_mode TEXT NOT NULL DEFAULT 'all'
        CHECK (series_monitor_mode IN ('all', 'future', 'missing', 'first_season', 'latest_season', 'pilot', 'none', 'manual')),
    monitor_new INTEGER NOT NULL DEFAULT 1,
    exclude_talk_shows INTEGER NOT NULL DEFAULT 1,
    quality_profile_id INTEGER REFERENCES quality_profiles(id) ON DELETE SET NULL,
    root_folder_id INTEGER REFERENCES root_folders(id) ON DELETE SET NULL,
    tag_id INTEGER REFERENCES tags(id) ON DELETE SET NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    last_sync_at TEXT,
    last_status TEXT,
    imported_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE INDEX IF NOT EXISTS ix_monitored_people_enabled
    ON monitored_people(enabled, name);
