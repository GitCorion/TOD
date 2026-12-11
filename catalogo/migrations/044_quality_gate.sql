-- Filtro de calidad mínima para altas: evita cortos y fichas sin sinopsis
-- ni valoraciones que nunca tendrán fuente.

ALTER TABLE media_items ADD COLUMN vote_count INTEGER;

INSERT OR IGNORE INTO settings(key, value) VALUES
    ('intake.quality_enabled', '1'),
    ('intake.min_runtime_minutes', '30'),
    ('intake.min_votes', '5'),
    ('intake.require_overview', '1');
