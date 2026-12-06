# Web management, phase 4: news

Status: done (steps 1–3 of section 7). Smoke test 852/852. Not done: applying `009_news.sql` to the production
database before deploying, and a manual browser pass. Phase 4 of [management-plan.md](management-plan.md) (section 9). Builds on phase 2
([management-phase2.md](management-phase2.md): `editing.py`'s rollback-safe file writes, `admin_log`).

Goal: write, edit and delete news posts from `/admin/news` instead of writing a Markdown file into `content/news/`
and inserting a `news` row in pgAdmin. Same rules as before: legacy look, no JavaScript required, one POST per action
with the CSRF token, every action logged.

## 1. What exists today

- `news` table: `id`, `title`, `file` (a name under `content/news/`), `created_at`. No `updated_at`, no unique
  constraint on `file`.
- `db.get_news()` reads each row's file, renders it with `markdown()` through `_render_news(path, mtime_ns)` (an
  `lru_cache` keyed on mtime, so a rewritten file renders fresh in every worker) and drops rows whose file is missing.
  `_render_news` opens the file without an encoding, so it depends on the container's locale.
- Readers: `/news`, `/news/<id>`, the home page's latest post, `/feed.xml`, `/sitemap.xml` (`lastmod` is
  `created_at`), `/api/v1/news`.
- The HTML is printed with `|safe`. Only admins will write it, so Markdown with inline HTML stays allowed, as now.

## 2. Decisions

- **Code:** a new `wunderland/news.py` (no Flask, like `editing.py`), so phase 7's API news endpoints reuse it. It
  writes files with `editing.file_transaction()` and `editing.install_file()`, so a failed commit leaves the old file
  and a crash leaves only a `.<name>.<16 hex>.tmp` that `flask clean` sweeps.
- **File names:** a new post is `<id>.md` (the ID from `nextval('news_id_seq')`, inserted explicitly). If a file of
  that name exists already (written by hand), `<id>-2.md`, `-3`, … An edit keeps the post's file name; existing
  hand-written names are never renamed.
- **Edit** rewrites the file in place (temp file, then `os.replace`) and updates the title. `created_at` never
  changes (it's the post's date in the list, the feed and the API); a new `updated_at` column, kept by the existing
  `update_updated_at_column` trigger, records edits and becomes the sitemap's `lastmod`.
- **Lost edits:** the edit form carries the row's `updated_at`; saving when it no longer matches is refused with
  "Someone changed this post since you opened it", and the form shows the admin's text again so nothing is lost.
- **Delete** removes the row, then the file after the commit unless another `news` row names it. The form needs a
  ticked "Delete this post" box (no JavaScript `confirm()`). There's no hide or draft state: the preview covers
  checking a post before it goes out.
- **Preview:** the form has two buttons, **Preview** and **Save**. Preview renders the posted text with the same
  `markdown()` call as the public page, above the form, and saves nothing. New and edit pages both have it.
- **Text rules:** title required, stripped, at most 200 characters; body required (not blank), at most 100 000
  characters. Line endings are normalised to `\n`; the file is written and read as UTF-8 (fixing `_render_news`).
- **A row whose file is missing** shows in the admin list as "file missing"; its edit page starts with an empty body,
  and saving writes the file again (the post reappears on the site).
- **Log:** `admin_log` gets a `news_id` column (`ON DELETE SET NULL`) and the actions `news_create`, `news_edit`,
  `news_delete`. `changes`: `title` as `[old, new]` when it changed, `text: true` when the body changed, `file` on
  create and delete, and `id` on delete (the column goes NULL with the row). The edit page shows History.
- **Not in this phase:** the API endpoints (phase 7), scheduling, images upload (posts link to images by URL as
  now), changing a post's date.

## 3. Data: `db/migrations/009_news.sql`

```sql
-- Track news edits and log admin actions on news.
-- Apply once to a database created from an older db/schema.sql:
--   docker compose exec -T db sh -c 'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' < db/migrations/009_news.sql

BEGIN;
ALTER TABLE news ADD COLUMN updated_at timestamptz;
UPDATE news SET updated_at = created_at;
ALTER TABLE news ALTER COLUMN updated_at SET DEFAULT now(), ALTER COLUMN updated_at SET NOT NULL;
CREATE TRIGGER update_news_updated_at BEFORE UPDATE ON public.news
    FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
ALTER TABLE admin_log ADD COLUMN news_id integer REFERENCES news(id) ON DELETE SET NULL;
CREATE INDEX admin_log_news_id_idx ON admin_log (news_id);
COMMIT;
```

Put the same changes into `db/schema.sql` by hand, next to the existing triggers and `admin_log` constraints.

