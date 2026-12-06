# Web management, phase 3: updates from users

Status: done (steps 1–5 of section 6). Smoke test 754/754. Not done: applying `008_updates.sql` to the production
database before deploying. This is Phase 3 of [management-plan.md](management-plan.md) (section 9).
Builds on phase 1 (submissions, review) and phase 2 ([management-phase2.md](management-phase2.md): editing published
items, `editing.py`).

Goal: any logged-in user can propose a change to a published item: a new version, a fixed description, screenshots
for an item without any, a better icon. It goes through the normal review queue, the admin sees only what changes,
and approval applies it to the live item instead of creating a new one. Same rules as before: legacy look, no
JavaScript required, one POST per action with the CSRF token.

## 1. Decisions taken in the conversation

- **Who:** any logged-in, confirmed user, for any visible item. Items have no owner (`content` has no user column and
  all 711 production items came in through pgAdmin), so there's nothing narrower to check. Updates count toward the
  same `max_pending_submissions` limit as new uploads.
- **What:** everything. The upload form opens pre-filled with the live item; title, category, platforms, publisher,
  version, description, UID, latest release URL, extra file text, main file, extra file, extra file name, icon and
  screenshots can all change. Only what differs from the live item counts as the update.
- **Several pending updates per item are allowed.** Each is reviewed against the item as it is at review time; fields
  that changed on the live item after the user started are marked.
- **No redirects** when an update changes a file name (same as phase 2, 3.4). The old file is deleted after the
  commit unless another item uses it.

## 2. Approaches

- **A. A normal `submissions` row holding the full proposed state, plus a snapshot of the live item.** Starting an
  update fills the row with the live item's metadata, as if the user had typed it; a new `base` column (jsonb) records
  the live values at that moment. The update is the difference between the row and `base`; "changed since submitted"
  is where the live item now differs from `base`. **Chosen**: `save_form()`, the form, staging, the admin edit form,
  withdraw and "Submit again" keep working almost unchanged, because they already treat a submission as a full state.
- B. A submission that stores only changed fields (NULL = unchanged, plus a list of changed fields). NULL would mean
  both "unchanged" and "cleared", so every form and check needs an update special case.
- C. A separate `content_updates` table. Duplicates staging, queue, withdraw, resubmit and notifications; against
  phase 1's "one pipeline for everyone" (management-plan 2.5).
- Not considered further: copying the live files into staging so the update is self-contained. Simplest of all, but
  it copies files of up to 1 GB to change a description.

## 3. Design

### 3.1 Data

