-- The search index's change queue and readiness flag.
-- Triggers on content, content_platforms and ratings queue the content ID of every committed change that can
-- alter an item's search document, in the same transaction; one row per ID holds its newest revision.
-- The index starts not ready: build it with a rebuild, which also covers items that existed before this.
-- Apply once to a database created from an older db/schema.sql:
--   docker compose exec -T db sh -c 'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' < db/migrations/012_search_index.sql

BEGIN;

CREATE TABLE public.search_queue (
    content_id integer NOT NULL,
    revision bigint NOT NULL,
    queued_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE SEQUENCE public.search_queue_revision_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    NO CYCLE
    CACHE 1;

ALTER SEQUENCE public.search_queue_revision_seq OWNED BY public.search_queue.revision;

ALTER TABLE ONLY public.search_queue
    ALTER COLUMN revision SET DEFAULT nextval('public.search_queue_revision_seq'::regclass);

ALTER TABLE ONLY public.search_queue
    ADD CONSTRAINT search_queue_pkey PRIMARY KEY (content_id);

CREATE UNIQUE INDEX search_queue_revision_idx ON public.search_queue USING btree (revision);

CREATE TABLE public.search_index_state (
    singleton boolean DEFAULT true NOT NULL,
    ready boolean DEFAULT false NOT NULL,
    CONSTRAINT search_index_state_singleton_check CHECK (singleton)
);

ALTER TABLE ONLY public.search_index_state
    ADD CONSTRAINT search_index_state_pkey PRIMARY KEY (singleton);

INSERT INTO public.search_index_state (singleton, ready) VALUES (true, false);

CREATE FUNCTION public.queue_search_change(changed_id integer) RETURNS void
    LANGUAGE sql
    AS $$
    INSERT INTO public.search_queue (content_id) VALUES (changed_id)
    ON CONFLICT (content_id) DO UPDATE
        SET revision = nextval('public.search_queue_revision_seq'::regclass), queued_at = now();
$$;

CREATE FUNCTION public.queue_search_content() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    IF TG_OP IN ('UPDATE', 'DELETE') THEN
        PERFORM public.queue_search_change(OLD.id);
    END IF;
    IF TG_OP = 'INSERT' OR (TG_OP = 'UPDATE' AND NEW.id IS DISTINCT FROM OLD.id) THEN
        PERFORM public.queue_search_change(NEW.id);
    END IF;
    RETURN NULL;
END;
$$;

CREATE FUNCTION public.queue_search_relation() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    IF TG_OP IN ('UPDATE', 'DELETE') THEN
        PERFORM public.queue_search_change(OLD.content_id);
    END IF;
    IF TG_OP = 'INSERT' OR (TG_OP = 'UPDATE' AND NEW.content_id IS DISTINCT FROM OLD.content_id) THEN
        PERFORM public.queue_search_change(NEW.content_id);
    END IF;
    RETURN NULL;
END;
$$;

CREATE TRIGGER queue_search_content AFTER INSERT OR DELETE ON public.content
    FOR EACH ROW EXECUTE FUNCTION public.queue_search_content();

CREATE TRIGGER queue_search_content_update AFTER UPDATE ON public.content FOR EACH ROW
    WHEN ((OLD.id IS DISTINCT FROM NEW.id) OR (OLD.title IS DISTINCT FROM NEW.title)
          OR (OLD.publisher IS DISTINCT FROM NEW.publisher) OR (OLD.description IS DISTINCT FROM NEW.description)
          OR (OLD.visible IS DISTINCT FROM NEW.visible) OR (OLD.taken_down_at IS DISTINCT FROM NEW.taken_down_at)
          OR (OLD.created_at IS DISTINCT FROM NEW.created_at) OR (OLD.updated_at IS DISTINCT FROM NEW.updated_at))
    EXECUTE FUNCTION public.queue_search_content();

CREATE TRIGGER queue_search_content_platforms AFTER INSERT OR DELETE OR UPDATE ON public.content_platforms
    FOR EACH ROW EXECUTE FUNCTION public.queue_search_relation();

CREATE TRIGGER queue_search_ratings AFTER INSERT OR DELETE ON public.ratings
    FOR EACH ROW EXECUTE FUNCTION public.queue_search_relation();

CREATE TRIGGER queue_search_ratings_update AFTER UPDATE ON public.ratings FOR EACH ROW
    WHEN ((OLD.rating IS DISTINCT FROM NEW.rating) OR (OLD.content_id IS DISTINCT FROM NEW.content_id))
    EXECUTE FUNCTION public.queue_search_relation();

COMMIT;
