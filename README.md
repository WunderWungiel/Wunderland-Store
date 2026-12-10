# Wunderland Store

A revival of the Nokia/Ovi Store for Symbian apps, games and themes, with a web storefront and APIs for native clients.

## Quick start with Docker

Run these steps from the repository root with Docker Compose.

1. Copy the example configuration.

   ```sh
   cp .env.example .env
   cp config.yaml.example config.yaml
   ```

2. Set `POSTGRES_PASSWORD` in `.env`. In `config.yaml`, set a long random `secret_key`, the store's public `base_url`, and the operator details under `legal`. For a local setup, use `http://127.0.0.1:8080` as `base_url` if you keep the default port. Configure `email` to send account confirmation and password reset messages.

3. Create the storage directories and make them writable by the app. If you change `APP_UID` or `APP_GID` in `.env`, use those values for ownership.

   ```sh
   mkdir -p submissions takedowns
   sudo chown -R 1000:1000 content submissions takedowns
   ```

4. Start the stack and check its health.

   ```sh
   docker compose up -d --build
   docker compose ps
   ```

Open [the local store](http://127.0.0.1:8080/) once `app`, `db` and `proxy` are healthy. Change the listener with `BIND_ADDRESS` and `PORT` in `.env`. For a public deployment, put the stack behind your HTTPS reverse proxy.

A fresh database loads [the schema](db/schema.sql) automatically and starts with an empty catalogue. If you already run a store, follow the [upgrade instructions](docs/operations.md#upgrading-an-existing-store) before starting the new code.

The store searches titles in PostgreSQL. For ranked, typo-tolerant search, add the optional Meilisearch services described in [ranked search](docs/operations.md#ranked-search).

## More documentation

- [Local development and the smoke test](docs/operations.md#running-without-docker)
- [Ranked search](docs/operations.md#ranked-search) with Meilisearch: setup, keys, recovery and tests
- [Admin workflows](docs/operations.md#admin-workflows) for submissions, published content, reviews, news and takedowns
- [JSON API v1 reference](docs/api.md) for native client developers
- [Backlog](docs/backlog.md) for open follow-ups
