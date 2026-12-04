-- Takedowns: an item taken down (after a copyright notice, say) is hidden, and its files are moved
-- out of the content directory into takedown_dir. It can't be shown again until it is restored.
-- Apply once to a database created from an older db/schema.sql:
--   docker compose exec -T db sh -c 'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' < db/migrations/006_takedowns.sql

BEGIN;

ALTER TABLE public.content
    ADD COLUMN taken_down_at timestamp with time zone,
    ADD COLUMN takedown_reason text,
    ADD CONSTRAINT content_taken_down_hidden CHECK (((taken_down_at IS NULL) OR (NOT visible)));

COMMIT;