`submissions` gets `base jsonb` (NULL for a new item). **`base IS NOT NULL` is what makes a submission an update**,
not `content_id`: phase 1 sets `content_id` on approval of new items too, and `content_id` is `ON DELETE SET NULL`, so
an update whose item was deleted (pgAdmin; there's no delete in the UI) must not turn into a new-item submission. An
update with `content_id` NULL can't be approved ("The item no longer exists").

`base` holds what the form was filled from: every metadata field, `platforms` (ID list), `icon`, `file`,
`addon_file`, `screenshot_prefix`, `screenshot_count`, and for each live file name its size on disk (or null when
missing), so a replaced file can be noticed later without hashing it.

Updates reuse the existing nullable `submissions.addon_file_name` for the requested extra file name. A null value
uses the automatic naming rules in 3.4. The original published name is already in `base.addon_file`.

`submission_files` rows can now also **point at a live file instead of a staged one**: new nullable column `live_name`
(the name under its content directory: `Maps.sisx`, `Maps.png`, `Maps3.jpg`); `token` and `sha256` become nullable,
with `CHECK ((token IS NULL) <> (live_name IS NULL))` and `sha256` required when `token` is set. When an update
starts, one live row is created per live file the item has (main file, extra file, icon unless `Store.png`, each
screenshot in order, its `position` from the number). Then each slot is in one of three states, with no new code in
`save_form()`'s slot handling:

| Slot | Unchanged | Replaced | Removed |
|---|---|---|---|
| file / addon / icon | live row | staged row | no row |
| screenshots | the list of rows is the proposed order: live rows (kept) and staged rows (new) mixed |||

`missing()` keeps working (a live row counts as present). An icon on `Store.png` starts with no icon row and
`no_icon` ticked, so the icon rules of phase 1 apply as they are.

Code that reads staged files must handle live rows: `staged_file_path()` returns None for them, `delete_staged()`
skips them, `copy_submission()` copies them as live rows, `approval_problems()` checks kept screenshots, and a kept
extra file being renamed, against `content_dir` (other kept files aren't checked, see 3.5), and `submit.file` serves
a live row from `content_dir` (the item may be hidden by now, so not through a public URL).

Migration scripts and schema are in `db/migrations/008_updates.sql` and `db/schema.sql`.

### 3.2 Starting and editing an update

- **"Submit an update"** link on `item.html` for published items (not the preview), for everyone; anonymous users go
  through `login_required`. Not shown on hidden items (they 404 for non-admins anyway).
- `GET /content/<id>/update` shows the form pre-filled from the live item and signs the snapshot (nothing is saved yet);
  `POST` creates the submission (`content_id`, `base`, live file rows) and applies the form with `save_form()`, in
  that order, like `create_submission()`. Hidden or missing item → 404 for non-admins. The limit check is the same as
  `/content/upload`.
- If the user already has an open update for this item, the item page says so with a link to it, and the GET goes to
  that update's edit page instead of starting a second one (my call: two open updates from one person for one item
  only confuse the review). The `submissions_open_update_idx` unique index enforces it.
- Admins can open `/content/<id>/update` for a hidden item; the item page shows no link for it.
- **Nothing changed** is a problem in the `missing()` sense: the update is saved as a draft with "Change something
  before sending this update" and can't be sent. The form's header reads "Update to <title> (#id)", and shows the
  live item's icon and a link to it.
- Platforms: an item already on no platforms (shown for every platform) may stay that way in an update, as on the
  phase 2 edit page; `missing()` only requires platforms when `base` had some.
- The optional **Extra file name** field starts blank. The form shows the current name if there is one. A user can
  set the name for a new upload or rename a kept extra file without uploading it again. Clearing the field restores
  automatic naming. Removing the extra file clears the requested name. A rename on its own counts as a change.
- Screenshots on the form: kept live screenshots and new uploads in order, each with Remove and a file input to
  replace it, as for new submissions. Reordering isn't offered to users (it isn't for new submissions either); admins
  can reorder after approval on the edit page.
- No **Publish now** box on the update form: an admin fixes an item directly on the phase 2 edit page.
- Withdraw, the draft rules, "Submit again" after a rejection (keeps the same `base`), `flask clean` and the submitter
  pages work as for new submissions. Lists label updates "Update to <title>". "Submit again" is refused once the
  item no longer exists, since such an update could never be approved.

### 3.3 Review

The admin review page for an update replaces the "Final names" section with **Changes**, a list of only what differs
between the submission and the live item, each line old → new:

```
Update to: Nokia Maps (#123), by user42                     [View item] [Edit item]
Version       1.0(5)  →  1.1(0)
Description   line diff                                     changed on the live item since submitted
Main file     Maps.sisx (2.1 MB)  →  new upload maps_v11.sisx (2.4 MB), saved as Maps.sisx
Icon          unchanged
Screenshots   4 → 3: keeps 1, 3, 4; removes 2; adds 1 new (thumbnails)
```

- Diff source: the submission vs the **current** live item, for the metadata fields the update changes (those where
  the submission differs from `base`). The others aren't listed and approval leaves them as they are on the live
  item, even if they changed after the update started, so an update never undoes a later edit it didn't touch. A
  listed field that also differs between `base` and the live item → "changed on the live item since submitted" (the
  admin decides; approval doesn't block on it).
- Description and extra file text: a line diff (`difflib`, rendered server-side); short fields: old → new.
- If the submission and the live item agree on a field, it isn't listed, even if `base` differs (someone already made
  that change).
- If the proposal, live item or destination names change while the review is open, approval asks the reviewer to check
  the refreshed Changes section.
- Files: the live file's name and size, the staged file's original name and size when applicable, and the name it will
  get (3.4), with "Also used by: <items>" when the name is shared. A rename of a kept extra file shows old name →
  requested name. The admin can edit the requested extra file name before approval.
- The rest of the review page stays: submitter's note, edit form (the admin can change the proposed state, as for new
  submissions), files, History, approve / reject with reason / reopen, preview. The preview renders the item as it
  would look after approval.
- Admin queue and dashboard: updates listed with new submissions, labelled "Update to #123".

### 3.4 Final names

Final names are resolved at approval and shown on the review page beforehand. Updates offer one naming field,
**Extra file name**. Admins can choose main file, icon, and screenshot names on the published item edit page.

- **Custom extra file name.** A requested name such as `QuickOffice_docs.zip` takes precedence over the automatic
  name. Use the existing `addon_file_name` validation and require the extension to match the staged upload or kept
  file. The destination must be free on disk and unused by other file slots, including the item's main file. The
  current extra file name is allowed when keeping the file or replacing an unshared file in place. A replacement
  cannot explicitly reuse a shared name. The admin can clear the requested name to use the automatic split rule.
- **Rename a kept extra file.** The item's current extra file must still exist. Give it the requested name and update
  this item's `addon_file` reference. If the source is shared, hard-link it under the requested name so the other
  item's file stays available through its existing name.

For slots without a custom name:

