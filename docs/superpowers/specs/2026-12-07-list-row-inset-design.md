# List Row Inset Design

**Date** — 2026-12-07
**Status** — for approval

## Why

Store list rows get their 5px left inset from the icon cell: `.contentItem .thumbnail { width: 46px; padding: 5px }` in the untouched Ovi stylesheet. A row without an icon must still carry an empty `<td class="thumbnail noIcon"></td>` — a contentless, zero-width cell that exists only for its padding. Nothing marks that cell as load-bearing, so every new list template drops it: 01fe17a (admin news list, Dec 6), 98900e6 (My ratings, Dec 7), and 93aec50 for the same invariant outside lists. Each fix patched one template and left the convention undocumented and untested.

The smoke suite already renders every populated list page and still misses this, because its assertions are `contains` strings, never row structure.

## Goals

- A `contentList` row is inset 5px whether or not its template remembers the empty cell.
- The next missing-cell regression fails the smoke suite instead of waiting for a browser.

## Non-goals

- No shared row macro across the ten list templates (declined: the largest diff, and it protects only as long as it is used).
- No pixel change to rows that render correctly today, including empty-state rows.
- `global-min.css` stays untouched.

## Approaches

| Approach | Trade-off | Verdict |
| --- | --- | --- |
| **A. CSS fallback** — pad a text cell that is its row's first cell | One rule; the layout stops depending on a marker cell; only currently broken rows change | Chosen |
| **B. Shared Jinja row macro** for all ten templates | Unifies the markup, but the biggest diff and future hand-written rows can still drift | Declined |
| **C. Structural smoke assertion** on the list pages | Catches drift at test time; fixes nothing by itself | Chosen, with A |

## Design

1. `style.css`, in the Lists section next to `.contentItem .thumbnail.noIcon`:

   ```css
   /* A row whose text cell comes first still gets the box's 5px inset */
   .contentList tr.contentItem > .contentType:first-child {
       padding-left: 5px;
   }
   ```

   Rows that begin with a thumbnail cell are untouched. Empty-state rows, and any future row that forgets the cell, get the inset from the stylesheet instead of a template's memory.

2. Empty-state titles already carry a 5px left margin (`.contentList .contentType .emptyTitle`), which would double up: drop their left margin to 0, same for `.afterSearch`, and reword the two comments to say the text cell supplies the inset.

3. The empty `noIcon` cells stay in the templates: harmless under the fallback, and they keep the convention visible to template readers.

4. `tests/smoke_test.py`: one `run.verify`-style check fetching each populated list page — `/home`, `/news`, `/content/apps`, `/search?query=Smoke`, `/submissions` and `/profile/ratings` as the user, `/admin/submissions`, `/admin/content`, `/admin/news` as the admin — asserting that every `<tr class="contentItem…">` without an `emptyTitle` begins with a `<td class="thumbnail` cell. It runs late in the suite, where content, news, submissions, and ratings all exist and both clients are logged in. Prove the tripwire once by temporarily deleting a `noIcon` cell and watching the check fail, before landing it.

## Left to the builder

Exact placement inside the suite's flow (it needs the seeded rows and the logged-in user and admin clients). The check's parsing follows the file's existing regex-heavy idiom.
