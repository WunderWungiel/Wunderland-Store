-- Written reviews on a rating: optional text, when it last changed, and whether an admin hid it.
-- Existing ratings stay star-only; there is nothing to backfill.
-- Apply once to a database created from an older db/schema.sql:
--   docker compose exec -T db sh -c 'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' < db/migrations/010_written_reviews.sql

BEGIN;

ALTER TABLE public.ratings
    ADD COLUMN review_text text,
    ADD COLUMN review_updated_at timestamp with time zone,
    ADD COLUMN review_hidden boolean DEFAULT false NOT NULL,
    ADD CONSTRAINT ratings_review_pair_check CHECK (((review_text IS NULL) = (review_updated_at IS NULL))),
    ADD CONSTRAINT ratings_review_text_check CHECK (
        ((review_text IS NULL) OR ((char_length(review_text) >= 1) AND (char_length(review_text) <= 2000)))
    );

CREATE INDEX ratings_public_reviews_idx ON public.ratings USING btree
    (content_id, review_updated_at DESC, id DESC) WHERE (review_text IS NOT NULL);

COMMIT;