## 4. Code

### `wunderland/db.py`

- `render_markdown(text) -> str`: the one `markdown()` call; `_render_news` and the preview use it.
  `_render_news` opens with `encoding='utf-8'`.
- `get_news()` also returns `updated_at`; `get_sitemap_entries()` selects `updated_at` and the sitemap uses it.
- `get_news_admin(limit, offset) -> (rows, total)`: every row, newest first, with `file_missing: bool`, no rendering.
- `get_news_row(news_id, cursor=None, lock=False) -> dict | None`: the raw row; `lock` adds `FOR UPDATE`.
- `insert_news(cursor, title, file) -> int` (takes the ID from the sequence first, see 2), `update_news_title(cursor,
  news_id, title)`, `touch_news(cursor, news_id)` (a no-op `UPDATE` so the trigger moves `updated_at` when only the
  text changed), `delete_news(cursor, news_id)`, `news_file_in_use(cursor, file, except_id) -> bool`.
- `LOG_ACTIONS` += `news_create`, `news_edit`, `news_delete`; `log(..., news_id=None)`;
  `get_log(content_id=None, submission_id=None, news_id=None, limit=20)`, exactly one of the three.

### `wunderland/editing.py`

- Rename `_temp_path` to `temp_path` (now used from `news.py`). `file_transaction(label)` takes any label for its log
  message; existing callers pass the content ID as now.
- `cli.sweep_content_temp_files()` also sweeps `news/`.

### `wunderland/news.py`

```python
TITLE_MAX = 200
TEXT_MAX = 100_000

class NewsError(Exception): fields: dict[str, str]     # {'title' | 'text' | 'stale' | 'confirm': message}

def clean(form) -> tuple[dict, dict]                    # ({'title', 'text'}, errors); the rules of section 2
def source(row) -> str                                  # the file's text, '' when missing
def create(title, text, admin_id) -> int                # new news ID
def edit(news_id, title, text, updated_at, admin_id) -> bool   # False: the post is gone (404)
def delete(news_id, admin_id) -> bool                   # False: already gone
```

- `create`: in one `file_transaction`: `insert_news`, write `<id>.md` with `install_file(..., replace=False)` (on
  `FileError` for an existing name try the next suffix), log `news_create`.
- `edit`: lock the row; `updated_at` differs from the locked row's → `NewsError({'stale': ...})`; nothing changed →
  no write, no log, still `True`; otherwise `install_file(..., replace=True)` when the text changed, update or touch the
  row, log `news_edit`.
- `delete`: lock the row, `delete_news`, log `news_delete`, and after the commit remove the file unless
  `news_file_in_use`.
- Writes go through `editing.content_path('news', name)`, so the smoke test's patched `editing.CONTENT_DIR` covers
  them.

### `wunderland/blueprints/admin.py` and templates

| Route | What |
|---|---|
| `GET /admin/news` | `admin/news_list.html`: title (link to the edit page), date, "file missing", link to the public post; paginated with `helpers.paginate`; **Write a post** button |
| `GET\|POST /admin/news/new` | `admin/news_edit.html`: title, textarea, Preview / Save (`action=preview\|save`). Save → redirect to the edit page with a flash |
| `GET\|POST /admin/news/<id>` | the same form filled from the row and `news.source()`, hidden `updated_at`, History, link to the public post |
| `POST /admin/news/<id>/delete` | needs `confirm=1`; → `/admin/news` with a flash |

- All `admin_required` (404 for others). Errors re-render the form with status 400, keeping the admin's text; a
  stale save re-renders with 409.
- The preview block reuses `news.html`'s markup (`.noaOviTermsOfService`) inside the edit page.
- `describe_changes()` renders `text: true` as "Text changed" and `file` / `id` plainly; `history()` takes `news_id`.
- Dashboard: a "News" row linking to `/admin/news` with the post count.
- `robots.txt` already disallows `/admin/`.

## 5. Review focus

The cases most likely to bite, each with a smoke check in section 6:

- Two admins editing the same post: the second save must not silently overwrite the first.
- A save failing after the file is written (DB error at commit): the old file must be back.
- A hand-written post whose file is shared by two rows: deleting one keeps the other's file.
- Non-ASCII text (Polish, emoji) and CRLF from the browser: stored as UTF-8 with `\n`, rendered identically.
- An edit right after another within the same mtime tick: the cache key is `mtime_ns`, and `os.replace` gives the
  new file a new inode and mtime; check the public page shows the new text immediately.

## 6. Smoke tests

