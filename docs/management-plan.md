# Web management plan

Status: phases 1 to 4 done (see [management-handoff.md](management-handoff.md),
[management-phase2.md](management-phase2.md), [management-phase3.md](management-phase3.md) and
[management-phase4.md](management-phase4.md)).

Goal: let admins run the store from the web UI instead of editing rows in pgAdmin and copying files into
`content/` by hand. Phase 1 replaces the admin-only upload form with a submission flow: any logged-in user submits
content, and admins review it, fix it (metadata, file names, replacement files) and approve or reject it. Later
phases cover editing published content, then news, reference data and users.

Every new page keeps the legacy Ovi Store look: it extends `base.html`, reuses the existing markup and classes
(`#views` / `.view` / `.contentItem`, `.Form`, `.Btn`, `a.linkButton`, `.alert-*` flashes) and works without
JavaScript, like the rest of the site.

---

## 1. What exists today

| Task | How it's done now |
|---|---|
| Add content | `/content/upload` (`store.upload`), admins only. One form, one request: it writes the files straight into `content/` and inserts the row. No review, no edit afterwards. |
| Fix a typo, change category/platforms/version | pgAdmin |
| Replace a file, add screenshots, change the icon | Copy files into `content/` by hand, then fix `screenshot_count` / `file` in pgAdmin |
| Hide content | `UPDATE content SET visible = false` in pgAdmin |
| Set a UID | pgAdmin (the form reads `uid` but the template has no field for it) |
| News | Write a Markdown file into `content/news/`, insert a `news` row in pgAdmin (since phase 4: `/admin/news`) |
| Categories, platforms, legacy ID mappings, users' roles | pgAdmin |

Problems with the current upload view (`wunderland/blueprints/store.py`, `upload()`):

- It's one 130-line view that mixes validation, naming and file writing, so nothing else (an edit page, the JSON
  API's reserved `POST /content`) can reuse it.
- Mistakes are permanent: a wrong prefix or extension means renaming files on disk and editing the row by hand.
- Validation only looks at the extension: a `.png` that isn't a PNG is accepted.
- Required fields fail with one generic "Missing required parameters!" and an empty form, so everything has to be
  typed again.
- There is no size limit (nginx has `client_max_body_size 0`, Flask has no `MAX_CONTENT_LENGTH`).

## 2. Decisions

### 2.1 Submissions are their own table, not hidden `content` rows

A pending submission could be a `content` row with `visible = FALSE` plus a status column. That's rejected because:

- `visible = FALSE` already means "taken down", and the JSON API treats it as 404 everywhere (api-plan 5.1). Pending
  uploads would mix with removed content.
- A `content` row needs final file names (`icon`, `file`, `screenshot_prefix`) and the `content_file_or_latest_url`
  check. A submission doesn't have final names until an admin approves it, and that's the point: names stay
  editable until then.
- Later phases want "update submissions" for content that already exists (a user sends version 1.1 of an app).
  A separate table with an optional target `content_id` handles that; a second `content` row doesn't.

So: `submissions` + `submission_platforms` + `submission_files` (section 3). Approval copies a submission into
`content` in one transaction.

### 2.2 Staged files live outside the served directory

The `content` endpoint in `app.py` serves **everything** under `CONTENT_DIR` at `/static/content/...`. Staged files
must not go there, or anyone who guesses a path can download unreviewed uploads. They go in a new `submissions_dir`
(default `submissions/` at the repo root, gitignored, mounted at `/srv/submissions` in Docker).

On disk a staged file is `submissions/<submission id>/<random token>`, never the name the user sent. Original
names are kept in the DB for display only. That rules out path traversal and name collisions between users and
makes "replace this file" a write of a new token plus a row update.

Staged files are only served through authenticated views (the submitter, or an admin), with
`X-Content-Type-Options: nosniff`. Installers and add-on files go out as attachments; icons and screenshots go
inline only as `image/png` / `image/jpeg`, and only after the signature check (2.4) passed.

### 2.3 Final names are decided at approval, and the admin can change them

