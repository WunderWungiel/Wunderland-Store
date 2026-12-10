# Meilisearch Implementation Plan

> For agentic workers, use the applicable Superpowers implementation workflow after the user requests execution. Track progress with the checkboxes below.

**Goal** — Give the Wunderland web store ranked, typo-tolerant search with device-compatible results and the existing server-rendered experience.

**Architecture** — PostgreSQL owns the catalog and records changes in a transactional queue. A dedicated worker builds and maintains a private Meilisearch index. Flask asks Meilisearch for candidate IDs, loads the current catalog rows from PostgreSQL, and falls back to the existing title search when the index cannot serve the request.

**Tech stack** — Flask, psycopg 3, PostgreSQL 18, Docker Compose, Meilisearch Community Edition, Python standard-library HTTP client.

**Design baseline** — The agreed design is Meilisearch for the existing web results page. Autocomplete, ranked native search, and semantic search are out of scope. Use the existing JSON, XML, and admin search paths as compatibility checks.

## User-visible behavior and operating constraints

- Keep `GET /search?query=…`, its existing pagination links, search form, noindex behavior, and server-rendered HTML. Trim the query. A blank query renders the search form. Reject a trimmed query above 200 characters on the form with HTTP 400 and a clear message.
- Default to **Relevance** when the ranker is available. Preserve the existing Updated, Created, ID, Title, and Rating sorts and ASC/DESC controls. Explicit sorting applies across all matching results. Reset restores the default. Keep a deterministic ID tie-breaker.
- Search title, publisher, and plain-text description. Tune exact titles ahead of description-only matches, support last-word prefixes and ordinary misspellings, and keep fuzzy matching conservative on short app names. Route syntactically valid Symbian UIDs to the existing exact case-insensitive PostgreSQL lookup with public filters.
- Apply the selected platform in Meilisearch before pagination and in PostgreSQL before rendering. Items without platform rows match every selected platform. Hidden, deleted, taken-down, or newly incompatible items are excluded using current PostgreSQL state.
- During an outage, cold start, or rebuild, keep the page usable with the existing PostgreSQL search. Show a short notice when ranked search is configured but temporarily unavailable. When no engine is configured, keep the current title search and its Updated default.
- Put only published catalog fields in the engine, keep it off public ports and nginx routes, and use distinct search and indexing keys. Catalog writes and `/healthz` remain independent of Meilisearch availability.

## Files and responsibilities

| File | Work |
| --- | --- |
| `db/schema.sql`, `db/migrations/012_search_index.sql` | Queue, readiness state, and transactional change triggers |
| `wunderland/db.py` | Catalog projections and SQL helpers for the queue and readiness state |
| `wunderland/config.py`, `.env.example` | Search endpoint and credentials |
| `wunderland/search.py` | Meilisearch HTTP adapter, document/index settings, and web candidate lookup |
| `wunderland/search_index.py` | Worker synchronization, exclusive writer lock, retry policy, and rebuild |
| `wunderland/cli.py`, `wunderland/app.py` | Register the worker, rebuild, and status commands |
| `wunderland/blueprints/store.py`, `wunderland/templates/results.html`, `wunderland/templates/search.html` | Web routing, sorting, validation, and fallback notice |
| `compose.yaml`, `docs/operations.md` | Optional services and operator runbook |
| `tests/test_search.py`, `tests/smoke_test.py`, `tests/test_search_integration.py` | Adapter, database/route, and real-engine verification |

## Failure cases to review

| Case | Expected behavior | Verification |
| --- | --- | --- |
| A content change commits while an older index write is in flight | The newer change stays queued and then wins | Task 3 delayed-task test |
| A takedown commits while index deletion is pending | The stale hit cannot render or contribute to the displayed page in that request | Task 4 stale-hit test |
| The engine never finishes a batch, or the worker exits after enqueueing it | Work is retained and replayed from the current database state | Task 3 timeout and restart test |
| A rebuild is interrupted or the engine volume is lost | Website falls back and a rerun reconstructs the index | Tasks 3 and 5 recovery tests |
| An explicit sort crosses a page boundary with equal values | The ordered result IDs remain stable across pages | Task 4 real-engine paging test |

## Task 1 — Capture committed catalog changes

