-- La versión elegida debe sobrevivir a intenciones, leases y sondeos: así
-- el guardián y el panel pueden distinguir una selección manual del punchero
-- automático y el plugin/Medusa reciben el release real de cada intento.
ALTER TABLE play_intents ADD COLUMN release_id INTEGER;
ALTER TABLE stream_leases ADD COLUMN release_id INTEGER;
CREATE INDEX IF NOT EXISTS ix_play_intents_release ON play_intents(release_id);
CREATE INDEX IF NOT EXISTS ix_stream_leases_release ON stream_leases(release_id);
