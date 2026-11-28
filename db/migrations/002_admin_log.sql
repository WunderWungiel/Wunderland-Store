-- Admin log: one row per admin action on a submission or a published item (docs/management-phase2.md, 3.7).
-- Apply once to a database created from an older db/schema.sql:
--   docker compose exec -T db sh -c 'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' < db/migrations/002_admin_log.sql

BEGIN;

CREATE TABLE public.admin_log (
    id integer NOT NULL,
    user_id integer,
    content_id integer,
    submission_id integer,
    action text NOT NULL,
    changes jsonb,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE SEQUENCE public.admin_log_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.admin_log_id_seq OWNED BY public.admin_log.id;

ALTER TABLE ONLY public.admin_log ALTER COLUMN id SET DEFAULT nextval('public.admin_log_id_seq'::regclass);

ALTER TABLE ONLY public.admin_log
    ADD CONSTRAINT admin_log_pkey PRIMARY KEY (id);

CREATE INDEX admin_log_content_id_idx ON public.admin_log USING btree (content_id, created_at);

CREATE INDEX admin_log_submission_id_idx ON public.admin_log USING btree (submission_id, created_at);

ALTER TABLE ONLY public.admin_log
    ADD CONSTRAINT admin_log_content_id_fkey FOREIGN KEY (content_id) REFERENCES public.content(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.admin_log
    ADD CONSTRAINT admin_log_submission_id_fkey FOREIGN KEY (submission_id) REFERENCES public.submissions(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.admin_log
    ADD CONSTRAINT admin_log_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(id) ON DELETE SET NULL;

COMMIT;