| Slot | Final path (under `content_dir`) | Default | Editable by admin |
|---|---|---|---|
| Main file | `files/<file name>` | `<prefix>.<uploaded ext>` | full file name |
| Add-on file | `files/<addon name>` | `<prefix>_addon.<ext>` | full file name |
| Icon | `icons/<prefix>.png` | from prefix | via prefix only |
| Screenshots | `screenshots/<prefix><n>.jpg` | from prefix, n = 1.. | via prefix and order |

Icon and screenshot names stay tied to the prefix because `_format_content()` builds screenshot names from
`screenshot_prefix` + `screenshot_count` and `prefix_in_use()` checks `icon = '<prefix>.png'`. The main and add-on
file names are free columns already, so they can be anything valid.

- Prefix: suggested from the title (`Nokia Maps 3.0` → `NokiaMaps`), set or changed by the admin. Pattern
  `^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$` (stricter than `secure_filename`, which allows dots and would let a prefix
  look like an extension).
- File names: `^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$`, extension in the allowlist (2.4), case kept as typed.
- The review page shows the final paths live (after each save) and marks any that are taken, in the DB
  (`prefix_in_use()`, plus a new check that no `content.file` / `content.addon_file` has the name) or on disk.

### 2.4 Validation

Shared by the user form, the admin form and approval, in one module (section 4):

- **Size:** `max_upload_size` in `config.yaml` (default 1 GB per request), set per request with
  `request.max_content_length` on the upload views only, as `api.py` already does for `/updates`. nginx keeps
  `client_max_body_size 0`; its request buffering means a slow upload doesn't hold a gunicorn thread. What 1 GB
  means in practice:
  - A file passes through disk up to four times: nginx's body buffer, Werkzeug's temp file, the staged copy and,
    on approval, the published copy. The first two are freed when the request ends, but the volume holding nginx's
    and the app's temp dirs needs room for a few uploads at once. The README notes this.
  - Every file is streamed (save, SHA-256, copy at approval) in chunks, never read into memory whole.
  - Approval copies the files before responding. A large item takes seconds, well inside nginx's default 60 s
    `proxy_read_timeout`; if that ever gets tight, raise the timeout for `/admin/` only.
  - A user replacing one file only resends that file (the review and edit pages have one form per file), so a
    typo fix never means sending 1 GB again.
- **Icon:** what's accepted depends on the content type of the chosen category (`content_types.show_icons`):
  - Type shows icons (apps, games): an icon is required, unless the **This content has no icon** box is ticked, in
    which case the item gets the default `Store.png`. Ticking the box and uploading an icon in the same request is a
    field error. Ticking it on the edit page removes the icon already uploaded.
  - Type has icons turned off (themes, for example): no icon is accepted. An uploaded one is a field error and isn't
    saved, and the checkbox isn't shown. The label names these types ("Icon: not used for Themes"), since the form
    can't hide the field without JavaScript; `script.js` hides it when such a category is picked.
  - Changing the category to a type without icons (by the user or an admin) removes the staged icon, with a notice
    saying so. Changing it the other way makes the icon required again (or the box ticked).
  - The file itself: PNG signature (`\x89PNG\r\n\x1a\n`), and width/height read from the IHDR chunk (no Pillow
    needed). Warn, don't reject, if it isn't square or is larger than 256 px; the store shows icons at 66×66 and
    46×46.
- **Screenshots:** JPEG signature (`FF D8 FF`). Up to `max_screenshots` (default 10).
- **Main file / add-on:** extension in `allowed_file_extensions` (config; default `7z, jar, n-gage, nth, sis, sisx,
  zip`), compared lower-case. `n-gage` is a whole extension (`game.n-gage`), which `os.path.splitext` already
  handles. No content sniffing beyond that: reviewing the file is the admin's job.
- **Main file or `latest_url`:** at least one, like the DB check. `latest_url` must be `http(s)://`.
- **UID:** empty, or `0x` + 8 hex digits (api-plan 5.4), stored lower-case `0x` with the digits as typed.
- **Version:** required, free text. If it is neither Symbian (`1.02(3)`) nor dotted (`1.2.3`), the admin review page
  warns that the update checks (`/applist.php?widget=1`, `/api/v1/updates`) can't compare it.
- **Category / platforms:** must exist (`db.get_category`, `db.get_platform`), at least one platform.
- **Limits per user:** at most `max_pending_submissions` (default 5) drafts and pending submissions together, since
  both hold staged files. Admins are exempt.