A `run_news_checks(run, ids)` block in `tests/smoke_test.py`, with `editing.CONTENT_DIR` and `db.CONTENT_DIR`
patched to a temp directory holding `news/`, called from `run_checks()`:

- Anonymous → `/login?next=`; a plain user gets 404 on every route, GET and POST.
- New: blank title, blank text, a 201-character title → 400 with the messages and the text kept; nothing written.
- Preview: 200, the rendered HTML (`**bold**` → `<strong>bold</strong>`) on the page, no row, no file.
- Save: a row, `<id>.md` with the exact bytes (UTF-8 `zażółć 🎉`, CRLF → LF); `/news/<id>`, `/news`, `/feed.xml`,
  `/sitemap.xml` and `/api/v1/news` show it; one `news_create` log row with `news_id`.
- A file `<next id>.md` placed by hand first → the post is saved as `<id>-2.md`, the hand-written file untouched.
- Edit text and title → file rewritten, `updated_at` moved, `created_at` not, public page shows the new text, log row
  with `title` and `text: true`. Saving unchanged → no new log row.
- Stale `updated_at` → 409, file and row unchanged, the posted text shown.
- Commit fails (`mock.patch` `db.log` to raise after the file is installed) → old file bytes back, no `.tmp` left.
- Missing file: listed as "file missing", absent from `/news`; saving the edit page brings it back.
- Delete without `confirm` → 400, nothing removed; with it → row and file gone, `/news/<id>` redirects home, log row
  keeps `id`; with two rows sharing a file, deleting one keeps the file.
- `flask clean` removes an old `.x.md.0123456789abcdef.tmp` from `news/`.

## 7. Implementation order

Each step is one commit, leaves the app working and adds its smoke checks.

1. **Data and `news.py`.** Migration 009 and `schema.sql`; the `db.py` functions; `editing` renames; `news.py`; the
   `clean` sweep; the sitemap's `lastmod`. Checks: `news.create/edit/delete` called directly (save, stale, rollback,
   shared file, UTF-8, suffix), the sweep, the sitemap date.
2. **Admin pages.** Routes, `admin/news_list.html`, `admin/news_edit.html`, preview, delete, History, dashboard row.
   Checks: the access, form, preview, missing-file and delete checks of section 6.
3. **Docs.** README (news is written in `/admin/news`; apply `009_news.sql`), CLAUDE.md (`news.py`, the `news`
   trigger, `admin_log.news_id`), `docs/api.md` only if the API output changed (it shouldn't), this file's status and
   the Phase 4 entry and section 1 table of `management-plan.md`.

Before deploying: apply `009_news.sql` to the production database.

## 8. As built

Where the code differs from sections 2–6:

- `db.insert_news(cursor, news_id, title, file)` takes the ID from `db.next_news_id(cursor)`, called first, since
  the file is written (and named after the ID) before the row is inserted. A new post also skips a name another
  `news` row already holds, even when that file isn't on disk.
- `editing._temp_path` keeps its name: `news.py` writes only through `install_file()`. `file_transaction(label)`
  takes a label, and `editing.py` and `uploads.py` pass `"item <id>"`.
- `_render_news` is keyed on the file's inode and size as well as its mtime: two saves within one mtime tick (a few
  milliseconds on ext4) kept the older text with mtime alone. The smoke test forces that case.
- Preview is the form's first button, and anything but **Save** previews, so Enter in the title field never
  publishes. A preview of an edit keeps the `updated_at` the form was filled from.
- A refused stale save shows the post as it is now above the admin's text, and the form then carries the current
  `updated_at`, so saving again replaces it on purpose.
- `news_create` logs `title` and `file`; `news_delete` logs `id`, `title` and `file`.
- `/news/<id>` of a deleted post is a 404, as before (not a redirect home). Saving the edit form of a post deleted
  in the meantime is a 404 too, but it shows the admin's title and text in the form for a new post.
- A new post is written to a temp file and hard-linked to its name, so a crash during the write leaves only a
  `.tmp`. A crash between the link and the commit can still leave `<id>.md` without a row; `flask clean` doesn't
  remove it, since files written by hand look the same.
- A file that can't be put in place (the content directory refuses hard links) is a message on the form (400),
  not a 500. The title field has no `maxlength`, which browsers count in UTF-16 units; the server checks it.
- `db.count_news()` is new, for the dashboard row; the admin list's page size is `per_page`, without an excerpt.
- Not handled: two rows sharing one file (only possible by hand) share their text too, so editing one changes the
  other's.

## 9. Left to the builder

Template layout and exact messages, the textarea's size, whether the list shows an excerpt, and the page size of
`/admin/news` (`per_page` from the config unless that looks wrong).
