# List Row Inset Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make the 5px left inset of store list rows come from the stylesheet instead of a template's memory, and fail the smoke suite when a row loses its thumbnail cell.

**Architecture:** One CSS rule pads any text cell that is its row's first cell, so a row that forgets the empty `noIcon` cell still renders inset; the empty-state titles drop their left margin so they don't double up. A structural check in the smoke suite parses every populated list page and asserts each data row starts with a `td.thumbnail` cell — pins the markup convention the CSS makes non-load-bearing, so drift is loud instead of silent.

**Tech Stack:** Flask, Jinja, CSS, `tests/smoke_test.py`.

**Spec:** `docs/superpowers/specs/2026-12-07-list-row-inset-design.md`

## Global Constraints

- Run every command from the repo root; `wunderland` is a package with relative imports.
- The smoke suite runs against a throwaway database created from `db/schema.sql`, pointed at by the `POSTGRES_*` environment variables; it refuses non-empty tables. There is no other test runner.
- `wunderland/static/css/global-min.css` stays untouched; additions go in `style.css`'s Lists section with an explanatory comment, house style.
- autopep8 formatting, max line length 120.
- Commit subjects are short imperative sentences in the house style ("Inset the admin news list's rows like the store's news list").
- Line numbers below are as of current HEAD and shift as tasks land; match on the quoted code, not the number.

## Review Focus

Most likely ways this bites a person, and where each is pinned:

1. **A future hand-written data row without a thumbnail cell** (the 01fe17a / 98900e6 class) must still render inset. Pinned in Task 1: the suite asserts the fallback selector stays in the served stylesheet.
2. **The same row appearing on one of the nine existing list pages** must fail the suite naming the page. Pinned in Task 2: the mutant run.
3. **Empty-state rows doubling to 10px** if the margin reconciliation is skipped — "Nothing here" must stay 5px in. Pinned in Task 1: the suite asserts the reconciled margin stays in the served stylesheet.
4. **A check page left with zero data rows** (a fixture change, a broken query) must fail as "no data rows", not pass vacuously. Pinned in Task 2: the guard in `data_row_problems`' caller.
5. **The item page's recommended list** — the one list the suite never populates; its rows are covered only by the CSS fallback, not the structural check. No automated pin exists; a reviewer should eyeball an item with recommendations once.

---

### Task 1: The stylesheet fallback

**Files:**
- Modify: `wunderland/static/css/style.css:134-164` (empty-state margins, and the Lists section after the `noIcon` rule)
- Test: `tests/smoke_test.py:3344` (the existing `GET /static/css/style.css` check)

**Interfaces:**
- Consumes: nothing new.
- Produces: the served stylesheet gains `.contentList tr.contentItem > .contentType:first-child { padding-left: 5px; }` and `.contentList .contentType .emptyTitle` margin-left 0. The suite pins both strings.

- [ ] **Step 1: Write the failing test — pin both changes in the served stylesheet**

Change the existing check at `tests/smoke_test.py:3344` from:

```python
        run.check(client, 'GET', '/static/css/style.css', 200)
```

to:

```python
        run.check(client, 'GET', '/static/css/style.css', 200, contains=[
            '.contentList tr.contentItem > .contentType:first-child', 'margin: 5px 5px 5px 0'])
```

- [ ] **Step 2: Run the suite and verify it fails**

Run: `python -m tests.smoke_test`
Expected: exactly one failing check — `FAIL GET /static/css/style.css: body lacks '.contentList tr.contentItem > .contentType:first-child'; body lacks 'margin: 5px 5px 5px 0'` — and no other failures.

- [ ] **Step 3: Implement the CSS**

In `wunderland/static/css/style.css`, replace the two empty-title rules (lines 134-142) with:

```css
/* "Nothing here" and the like, in place of an empty list's rows. The text cell below
   supplies the left inset now, so the title keeps only its other margins. */
.contentList .contentType .emptyTitle {
    margin: 5px 5px 5px 0;
}

/* "No results found" under the search box: the text cell below supplies the left inset */
.contentList .contentType .emptyTitle.afterSearch {
    margin: 0 0 2px;
}
```

Then, right after the `.contentItem .thumbnail.noIcon` rule in the same Lists section (lines 161-164), add:

```css
/* A row whose text cell comes first still gets the icon cell's 5px left padding itself,
   so forgetting the empty thumbnail cell can't put its text against the edge */
.contentList tr.contentItem > .contentType:first-child {
    padding-left: 5px;
}
```

No template changes in this task: the existing empty `noIcon` cells stay, per the design.

- [ ] **Step 4: Run the suite and verify it passes**

