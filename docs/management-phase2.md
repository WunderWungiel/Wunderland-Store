# Web management, phase 2: edit published content

Status: done (steps 1–5 of section 7) on branch `management-phase2`; not merged. Smoke test 412/412. Not done: the
manual browser pass, and applying `002_admin_log.sql` to the production database before deploying. Phase 2 of [management-plan.md](management-plan.md) (section 9), worked out in detail.

Goal: fix published items from `/admin/` instead of pgAdmin and copying files by hand: metadata, visibility,
replacing and renaming files, screenshots. Every change is logged. Same rules as phase 1: legacy look, no
JavaScript required, one POST per action with the CSRF token.

## 1. What the production data looks like (export of 2026-11-28)

711 items, 5 hidden. From `content` and listings of `content/files/`, `content/icons/` (608 files) and
`content/screenshots/` (1951 files):

- **Names follow no single rule.** 98 screenshot prefixes end in `-` or `_` (`ProCalc5-` next to icon
  `ProCalc5.png`), and about 20 more differ from the icon name outright. 123 items have no screenshot prefix (all with
  0 screenshots). Every existing name passes the phase 1 name patterns.
- **Sharing is rare but real.** 4 icons are shared by two items (Google Maps, Asphalt 6 HD, Spider-Man, Brain Cube),
  2 screenshot prefixes too (`HDRPhotoCamera`, `Asphalt6HD-`). No main file is shared, but
  `PythonScriptShell_1.4.5.sisx` is item 268's file and item 196's extra file. `Store.png` (101 items) is the default,
  not a shared icon.
- **4 broken downloads:** `BlacklistManager.sisx` (on disk: `BlackListManager.sisx`), `BoldbeastRecorderAdvance.sis`
  (on disk: `…Advanced.sis`), `City.sisx`, `TicTacToe_smart.sisx`. 10 files on disk belong to no item.
- **Wrong screenshots:** Mega Avatars (350) and Sketch Brush (353) have each other's prefix; Group My Pictures (351)
  has `GrupMyPictures`.
- **Icons are all there:** every `icon` exists on disk; one orphan, `MicroTube.png` (its `MicroTube.jar` is one of the
  10 orphan files).
- **6 screenshot mismatches:** Birthday Manager (6), Business Calendar (300), Elements Touch (403) and Bling (452) have
  `screenshot_count` 4 but only 3 files; Dark Illusion 2.0 (669) has prefix `DarkIllusion2-` while the files are
  `DarkIllussion2-1..3.jpg`; ReAction (713) has count 2 but a third file. Orphans: those 3 + 1, plus
  `TotalNGageLoader-1..4.jpg` (no item). All files are `.png` / `.jpg` as the convention says.

## 2. Approaches