Errors are per field: the form is re-rendered (HTTP 400) with the values kept and a message next to each bad field,
instead of the current redirect to an empty form. Files already staged in an earlier request are kept, so a typo
in the title doesn't mean uploading 20 MB again.

### 2.5 One pipeline for everyone

Admins don't keep a separate "publish directly" form. An admin uploading their own content fills the same form and
ticks **Publish now**, which creates the submission and approves it in one request. One code path for naming,
validation and file moves, and every published item has a submission record saying who added it and when.

### 2.6 Access

- New helpers `login_required` and `admin_required` (decorators in a new `wunderland/access.py`).
  Anonymous → redirect to `auth.login` with `next=`; logged-in non-admin on an admin page → 404, so the admin area
  isn't advertised.
- `/admin/*` stays out of the sitemap and goes into `ROBOTS_DISALLOW`; every admin and submission page sets
  `noindex = true`.
- Every state change is a POST with the existing CSRF token (`csrf.protect()` already covers multipart forms, since
  it reads `request.form`).

### 2.7 Schema changes without a migration tool

`db/schema.sql` stays the source of truth and is edited by hand, as now. Existing databases also need the change,
so each one comes with a plain SQL file in `db/migrations/` (`001_submissions.sql`, ...), applied once with
`docker compose exec -T db psql -U ... < db/migrations/001_submissions.sql`. The README says so. No migration
runner; it's a handful of files over the life of the project.

---

## 3. Schema (phase 1)

```sql
CREATE TABLE public.submissions (
    id integer NOT NULL,                          -- serial, like the other tables
    user_id integer REFERENCES users(id) ON DELETE SET NULL,
    content_id integer REFERENCES content(id) ON DELETE SET NULL,  -- set on approval; later: the item an update targets
    status text DEFAULT 'draft' NOT NULL
        CHECK (status IN ('draft', 'pending', 'approved', 'rejected', 'withdrawn')),

    -- the same fields as content, all editable until approval
    title text NOT NULL,
    category_id integer NOT NULL REFERENCES categories(id),
    description text,
    publisher text NOT NULL,
    version text NOT NULL,
    uid text,
    latest_url text,
    addon_text text,
    no_icon boolean DEFAULT false NOT NULL,       -- "This content has no icon" (2.4)

    -- naming, set by the admin
    prefix text,
    file_name text,
    addon_file_name text,

    submitter_note text,                          -- "where is this from, licence, tested on N95"
    reviewer_note text,                           -- shown to the submitter on reject
    reviewed_by integer REFERENCES users(id) ON DELETE SET NULL,
    reviewed_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);
CREATE INDEX submissions_status_idx ON public.submissions (status, created_at);
CREATE INDEX submissions_user_id_idx ON public.submissions (user_id);
CREATE TRIGGER update_submissions_updated_at BEFORE UPDATE ON public.submissions
    FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();

CREATE TABLE public.submission_platforms (
    submission_id integer NOT NULL REFERENCES submissions(id) ON DELETE CASCADE,
    platform_id text NOT NULL REFERENCES platforms(id),
    PRIMARY KEY (submission_id, platform_id)
);

CREATE TABLE public.submission_files (
    id integer NOT NULL,                          -- serial
    submission_id integer NOT NULL REFERENCES submissions(id) ON DELETE CASCADE,
    kind text NOT NULL CHECK (kind IN ('file', 'addon', 'icon', 'screenshot')),
    position integer DEFAULT 0 NOT NULL,          -- screenshot order, 1..n; 0 for the other kinds
    token text NOT NULL UNIQUE,                   -- name on disk under submissions/<submission_id>/
    original_name text NOT NULL,                  -- display only
    size bigint NOT NULL,
    sha256 text NOT NULL,                         -- spot duplicates of published files later
    uploaded_by integer REFERENCES users(id) ON DELETE SET NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);
CREATE UNIQUE INDEX submission_files_slot_idx ON public.submission_files (submission_id, kind, position);
```

Notes:

- `user_id ... ON DELETE SET NULL`: a user deleting their account doesn't delete published content's history.
  Their drafts are deleted and their **pending** submissions withdrawn in the same transaction as the account delete (`db.delete_user()`),
  and their staged files removed after it.