Run: `python -m tests.smoke_test`
Expected: all checks pass, including the pinned stylesheet.

- [ ] **Step 5: Commit**

```bash
git add wunderland/static/css/style.css tests/smoke_test.py
git commit -m "Inset list rows that lost their thumbnail cell"
```

### Task 2: The structural smoke check

**Files:**
- Modify: `tests/smoke_test.py` — add two functions after `_run_news_admin_checks` (ends at line 3254, before `csrf_token`), and one call in `run_checks` after `run_news_checks(run, ids)` (line 3596)

**Interfaces:**
- Consumes: `Runner.verify(label, callable)` (callable returns `True` or a problem string), `login(run, client, email, password)`, `db.rate(rating, content_id, user_id)` (stars-only upsert), the `USER_EMAIL`/`USER_PASSWORD`/`ADMIN_EMAIL`/`ADMIN_PASSWORD` constants, `re`, `app.test_client()`.
- Produces: `data_row_problems(body: bytes) -> tuple[int, list[str]]` and `run_list_row_checks(run, ids) -> None`, called as the suite's last data check.

- [ ] **Step 1: Write the check**

Add after `_run_news_admin_checks`:

```python
def data_row_problems(body):
    """(data_rows, problems): every contentList data row must start with a thumbnail cell.

    Empty-state rows (emptyTitle) are skipped: the stylesheet insets their text cell itself.
    """
    rows, problems = 0, []
    for row in re.finditer(rb'<tr class="[^"]*contentItem[^"]*">(.*?)</tr>', body, re.DOTALL):
        cells = row.group(1)
        if b'emptyTitle' in cells:
            continue
        rows += 1
        if not cells.lstrip().startswith(b'<td class="thumbnail'):
            problems.append(cells.lstrip()[:80].decode('utf-8', 'replace'))
    return rows, problems


def run_list_row_checks(run, ids):
    """Every list page's data rows keep their thumbnail cell, the row's left inset."""
    # My ratings needs a row: an upsert, so it also works if a rating already exists.
    db.rate(4, ids['content_id'], ids['user_id'])
    with app.test_client() as anonymous:
        user, admin = app.test_client(), app.test_client()
        login(run, user, USER_EMAIL, USER_PASSWORD)
        login(run, admin, ADMIN_EMAIL, ADMIN_PASSWORD)
        pages = [('/home', anonymous), ('/news', anonymous), ('/content/apps', anonymous),
                 ('/search?query=Smoke', anonymous), ('/submissions', user), ('/profile/ratings', user),
                 ('/admin/submissions?status=all', admin), ('/admin/content', admin), ('/admin/news', admin)]
        for path, client in pages:

            def rows_start_with_thumbnail(path=path, client=client):
                response = client.get(path)
                if response.status_code != 200:
                    return f'status {response.status_code}'
                rows, problems = data_row_problems(response.get_data())
                if not rows:
                    return 'no data rows to check'
                return True if not problems else '; '.join(problems)

            run.verify(f'every data row on {path} starts with a thumbnail cell', rows_start_with_thumbnail)
```

And in `run_checks`, after the `run_news_checks(run, ids)` line, add:

```python
    run_list_row_checks(run, ids)
```

All nine pages hold data at that point in the suite: the seeded content row and news post, the submitter's approved upload, the upserted rating, the leftover rejected submissions, and every published item. `/admin/submissions` requests `?status=all` because the default filter is pending only, which may be empty by then.

- [ ] **Step 2: Run the suite and verify the new checks pass on the current markup**

Run: `python -m tests.smoke_test`
Expected: all checks pass, including nine new `every data row on … starts with a thumbnail cell` verifies.

- [ ] **Step 3: Prove the tripwire with a mutant**

Delete the line `<td class="thumbnail noIcon"></td>` from `wunderland/templates/auth/ratings.html` (the exact bug 98900e6 fixed), run `python -m tests.smoke_test`, and confirm:

`FAIL every data row on /profile/ratings starts with a thumbnail cell: <td class="contentType">…` (the message shows the row's first 80 bytes, starting with the text cell's opening tag)

The page still renders correctly — Task 1's fallback insets it — and that is the point: the check pins the markup convention so drift is caught even when the rendering no longer shows it. Restore the file with `git checkout -- wunderland/templates/auth/ratings.html`. Do not commit the mutant.

- [ ] **Step 4: Run the suite once more, clean**

Run: `python -m tests.smoke_test`
Expected: all checks pass.

- [ ] **Step 5: Commit**

```bash
git add tests/smoke_test.py
git commit -m "Fail the smoke suite when a list row loses its thumbnail cell"
```
