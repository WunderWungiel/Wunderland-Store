--
-- PostgreSQL database dump
--

\restrict 6mzxRjLWbh5Sf9ML4c17m21gTJYFMRk1CrF4xpT6v9nTd1SLh6ksozrVpNJGk37

-- Dumped from database version 18.3
-- Dumped by pg_dump version 18.3

SET statement_timeout = 0;
SET lock_timeout = 0;
SET idle_in_transaction_session_timeout = 0;
SET transaction_timeout = 0;
SET client_encoding = 'UTF8';
SET standard_conforming_strings = on;
SELECT pg_catalog.set_config('search_path', '', false);
SET check_function_bodies = false;
SET xmloption = content;
SET client_min_messages = warning;
SET row_security = off;

--
-- Name: update_updated_at_column(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.update_updated_at_column() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    NEW.updated_at = NOW();
    RETURN NEW;
END;
$$;


--
-- Name: queue_search_change(integer); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.queue_search_change(changed_id integer) RETURNS void
    LANGUAGE sql
    AS $$
    INSERT INTO public.search_queue (content_id) VALUES (changed_id)
    ON CONFLICT (content_id) DO UPDATE
        SET revision = nextval('public.search_queue_revision_seq'::regclass), queued_at = now();
$$;


--
-- Name: queue_search_content(); Type: FUNCTION; Schema: public; Owner: -
--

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


--
-- Name: queue_search_relation(); Type: FUNCTION; Schema: public; Owner: -
--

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


SET default_tablespace = '';

SET default_table_access_method = heap;

--
-- Name: admin_log; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.admin_log (
    id integer NOT NULL,
    user_id integer,
    content_id integer,
    submission_id integer,
    action text NOT NULL,
    changes jsonb,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    news_id integer
);


--
-- Name: admin_log_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.admin_log_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: admin_log_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.admin_log_id_seq OWNED BY public.admin_log.id;


--
-- Name: api_tokens; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.api_tokens (
    id integer NOT NULL,
    user_id integer NOT NULL,
    token_hash bytea NOT NULL,
    device_name text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    last_used_at timestamp with time zone DEFAULT now() NOT NULL,
    expires_at timestamp with time zone NOT NULL
);


--
-- Name: api_tokens_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.api_tokens_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: api_tokens_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.api_tokens_id_seq OWNED BY public.api_tokens.id;


--
-- Name: categories; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.categories (
    id integer NOT NULL,
    name text NOT NULL,
    type_id text NOT NULL,
    client_id integer
);


--
-- Name: categories_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.categories_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: categories_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.categories_id_seq OWNED BY public.categories.id;


--
-- Name: categories_legacy; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.categories_legacy (
    type_id text NOT NULL,
    old_id integer NOT NULL,
    new_id integer NOT NULL
);


--
-- Name: content; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.content (
    id integer NOT NULL,
    title text NOT NULL,
    file text,
    latest_url text,
    category_id integer NOT NULL,
    description text,
    publisher text NOT NULL,
    version text NOT NULL,
    icon text DEFAULT 'Store.png'::text NOT NULL,
    screenshot_prefix text,
    screenshot_count integer DEFAULT 0 NOT NULL,
    visible boolean DEFAULT true NOT NULL,
    addon_text text,
    addon_file text,
    uid text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    taken_down_at timestamp with time zone,
    takedown_reason text,
    CONSTRAINT content_file_or_latest_url CHECK (((file IS NOT NULL) OR (latest_url IS NOT NULL))),
    CONSTRAINT content_taken_down_hidden CHECK (((taken_down_at IS NULL) OR (NOT visible)))
);


--
-- Name: content_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.content_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: content_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.content_id_seq OWNED BY public.content.id;


--
-- Name: content_legacy; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.content_legacy (
    type_id text NOT NULL,
    old_id integer NOT NULL,
    new_id integer NOT NULL
);


--
-- Name: content_platforms; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.content_platforms (
    content_id integer NOT NULL,
    platform_id text NOT NULL
);


--
-- Name: content_stats; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.content_stats (
    content_id integer NOT NULL,
    visited integer DEFAULT 0 NOT NULL
);


--
-- Name: content_types; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.content_types (
    id text NOT NULL,
    name text NOT NULL,
    prefix text NOT NULL,
    show_icons boolean DEFAULT true NOT NULL,
    show_categories boolean DEFAULT true NOT NULL
);


--
-- Name: news; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.news (
    id integer NOT NULL,
    title text NOT NULL,
    file text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: news_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.news_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: news_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.news_id_seq OWNED BY public.news.id;


--
-- Name: password_resets; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.password_resets (
    id integer NOT NULL,
    user_id integer NOT NULL,
    token_hash bytea NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    expires_at timestamp with time zone NOT NULL
);


--
-- Name: password_resets_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.password_resets_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: password_resets_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.password_resets_id_seq OWNED BY public.password_resets.id;


--
-- Name: platforms; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.platforms (
    id text NOT NULL,
    name text NOT NULL,
    parent_id text
);


--
-- Name: ratings; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.ratings (
    id integer NOT NULL,
    content_id integer NOT NULL,
    rating smallint NOT NULL,
    user_id integer NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    review_text text,
    review_updated_at timestamp with time zone,
    review_hidden boolean DEFAULT false NOT NULL,
    CONSTRAINT ratings_rating_check CHECK (((rating >= 1) AND (rating <= 5))),
    CONSTRAINT ratings_review_pair_check CHECK (((review_text IS NULL) = (review_updated_at IS NULL))),
    CONSTRAINT ratings_review_text_check CHECK (((review_text IS NULL) OR ((char_length(review_text) >= 1) AND (char_length(review_text) <= 2000))))
);


--
-- Name: ratings_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.ratings_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: ratings_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.ratings_id_seq OWNED BY public.ratings.id;


--
-- Name: search_index_state; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.search_index_state (
    singleton boolean DEFAULT true NOT NULL,
    ready boolean DEFAULT false NOT NULL,
    CONSTRAINT search_index_state_singleton_check CHECK (singleton)
);


--
-- Name: search_queue; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.search_queue (
    content_id integer NOT NULL,
    revision bigint NOT NULL,
    queued_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: search_queue_revision_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.search_queue_revision_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: search_queue_revision_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.search_queue_revision_seq OWNED BY public.search_queue.revision;


--
-- Name: sessions; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.sessions (
    id integer NOT NULL,
    user_id integer,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    token_hash bytea NOT NULL
);


--
-- Name: sessions_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.sessions_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: sessions_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.sessions_id_seq OWNED BY public.sessions.id;


--
-- Name: submission_files; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.submission_files (
    id integer NOT NULL,
    submission_id integer NOT NULL,
    kind text NOT NULL,
    "position" integer DEFAULT 0 NOT NULL,
    token text,
    original_name text NOT NULL,
    size bigint,
    sha256 text,
    uploaded_by integer,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    live_name text,
    CONSTRAINT submission_files_source_check CHECK (
        (token IS NULL) <> (live_name IS NULL)
        AND (token IS NULL OR (sha256 IS NOT NULL AND size IS NOT NULL))
    ),
    CONSTRAINT submission_files_kind_check CHECK ((kind = ANY (ARRAY['file'::text, 'addon'::text, 'icon'::text, 'screenshot'::text])))
);


--
-- Name: submission_files_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.submission_files_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: submission_files_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.submission_files_id_seq OWNED BY public.submission_files.id;


--
-- Name: submission_platforms; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.submission_platforms (
    submission_id integer NOT NULL,
    platform_id text NOT NULL
);


--
-- Name: submissions; Type: TABLE; Schema: public; Owner: -
--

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
    base jsonb,
    CONSTRAINT submissions_complete_check CHECK (((status = 'draft'::text) OR ((title IS NOT NULL) AND (category_id IS NOT NULL) AND (publisher IS NOT NULL) AND (version IS NOT NULL)))),
    CONSTRAINT submissions_status_check CHECK ((status = ANY (ARRAY['draft'::text, 'pending'::text, 'approved'::text, 'rejected'::text, 'withdrawn'::text])))
);


--
-- Name: submissions_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.submissions_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: submissions_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.submissions_id_seq OWNED BY public.submissions.id;


--
-- Name: users; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.users (
    id integer NOT NULL,
    email text NOT NULL,
    password text NOT NULL,
    confirmed boolean DEFAULT false NOT NULL,
    username text NOT NULL,
    confirmation_token text,
    confirmation_token_expires_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    role text DEFAULT 'user'::text NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: users_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.users_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: users_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.users_id_seq OWNED BY public.users.id;


--
-- Name: admin_log id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.admin_log ALTER COLUMN id SET DEFAULT nextval('public.admin_log_id_seq'::regclass);


--
-- Name: api_tokens id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.api_tokens ALTER COLUMN id SET DEFAULT nextval('public.api_tokens_id_seq'::regclass);


--
-- Name: categories id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.categories ALTER COLUMN id SET DEFAULT nextval('public.categories_id_seq'::regclass);


--
-- Name: content id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.content ALTER COLUMN id SET DEFAULT nextval('public.content_id_seq'::regclass);


--
-- Name: news id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.news ALTER COLUMN id SET DEFAULT nextval('public.news_id_seq'::regclass);


--
-- Name: password_resets id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.password_resets ALTER COLUMN id SET DEFAULT nextval('public.password_resets_id_seq'::regclass);


--
-- Name: ratings id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.ratings ALTER COLUMN id SET DEFAULT nextval('public.ratings_id_seq'::regclass);


--
-- Name: search_queue revision; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.search_queue ALTER COLUMN revision SET DEFAULT nextval('public.search_queue_revision_seq'::regclass);


--
-- Name: sessions id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sessions ALTER COLUMN id SET DEFAULT nextval('public.sessions_id_seq'::regclass);


--
-- Name: submission_files id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.submission_files ALTER COLUMN id SET DEFAULT nextval('public.submission_files_id_seq'::regclass);


--
-- Name: submissions id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.submissions ALTER COLUMN id SET DEFAULT nextval('public.submissions_id_seq'::regclass);


--
-- Name: users id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.users ALTER COLUMN id SET DEFAULT nextval('public.users_id_seq'::regclass);


--
-- Name: admin_log admin_log_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.admin_log
    ADD CONSTRAINT admin_log_pkey PRIMARY KEY (id);


--
-- Name: api_tokens api_tokens_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.api_tokens
    ADD CONSTRAINT api_tokens_pkey PRIMARY KEY (id);


--
-- Name: api_tokens api_tokens_token_hash_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.api_tokens
    ADD CONSTRAINT api_tokens_token_hash_key UNIQUE (token_hash);


--
-- Name: categories_legacy categories_legacy_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.categories_legacy
    ADD CONSTRAINT categories_legacy_pkey PRIMARY KEY (type_id, old_id);


--
-- Name: categories categories_name_type_id_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.categories
    ADD CONSTRAINT categories_name_type_id_key UNIQUE (name, type_id);


--
-- Name: categories categories_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.categories
    ADD CONSTRAINT categories_pkey PRIMARY KEY (id);


--
-- Name: content_legacy content_legacy_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.content_legacy
    ADD CONSTRAINT content_legacy_pkey PRIMARY KEY (type_id, old_id);


--
-- Name: content content_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.content
    ADD CONSTRAINT content_pkey PRIMARY KEY (id);


--
-- Name: content_platforms content_platforms_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.content_platforms
    ADD CONSTRAINT content_platforms_pkey PRIMARY KEY (content_id, platform_id);


--
-- Name: content_stats content_stats_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.content_stats
    ADD CONSTRAINT content_stats_pkey PRIMARY KEY (content_id);


--
-- Name: content_types content_types_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.content_types
    ADD CONSTRAINT content_types_pkey PRIMARY KEY (id);


--
-- Name: content_types content_types_prefix_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.content_types
    ADD CONSTRAINT content_types_prefix_key UNIQUE (prefix);


--
-- Name: news news_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.news
    ADD CONSTRAINT news_pkey PRIMARY KEY (id);


--
-- Name: password_resets password_resets_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.password_resets
    ADD CONSTRAINT password_resets_pkey PRIMARY KEY (id);


--
-- Name: password_resets password_resets_token_hash_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.password_resets
    ADD CONSTRAINT password_resets_token_hash_key UNIQUE (token_hash);


--
-- Name: platforms platforms_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.platforms
    ADD CONSTRAINT platforms_pkey PRIMARY KEY (id);


--
-- Name: ratings ratings_content_id_user_id_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.ratings
    ADD CONSTRAINT ratings_content_id_user_id_key UNIQUE (content_id, user_id);


--
-- Name: ratings ratings_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.ratings
    ADD CONSTRAINT ratings_pkey PRIMARY KEY (id);


--
-- Name: search_index_state search_index_state_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.search_index_state
    ADD CONSTRAINT search_index_state_pkey PRIMARY KEY (singleton);


--
-- Name: search_queue search_queue_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.search_queue
    ADD CONSTRAINT search_queue_pkey PRIMARY KEY (content_id);


--
-- Name: sessions sessions_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sessions
    ADD CONSTRAINT sessions_pkey PRIMARY KEY (id);


--
-- Name: sessions sessions_token_hash_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sessions
    ADD CONSTRAINT sessions_token_hash_key UNIQUE (token_hash);


--
-- Name: submission_files submission_files_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.submission_files
    ADD CONSTRAINT submission_files_pkey PRIMARY KEY (id);


--
-- Name: submission_files submission_files_token_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.submission_files
    ADD CONSTRAINT submission_files_token_key UNIQUE (token);


--
-- Name: submission_platforms submission_platforms_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.submission_platforms
    ADD CONSTRAINT submission_platforms_pkey PRIMARY KEY (submission_id, platform_id);


--
-- Name: submissions submissions_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.submissions
    ADD CONSTRAINT submissions_pkey PRIMARY KEY (id);


--
-- Name: users users_email_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.users
    ADD CONSTRAINT users_email_key UNIQUE (email);


--
-- Name: users users_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.users
    ADD CONSTRAINT users_pkey PRIMARY KEY (id);


--
-- Name: users users_username_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.users
    ADD CONSTRAINT users_username_key UNIQUE (username);


--
-- Name: admin_log_content_id_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX admin_log_content_id_idx ON public.admin_log USING btree (content_id, created_at);


--
-- Name: admin_log_news_id_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX admin_log_news_id_idx ON public.admin_log USING btree (news_id, created_at);


--
-- Name: admin_log_submission_id_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX admin_log_submission_id_idx ON public.admin_log USING btree (submission_id, created_at);


--
-- Name: api_tokens_user_id_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX api_tokens_user_id_idx ON public.api_tokens USING btree (user_id);


--
-- Name: content_category_id_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX content_category_id_idx ON public.content USING btree (category_id);


--
-- Name: content_platforms_platform_id_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX content_platforms_platform_id_idx ON public.content_platforms USING btree (platform_id);


--
-- Name: password_resets_user_id_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX password_resets_user_id_idx ON public.password_resets USING btree (user_id);


--
-- Name: ratings_user_id_updated_at_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ratings_user_id_updated_at_idx ON public.ratings USING btree (user_id, updated_at DESC);


--
-- Name: ratings_public_reviews_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ratings_public_reviews_idx ON public.ratings USING btree (content_id, review_updated_at DESC, id DESC) WHERE (review_text IS NOT NULL);


--
-- Name: submission_files_slot_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX submission_files_slot_idx ON public.submission_files USING btree (submission_id, kind, "position");


--
-- Name: search_queue_revision_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX search_queue_revision_idx ON public.search_queue USING btree (revision);


--
-- Name: submissions_status_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX submissions_status_idx ON public.submissions USING btree (status, created_at);


--
-- Name: submissions_user_id_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX submissions_user_id_idx ON public.submissions USING btree (user_id);

CREATE UNIQUE INDEX submissions_open_update_idx ON public.submissions (user_id, content_id)
    WHERE base IS NOT NULL AND status IN ('draft', 'pending');


--
-- Name: content update_content_updated_at; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER update_content_updated_at BEFORE UPDATE ON public.content FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();


--
-- Name: content queue_search_content; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER queue_search_content AFTER INSERT OR DELETE ON public.content FOR EACH ROW EXECUTE FUNCTION public.queue_search_content();


--
-- Name: content queue_search_content_update; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER queue_search_content_update AFTER UPDATE ON public.content FOR EACH ROW
    WHEN ((OLD.id IS DISTINCT FROM NEW.id) OR (OLD.title IS DISTINCT FROM NEW.title)
          OR (OLD.publisher IS DISTINCT FROM NEW.publisher) OR (OLD.description IS DISTINCT FROM NEW.description)
          OR (OLD.visible IS DISTINCT FROM NEW.visible) OR (OLD.taken_down_at IS DISTINCT FROM NEW.taken_down_at)
          OR (OLD.created_at IS DISTINCT FROM NEW.created_at) OR (OLD.updated_at IS DISTINCT FROM NEW.updated_at))
    EXECUTE FUNCTION public.queue_search_content();


--
-- Name: content_platforms queue_search_content_platforms; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER queue_search_content_platforms AFTER INSERT OR DELETE OR UPDATE ON public.content_platforms FOR EACH ROW EXECUTE FUNCTION public.queue_search_relation();


--
-- Name: news update_news_updated_at; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER update_news_updated_at BEFORE UPDATE ON public.news FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();


--
-- Name: ratings update_ratings_updated_at; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER update_ratings_updated_at BEFORE UPDATE ON public.ratings FOR EACH ROW
    WHEN ((OLD.rating IS DISTINCT FROM NEW.rating) OR (OLD.review_text IS DISTINCT FROM NEW.review_text))
    EXECUTE FUNCTION public.update_updated_at_column();


--
-- Name: ratings queue_search_ratings; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER queue_search_ratings AFTER INSERT OR DELETE ON public.ratings FOR EACH ROW EXECUTE FUNCTION public.queue_search_relation();


--
-- Name: ratings queue_search_ratings_update; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER queue_search_ratings_update AFTER UPDATE ON public.ratings FOR EACH ROW
    WHEN ((OLD.rating IS DISTINCT FROM NEW.rating) OR (OLD.content_id IS DISTINCT FROM NEW.content_id))
    EXECUTE FUNCTION public.queue_search_relation();


--
-- Name: submissions update_submissions_updated_at; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER update_submissions_updated_at BEFORE UPDATE ON public.submissions FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();


--
-- Name: users update_users_updated_at; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER update_users_updated_at BEFORE UPDATE ON public.users FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();


--
-- Name: admin_log admin_log_content_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.admin_log
    ADD CONSTRAINT admin_log_content_id_fkey FOREIGN KEY (content_id) REFERENCES public.content(id) ON DELETE SET NULL;


--
-- Name: admin_log admin_log_news_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.admin_log
    ADD CONSTRAINT admin_log_news_id_fkey FOREIGN KEY (news_id) REFERENCES public.news(id) ON DELETE SET NULL;


--
-- Name: admin_log admin_log_submission_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.admin_log
    ADD CONSTRAINT admin_log_submission_id_fkey FOREIGN KEY (submission_id) REFERENCES public.submissions(id) ON DELETE SET NULL;


--
-- Name: admin_log admin_log_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.admin_log
    ADD CONSTRAINT admin_log_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(id) ON DELETE SET NULL;


--
-- Name: api_tokens api_tokens_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.api_tokens
    ADD CONSTRAINT api_tokens_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(id) ON DELETE CASCADE;


--
-- Name: categories_legacy categories_legacy_new_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.categories_legacy
    ADD CONSTRAINT categories_legacy_new_id_fkey FOREIGN KEY (new_id) REFERENCES public.categories(id) ON DELETE CASCADE;


--
-- Name: categories_legacy categories_legacy_type_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.categories_legacy
    ADD CONSTRAINT categories_legacy_type_id_fkey FOREIGN KEY (type_id) REFERENCES public.content_types(id);


--
-- Name: categories categories_type_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.categories
    ADD CONSTRAINT categories_type_id_fkey FOREIGN KEY (type_id) REFERENCES public.content_types(id);


--
-- Name: content content_category_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.content
    ADD CONSTRAINT content_category_id_fkey FOREIGN KEY (category_id) REFERENCES public.categories(id);


--
-- Name: content_legacy content_legacy_new_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.content_legacy
    ADD CONSTRAINT content_legacy_new_id_fkey FOREIGN KEY (new_id) REFERENCES public.content(id) ON DELETE CASCADE;


--
-- Name: content_legacy content_legacy_type_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.content_legacy
    ADD CONSTRAINT content_legacy_type_id_fkey FOREIGN KEY (type_id) REFERENCES public.content_types(id);


--
-- Name: content_platforms content_platforms_content_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.content_platforms
    ADD CONSTRAINT content_platforms_content_id_fkey FOREIGN KEY (content_id) REFERENCES public.content(id) ON DELETE CASCADE;


--
-- Name: content_platforms content_platforms_platform_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.content_platforms
    ADD CONSTRAINT content_platforms_platform_id_fkey FOREIGN KEY (platform_id) REFERENCES public.platforms(id);


--
-- Name: content_stats content_stats_content_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.content_stats
    ADD CONSTRAINT content_stats_content_id_fkey FOREIGN KEY (content_id) REFERENCES public.content(id) ON DELETE CASCADE;


--
-- Name: password_resets password_resets_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.password_resets
    ADD CONSTRAINT password_resets_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(id) ON DELETE CASCADE;


--
-- Name: platforms platforms_parent_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.platforms
    ADD CONSTRAINT platforms_parent_id_fkey FOREIGN KEY (parent_id) REFERENCES public.platforms(id);


--
-- Name: ratings ratings_content_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.ratings
    ADD CONSTRAINT ratings_content_id_fkey FOREIGN KEY (content_id) REFERENCES public.content(id) ON DELETE CASCADE;


--
-- Name: ratings ratings_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.ratings
    ADD CONSTRAINT ratings_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(id) ON DELETE CASCADE;


--
-- Name: sessions sessions_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sessions
    ADD CONSTRAINT sessions_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(id) ON DELETE CASCADE;


--
-- Name: submission_files submission_files_submission_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.submission_files
    ADD CONSTRAINT submission_files_submission_id_fkey FOREIGN KEY (submission_id) REFERENCES public.submissions(id) ON DELETE CASCADE;


--
-- Name: submission_files submission_files_uploaded_by_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.submission_files
    ADD CONSTRAINT submission_files_uploaded_by_fkey FOREIGN KEY (uploaded_by) REFERENCES public.users(id) ON DELETE SET NULL;


--
-- Name: submission_platforms submission_platforms_platform_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.submission_platforms
    ADD CONSTRAINT submission_platforms_platform_id_fkey FOREIGN KEY (platform_id) REFERENCES public.platforms(id);


--
-- Name: submission_platforms submission_platforms_submission_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.submission_platforms
    ADD CONSTRAINT submission_platforms_submission_id_fkey FOREIGN KEY (submission_id) REFERENCES public.submissions(id) ON DELETE CASCADE;


--
-- Name: submissions submissions_category_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.submissions
    ADD CONSTRAINT submissions_category_id_fkey FOREIGN KEY (category_id) REFERENCES public.categories(id);


--
-- Name: submissions submissions_content_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.submissions
    ADD CONSTRAINT submissions_content_id_fkey FOREIGN KEY (content_id) REFERENCES public.content(id) ON DELETE SET NULL;


--
-- Name: submissions submissions_reviewed_by_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.submissions
    ADD CONSTRAINT submissions_reviewed_by_fkey FOREIGN KEY (reviewed_by) REFERENCES public.users(id) ON DELETE SET NULL;


--
-- Name: submissions submissions_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.submissions
    ADD CONSTRAINT submissions_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(id) ON DELETE SET NULL;


--
-- Name: search_index_state; Type: TABLE DATA; Schema: public; Owner: -
--

-- The search index starts not ready, until a rebuild fills it.
INSERT INTO public.search_index_state (singleton, ready) VALUES (true, false);


--
-- PostgreSQL database dump complete
--

\unrestrict 6mzxRjLWbh5Sf9ML4c17m21gTJYFMRk1CrF4xpT6v9nTd1SLh6ksozrVpNJGk37