- `uploaded_by` on files records whether the submitter or an admin put a file there, for "replaced by admin".
- One-per-slot uniqueness makes "replace" an update of one row, and screenshot reordering a renumbering in one
  transaction (deferrable constraint or a temporary offset, settled during implementation).

## 4. Code layout (phase 1)

| Where | What |
|---|---|
| `wunderland/config.py`, `config.yaml.example` | `submissions_dir` (`SUBMISSIONS_DIR`), `max_upload_size`, `max_screenshots`, `max_pending_submissions`, `allowed_file_extensions`, `draft_retention_days`, `submission_retention_days`, all with defaults |
| `wunderland/access.py` | `login_required`, `admin_required` |
| `wunderland/uploads.py` (new) | No Flask views. Validation (2.4), the naming rules (2.3: `suggest_prefix`, `final_paths(submission)`, `check_names_free`), staging (`stage_file(submission_id, kind, storage)` → token, size, sha256, written with `open(..., 'xb')`), `delete_staged`, and `publish(submission_id, admin)` (section 5.3) |
| `wunderland/db.py` | Submission queries: `create_submission`, `get_submission`, `get_submissions(status, user_id, offset, limit)`, `update_submission`, `set_submission_file`, `delete_submission_file`, `reorder_screenshots`, `count_submissions(statuses, user_id=None)` (drafts + pending for the per-user limit, pending only for the header count), `file_name_in_use`. Approval needs the content insert and the status update in **one** transaction, so `db.upload()` gets a variant that takes a cursor (or `publish` runs in one `pool.connection()` block that calls both) |
| `wunderland/blueprints/submit.py` (new, `submit`) | User side: `/content/upload` (the URL stays, it's already in `ROBOTS_DISALLOW`), `/submissions`, `/submissions/<id>`, `/submissions/<id>/edit`, `/submissions/<id>/withdraw`, `/submissions/<id>/files/<file_id>` |
| `wunderland/blueprints/admin.py` (new, `admin`, prefix `/admin`) | `/admin` dashboard, `/admin/submissions`, `/admin/submissions/<id>` (review + edit), file replace/remove/reorder, `/approve`, `/reject` |
| `wunderland/blueprints/store.py` | `upload()` removed |
| `templates/submit/*.html`, `templates/admin/*.html` | New pages, legacy look (section 6) |
| `templates/includes/header.html` | For logged-in users an "Upload" link; for admins "Admin" with the pending count, e.g. `Admin (3)` |
| `templates/auth/profile.html` | Link to "My submissions" |
| `cli.py` | `clean` also deletes staged directories with no submission row, drafts unchanged for `draft_retention_days` (default 30) with their files, and staged files of submissions rejected or withdrawn more than `submission_retention_days` (default 30) ago |
| `compose.yaml`, `.gitignore`, `.dockerignore`, README | `./submissions:/srv/submissions` mount, ignore `submissions/`, docs |
| `db/schema.sql`, `db/migrations/001_submissions.sql` | Section 3 |
| `app.py` | `ROBOTS_DISALLOW` gains `/admin/`, `/submissions` |
| `tests/smoke_test.py` | Section 7 |

## 5. Phase 1 flows

### 5.1 User submits (`/content/upload`)

Fields, in the order of today's form (minus prefix, which is the admin's call):

Title*, Category*, Platforms* (multi-select, as now), Publisher*, Version*, Description, File or Latest release
URL*, Icon* (with the **This content has no icon** box, or not accepted at all, by content type: 2.4), Screenshots
(multiple), UID, Extra file text, Extra file, **Notes for the reviewers**.

If everything is valid, the submission is created as `pending` and the user is redirected to `/submissions/<id>`
with "Thanks! Your submission is waiting for review."

If anything is wrong, nothing that passed is lost: the submission is saved as a **draft** with every valid field and
every file that passed validation, and the edit page is shown with the errors. That way a typo in the title never
costs re-uploading a 1 GB file. A draft:

