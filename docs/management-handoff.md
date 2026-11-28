# Web management, phase 1: handoff

Where phase 1 of [management-plan.md](management-plan.md) stands, for picking it up in a new session.
Read the plan first; this file only records progress, what differs from the plan, and what's left.

Branch: `management-phase1` (not pushed). Smoke test: 271/271 passing at the last commit.

## Done (plan section 8, steps 1–5)

| Step | Commit | What |
|---|---|---|
| 1 | `ddbe9c4` | Config keys with defaults (`config.setting()`, `OPTIONAL_KEYS`, `SUBMISSIONS_DIR`, `MAX_UPLOAD_SIZE`, `ALLOWED_FILE_EXTENSIONS`), `wunderland/access.py`, `helpers.paginate` (was `store._paginate`), login `next=` |
| 2 | `6728a8d` | `db/schema.sql`, `db/migrations/001_submissions.sql`, submission queries in `db.py` |
| 3 | `345ac04` | `wunderland/uploads.py`: validation, naming, staging, `save_form()`, `publish()`, reject/reopen/withdraw/copy |
| 4 | `d166e39` | `submit` blueprint + `templates/submit/`, header "Upload" link, profile link, 413 page |
| 5 | `3cf625a` | `admin` blueprint (`/admin`) + `templates/admin/`, header "Admin (n)" |

## Where things are

- `uploads.save_form(submission, form, files, user_id, fields, strict)` is the one entry point for every form that
  changes a submission (user upload/edit, admin metadata, admin file forms). `fields=()` means a file-only form.
  File inputs: `file`, `addon_file`, `icon`, `screenshots` (adds), `screenshot_<file id>` (replaces one);
  removals: `remove_file`, `remove_addon`, `remove_icon`, `remove_screenshot=<file id>`.
- `uploads.create_submission()` creates a draft, runs `save_form`, and moves it to pending when nothing is wrong or
  missing. `uploads.missing()` is what a draft still needs; `uploads.approval_problems()` is that plus the
  re-validation and name checks done at approval.
- `uploads.names()` gives the effective prefix and file names (the admin's, else defaults: `suggest_prefix(title)`,
  with a number added if taken); `final_paths()` lists target paths with a `taken` flag.
- Views mark upload endpoints with `@helpers.accepts_uploads` (below the access decorator);
  `app.limit_upload_size` sets `request.max_content_length` before `check_csrf` parses the body.
- Staged files are served only by `submit.file` (`/submissions/<id>/files/<file_id>`), to the submitter and admins.

## Where it differs from the plan

- **Nullable columns.** `submissions.title`, `category_id`, `publisher`, `version` are nullable, because a draft
  keeps whatever was valid (a missing title must be storable). `submissions_complete_check` requires them for
  every status except `draft`.
- **Retention clock** for rejected/withdrawn is `updated_at` (both are read-only, so it's when the status changed).
- **Approved submissions keep their `submission_files` rows** (sizes, SHA-256) as the record of what was
  published; only the staged files are deleted. Approval also saves the names it used into `prefix`, `file_name`,
  `addon_file_name`.
- **Form semantics:** a metadata field left out of a posted form counts as cleared (checkboxes and multi-selects
  can't be told apart from "empty" otherwise). Every real form sends all its fields.
- **User edit page is one multipart form** (file inputs are empty unless chosen, so nothing is resent). The admin
  review page has one form per file, as planned.
- **Approve hidden:** `/item/<id>` now shows hidden items to admins (with a "Hidden" banner and `noindex`;
  `db.get_item(..., include_hidden=True)`), and an approved hidden submission has a **Show in the store** button
  (`admin.show`, `db.set_content_visible`). Without these, hiding was only undoable in pgAdmin.
- **Login `next=`** was added (the plan assumed it existed); `access.safe_next` allows local paths only.
- **The old admin form** moved from `/content/upload` to `/content/upload/direct` so the new form could take the
  URL. It goes away in step 6.

## Left to do

### Step 6: "Publish now", remove the old form

- Add a **Publish now** checkbox to `templates/submit/form.html` for admins only. In `submit.upload`, when it's
  ticked by an admin and the submission came out pending, call `uploads.publish(submission_id, g.user['id'])`
  (catch `PublishError`: flash it and redirect to `admin.review`, where the problems show), then redirect to
  `store.item` with "Published.".
- Delete `store.upload()`, `templates/upload.html`, the `/content/upload/direct` route, and the now unused imports
  in `store.py` (`os`, `urlparse`, `secure_filename`, `CONTENT_DIR`).
- `ROBOTS_DISALLOW` in `app.py`: add `/admin/` and `/submissions`; update the robots checks in the smoke test.

### Step 7: sweeping, Docker, docs

- `cli.clean`: delete staged directories under `SUBMISSIONS_DIR` with no row (`db.get_submission_ids()`), drafts
  unchanged for `draft_retention_days` with their directories (`db.delete_stale_drafts()` returns the IDs), and the
  staged files of expired rejected/withdrawn ones (`db.get_expired_submissions()`, then `uploads.delete_staged()`
  and `db.delete_submission_files()`). Only directory names that are integers.
- `compose.yaml`: `./submissions:/srv/submissions` on **app and clean** (clean deletes staged files).
- `.gitignore`: `/submissions/`. `.dockerignore` is an allowlist, nothing to add.
- README: applying `db/migrations/001_submissions.sql` to an existing DB (command is in the file's header), the
  submissions directory (writable by `APP_UID`), temp-space needs for 1 GB uploads (plan 2.4), the new settings.
- CLAUDE.md: the `submit` and `admin` blueprints, `uploads.py`, `access.py`, the submissions dir and its rule
  (never under `content_dir`, served only through `submit.file`), migrations in `db/migrations/`.

### Step 8: smoke tests still missing

Already covered: everything in plan section 7 except **admin "Publish now"** and **`flask clean` removing an
orphaned staging directory** (call the click command with `CliRunner` or `app.test_cli_runner()`, with
`uploads.SUBMISSIONS_DIR` patched as `run_submission_checks` does).

### Step 9 (optional)

Notifications (plan 5.4; `notify_submitters` is already a config key, `submitter_email` is in the submission
rows) and the preview (plan section 6).

### Also

- The manual browser pass (desktop, and the Symbian browser for the user pages) hasn't been done. Pages were only
  checked through the smoke test.
- Smoke test against a throwaway DB on the host Postgres (`psql -U postgres -h localhost`, no password):
  create a DB, load `db/schema.sql` with `-v ON_ERROR_STOP=1`, then
  `FLASK_SKIP_DOTENV=1 POSTGRES_HOST=localhost POSTGRES_DB=<db> POSTGRES_USER=postgres POSTGRES_PASSWORD= .venv/bin/python -m tests.smoke_test`, and drop the DB.
  The submission checks stage and publish into temp directories, never the real `content/`.
