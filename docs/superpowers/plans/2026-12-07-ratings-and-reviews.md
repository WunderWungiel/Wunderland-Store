# Ratings and Reviews Implementation Plan

> Implement each task against the existing smoke suite and verify it before moving to the next task. The checkboxes track implementation work.

**Goal** — Give users a My ratings page and let them publish, edit, and remove written reviews through the web store and the v1 JSON API.

**Architecture** — Extend the existing rating row, which already enforces one rating per user and item. Share text validation, persistence, and visibility rules between the Flask web routes and the JSON API. Reuse the store’s reporting mailbox and admin log for review moderation.

**Stack** — Flask, Jinja, PostgreSQL, psycopg, and `tests/smoke_test.py`.

**Scope** — This plan records the design from the feature discussion. Wunderland-LE handles update tracking. Saved items are deferred.

## Product rules and defaults

- A rating requires 1–5 stars. Review text is optional, plain text, and limited to 2,000 Unicode code points after trimming. Normalize CRLF and CR to LF, preserve internal line breaks, and reject embedded NUL or unpaired surrogates. Empty or whitespace-only text clears the written review.
- Existing ratings remain star-only and appear in My ratings. Every rating counts toward aggregates. A reviewer’s username, stars, review text, and text edit date become public when they publish text. Show that disclosure at the web editor and document it for client authors.
- Publish text immediately. Reuse the reporting mailbox. Admins can hide or restore text while keeping the rating. Subsequent edits to a hidden rating remain hidden until an admin restores it, even if the author first clears the text. Deleting the rating removes the entire row, including its text and moderation state. A later rating is a new entry.
- Use ordinary HTML forms and paginated pages so the web feature works on older browsers. Keep the existing web rating URL, API version, legacy redirects, and native client update check.

## API contract

All paths below are under `/api/v1`. Reuse the existing envelopes, error codes, bearer-token rules, caching, and pagination parameters.

| Method and path | Behavior |
| --- | --- |
| `GET /content/{id}/reviews` | Public paginated list, newest text edit first and rating ID descending for ties. Each row has `id`, `username`, `rating`, `text`, `updated_at` as a UTC ISO timestamp, and `report_url` as a mailto URL. Includes only visible items and published text. |
| `GET /content/{id}/rating` | Preserve the aggregate, distribution, and numeric or null `mine`. Add `my_review`, which is null for anonymous requests and callers without text. Otherwise it contains `text`, `updated_at`, and boolean `hidden` for the caller’s own text. |
| `PUT /content/{id}/rating` | Bearer token. Require the existing integer `rating` field. Omitted `review_text` preserves text. Explicit null or blank text clears it. A nonblank string creates or replaces it. Invalid text returns `400 invalid_parameter` with `details.parameter = "review_text"`. Return the same object as GET. |
| `DELETE /content/{id}/rating` | Bearer token. Remove the caller’s stars and text together. Keep the existing idempotent response, with both `mine` and `my_review` null. |
| `GET /me/ratings` | Bearer token. Keep pagination, ordering, visibility filters, and existing fields. Add a `review` field with the same object or null as `my_review`. |

Expose the reviews collection through `links.reviews` on item detail. Keep reporting available to API clients through `report_url`. Admin moderation uses the existing web admin area.

## Regressions to cover

- An existing client changes stars without sending text while a written review exists.
- A legacy rating shows up in My ratings without revealing its author publicly.
- A different signed-in user and an anonymous visitor cannot see moderated text.
- An admin opens a review, the author edits it, and the admin submits the older form.
- Markup, Unicode, blank text, and invalid input behave consistently through both interfaces.

## Task 1 — Extend ratings storage

**Files** — `db/schema.sql`, new `db/migrations/010_written_reviews.sql`, `wunderland/db.py`, new `wunderland/reviews.py`, and `tests/smoke_test.py`.

- [x] Add smoke assertions against an existing star-only fixture for default review fields and preserved stars and timestamps. Exercise text creation, a stars-only update, a text update, a repeated identical text submission, clearing, and deletion. Check that the public collection excludes star-only ratings and that a page past the end still reports the correct total through the existing pagination helpers. Run the smoke suite and confirm these cases fail against the current code.
- [x] Add nullable `ratings.review_text text` and `ratings.review_updated_at timestamptz`, plus `review_hidden boolean NOT NULL DEFAULT false`. Add a constraint pairing text and text date, with text length 1–2,000 when present. Add a partial index on `(content_id, review_updated_at DESC, id DESC)` for public text. Match the schema and migration. Existing rows need no text or date backfill.
- [x] Add `reviews.normalize_text(value: str | None) -> str | None`, raising `ValueError` on invalid text. Extend `db.rate(rating, content_id, user_id, *, review_text=KEEP_REVIEW)` with a sentinel distinct from null. Use an atomic upsert that leaves the text, text date, and moderation flag alone for a stars-only write. Set the text date only when normalized text changes. A normalized repeat preserves the text date and does not reorder public reviews. Clearing sets the text and its date to null and preserves the moderation flag. Keep the existing meaning of the rating’s `updated_at`.
- [x] Add `db.get_rating_entry(content_id, user_id)` for the owner, returning `rating`, `review_text`, `review_updated_at`, and `review_hidden`, or null when no row exists. Extend `db.get_user_ratings(user_id, offset, limit)` with the same review fields alongside the existing fields. Add `db.get_public_reviews(content_id, offset, limit)` returning `(rows, total)` with public fields from the API contract, except the generated report URL. Filter visible content in the query and select only the public username from the user table.
- [x] Run the smoke suite on a fresh disposable database and on a disposable database upgraded from migration 009. On the upgrade path, seed a star-only rating before applying 010 and verify the row and its aggregate survive. Keep the preserved-row check separate from the smoke runner, which requires an empty database.

