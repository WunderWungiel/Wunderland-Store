# Wunderland Store

A revival project of the Nokia/Ovi Store. It's a web store for apps, games and themes for Symbian devices, with support for native clients.

## Running with Docker

```sh
cp .env.example .env
cp config.yaml.example config.yaml
mkdir -p submissions takedowns
sudo chown -R 1000:1000 content submissions takedowns
docker compose up -d --build
```

Before the first start:

- In `.env`, set a real `POSTGRES_PASSWORD`. The other values have working defaults, and each one is explained in the file.
- In `config.yaml`, set `secret_key` to a long random string and `base_url` to the store's public address. Fill in `legal` (see [Legal pages](#legal-pages)); the store won't start without it. Fill in `email` if you want registration emails to go out. The database settings live only in `.env`.
- The app runs as UID 1000, and `content/` (published files, icons, screenshots and news), `submissions/` (uploads waiting for review) and `takedowns/` (files of items taken down) must be writable by that user. Create `submissions/` and `takedowns/` before the first start, or Docker creates them owned by root. To use another UID, set `APP_UID` and `APP_GID` in `.env`.

The store then listens on `127.0.0.1:8080`, which you can change with `BIND_ADDRESS` and `PORT`. It's meant to sit behind your own reverse proxy (with HTTPS). On the first start, Postgres creates the database from `db/schema.sql`.