- **Replaced file, same extension:** keeps its live name (the bytes change; links keep working).
- **Different extension** (`.sis` → `.sisx`): `<live stem>.<new ext>` (phase 2's replace-plus-rename rule).
- **A slot the item didn't have** (a first extra file, a first icon, the first screenshots): `editing.default_name()` /
  `editing.default_screenshot_prefix()`.
- **Shared name** (another item uses the icon, file or screenshot prefix, or the item's main and extra file have the
  same name): the update **never changes the other item**. The replaced file goes under a new default name for this
  item only (the phase 2 "upload under a new name" split), and changed screenshots go under a new prefix, kept live
  screenshots copied (hard-linked) across. My call: a user's update to one item shouldn't silently change another;
  if the admin wants both changed, they do it on the edit page.
- A name taken in the meantime → approval problem, as in phase 1.

### 3.5 Approval

`uploads.apply_update(submission_id, admin_id)`, next to `publish()`: in one transaction, lock the submission
(`FOR UPDATE`), check it again (`approval_problems()` adapted for updates), lock the item and every row sharing an
affected name, write the files, update the row, mark the submission approved, log, commit; then delete old files that
no item uses any more and the staged files.

- **Composable operations in `editing.py`.** `editing.file_transaction(content_id)` gives `(cursor, undo, after)`.
  Phase 2's actions and `apply_update()` both use the same steps on it (`install_file`, `prepare_file`,
  `prepare_link`, `link_file`, `remove_unused_file`, `renumber_screenshots`, `remove_unused_screenshots`), so one
  update with a new file, a new icon and new screenshots is all-or-nothing on disk and in the DB.
- Screenshots: the target list is computed from the update's rows (kept live numbers, new staged files) and applied
  with `editing.renumber_screenshots()` after the new files are written to temporary names. A kept live screenshot
  missing on disk is an approval problem ("Screenshot 2 of the live item is missing; remove it from the update"). The
  screenshot limit only blocks an update that has more than `max_screenshots` and more than the live item had, so an
  item already over the limit can be updated without cutting screenshots.
- A custom extra file name is checked again at approval under the same locking and rollback rules as other file
  changes. An extra-file rename updates `content.addon_file` and is recorded in the log's file changes.
- Metadata goes through the same `db.update_content()` as the phase 2 metadata form; `updated_at` moves on (the
  trigger), which is what phones check for updates.
- Unchanged slots are left alone even if broken (an untouched main file that's missing on disk stays missing).
- **Log:** one `admin_log` row, action `update`, with `content_id` and `submission_id`; `changes` holds the metadata
  `[old, new]` pairs and a `files` list of `{slot, old_name, new_name, sha256, size}` as in phase 2. It shows in the
  item's and the submission's History.
- **Email:** `notify.py` sends the approved / rejected message as now, worded for an update ("Your update to <title>
  was approved").
- An item hidden after the update was started can still get it applied; it stays hidden. A taken-down item must be
  restored before approval.

## 4. Routes and code

- `submit`: `GET|POST /content/<id>/update` (`login_required`, `accepts_uploads`). Editing, viewing, withdrawing and
  resubmitting an update use the existing `/submissions/...` routes.
- `admin`: the existing review routes; `approve` calls `apply_update()` when `base` is set.
- `uploads.py`: `start_update(content_id, form, files, user_id)`, `update_changes(submission, item)` (the list the
  review page and the log use), `apply_update()`, and the live-row handling in 3.1.
- `editing.py`: the composable operations (3.5).
- `db.py`: `base` and `live_name` in the submission queries, `get_open_update(user_id, content_id)`.

## 5. Smoke tests

Against temp `content_dir` / `submissions_dir`, as before:

- Anonymous → login; hidden item → 404 for a user; the limit applies.
- Starting an update makes a submission with `base` and live rows; sending it unchanged is refused.
- Version and description change → review lists only those; approve → item shows them, `updated_at` moved, one
  `update` log row, the submission approved, the item ID unchanged.
- Main file replaced, same extension → same name, new bytes; `.sis` → `.sisx` → new name, old file gone.
- Extra file added or replaced with a custom name → published under that name. Blank name → automatic naming.
- Rename a kept extra file → no upload needed and the bytes are preserved. With a shared source, the other item
  still serves its original name.
- Wrong extension or occupied custom extra file name → approval blocked. Removing the extra file clears the name.
- Screenshots: remove the 2nd of 3 and add one → files renumbered 1..3, bytes follow, no `.tmp` left.
- Shared icon: an update with a new icon leaves the other item's icon untouched.
- Live field changed after the update started → marked on the review page.
- Approval fails halfway (a name taken in the meantime) → item, files and submission unchanged.
- An update whose item was deleted can't be approved; it never becomes a new item.
- Second "Submit an update" by the same user goes to the open one.
- Withdraw and "Submit again" keep the live rows; `submit.file` serves a live row to its submitter and admins only.

## 6. Implementation order

Each step is one commit and leaves the app working.

1. Schema and migration 008; live rows in `db.py` and the staged-file helpers; `start_update()`; the update route and
   form with the optional extra file name; the item-page link; lists labelled.
2. `update_changes()` and the review page's Changes section; the preview of the result.
3. `editing.py` composable operations (phase 2 behaviour unchanged, its smoke tests still pass).
4. `apply_update()`: names, files, screenshots, metadata, log, email.
5. README, CLAUDE.md, `docs/management-plan.md` status.

Smoke tests go in with each step.

## 7. Left to the builder

Template details, exact messages, how the line diff is rendered, the shape of `base` beyond what 3.1 lists, and
whether `update_changes()` returns display-ready rows or data the template formats.