## Task 2 — Ship the web review flow and My ratings

**Files** — `wunderland/blueprints/store.py`, `wunderland/blueprints/auth.py`, `wunderland/templates/rate.html`, `wunderland/templates/item.html`, `wunderland/templates/auth/profile.html`, new `wunderland/templates/auth/ratings.html` and `wunderland/templates/reviews.html`, `wunderland/helpers.py`, `wunderland/static/css/style.css`, and `tests/smoke_test.py`.

- [x] Add smoke cases for anonymous redirects, a legacy star-only rating in My ratings, editing prefilled stars and text, a missing CSRF token on save or delete, and a successful deletion from the current account. Verify a second account cannot edit or delete the first account’s review and that hidden items cannot be reviewed or listed.
- [x] Extend `GET/POST /content/<id>/rate` to prefill the caller’s rating and text. Save through the shared validator and upsert. A form without a text field preserves existing text. An invalid form redisplays input and an error with HTTP 400. Add `POST /content/<id>/unrate` for CSRF-protected removal with confirmation on the editor. Scope both writes to the authenticated user and a visible item.
- [x] Add `GET /profile/ratings` as `auth.ratings`, linked from Profile. Reuse `db.get_user_ratings` and `helpers.paginate`. Show the title, stars, text if present, a hidden status for moderated text, and a link to the editor. Mark the page noindex and include an empty state.
- [x] Show the latest three written reviews on visible item pages, with a link to `GET /content/<id>/reviews` for the paginated list. Keep the review section out of admin upload previews and hidden item pages. Use the existing `nl2br` filter to escape text and preserve line breaks, with CSS to wrap long words. Reuse `helpers.add_page_urls` for existing item links. Add `helpers.review_report_mailto(item, review_id)` using the existing legal mailbox and URL encoding, with the item and review IDs in the message.
- [x] Verify on the smoke suite that literal HTML is escaped, line breaks survive, star-only entries have no public author, and page links lead to the right review list. Check the editor, My ratings, and reviews list at a narrow viewport with JavaScript disabled.

## Task 3 — Extend and document v1

**Files** — `wunderland/blueprints/api.py`, `wunderland/api_format.py`, `docs/api.md`, and `tests/smoke_test.py`.

- [x] Add API smoke cases for every operation in the contract. Include omitted versus null `review_text`, stars-only and written submissions, UTF-8 round trips, empty input, 2,000 and 2,001 characters, non-string types, invalid Unicode, visibility, authorization, privacy, and pagination. Exercise `X-HTTP-Method-Override`, a web-written review edited by an old API client, and an API-written review edited on the web.
- [x] Add `api.content_reviews(content_id)` using `get_visible_item`, `db.get_public_reviews`, `fetch_page`, and `page_envelope`. Add `api_format.public_review(row, item)` and `api_format.own_review(row)`. Update the rating detail and personal history serializers without changing the types or meanings of existing keys. Use the existing item link serialization and preserve the current response caching rules for bearer tokens.
- [x] Update `docs/api.md` with request and response examples for star-only updates, posting text, clearing text, and listing reviews. Document which fields are public and what the hidden flag means. Run the full smoke suite, including existing JSON and legacy client assertions.

## Task 4 — Moderate reviews and prepare deployment

**Files** — `wunderland/blueprints/admin.py`, `wunderland/db.py`, `wunderland/templates/admin/content.html`, new `wunderland/templates/admin/reviews.html`, `wunderland/templates/legal/privacy.html`, `wunderland/templates/legal/terms.html`, `wunderland/templates/legal/_page.html`, `README.md`, and `tests/smoke_test.py`.

- [x] Add smoke cases for admin-only access, CSRF, hide and restore, and submitting an outdated moderation form. Assert that public HTML and JSON omit hidden text, the owner can still read it privately, editing or clearing and re-adding text leaves the hold in place, and the aggregate stays the same. Verify that audit entries contain the review ID and action without copying the text, and the IDs in a report identify the same review in the admin view.
- [x] Add `GET /admin/content/<id>/reviews` from the published item editor, with pagination and optional lookup by review ID from reports. Add `POST /admin/content/<id>/reviews/<review_id>/moderate` with `hide` and `restore` actions. Require admin and CSRF. Pass the viewed text edit timestamp to the form. In the DB write, match the item and review IDs, require current text, and match the submitted text edit timestamp under the write lock. Return 409 on a stale form and 404 for an unknown or mismatched review. Write the admin log entry in the same transaction. An already-applied action on the same text succeeds without a duplicate log entry. Update the moderation flag without changing the text edit date.
- [x] Update the store’s privacy and terms copy to describe public usernames and written reviews, visibility of star-only ratings, and reporting and moderation. Update the policy date at release. Document the feature and migrations 010 and 011 in the README. Migration 011 keeps review moderation from changing the rating’s timestamp.
- [x] Run `POSTGRES_DB=wunderland_test python -m tests.smoke_test` against an empty disposable database with the current schema. Repeat against an empty disposable database upgraded from 009 through 011. Confirm the full check count passes and verify the web and API flows together. Apply migrations 010 and 011 in order before restarting the application so existing workers can continue handling star-only writes during the rollout.
