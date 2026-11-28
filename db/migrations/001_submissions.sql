-- Submissions: uploads waiting for review (docs/management-plan.md, section 3).
-- Apply once to a database created from an older db/schema.sql:
--   docker compose exec -T db sh -c 'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' < db/migrations/001_submissions.sql

BEGIN;

CREATE TABLE public.submissions (
    id integer NOT NULL,
    user_id integer,
    content_id integer,
    status text DEFAULT 'draft'::text NOT NULL,
    title text,
    category_id integer,
    description text,
    publisher text,
    version text,
    uid text,
    latest_url text,
    addon_text text,
    no_icon boolean DEFAULT false NOT NULL,
    prefix text,
    file_name text,
    addon_file_name text,
    submitter_note text,
    reviewer_note text,
    reviewed_by integer,
    reviewed_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT submissions_complete_check CHECK (((status = 'draft'::text) OR ((title IS NOT NULL) AND (category_id IS NOT NULL) AND (publisher IS NOT NULL) AND (version IS NOT NULL)))),
    CONSTRAINT submissions_status_check CHECK ((status = ANY (ARRAY['draft'::text, 'pending'::text, 'approved'::text, 'rejected'::text, 'withdrawn'::text])))
);

CREATE SEQUENCE public.submissions_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.submissions_id_seq OWNED BY public.submissions.id;

CREATE TABLE public.submission_platforms (
    submission_id integer NOT NULL,
    platform_id text NOT NULL
);

CREATE TABLE public.submission_files (
    id integer NOT NULL,
    submission_id integer NOT NULL,
    kind text NOT NULL,
    "position" integer DEFAULT 0 NOT NULL,
    token text NOT NULL,
    original_name text NOT NULL,
    size bigint NOT NULL,
    sha256 text NOT NULL,
    uploaded_by integer,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT submission_files_kind_check CHECK ((kind = ANY (ARRAY['file'::text, 'addon'::text, 'icon'::text, 'screenshot'::text])))
);

CREATE SEQUENCE public.submission_files_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.submission_files_id_seq OWNED BY public.submission_files.id;

ALTER TABLE ONLY public.submission_files ALTER COLUMN id SET DEFAULT nextval('public.submission_files_id_seq'::regclass);

ALTER TABLE ONLY public.submissions ALTER COLUMN id SET DEFAULT nextval('public.submissions_id_seq'::regclass);

ALTER TABLE ONLY public.submission_files
    ADD CONSTRAINT submission_files_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.submission_files
    ADD CONSTRAINT submission_files_token_key UNIQUE (token);

ALTER TABLE ONLY public.submission_platforms
    ADD CONSTRAINT submission_platforms_pkey PRIMARY KEY (submission_id, platform_id);

ALTER TABLE ONLY public.submissions
    ADD CONSTRAINT submissions_pkey PRIMARY KEY (id);

CREATE UNIQUE INDEX submission_files_slot_idx ON public.submission_files USING btree (submission_id, kind, "position");

CREATE INDEX submissions_status_idx ON public.submissions USING btree (status, created_at);

CREATE INDEX submissions_user_id_idx ON public.submissions USING btree (user_id);

CREATE TRIGGER update_submissions_updated_at BEFORE UPDATE ON public.submissions FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();

ALTER TABLE ONLY public.submission_files
    ADD CONSTRAINT submission_files_submission_id_fkey FOREIGN KEY (submission_id) REFERENCES public.submissions(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.submission_files
    ADD CONSTRAINT submission_files_uploaded_by_fkey FOREIGN KEY (uploaded_by) REFERENCES public.users(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.submission_platforms
    ADD CONSTRAINT submission_platforms_platform_id_fkey FOREIGN KEY (platform_id) REFERENCES public.platforms(id);

ALTER TABLE ONLY public.submission_platforms
    ADD CONSTRAINT submission_platforms_submission_id_fkey FOREIGN KEY (submission_id) REFERENCES public.submissions(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.submissions
    ADD CONSTRAINT submissions_category_id_fkey FOREIGN KEY (category_id) REFERENCES public.categories(id);

ALTER TABLE ONLY public.submissions
    ADD CONSTRAINT submissions_content_id_fkey FOREIGN KEY (content_id) REFERENCES public.content(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.submissions
    ADD CONSTRAINT submissions_reviewed_by_fkey FOREIGN KEY (reviewed_by) REFERENCES public.users(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.submissions
    ADD CONSTRAINT submissions_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(id) ON DELETE SET NULL;

COMMIT;
