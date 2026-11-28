# Web management, phase 1: handoff

Where phase 1 of [management-plan.md](management-plan.md) stands, for picking it up in a new session.
Read the plan first; this file only records progress, what differs from the plan, and what's left.

Branch: `management-phase1` (not pushed). Smoke test: 305/305 passing at the last commit (306 with
`allow_indexing: true`, which adds the prefixed robots check).

## Done (plan section 8, steps 1–9)

| Step | Commit | What |
|---|---|---|
| 1 | `ddbe9c4` | Config keys with defaults (`config.setting()`, `OPTIONAL_KEYS`, `SUBMISSIONS_DIR`, `MAX_UPLOAD_SIZE`, `ALLOWED_FILE_EXTENSIONS`), `wunderland/access.py`, `helpers.paginate` (was `store._paginate`), login `next=` |
| 2 | `6728a8d` | `db/schema.sql`, `db/migrations/001_submissions.sql`, submission queries in `db.py` |
| 3 | `345ac04` | `wunderland/uploads.py`: validation, naming, staging, `save_form()`, `publish()`, reject/reopen/withdraw/copy |
| 4 | `d166e39` | `submit` blueprint + `templates/submit/`, header "Upload" link, profile link, 413 page |
| 5 | `3cf625a` | `admin` blueprint (`/admin`) + `templates/admin/`, header "Admin (n)" |
| 6 | `0e4b806` | "Publish now" for admins on the upload form; old `/content/upload/direct` form removed; robots disallows `/admin/` and `/submissions` |
| 7 | `99a14a5`, `547a607` | `clean` sweeping; `./submissions` mounted on app and clean; `.gitignore`; README and CLAUDE.md |
| 8 | in `0e4b806`, `99a14a5` | Smoke tests for "Publish now" (admin, ignored for users, refused approval) and for `clean` |
| 9 | see `git log` | Review emails (`wunderland/notify.py`) and the admin preview (`admin.preview`, `admin.preview_images`) |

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
- **Publish now** only exists on the new-upload form. If that upload comes back with errors it's a draft, and the
  re-rendered edit form has no Publish now box: the admin sends it for review and approves it under `/admin/`.
  A refused approval leaves it pending and redirects to `admin.review`.
- **Review emails** (`notify.submission_reviewed`) go out after approve, reject and show. Nothing is sent for a
  hidden approval (the item isn't visible yet; showing it sends the email, once), for an admin's own upload, or when
  the submitter is gone. A send failure is logged and the decision stands.
- **Preview** renders `item.html` / `images.html` with `preview=<submission id>` and an item dict built from the
  submission (`admin.preview_item`), whose URLs point at `submit.file`. Both templates now take `icon_url`,
  `file_url`, `addon_url`, `screenshot_urls`, `page_url`, `images_url` and `rate_url` from the item;
  `helpers.add_page_urls()` sets them for published items. An approved submission's preview redirects to its item.
  `store.images` now also shows hidden items to admins, like `store.item`.
- **`clean` sweeps orphans only for directory names matching `[1-9][0-9]*`**, so a name like `007` can't make
  `submission_dir()` point at another submission. It lists the directories before reading the IDs, so a submission
  created in between isn't swept.

## Left to do

Phase 1 is complete in code. Before merging:

- The manual browser pass (desktop, and the Symbian browser for the user pages) hasn't been done. Pages were only
  checked through the smoke test.
- Smoke test against a throwaway DB on the host Postgres (`psql -U postgres -h localhost`, no password):
  create a DB, load `db/schema.sql` with `-v ON_ERROR_STOP=1`, then
  `FLASK_SKIP_DOTENV=1 POSTGRES_HOST=localhost POSTGRES_DB=<db> POSTGRES_USER=postgres POSTGRES_PASSWORD= .venv/bin/python -m tests.smoke_test`, and drop the DB.
  The submission checks stage and publish into temp directories, never the real `content/`.
