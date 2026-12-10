# Operating Wunderland Store

- [Docker configuration](#docker-configuration)
- [Running without Docker](#running-without-docker)
- [Smoke test](#smoke-test)
- [Upgrading an existing store](#upgrading-an-existing-store)
- [Admin workflows](#admin-workflows)
- [Ranked search](#ranked-search)
- [Search engine indexing](#search-engine-indexing)

## Docker configuration

Follow the [Docker quick start](../README.md#quick-start-with-docker). The examples document the available [environment variables](../.env.example) and [application settings](../config.yaml.example). For local changes to the Compose stack, use `compose.override.yaml`. Compose loads it automatically and Git ignores it.

The `clean` service runs daily. It removes expired unconfirmed accounts, sessions, API tokens and password reset links. It also removes expired drafts, staged files from old rejected or withdrawn submissions, orphan staging directories, and temporary files left by interrupted edits. Rejected and withdrawn submission records stay in the database with their reasons. The retention settings are `draft_retention_days` and `submission_retention_days`.

## Running without Docker

Install Python 3 and PostgreSQL. The supplied schema comes from PostgreSQL 18, the version used by Compose. Run commands from the repository root.

```sh
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
cp config.yaml.example config.yaml
mkdir -p submissions takedowns
```

Set `secret_key`, `base_url` and `legal` as in the [quick start](../README.md#quick-start-with-docker). For Flask's default development listener, use `http://127.0.0.1:5000` for `base_url`. Set `WUNDERLAND_CONFIG` to use a different file. The process needs write access to `content/`, `submissions/` and `takedowns/` or the equivalents in your configuration.

Create an empty PostgreSQL database and a role with access to it. Point the app and PostgreSQL tools at that database. For example, with a local server and a database and role named `wunderland`:

```sh
export POSTGRES_HOST=localhost POSTGRES_DB=wunderland POSTGRES_USER=wunderland
export POSTGRES_PASSWORD='replace-with-your-database-password'
PGPASSWORD="$POSTGRES_PASSWORD" psql -X -v ON_ERROR_STOP=1 \
  -h "$POSTGRES_HOST" -U "$POSTGRES_USER" -d "$POSTGRES_DB" -f db/schema.sql
flask --app wunderland.app run --debug
```

The app requires `POSTGRES_DB` and `POSTGRES_USER`. The host, port and password fall back to libpq defaults when unset. With python-dotenv installed, the Flask CLI also loads `.env`. Set `FLASK_SKIP_DOTENV=1` to disable that behavior. Export the variables for Gunicorn or supply them through your service manager.

For production, run `gunicorn wunderland.app:app` behind a reverse proxy. It listens on `127.0.0.1:8000` by default. Keep the port reachable only by the proxy if you change `GUNICORN_BIND`, since the app trusts its forwarded headers. Schedule `flask --app wunderland.app clean` to run daily with the same configuration.

## Smoke test

Run this from the repository root against an **empty, disposable** database loaded from [the current schema](../db/schema.sql). Point the other `POSTGRES_*` variables at the same PostgreSQL instance and role. Use a test config with a disposable copy of `content/` and separate staging and takedown directories, especially on a server that also hosts a live store.

```sh
WUNDERLAND_CONFIG=/path/to/test-config.yaml POSTGRES_DB=wunderland_test python -m tests.smoke_test
```

The suite exercises the web routes and client APIs. It refuses to run if the tables it uses already contain data or its fixture files already exist. It adds database and file fixtures and cleans them up when it finishes.

## Upgrading an existing store

A fresh installation gets the current schema from `db/schema.sql`. PostgreSQL loads that file only when initializing an empty database volume. For an existing store, back up the database and content, then apply only the missing [numbered migrations](../db/migrations/) once each, in order, before starting the new app. Each script's header gives the Docker command. Review the old and new example configs for new settings, including the required `legal` section, and create any missing storage directories before the restart.

For example, if the submissions migration is missing, run the following with the database service up:

```sh
docker compose exec -T db sh -c 'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' \
  < db/migrations/001_submissions.sql
```

Without Docker, run `psql -v ON_ERROR_STOP=1 -f db/migrations/001_submissions.sql` with the connection settings for the store's database. Substitute the migration file you need in either command. When upgrading from before written reviews, apply both `010_written_reviews.sql` and `011_rating_updated_at.sql` in that order. These migrations can temporarily block writes to `ratings`. `012_search_index.sql` adds the queue, triggers and readiness flag that [ranked search](#ranked-search) uses. Apply it with this release even if ranked search stays off, so the queue records changes from the start. Without an indexer, the queue holds at most one row per item.

### Legacy Docker layout

Older checkouts kept the app and configuration in `app/`, uploads in `Ovi/`, and an untracked `compose.yaml`. To upgrade one of those checkouts:

1. Run `docker compose down` while the old files are still in place. Keep the database volume and the checkout directory name. Compose uses that name for the volume by default.
2. Run `mv compose.yaml compose.yaml.old` before `git pull` so Git can install the tracked Compose file.
3. Move `app/config.yaml` to the repository root. Copy the uploads with `sudo cp -a Ovi/. content/` and set directory ownership as in the [quick start](../README.md#quick-start-with-docker). Keep the original uploads until you have verified that the store serves the copies.
4. Bring `.env` up to date from `.env.example` and carry over your local Compose settings. Set `POSTGRES_DB`, `POSTGRES_USER` and `POSTGRES_PASSWORD` to reach the original database. Compare them with the old `database` section in `config.yaml` before removing that section.
5. Start just PostgreSQL with `docker compose up -d db`. Apply the missing migrations, then run `docker compose up -d --build` and check `docker compose ps`.

Use `docker compose exec db` to reach PostgreSQL. Current Compose files use service names in place of fixed container names.

## Admin workflows

### Submissions and updates

Signed-in users upload apps, games and themes at `/content/upload`. Admins review and preview staged submissions under `/admin/`. Approval copies files into `content/` and creates the item, which can start out hidden. Admins can use **Publish now** on their own upload. Pending files are visible to the submitter and admins, so keep `submissions_dir` outside the public `content_dir`.

**Submit an update** on a visible item opens the same workflow with its current metadata and files. Admins see changes against the live item and a warning if it changed after the proposal was opened. Approval preserves the item's visibility and gives replacements their own names if the original files are shared.

The [config example](../config.yaml.example) lists upload limits and optional decision emails. Large uploads need disk space for the proxy's request buffer, the app's temp file, staging, and the published copy. With Docker, the temporary copies use the storage backing the proxy and app containers. Outside Docker, check the proxy buffer directory and the app's `TMPDIR`.

### Published content

Open **Published content** under `/admin/` to find items, including hidden ones and items with missing files. The edit screen manages metadata, visibility, file slots and screenshots. Replacing or renaming a shared file affects every item that uses it. Select **Share it** when pointing a slot at another item's file. Renamed files stop working at their old direct URLs. The default `Store.png` stays in place. Edits move the item up the newest list and count as an update for phones. The **History** section records admin edits and review decisions.

### Written reviews

Use **Moderate written reviews** on an item's edit page. Reports include a review ID that you can use to find it. **Hide** removes the text from public pages and the API while its stars still count. Authors can see and edit their hidden text. It stays hidden until an admin selects **Restore**. If the author edits it while you have it open, reload before moderating. History records the action and the review ID.

### News

In **News** under `/admin/`, write a title and Markdown body. **Preview** shows the result and **Save** publishes it to the site, RSS and API. If someone saved a newer version while you were editing, the page shows both versions. If the post's file is missing, saving the post recreates it. The edit page shows its history.

### Legal pages and takedowns

The footer links to `/terms`, `/privacy` and `/copyright`. These pages show `legal.operator`, `legal.email`, `legal.country` and, if set, `legal.address`. Item reports go to the configured contact email. If you change what the store keeps, update [the legal templates](../wunderland/templates/legal/) and their publication date.

From the item's edit page, select **Takedown** and provide a reason. The reason is logged and sent to the uploader unless you turn off that email for the takedown. A takedown hides and locks the item and moves files used only by that item into `takedowns/<item id>/`, where their old direct links stop working. Shared files stay in place and the screen lists the other items that use them.

**Restore** moves the files back if their names are free. The item stays hidden until you show it again. Keep `takedown_dir` separate from both the public and staging directories.

## Ranked search

The web search can rank its results with [Meilisearch](https://www.meilisearch.com/) Community Edition. Ranked search tolerates typos, matches word prefixes, and searches publishers and descriptions as well as titles. It is optional: without it, the store keeps its PostgreSQL title search. The JSON API, the phone clients and the admin search always use PostgreSQL.

PostgreSQL stays the catalog. The engine holds a disposable index of published fields only: title, publisher, plain-text description, platforms, dates and average rating. Catalog writes queue the IDs they change in the `search_queue` table, and the `search-indexer` service writes them to the index. The website asks the engine for the IDs of one page of results and renders them from the database. A hit that has since been hidden, removed or moved off the visitor's platform never shows. If the engine is down, rebuilding or out of step, the page uses the title search and says so. `/healthz` and catalog writes never depend on the engine.

### Keys

Compose runs the engine as the `search` service, on the Compose network only, with no published port and telemetry turned off. The master key in `.env` stays with the engine. The store's processes each get one key scoped to the `wunderland_content` index:

| Variable | Used by | Actions |
| --- | --- | --- |
| `MEILISEARCH_SEARCH_KEY` | the website (`app`) | `search` |
| `MEILISEARCH_INDEX_KEY` | `search-indexer`, `search-index status` | `documents.add`, `documents.delete`, `indexes.get`, `tasks.get` |
| `MEILISEARCH_REBUILD_KEY` | `search-rebuild` only | the indexer's, plus `indexes.create`, `indexes.delete`, `settings.update` |

The engine derives a key from the master key and the key's UID. The commands below give each key a fixed UID, so after losing the engine's data the same commands recreate the same keys. Run them from the checkout while the `search` service is up. Each prints the new key as JSON, and its `key` value goes into `.env`.

```sh
make_key() {
  docker compose exec -T search sh -c 'curl -sS --fail-with-body -X POST http://127.0.0.1:7700/keys \
    -H "Authorization: Bearer $MEILI_MASTER_KEY" -H "Content-Type: application/json" --data-binary @-'
}
make_key <<'EOF'
{"uid": "83d5dd12-a9e1-48bb-a526-57c7c593728e", "description": "Wunderland website",
 "actions": ["search"], "indexes": ["wunderland_content"], "expiresAt": null}
EOF
make_key <<'EOF'
{"uid": "16bcabc1-b3a7-407b-b821-1dddeacc2d81", "description": "Wunderland indexer",
 "actions": ["documents.add", "documents.delete", "indexes.get", "tasks.get"],
 "indexes": ["wunderland_content"], "expiresAt": null}
EOF
make_key <<'EOF'
{"uid": "46976896-9da3-4426-9161-03a74f9b2479", "description": "Wunderland rebuild",
 "actions": ["documents.add", "documents.delete", "indexes.get", "tasks.get",
             "indexes.create", "indexes.delete", "settings.update"],
 "indexes": ["wunderland_content"], "expiresAt": null}
EOF
```

A second run fails with `api_key_already_exists`. To see the existing keys, run:

```sh
docker compose exec search sh -c 'curl -sS http://127.0.0.1:7700/keys -H "Authorization: Bearer $MEILI_MASTER_KEY"'
```

### Turning it on

1. Back up the database. On an existing store, apply [`db/migrations/012_search_index.sql`](../db/migrations/012_search_index.sql) as in [Upgrading an existing store](#upgrading-an-existing-store) before starting the new code, then run `docker compose up -d --build`. The store still uses the title search, and catalog changes start collecting in the queue.
2. In `.env`, set `COMPOSE_PROFILES=search`, which makes every `docker compose` command include the search services. Set `MEILI_MASTER_KEY` to a new random value such as the output of `openssl rand -hex 32`, and leave `MEILISEARCH_URL` empty for now. Start only the engine with `docker compose up -d --wait search`. In production mode it refuses to start without a master key of at least 16 bytes.
3. Create the three keys as above and put them in `.env`.
4. Build the index with `docker compose run --rm search-rebuild`. It recreates the index from the catalog, writes the changes queued meanwhile and marks the index ready. It prints `The search index is rebuilt and ready.`
5. Start the indexer with `docker compose up -d`. This also recreates the app with the search key, which changes nothing until the next step. Check the index with `docker compose exec search-indexer flask --app wunderland.app search-index status`, which should print `ready: yes`, `engine: reachable`, `index: present` and a short queue. To check a few queries before visitors see them, ask the engine with the search key. The hits are content IDs.

   ```sh
   docker compose exec -T search sh -c 'curl -sS --fail-with-body http://127.0.0.1:7700/indexes/wunderland_content/search \
     -H "Authorization: Bearer $0" -H "Content-Type: application/json" --data-binary @-' \
     "$(sed -n 's/^MEILISEARCH_SEARCH_KEY=//p' .env)" <<<'{"q": "angri birds", "matchingStrategy": "all"}'
   ```

6. Turn on ranked web search: set `MEILISEARCH_URL=http://search:7700` in `.env` and run `docker compose up -d app`. **Relevance** becomes the default sort on the results page.

The [tuning record](search-tuning.md) lists real catalog queries and the release targets to recheck after changing the index settings or the engine version.

### Watching it

`search-index status` exits with an error when the engine can't be reached (`engine: unreachable`), refuses the index key (`engine: refused MEILISEARCH_INDEX_KEY`) or answers with another error. Lines in `docker compose logs app` that start with `Ranked search unavailable` give the reason for each fallback, for example `connection` or `stale_hit`. The indexer logs failed writes with growing retry delays, up to a minute, and keeps the changes queued until the engine has applied them. A long or growing `queued` count means the indexer is stopped or failing.

### Turning it off and recovering

The PostgreSQL catalog and its volume are never involved. Leave them in place.

- **Stop ranking on the website:** clear `MEILISEARCH_URL` in `.env` and run `docker compose up -d app`. The title search and its Updated default return, and the engine and indexer can keep running.
- **Stop the indexer:** `docker compose stop search-indexer`. To keep it and the engine stopped across later `docker compose up` runs, also remove `search` from `COMPOSE_PROFILES`. Changes keep collecting in the queue, and the indexer writes them when it starts again. While it is stopped and the website still ranks, results can miss new items or show old text. Hidden and incompatible items still never show, because every page is checked against the database.
- **Lost or damaged index:** the keys are kept in the engine's volume, so if it is lost, `status` shows `engine: refused MEILISEARCH_INDEX_KEY (invalid_api_key)` and the website falls back. Recreate the keys with the same commands and `MEILI_MASTER_KEY`, so `.env` needs no change. `status` then shows `index: missing`; run `docker compose run --rm search-rebuild`. If only the index is gone, `status` shows `index: missing` straight away: just rebuild. To discard the engine's data on purpose, run `docker compose rm -sf search`, then `docker volume rm <project>_search_data`, then `docker compose up -d --wait search`. Compose names the project after the checkout's directory.
- **A failed or interrupted rebuild** leaves ranked search off. Run it again, and it starts over.
- **Upgrading the engine:** change the image tag in a `compose.override.yaml`, discard its data as above, recreate the keys and rebuild. The index can always be rebuilt from the catalog, so there is no need to migrate it.

### Without Docker

Run Meilisearch where only the store can reach it, start it with `--env production`, a master key and `--no-analytics`, and create the keys as above against its address. Give each process only its own variables: `MEILISEARCH_URL` and `MEILISEARCH_SEARCH_KEY` for the website, `MEILISEARCH_URL` and `MEILISEARCH_INDEX_KEY` for a long-running `flask --app wunderland.app search-index run`, and `MEILISEARCH_URL` and `MEILISEARCH_REBUILD_KEY` for `search-index rebuild`. Leave `MEILISEARCH_URL` out of the website's environment until the first rebuild has finished.

### Tests

`python -m unittest tests.test_search` needs no engine. The live-engine suite writes to an engine and a database, so give it disposable ones only: an engine with its master key, and for its database half an empty database loaded from `db/schema.sql` with a test config, as for the [smoke test](#smoke-test).

```sh
WUNDERLAND_SEARCH_TEST=1 WUNDERLAND_SEARCH_TEST_URL=http://127.0.0.1:7700 WUNDERLAND_SEARCH_TEST_KEY=... \
  WUNDERLAND_SEARCH_TEST_DATABASE=1 WUNDERLAND_CONFIG=/path/to/test-config.yaml POSTGRES_DB=wunderland_test \
  python -m unittest tests.test_search_integration
```

Each run uses its own index and keys and deletes them afterwards. Without `WUNDERLAND_SEARCH_TEST=1` every test is skipped. Without `WUNDERLAND_SEARCH_TEST_DATABASE=1`, only the ranking checks run, and they need no database or config.

## Search engine indexing

Set `allow_indexing` in `config.yaml` to control crawler access. When enabled, `/robots.txt` blocks the JSON API, Qt store data, submission and admin paths and links to `/sitemap.xml`. When disabled, it disallows every path. Serve `/robots.txt` at the host root even if the store is mounted under a URL prefix.

Canonical links, Open Graph URLs and the sitemap use `canonical_url`, which defaults to `base_url` with HTTPS and without an explicit port. Set it if the public HTTPS address differs from that default. `google_site_verification` accepts the Google Search Console HTML tag's content value.
