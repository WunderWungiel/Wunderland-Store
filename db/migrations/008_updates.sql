-- Allow proposals to reference a published item and its files.
-- Apply once to a database created from an older db/schema.sql:
--   docker compose exec -T db sh -c 'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' < db/migrations/008_updates.sql

BEGIN;

ALTER TABLE public.submissions ADD COLUMN base jsonb;

ALTER TABLE public.submission_files
    ADD COLUMN live_name text,
    ALTER COLUMN token DROP NOT NULL,
    ALTER COLUMN sha256 DROP NOT NULL,
    ALTER COLUMN size DROP NOT NULL,
    ADD CONSTRAINT submission_files_source_check CHECK (
        (token IS NULL) <> (live_name IS NULL)
        AND (token IS NULL OR (sha256 IS NOT NULL AND size IS NOT NULL))
    );

CREATE UNIQUE INDEX submissions_open_update_idx ON public.submissions (user_id, content_id)
    WHERE base IS NOT NULL AND status IN ('draft', 'pending');

COMMIT;