- **A. Edit the live item directly, one form per part** (the review page's model). Each save takes effect at once.
  **Chosen**: it's what fixing a typo or a broken link needs, and it's what the phase 1 review page already does.
- B. Every edit is a submission aimed at the item (`content_id` set), reviewed and then applied. That's phase 3's
  mechanism for user updates; for an admin's own fixes it's a detour. Phase 3 will apply such submissions through the
  phase 2 functions, so nothing is lost by not starting there.
- C. Metadata only, files still by hand. Leaves the main pgAdmin chore (files) in place.

## 3. Decisions

### 3.1 Four name fields, no single prefix

Phase 1's one prefix doesn't fit the data (section 1). The edit page has four independent names: **icon**
(`icons/<name>`, `.png`), **screenshot prefix** (`screenshots/<prefix><n>.jpg`), **main file** and **extra file**
(`files/<name>`). Same patterns as phase 1 (icon: the file name pattern plus `.png`). Nothing forces them to line up;
tidying is done item by item.

Phase 1 keeps its single prefix: new uploads get matching names from it, and the review page already lets the
admin override the main and extra file names. A new item that should share an existing icon (another Asphalt 6
variant) is approved as usual and then re-pointed to that icon on its edit page.

### 3.2 Sharing: show it, and changes apply to every item that uses the name

Each name shows "Also used by: <items>" when other rows have it (icon also matches `icon`, a file name matches both
`file` and `addon_file`). Then:

- **Replace** (same name, new bytes) and **rename** change it for all those items; the page says so next to the button.
- **Splitting** one item off = give it a new name with a new upload ("Upload under a new name").
- Pointing an item at a name another item uses makes it shared, and needs the **Share it with <items>** box ticked;
  otherwise it's a field error.
- `Store.png` is never renamed, replaced or deleted from the UI (it's tracked in git and is the default). An item on
  `Store.png` gets **Add an icon** instead, default name `<screenshot prefix without trailing -/_>.png`, else
  `suggest_prefix(title).png`.

### 3.3 Changing a name: rename or re-point, decided by what's on disk

Typing a new name in a name field:

| New name on disk? | Current file on disk? | What happens |
|---|---|---|
| no | yes | **Rename**: the file is moved and every row using the old name is updated |
| yes | either | **Re-point**: only the row changes. The old file stays (it may become an orphan). Fixes the broken downloads above |
| no | no | Error: "the current file is missing; pick a file that exists or upload one" |

For a screenshot prefix, "on disk" means `<prefix>1.jpg` exists; a rename moves all `n` files, and a re-point needs
all `n` to exist. A name another row uses but that's missing on disk is refused.

The page shows the resulting action before saving only after a failed attempt; the field help text explains the table
in one line.

### 3.4 No redirects after a rename

The section 9 sketch had a `content_redirects` table and 301s from old paths. Dropped: the store's own clients and
pages build file URLs from the row on every request, so a rename only breaks direct links from other sites, which
isn't worth a table and a lookup in `app.content`. The edit page says so next to the name fields ("old direct links
to this file stop working").

### 3.5 File operations

All file work for one action runs while a transaction holds `SELECT ... FOR UPDATE` on the item **and every row
sharing the affected name**, so two admins can't interleave on the same files. New module `wunderland/editing.py`
(no Flask, my call instead of growing `uploads.py`, which is 830 lines; it reuses `uploads` validation). It's what
the JSON API's `PATCH /content/{id}` will call later.

- **Replace:** validate like phase 1 (`uploads.check_file`: signature, extension, size); stream to a temp file
  `.<name>.<random>.tmp` in the target directory (`'xb'`); hard-link the current file to a backup name;
  `os.replace(temp, final)`; update the row and log; commit; delete the backup. On failure before the commit the
  backup is moved back. A main file with a different extension (`.sis` → `.sisx`) is a replace plus a rename to
  `<stem>.<new ext>`.
- **Rename:** `os.link(old, new)` (fails if `new` exists, so nothing is overwritten), update rows, log, commit,
  then `os.unlink(old)`. On failure before the commit, `new` is unlinked. `content_dir` subdirectories are one
  filesystem, so links work; if `os.link` fails with `EXDEV`/`EPERM` that's an error, not a silent copy.
- **Screenshots** (add, replace one, remove, move up/down): every file whose number changes is first renamed to a temp
  name, then the temps are renamed to their final numbers, then `screenshot_count` is updated and committed. A crash
  can leave temp files or a gap, never two screenshots with the same number. Shared prefixes are renumbered for every
  item using them (same warning as 3.2).
- **Remove** (extra file, icon, main file when `latest_url` is set): the row is cleared (`icon` back to `Store.png`)
  and the file deleted **only if no other row uses it**.
- Built (step 4): items sharing a prefix share the files, so they share the count: every change sets
  `screenshot_count` for all of them. Re-pointing an item with no screenshots at a prefix takes the files that are
  there (1, 2, ... while they exist). A prefix rename needs every file on disk; a missing screenshot is removed
  first. A move or replace also moves `updated_at` on, like a file replace.
- `flask clean` also deletes `*.tmp` files under `content_dir` older than a day (left by a crash).
- Built (step 3): one form per slot, a name field plus an upload, so `.../names` became part of `.../files`.
  An upload under a new name for an item whose old file no other item uses deletes the old file after the commit
  (it would only be an orphan). A same-name replace moves `updated_at` on for every item using the file, since
  phones check for updates by it. The backup is a second `.<name>.<random>.tmp`, so the sweep covers both.
  Before deleting an old file after the commit, `editing` asks again whether any item uses it, which leaves only a
  sub-millisecond window for a second admin re-pointing an item at that name.

### 3.6 Metadata and visibility

- Fields: title, category, platforms, publisher, version, description, UID, latest release URL, extra file text.
  Validated with `uploads.clean_metadata` and the same per-field errors (400, values kept).
- The `content_file_or_latest_url` rule is checked before the DB sees it: clearing `latest_url` without a file is a
  field error.
- Changing the category to a type without icons leaves `icon` as it is (the file may be shared, and the store already
  hides icons for such types); the page notes it.
- `updated_at` is set by the trigger. Note that `updated_at` drives the store's "newest" sort and the update checks
  (`updated_since`), so a typo fix moves an item up the "new" list. Accepted for now; if it bothers, add a "minor
  edit" box later that sets `updated_at` back in the same transaction.
- **Hide / Show** buttons; `db.set_content_visible` already exists (phase 1 `admin.show`). No hard delete.
- Built (step 2): a save where nothing differs doesn't touch the row or the log, so `updated_at` stays. At least one
  platform is required, except that an item already on none (shown for every platform) may stay that way. The log
  stores the category as "Type / Name" and platforms as ID lists, so History reads without lookups.

### 3.7 Audit log

New table `admin_log (id serial, user_id → users ON DELETE SET NULL, content_id → content ON DELETE SET NULL,
submission_id → submissions ON DELETE SET NULL, action text, changes jsonb, created_at)`, indexed on
`(content_id, created_at)` and `(submission_id, created_at)`.

- Written in the same transaction as the change. `action`: `approve`, `reject`, `reopen`, `show`, `hide`, `edit`,
  `replace`, `rename`, `repoint`, `remove`, `screenshots`.
- `changes`: per field `[old, new]` for metadata; `{slot, old_name, new_name, sha256, size}` for files.
- Phase 1's approve, reject, reopen and show start writing to it (from now on; there's no backfill).
- Shown as **History** (newest 20) on the item's edit page and on the submission review page. No separate log page
  yet (my call).

## 4. Pages

- **`/admin/content`**: search by title, filters for type, category, visibility (all / visible / hidden) and
  **Missing files** (rows whose file, extra file, icon or screenshots aren't on disk; one `os.path.isfile` per name,
  fine at ~700 items). Paginated with `helpers.paginate`, rows with the 46 px icon. Linked from the admin dashboard.
- **`/admin/content/<id>`**, one form per part:
  1. **Metadata** (3.6) and **Hide / Show**.
  2. **Files:** one row per slot (main file, extra file, icon): name field, on disk or **missing**, size, "Also used
     by", a file input with **Replace**, **Remove** where allowed, the **Share it** box when needed.
  3. **Screenshots:** prefix field, thumbnails with up/down, replace and remove per screenshot, "add screenshots".
  4. **History** (3.7), plus links to the item page and to the submission it came from.
- An **Edit** link for admins on `item.html` (published items, not the preview).

Routes (all `admin_required`, POSTs redirect back to the section anchor):
`GET /admin/content`, `GET /admin/content/<id>`, `POST .../metadata`, `.../visibility`, `.../files` (name and/or
upload, or remove, one slot per POST; `accepts_uploads`), `.../screenshots` (add, `accepts_uploads`), and `.../screenshots/<n>/move|replace|remove`.

## 5. Schema

`db/schema.sql` plus `db/migrations/002_admin_log.sql`: `admin_log` and its indexes.

DB code in `db.py`: `get_admin_content(search, type, category, visibility, offset, limit)` (includes hidden),
`rows_using(column_names, name)`, `update_content(content_id, values, platforms, cursor)`, `rename_in_rows(...)`,
`log(...)`, `get_log(content_id=None, submission_id=None, limit=20)`.

## 6. Smoke tests

Against temp `content_dir` / `submissions_dir`, as in phase 1:

- Anonymous → login, plain user → 404 on every `/admin/content` route.
- List: search, the hidden filter, the missing-files filter finds a row pointing at a missing file.
- Metadata: a valid edit shows on the item page; a bad UID → 400 with values kept; clearing `latest_url` without a
  file → error; hide → store 404 for others, item visible to the admin; show.
- Replace the main file: same name, new bytes, no temp or backup left; a `.png` that isn't a PNG is refused and the
  old icon is untouched.
- Rename the main file: the new path has the bytes, the old one is gone, the item's download link uses the new name.
- Re-point a broken file name at an existing orphan file: the download works and the orphan isn't moved.
- Shared icon: renaming it updates both items; pointing a third item at it without **Share it** → error.
- Screenshots: add, swap two (bytes follow), remove the middle one (renumbered, count down), no `.tmp` left.
- `Store.png` can't be renamed or replaced.
- Every action writes one `admin_log` row; approving a submission writes `approve`.
- `flask clean` removes an old `.tmp` file in `content_dir`.

## 7. Implementation order

Each step is one commit and leaves the app working.

1. Schema and migration; `db.py` log queries; phase 1 approve/reject/reopen/show write to `admin_log`.
2. `editing.py`: metadata and visibility; `/admin/content` list and the edit page with Metadata, Hide/Show, History;
   Edit link on the item page.
3. `editing.py` file operations: replace, rename, re-point, remove, sharing; the Files section.
4. Screenshots.
5. `clean` temp sweep; README, CLAUDE.md, `docs/management-plan.md` status.

Smoke tests go in with each step.

## 8. Left to the builder

Template details, exact messages, the temp/backup name format, and how `rows_using` matches (exact, case-sensitive,
as the filesystem is).

Checked (section 1): icons are fine; screenshots have 6 mismatches. Removing a screenshot whose file is missing must
work (it only lowers the count, fixing the four items with a missing 4th file), the screenshots section shows files
past the count as "on disk, not shown" with an **Include** button (ReAction), and the prefix re-point covers Dark
Illusion 2.0.
