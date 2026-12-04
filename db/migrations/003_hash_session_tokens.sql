-- Store web session tokens as SHA-256 hashes, so a database dump or backup holds no working session.
-- Postgres sha256() gives the same bytes as db.hash_token(), so every session stays logged in.
-- Apply once to a database created from an older db/schema.sql:
--   docker compose exec -T db sh -c 'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' < db/migrations/003_hash_session_tokens.sql

BEGIN;

ALTER TABLE public.sessions ADD COLUMN token_hash bytea;

UPDATE public.sessions SET token_hash = sha256(convert_to(token, 'UTF8'));

ALTER TABLE public.sessions
    ALTER COLUMN token_hash SET NOT NULL,
    ADD CONSTRAINT sessions_token_hash_key UNIQUE (token_hash),
    DROP COLUMN token;

COMMIT;
