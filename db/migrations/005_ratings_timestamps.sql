-- When each rating was made and last changed, so a user's ratings can be listed newest first.
-- Existing ratings get the time of the migration for both; there is no better value.
-- Apply once to a database created from an older db/schema.sql:
--   docker compose exec -T db sh -c 'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' < db/migrations/005_ratings_timestamps.sql

BEGIN;

ALTER TABLE public.ratings
    ADD COLUMN created_at timestamp with time zone DEFAULT now() NOT NULL,
    ADD COLUMN updated_at timestamp with time zone DEFAULT now() NOT NULL;

CREATE TRIGGER update_ratings_updated_at BEFORE UPDATE ON public.ratings
    FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();

CREATE INDEX ratings_user_id_updated_at_idx ON public.ratings USING btree (user_id, updated_at DESC);

COMMIT;
