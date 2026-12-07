# Operating Wunderland Store

- [Docker configuration](#docker-configuration)
- [Running without Docker](#running-without-docker)
- [Smoke test](#smoke-test)
- [Upgrading an existing store](#upgrading-an-existing-store)
- [Admin workflows](#admin-workflows)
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

Without Docker, run `psql -v ON_ERROR_STOP=1 -f db/migrations/001_submissions.sql` with the connection settings for the store's database. Substitute the migration file you need in either command. When upgrading from before written reviews, apply both `010_written_reviews.sql` and `011_rating_updated_at.sql` in that order. These migrations can temporarily block writes to `ratings`.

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

## Search engine indexing

Set `allow_indexing` in `config.yaml` to control crawler access. When enabled, `/robots.txt` blocks the JSON API, Qt store data, submission and admin paths and links to `/sitemap.xml`. When disabled, it disallows every path. Serve `/robots.txt` at the host root even if the store is mounted under a URL prefix.

Canonical links, Open Graph URLs and the sitemap use `canonical_url`, which defaults to `base_url` with HTTPS and without an explicit port. Set it if the public HTTPS address differs from that default. `google_site_verification` accepts the Google Search Console HTML tag's content value.