**Interfaces** — Add `db.search_index_ready() -> bool`, `db.set_search_index_ready(ready: bool) -> None`, `db.get_search_queue(limit) -> list[dict]`, `db.acknowledge_search_queue(entries) -> None`, `db.get_search_rows(content_ids) -> list[dict]`, and `db.get_search_row_batch(after_id, limit) -> list[dict]`. Queue entries carry `content_id` and `revision`. Catalog rows contain the document fields from Task 2 and the current sorted platform IDs.

- [ ] Add smoke checks for creation, update, platform insertion and removal, star change and removal, hide, restore, deletion, and rollback. Assert that changes to the same ID coalesce and that an acknowledgement for an old revision leaves a newer revision intact. Verify that a timestamp-only content edit updates the searchable sort timestamp and that changing review text with the same stars leaves the queue alone. Add the queue table to smoke-test isolation checks and cleanup.
- [ ] Run `python -m tests.smoke_test` against a throwaway database and confirm that the new checks fail for the missing queue interfaces or schema.
- [ ] Add the queue with one row per content ID, a revision from a noncycling bigint sequence, and an enqueue timestamp. Keep deleted IDs representable without a content foreign key. Upsert a new revision in the catalog transaction. Acknowledge only exact `(content_id, revision)` pairs. Use a singleton boolean readiness row initialized to false in both schema paths. Order the queue by revision and index that column.
- [ ] Add row triggers on `content`, `content_platforms`, and `ratings`. Content changes include the fields that feed the projection, visibility, and `updated_at`. Relation inserts and deletes queue their content ID and updates queue both IDs if a relation moves. A rating update queues only when stars or content ID change. Queue deletes even when the parent row has already disappeared. No category trigger is needed because the first index contains no category metadata. Use the migration header convention from migration 011.
- [ ] Add a keyset-paginated public projection in `db.py`, shared by incremental reads and full builds. Read metadata, platform IDs, and rounded rating in one statement per batch, with zero for unrated items as in `get_content()`. Protect the queue/status API with parameterized SQL.
- [ ] Run the smoke suite against fresh schema and a disposable database initialized from the previous schema then migrated with `012_search_index.sql`. Both runs must exit 0. Review trigger order and catalog-write paths before committing this task.

## Task 2 — Define the Meilisearch document and HTTP interface

**Interfaces** — Add `search.MeiliClient(url, api_key, *, timeout, index_name=INDEX_NAME)`, `search.SearchUnavailable`, `search.make_document(row) -> dict`, `search.INDEX_NAME` with value `wunderland_content`, and `search.INDEX_SETTINGS`. The client exposes `search_ids(query, *, offset, limit, platform_id, sort, order) -> tuple[list[int], int]` plus `create_index() -> int`, `delete_index() -> int`, `set_settings(settings) -> int`, `replace_documents(documents) -> int`, `delete_documents(ids) -> int`, `get_task(task_id) -> dict`, and `index_exists() -> bool`. Integers returned by write methods are task IDs.

- [ ] Add standard-library `unittest` tests using an injected or mocked HTTP transport. Assert request method, JSON body, bearer credential, timeout, exact pagination parameters, allowed filter/sort strings, malformed JSON handling, and safe errors on missing index, authorization failure, and connection failure. Assert that encoded documents contain only the fields listed below.
- [ ] Run `python -m unittest tests.test_search` and confirm that the missing adapter fails the tests.
- [ ] Read `MEILISEARCH_URL`, `MEILISEARCH_SEARCH_KEY`, and `MEILISEARCH_INDEX_KEY` from the process environment. Empty URL disables ranked search. A configured web reader requires the search key and write CLI commands require the index key. Validate a configured endpoint as an HTTP(S) base URL without user info, query or fragment. Keep secrets out of errors and status output.
- [ ] Serialize `id`, `title`, `publisher`, `description`, `platform_ids`, `all_platforms`, `title_sort`, `created_at`, `updated_at`, and `rating`. Dates are numeric UTC epoch microseconds. Use a normalized, case-insensitive title sort key and document that this is lexical ordering. Convert Markdown descriptions to plain text, removing tags while retaining their displayed text. Test null, Unicode, Markdown links, and entities. Do not copy URLs, filenames, account data, review text, or staging metadata into the index.
- [ ] Configure searchable attributes in the order title, publisher, description. Filter on platform IDs and the unrestricted-platform boolean. Use the engine's default typo lengths initially, disable numeric typos, and require all query terms with `matchingStrategy=all` so token-dropping cannot introduce a second ordering between pages. Prefix and typo matches still count as matched terms. Set `displayedAttributes` to `["id"]`. Configure sortable fields from the existing web choices, with ID as the final descending key. Put `sort` first in the ranking rules so explicit sorts apply across matches. For relevance, omit the explicit sort and use an `id:desc` custom ranking rule last. Verify rule names and ordering on the pinned engine in Task 4.
- [ ] Translate offsets to numbered engine pages for totals. The regular fetches give a page-aligned offset and limit. Use numbered pagination for the first-page probe too. Cap the first-release result window at 10,000 hits with `pagination.maxTotalHits`. Return `([], 0)` for offsets at or above the cap so the existing paginator can probe page one and redirect. Validate response IDs and totals, including duplicate or noninteger IDs. Use a 0.5-second HTTP timeout on the web path and 5 seconds on writer requests.
- [ ] Run `python -m unittest tests.test_search` and review request construction before committing this task.

