-- A rating's updated_at means when the author last gave or changed it, so hiding or
-- restoring a review must not move it (it reattributes the story and reorders My ratings).
-- The trigger now fires only when the stars or the written text change.
-- Apply once to a database created from an older db/schema.sql:
--   docker compose exec -T db sh -c 'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' < db/migrations/011_rating_updated_at.sql

BEGIN;

DROP TRIGGER update_ratings_updated_at ON public.ratings;
CREATE TRIGGER update_ratings_updated_at BEFORE UPDATE ON public.ratings FOR EACH ROW
    WHEN ((OLD.rating IS DISTINCT FROM NEW.rating) OR (OLD.review_text IS DISTINCT FROM NEW.review_text))
    EXECUTE FUNCTION public.update_updated_at_column();

COMMIT;