- is listed under the user's `/submissions` as "Draft: not sent for review yet";
- shows on its edit page what's still missing, worked out from the saved state, so the list is still right after a
  reload or a week later (errors about rejected files, which aren't saved, are flashed once);
- has **Save** and **Submit for review**; the latter moves it to `pending` only when nothing is missing;
- isn't in the admin's pending list or the header count (admins can still see drafts under a "Drafts" filter);
- is deleted with its files by `clean` after `draft_retention_days` (default 30) without changes.

### 5.2 User manages their submissions

- `/submissions`: their submissions, newest first: title, status, date, and the reviewer note when rejected.
  Approved ones link to the published item.
- `/submissions/<id>`: read-only summary with the files (name, size) and status.
- While **draft** or **pending**: edit (same form, prefilled; file inputs replace the slot they're in) and withdraw
  (a withdrawn draft is just deleted). Edits to a pending submission must stay valid: a bad field isn't saved and
  shows its error, so a submission never drops back to draft while an admin may be reviewing it.
- Once approved/rejected/withdrawn it's read-only. A rejected submission can be copied into a new one ("Submit
  again"), which copies the metadata and staged files while they're still kept.
- Another user's submission is a 404.

### 5.3 Admin reviews (`/admin/submissions/<id>`)

The list (`/admin/submissions`) defaults to pending, oldest first, with filters for the other statuses, paginated
with the existing `_paginate` helper (move it from `store.py` to `helpers.py`).

The review page has four parts, each its own form so a metadata save never resends files:

1. **Metadata:** every field from 5.1, editable, plus the submitter's note (read-only) and who submitted it.
2. **Naming:** prefix (prefilled with `suggest_prefix(title)`), main file name, add-on file name, and the table of
   final paths from 2.3 with a "taken" mark on each conflict.
3. **Files:** one row per slot: original name, size, SHA-256 (short), download link, image preview for icon and
   screenshots, and per row a file input with **Replace** and a **Remove** button. Screenshots have up/down buttons
   (no JS drag and drop) and an "add screenshots" input.
4. **Decision:** **Approve** (with an "approve and hide" checkbox, which publishes with `visible = FALSE` so the admin
   can check the real item page first) and **Reject** with a reason (required, shown to the submitter).

`publish(submission_id, admin)` in `uploads.py`:

1. In one transaction: `SELECT ... FOR UPDATE` the submission; stop unless `status = 'pending'` (two admins
   clicking at once: the second gets "already approved").
2. Validate everything again (2.4), plus a prefix and file names are set, and every final name is free in the DB
   and on disk. The icon follows 2.4: with an icon, `content.icon = '<prefix>.png'`; with **no icon** ticked, or a
   type without icons, `content.icon` keeps its default `Store.png` and no icon file is written.
3. Copy each staged file to its final path with `open(path, 'xb')` (exclusive, as the current view does; a copy, not
   a rename, since `submissions/` and `content/` can be different mounts). Record each written path.
4. Insert into `content` and `content_platforms` (what `db.upload()` does now), set `submissions.status =
   'approved'`, `content_id`, `reviewed_by`, `reviewed_at`. Commit.
5. On any error before the commit: delete every file written in step 3, roll back, re-render the review page with
   the error. Nothing half-published.
6. After the commit: delete the staged files. A failure here is only logged; `clean` sweeps leftovers.

Then redirect to the new item page (`store.item`), with "Published." flashed.

Reject sets `status`, `reviewer_note`, `reviewed_by`, `reviewed_at`. Staged files stay until `clean` removes them
after the retention period, so a mistaken rejection can be reopened (a **Reopen** button on rejected submissions
sets them back to pending).

### 5.4 Notifications

Optional in phase 1, behind `notify_submitters: true` in the config: an email to the submitter on approve and
reject, through `mail.send_email()`. It's sent after the commit and a failure is logged, never shown as a failed
approval. No email to admins: the pending count in the header is enough for now.

## 6. Pages and the legacy look

- All pages extend `base.html` with `noindex = true` and use the existing structure:
  `#views > .view > .contentItem`, `<h1>` titles, `.Form` fieldsets with `<label>` above each input, `.Btn` submit
  buttons, `a.linkButton` for secondary actions, and the `.homeLink` footer link.
- Tables for lists, styled like the existing listings (rows with the 46 px icon where there is one).
- Error messages: the existing flash block for page-level errors, plus a `.fieldError` span (red, like `.required`)
  after each bad field. A few lines in `style.css`; no new framework, no new fonts.
- No JavaScript required. `script.js` may add niceties (show the chosen file name, confirm before Reject), but every
  action works without it, so the pages also work on the old browsers the store is for.
- Admin pages are where wider tables are acceptable; user pages must still fit a 240–360 px Symbian screen.

Optional at the end of phase 1: a **Preview** on the review page that renders `item.html` from the submission. That
needs `item.html` to take ready-made icon and screenshot URLs instead of building `url_for('content', ...)` itself,
which is worth doing anyway for phase 2. Skip it if it grows; "approve and hide" covers the same need.

## 7. Smoke tests

`tests/smoke_test.py` runs against an empty database, and phase 1 extends it (it seeds an admin already; add a
plain confirmed user and point `submissions_dir` / `content_dir` at temp directories):

- Anonymous: `/content/upload`, `/submissions`, `/admin` → 302 to login. Plain user: `/admin/...` → 404.
- User: GET `/content/upload` 200; POST with a missing title → 400 with the other values kept; POST a valid
  submission (tiny real PNG, JPEG and a dummy `.sis`) → 302 to `/submissions/<id>`; it's listed under `/submissions`;
  a second user gets 404 on it; a `.png` that isn't a PNG is rejected; the limit on open submissions is enforced.
- Drafts: a POST with a missing title and a valid file → a draft with the file kept, not in `/admin/submissions`;
  **Submit for review** while something is missing → still a draft; after fixing it → pending.
- Icons: an app without an icon and without the box ticked → error; with the box ticked → approved item has
  `icon = 'Store.png'`; an icon on a theme (a type with `show_icons = false`) → error; changing an app's category
  to a theme category removes its staged icon.
- Staged files aren't reachable under `/static/content/` and not served to another user.
- Admin: the submission is in `/admin/submissions`; change the prefix and the file name; replace the icon; reorder two
  screenshots; approve → item page 200, files at the final paths with the right bytes, staged files gone, status
  approved; approving again → "already approved".
- A name conflict (prefix of an existing item) blocks approval and leaves no files behind.
- Reject with a reason → the submitter sees the reason.
- Admin "Publish now" creates an approved submission and the item in one request.
- `flask clean` removes an orphaned staging directory.

Plus a manual pass in a real browser (desktop and, if possible, the Symbian browser for the user pages).

## 8. Phase 1 implementation order

Each step is one commit and leaves the app working.

1. Config keys, `access.py` decorators, move `_paginate` to `helpers.py`.
2. Schema: `schema.sql`, `db/migrations/001_submissions.sql`, the `db.py` submission queries.
3. `uploads.py`: validation, naming, staging, `publish()`. No views yet.
4. `submit` blueprint and templates: submit, my submissions, edit, withdraw, file download. Header and profile
   links. The old `store.upload` keeps working for admins until step 6.
5. `admin` blueprint: list and review page (metadata, naming, files), approve, reject, reopen.
6. "Publish now" for admins; remove `store.upload()` and `upload.html`; `ROBOTS_DISALLOW`.
7. `clean` sweeping, Docker mount, `.gitignore` / `.dockerignore`, README, CLAUDE.md (new blueprints, the
   submissions dir and its rule from 2.2).
8. Smoke tests (written alongside each step, listed here as the gate before merging).
9. Optional: notifications (5.4), preview (6).

---

## 9. Later phases

Rough order; each gets its own detailed plan when it starts.

### Phase 2: edit published content

Worked out in [management-phase2.md](management-phase2.md), which supersedes this sketch where they differ
(four separate name fields instead of one prefix, shared names, re-pointing, no redirects after a rename).

- `/admin/content` (search and filter by type, category, visibility, including hidden items) and
  `/admin/content/<id>`: the same four-part page as the review page, working on the live row.
- Metadata edits are plain `UPDATE`s (`updated_at` is maintained by the trigger).
- **Visibility toggle** (hide / unhide) replaces the pgAdmin `visible = false` step. No hard delete in the UI at
  first; a hard delete would also have to remove files and `content_legacy` rows.
- **Replacing a file** keeps its name by default, so every old link and the device clients' cached URLs keep
  working. Write the new file to a temp name next to it and `os.replace()` it in, so a download never sees half a
  file.
- **Renaming** (prefix or file name) is allowed, with redirects from the old paths:
  - Why allow it: the content added through pgAdmin over the years has whatever names it got then, and tidying those
    up is one of the things the edit page is for. Forbidding renames would leave them as they are forever.
  - Why it's safe: the store's own clients never keep file URLs. The web pages, the XML endpoints and the JSON API
    build them from the row on every request, and old Ovi Store links go through `legacy` to item pages, not files.
    What breaks are direct file links on forums and other sites, and a download a phone started just before the
    rename.
  - How: the file is moved (`os.replace()`, same directory) and the old path is recorded in a new
    `content_redirects` table (`old_path` primary key, `content_id`, `created_at`). The `content` endpoint looks it
    up **only when the file is missing**, so the lookup never costs a normal download anything, and answers with a
    301 to the new path. If a later item takes the old name, the real file wins and the redirect simply stops
    applying. Renaming back to an old name deletes its redirect row.
  - The edit page warns before a rename and lists the item's existing redirects.
  - Replacing a file without renaming it is still the default, and needs no redirect.
- Screenshots: add, remove, reorder, which means renumbering `<prefix><n>.jpg` files on disk and
  `screenshot_count`, done through temp names so a crash can't leave two files with the same number.
- An **audit log** (`admin_log`: who, when, which item, what changed as JSON) starts here, since edits to live
  content are the changes worth tracing. Approvals from phase 1 are written to it too.
- The edit logic lives in `uploads.py` next to `publish()`, so the JSON API's reserved `PATCH /content/{id}`
  (api-plan section 8) reuses it.

### Phase 3: update submissions from users

Implemented. A signed-in user can propose changes to an existing item's metadata and files from **Submit an update**.
The proposal uses the existing submission queue and carries a snapshot of the item. Review shows changes against the
current item, and approval applies them to that item. See [the Phase 3 design](management-phase3.md) and
`db/migrations/008_updates.sql` for existing databases.

### Phase 4: news

Implemented: `/admin/news` writes, previews, edits and deletes posts. See [the Phase 4 design](management-phase4.md),
which supersedes this sketch where they differ, and `db/migrations/009_news.sql` for existing databases.

`/admin/news`: write a news item in a textarea (Markdown, rendered with the same `markdown` call as
`db._render_news`), with a preview; saves the `content/news/<file>` and the `news` row together. Edit and delete.
The cached render (`_render_news` keyed on mtime) already picks up edits.

### Phase 5: reference data

Categories (with `client_id` for the Java client and the legacy mappings in `categories_legacy`), platforms
(`parent_id`), content types, and the `content_legacy` old-ID → new-ID mappings (an "Old Ovi Store IDs" field on
the content edit page). `get_platforms()` / `get_content_types()` are cached per worker (`_get_reference_rows`), so
edits need a cache bust or a short TTL, and with several gunicorn workers a TTL is the simple option.

### Phase 6: users and moderation

User list (search by name/email), confirm by hand, change role, delete; see a user's ratings and submissions and
remove ratings. A dashboard on `/admin` with counts (pending submissions, items per type, hidden items, missing
files: rows whose `get_file_size()` is 0, which today only shows up as a "0 B" download).

### Phase 7: the JSON API

The reserved admin endpoints of api-plan section 8 (`POST /content`, `PATCH /content/{id}`, news), built on the same
`uploads.py` functions once API authentication (api-plan section 7) exists.

---

## 10. Open questions

Settled:

- **Who may submit:** every confirmed user, with the pending limit (2.4).
- **Allowed file extensions:** `7z, jar, n-gage, nth, sis, sisx, zip` (2.4).
- **Size limit:** 1 GB per request (2.4).
- **Icon:** required where the content type shows icons, unless "This content has no icon" is ticked; not accepted
  where the type has icons turned off (2.4).
- **Drafts:** a submission with errors is saved as a draft that admins don't review until the user sends it (5.1).
- **Renaming live files (phase 2):** allowed, with redirects from the old paths (section 9, phase 2).

Nothing is open for phase 1.