## Task 3 — Synchronize the index and support rebuilding

**Interfaces** — Add `search_index.sync_once(client, *, batch_size=250) -> int`, `search_index.rebuild(client) -> None`, and `search_index.get_status(client) -> dict`. Register `flask --app wunderland.app search-index run`, `rebuild`, and `status`.

- [ ] Add tests for a delayed successful task, failed task, timeout, replay after lost acknowledgement, concurrent edit before acknowledgement, and a rebuild interrupted after readiness goes false. Test that a worker and a rebuild cannot run as index writers at the same time and that the lock releases on exit.
- [ ] Run the adapter/worker tests and smoke suite on a disposable database and confirm the worker and CLI assertions fail before implementation.
- [ ] Use a dedicated PostgreSQL connection for a stable session advisory lock. Hold it across a worker batch and across a full rebuild. Release it between batches so an operator can rebuild while the worker is deployed. Keep the lock connection in autocommit and do not hold a catalog transaction open during HTTP calls or task polling.
- [ ] Load a queue batch, fetch current public rows by ID, and submit full replacements for existing public rows and deletes for the other IDs. Confirm every submitted task reaches `succeeded` before acknowledging any entries in that batch. On a partial batch failure, replay the whole batch from fresh PostgreSQL state. Serialize writes to one engine index and poll accepted tasks to completion, with a 60-second polling deadline per incremental task. A timeout ends the attempt without acknowledging entries. A retry enqueues fresh replacements or deletes so earlier accepted tasks cannot overtake the later correction.
- [ ] Start with a two-second idle poll and exponential retry delays from two to 60 seconds. A failed batch leaves the queue intact. Log operation, task ID, error code, and retry delay without keys or document bodies. Report readiness, engine/index presence, queue count, and oldest queued age in `status`. Exit nonzero from a failed `rebuild` or unreachable `status`.
- [ ] Implement a rebuild under the same advisory lock. Commit readiness=false before changing the index. Delete any old index and wait, create the index with primary key `id`, apply settings and wait, and write public rows in ascending ID batches of 250. Bound each full-build task wait to ten minutes. Preserve queued revisions during the scan and replay a bounded catch-up pass before restoring readiness. If the pass reaches its time budget, leave remaining revisions for the worker and report backlog. Use a two-minute overall catch-up target checked between batches. Any task failure leaves readiness false. If the running worker detects that an index marked ready is missing, mark it unready and require a rebuild before submitting further writes.
- [ ] Confirm fake-engine tests and database smoke checks pass. Confirm the command is discoverable with `flask --app wunderland.app search-index --help` in a configured environment. Commit this task.

## Task 4 — Wire ranked results into the website

**Interfaces** — Add `search.fetch_web_results(query, *, platform_id, offset, limit, sort, order) -> tuple[list[dict], int]`. It returns PostgreSQL rows in engine hit order and the engine's bounded count, or raises `SearchUnavailable`. The store route owns fallback and form rendering.