`docker compose ps` should show `app` and `db` as healthy. A `clean` service deletes expired unconfirmed accounts, sessions, API tokens and password reset links, and old staged uploads (see [Uploads and review](#uploads-and-review)), once a day.

To change something in `compose.yaml` only on your machine, put it in a `compose.override.yaml`. Compose reads that file automatically and git ignores it.

## Running without Docker

You need Python 3 and a PostgreSQL database loaded from `db/schema.sql`.

```sh
pip install -r requirements.txt
cp config.yaml.example config.yaml   # then fill in secret_key and base_url
export POSTGRES_HOST=localhost POSTGRES_DB=wunderland POSTGRES_USER=postgres POSTGRES_PASSWORD=...
flask --app wunderland.app run --debug
```

The app connects to the database with the `POSTGRES_HOST`, `POSTGRES_PORT`, `POSTGRES_DB`, `POSTGRES_USER` and `POSTGRES_PASSWORD` environment variables. `POSTGRES_DB` and `POSTGRES_USER` are required; the others fall back to the libpq defaults (the local Unix socket, port 5432, no password). If python-dotenv is installed, the `flask` command also loads them from a `.env` in the current directory (`FLASK_SKIP_DOTENV=1` turns that off). gunicorn doesn't read `.env`, so export them or use the `EnvironmentFile=` of a systemd unit.

Run commands from the repo root. For production, use `gunicorn wunderland.app:app`, which reads `gunicorn.conf.py` and listens on `127.0.0.1:8000`. Put a reverse proxy in front of it. The app trusts the proxy's `X-Forwarded-*` headers, so anyone who can reach the port directly can fake the client address, host and scheme. If you change the address with `GUNICORN_BIND`, keep the port closed to everything but the proxy. Add a daily cron job for the cleanup:

```sh
flask --app wunderland.app clean
```

To use a config file somewhere else, point `WUNDERLAND_CONFIG` at it.

## Uploads and review

Every logged-in user can upload an app, game or theme at `/content/upload`. An upload is kept as a submission in `submissions_dir` (default `submissions/` at the repo root) until an admin approves it under `/admin/`; only then are its files copied into `content/` and the item created. Admins upload through the same form and can tick **Publish now** to approve their own upload in the same request. `submissions_dir` must not be inside `content_dir`, which is served to everyone; staged files are only served to their submitter and to admins.

The settings are in the uploads part of `config.yaml.example`, all optional: `max_upload_size` (default 1 GB per request), `max_screenshots`, `max_pending_submissions` (open drafts and pending submissions per user), `allowed_file_extensions`, `draft_retention_days`, `submission_retention_days` and `notify_submitters`, which emails submitters when their submission is approved or rejected (through the `email` settings).

Admins can preview a submission's item page, built from its staged files, from the review page before approving it.

A large upload passes through disk several times: nginx buffers the request body, the app writes it to a temp file, then stages it, and approval copies it into `content/`. The first two are freed when the request ends, but with Docker they live inside the `proxy` and `app` containers, so the disk holding Docker's storage needs room for a few uploads of `max_upload_size` at once. Without Docker, the same goes for your proxy's body buffer and the app's temp directory (`TMPDIR`).

`flask clean` (the daily `clean` service in Docker) deletes drafts unchanged for `draft_retention_days`, the staged files of submissions rejected or withdrawn more than `submission_retention_days` ago (the submission itself stays, with its reason), staging directories whose submission no longer exists, and temp files older than a day that an interrupted edit left in `content/`.

### Proposing updates

Signed-in users can choose **Submit an update** on a visible item and propose changes to its metadata or files. The form starts with the published values. You can rename an extra file without uploading it again, and the same draft and pending-submission limit applies.

Admins review the changes against the current item, with a warning on fields that changed since the form was opened. Approval updates the existing item and preserves its visibility. When a replacement file or a changed screenshot prefix is shared, approval gives the proposed files their own names so the other items keep their files.

Apply `db/migrations/008_updates.sql` once before starting the new code on an existing database. The migration header has the Docker command.

## Editing published content

Admins find every item, hidden ones too, under **Published content** in `/admin/` (`/admin/content`), with search and filters, including one for items whose files are missing on disk. An item's edit page (also linked from the item page) changes its metadata, hides or shows it, and manages its files and screenshots:

- **Files** (main file, extra file, icon): upload to replace the file, type another name to rename it, or type the name of a file that's already there to point the item at it. Several items can use the same file; replacing or renaming it changes it for all of them, and pointing an item at a file another item uses needs **Share it** ticked. Renamed files aren't redirected, so old direct links to them stop working. `Store.png`, the default icon, is never renamed or replaced.
- **Screenshots:** add, reorder, replace and remove them, include a file on disk that the item doesn't count yet, and rename or re-point the prefix.

Every change, and every review decision, is logged in the `admin_log` table and shown as History on the item and the submission. A database created before this needs `db/migrations/002_admin_log.sql` (the command is in its header). Edits move the item up the store's "newest" list and count as an update for phones.

## Ratings and reviews

Signed-in users rate an item from 1 to 5 stars and may add a written review of up to 2,000 characters. A star-only rating contributes anonymously to the item's average and star distribution. Publishing text makes the author's username, stars, the text and the date of its last edit public, on the item page (newest three), at `/content/<id>/reviews` and through `GET /api/v1/content/<id>/reviews`. Each review has a **Report this review** link that starts an e-mail naming the item and the review; `docs/api.md` describes the JSON endpoints.

Admins moderate from **Moderate written reviews** on an item's edit page (`/admin/content/<id>/reviews`), where a review can be found by the ID in a report. **Hide** takes the text off the public pages and the API while the stars keep counting; **Restore** puts it back. The author always sees their own text, marked as hidden, and later edits stay hidden until an admin restores them. A form opened before the author edited the text is refused with 409 instead of overwriting the newer text. Every hide and restore is logged in `admin_log` with the review ID, not a copy of the text.

A database created before this needs `db/migrations/010_written_reviews.sql` and `db/migrations/011_rating_updated_at.sql` (the commands are in their headers), applied before the new code is started. 010 adds the nullable text and date columns, the defaulted moderation flag, two checks and an index; 011 narrows the ratings timestamp trigger so moderating a review doesn't move the author's `rated_at` or their order in My ratings. Already-running workers keep serving star-only ratings while the scripts run, though the constraint checks, the index build and the trigger swap briefly block writes to `ratings` rather than failing them. Apply both first, then build and restart.

## News

Admins write news under **News** in `/admin/` (`/admin/news`): a title and a Markdown text (HTML works too; link images by their URL). **Preview** shows the post as the news page will, without saving it; **Save** publishes it at once on the site, the RSS feed and the API. A post is a row in the `news` table and its file in `content/news/`, named `<id>.md`; posts written by hand before keep their file names.

Editing a post keeps its date; the sitemap gives the date of the last edit. If someone else saved the post since you opened it, your save is refused and the page shows both versions, so nothing is lost. Deleting needs **Delete this post** ticked, and removes the file too unless another post names it. A post whose file is missing is marked in the list and is off the site; saving its edit page writes the file again. Every action is logged and shown as History on the edit page.

A database created before this needs `db/migrations/009_news.sql` (the command is in its header).

## Legal pages

Every footer links to `/terms`, `/privacy` and `/copyright` (`wunderland/templates/legal/`), and every item page has a **Report this item** link that starts an e-mail. They print the `legal` section of `config.yaml`: `operator` (who runs the store), `email` (where notices and requests go), `country` (whose law governs the terms) and, optionally, `address`. The section is required; a `config.yaml` from before it was added needs it filled in before the next start.

The texts describe what the store does, in plain words without technical detail. When you change what the store keeps, change the pages too, and the `updated` date in `legal/_page.html`. They are a starting point, not legal advice.

## Takedowns

When a rights holder asks for something to be removed (see `/copyright`), an admin uses **Takedown** at the bottom of the item's edit page. It needs a reason, which goes into the History and, unless unticked, to the uploader by e-mail (whatever `notify_submitters` says). The item is hidden and can't be shown again, and every file that only it uses moves from `content/` to `takedowns/<item id>/`, so direct links to them stop working too. Files that other items still use stay, and the page names those items so you can take them down as well. While an item is taken down its files and screenshots can't be changed.

**Restore** (after a counter-notice, or a mistake) moves the files back; the item stays hidden until you show it. It's refused while a file of the same name is in `content/`.

`takedown_dir` in `config.yaml` moves the directory; it must be outside `content_dir` and `submissions_dir`. In Docker it's mounted as its own volume, so files are copied across rather than linked. A database created before this needs `db/migrations/006_takedowns.sql` (the command is in its header), and an existing Docker checkout needs `mkdir takedowns && sudo chown 1000:1000 takedowns` before the next start.

## Search engines

`allow_indexing` in `config.yaml` decides what crawlers get:

- `false`: `/robots.txt` is `static/robots.txt`, which disallows everything.
- `true`: `/robots.txt` is generated. It blocks only the JSON API, the Qt store data, the upload and submission pages and the admin area, and points at `/sitemap.xml`, which lists the home page, the news list, the legal pages, every content type and category with content, every visible item (with its screenshots page) and every news post.

The disallowed paths carry the path prefix of `canonical_url`, like the `Sitemap:` line. Crawlers only read `/robots.txt` at the root of the host, so a deployment under a prefix must have the proxy serve it there.

Canonical links, `og:url`, `og:image` and the sitemap use `canonical_url`, which defaults to `base_url` over HTTPS without its port. Devices keep using plain HTTP; only search engines are pointed at HTTPS. Set `canonical_url` if the HTTPS address differs.

To verify the site in Google Search Console with the HTML tag method, put the tag's `content` value in `google_site_verification`. DNS verification needs no config.

## Smoke test

There is no test suite, but there is a script that requests every page and both client APIs and checks the responses:

```sh
POSTGRES_DB=wunderland_test python -m tests.smoke_test
```

Run it against an empty, throwaway database created from `db/schema.sql`, which the `POSTGRES_*` variables point at. It refuses to start if the tables already hold data. It adds its own test data, plus a few files under `content/`, and removes all of it when it finishes.

## Upgrading from the old layout

Older checkouts kept the code and `config.yaml` in `app/`, uploads in `Ovi/` and an untracked `compose.yaml`. To move a server to the current layout:

1. Stop the stack while the old files are still in place: `docker compose down`.
2. Move the old `compose.yaml` aside so `git pull` can create the new one: `mv compose.yaml compose.yaml.old`.
3. `git pull`.
4. `mv app/config.yaml config.yaml`
5. Copy the uploads: `sudo cp -a Ovi/. content/`, then `sudo chown -R 1000:1000 content`. Delete `Ovi/` once the store shows them.
6. Add the new settings from `.env.example` to your `.env`. The `POSTGRES_*` values must stay the ones the database was created with. Copy any local changes from `compose.yaml.old` (such as `TZ`) too.

   The database settings have moved from `config.yaml` to the `POSTGRES_*` values in `.env`, and the app refuses to start while `config.yaml` still has a `database` section. Compare its `name`, `user` and `password` with `POSTGRES_DB`, `POSTGRES_USER` and `POSTGRES_PASSWORD`. If they differ (for example, you created a second database by hand and pointed `config.yaml` at it), set the `.env` values to the ones that reach the data. Then delete the `database` section.
7. `docker compose up -d --build`, then check `docker compose ps`.

The database volume keeps its name, so the data stays where it was. Don't rename the checkout directory, because compose names the volume after it and would start on a new, empty one. Containers no longer have fixed names, so use `docker compose exec db psql ...` instead of `docker exec wunderland-db ...`.

## Adding submissions to an existing database

Postgres only loads `db/schema.sql` into an empty volume, so a database created before uploads and review existed needs `db/migrations/001_submissions.sql` applied once:

```sh
docker compose exec -T db sh -c 'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' < db/migrations/001_submissions.sql
```

Without Docker, run the file with `psql -v ON_ERROR_STOP=1 -f db/migrations/001_submissions.sql` against the store's database. It runs in one transaction, so a failure changes nothing. Then create `submissions/` as described in [Running with Docker](#running-with-docker), and pull and restart as usual.

Later migrations in `db/migrations/` are applied the same way, in order, to a database created before them; each header says what it changes:

- `003_hash_session_tokens.sql` stores web session tokens as SHA-256 hashes. Everyone stays logged in. Apply it before starting the new code, which no longer reads the old column.
- `004_api_tokens.sql` adds the `api_tokens` table for logins from native clients.
- `005_ratings_timestamps.sql` records when each rating was made and last changed.
- `008_updates.sql` adds update snapshots and references to live files for the web review queue.
- `009_news.sql` records when a news post was last edited and logs admin actions on news.
- `010_written_reviews.sql` adds the optional text, its edit date and the moderation flag to ratings.
- `011_rating_updated_at.sql` keeps hiding or restoring a review from moving the rating's `updated_at`.
