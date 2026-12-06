-- Track news edits and log admin actions on news.
-- Apply once to a database created from an older db/schema.sql:
--   docker compose exec -T db sh -c 'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' < db/migrations/009_news.sql

BEGIN;

ALTER TABLE public.news ADD COLUMN updated_at timestamp with time zone;
UPDATE public.news SET updated_at = created_at;
ALTER TABLE public.news
    ALTER COLUMN updated_at SET DEFAULT now(),
    ALTER COLUMN updated_at SET NOT NULL;
CREATE TRIGGER update_news_updated_at BEFORE UPDATE ON public.news
    FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();

ALTER TABLE public.admin_log ADD COLUMN news_id integer;
ALTER TABLE ONLY public.admin_log
    ADD CONSTRAINT admin_log_news_id_fkey FOREIGN KEY (news_id) REFERENCES public.news(id) ON DELETE SET NULL;
CREATE INDEX admin_log_news_id_idx ON public.admin_log USING btree (news_id, created_at);

COMMIT;