- [ ] Add Flask smoke checks for blank and over-limit input, default relevance, sort/reset links, exact UID lookup, empty results, out-of-range redirects, a platform-neutral result, stale hidden/deleted/wrong-platform IDs, and the outage notice. Test that the exact UID path uses the same public and platform checks even with the engine down. Test that existing web title matching still works without config and that JSON `q`, legacy XML, and admin search continue using title matching. Add real-engine assertions for relevance, typos, prefixes, and explicit sorting across at least two pages with rating and ID ties.
- [ ] Run the smoke and real-engine tests against disposable services and confirm the route and ranking cases fail before integration.
- [ ] Fetch ordered IDs and hydrate them in one `db.get_content(content_ids=..., platforms=...)` call with its public defaults. Reassemble rows according to engine order. Any missing or disallowed hit makes that page unreliable and raises `SearchUnavailable`; the route retries the whole pagination operation using PostgreSQL, including any page-count probe. Never render partially filtered engine pages with the original total. Changes on other pages can still briefly affect counts until the index catches up.
- [ ] Reuse `helpers.paginate()` for link generation and redirects. A legitimate engine zero-hit response is a ranked result. A missing index, invalid response, timeout, stale hit, or unready state triggers the fallback. Preserve explicit sorts in fallback and use Updated when relevance was requested. Keep the sort inputs allowlisted and preserve the existing `order=-1/1` convention.
- [ ] Render the new Relevance choice only for configured search, with a short fallback notice when applicable. Keep the result cards and URLs sourced from PostgreSQL. Render the trimmed query as escaped text and preserve selected values without adding JavaScript or engine highlights.
- [ ] Run `python -m tests.smoke_test`, `python -m unittest tests.test_search`, and the live-engine test command from Task 5. Verify the pinned version's ordering for title-versus-description matches, tie-breaking, numeric handling, and page totals. Include an exact-title fixture with a description-only competitor and an exact title with extra punctuation. Commit this task.

## Task 5 — Deploy, tune, and document recovery

- [ ] Add a Compose `search` profile with a version-pinned Community Edition service and a single `search-indexer` using the existing app image and CLI. Use `getmeili/meilisearch:v1.60.0` as the initial implementation target and verify its available image and behavior before release. Put engine data in a named volume and give the engine no published ports. Mount only read-only app configuration in the worker. Use a production master key only on the engine, an index-scoped search-only key on Flask, and a separately scoped key for index creation/deletion, settings, document writes, and task/status reads on the worker. Document key provisioning and keep local values in ignored configuration. Gate keys when the profile is used without making the default Compose startup require search configuration.
- [ ] Finish the live-engine suite as an explicit opt-in invocation, `python -m unittest tests.test_search_integration`, using operator-supplied test credentials and a disposable engine and database. Require explicit test opt-in before writes and use a unique test index. Exercise real async task failures, the full rebuild, engine loss and recovery, and a visibility change after an engine response but before hydration.
- [ ] Build a table of at least 20 real catalog queries covering exact titles, short names, punctuation, accented text, typos, prefixes, publishers, descriptions, UIDs, and incompatible items. Record intended item IDs and the results for both the current title search and Meilisearch. Release targets are first place for unique exact-title queries, all designated typo and prefix targets in the first five, zero incompatible or hidden rendered items, and warm p95 under 300 ms for the web search on the deployment host or a representative staging host. Record timing and catalog size. Treat a miss as a tuning task, with intentional exceptions documented before release.
- [ ] Write the deployment sequence in `docs/operations.md`. Apply migration 012 on existing databases before deploying schema-dependent code. Start the engine with the app reader disabled, provision keys, run rebuild, and inspect status and query results. Enable ranked web search by setting its URL and key and recreating the app. Document how to disable ranking by clearing the app endpoint and recreating the app, how to stop the worker, and how to rebuild the disposable index after volume loss. The PostgreSQL catalog and its volumes stay in place during rollback.
- [ ] Run `docker compose config --quiet` and `docker compose --profile search config --quiet` with the respective test environments. Run the unit, smoke, and live-engine suites. On a disposable stack, start the default deployment without search, enable the profile, rebuild, then stop Meilisearch and verify `/search` falls back while `/healthz` stays healthy. Restart and verify ranking returns. Review the migration, logs, and rollout steps before committing this task.

## References

- [Meilisearch release notes](https://github.com/meilisearch/meilisearch/releases/tag/v1.60.0)
- [Meilisearch Docker setup](https://www.meilisearch.com/docs/resources/self_hosting/getting_started/docker)
- [Asynchronous indexing tasks](https://www.meilisearch.com/docs/capabilities/indexing/tasks_and_batches/async_operations)
- [Ranking and explicit sorting](https://www.meilisearch.com/blog/the-art-of-sorting)
- [Numbered pagination and the hit limit](https://www.meilisearch.com/blog/whats-new-in-v0-30)
- [Matching strategies](https://www.meilisearch.com/blog/matching-strategy)
- [Typo tolerance and length thresholds](https://www.meilisearch.com/blog/typo-tolerance)
