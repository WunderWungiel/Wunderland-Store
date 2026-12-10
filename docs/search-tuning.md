# Search tuning record

The release check for ranked search ([operations](operations.md#ranked-search)): real catalog queries, the items each should find, and what the PostgreSQL title search and the Meilisearch ranking returned for them through `/search`.

## Setup

- **Catalog:** a copy of the store's catalog taken on 2026-12-10, with 705 items, 700 of them visible, on five platforms (`s40`, `ngage2`, `s60v3`, `s60v5`, `symbian3`). 33 visible items have no platform rows. Migrations 001 to 012 were applied in order, then the index was rebuilt from it.
- **Engine:** `getmeili/meilisearch:v1.60.0` with the settings in `wunderland/search.py` (`INDEX_SETTINGS`, matching strategy `all`), unchanged by this tuning.
- **Pages:** 10 results a page (`per_page`). Ranked columns use the default Relevance order, and title search columns use its Updated order, newest first. Rows with a platform set it in the session as a phone would.

## Targets

- A unique exact title is the first result.
- Every designated typo and prefix target is in the first five.
- No hidden item, and no item incompatible with the selected platform, renders. Every rendered row in the run below was checked against the database for this, not only the designated ones.
- Warm p95 of the whole web search request is under 300 ms.

## Results

"#n" is the designated item's place, and "(miss)" marks a missed target. UIDs go to the exact PostgreSQL lookup whether or not the engine is on, so both columns match for them.

| # | Query | Platform | Kind | Target | Title search (top 3) | Ranked (top 3) | Title search | Ranked |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | `Angry Birds` | any | exact title | 448 (first) | Angry Birds Free with Magic (480); Angry Birds Seasons (475); Angry Birds (448) | Angry Birds (448); Angry Birds Free with Magic (480); Angry Birds Seasons (475) | #3 (miss) | #1 |
| 2 | `Opera Mini` | any | exact title | 222 (first) | Opera Mini (222); Opera Mini Advanced (158) | Opera Mini (222); Opera Mini Advanced (158) | #1 | #1 |
| 3 | `Tetris` | any | exact title | 561 (first) | Tetris (561) | Tetris (561); Brick Game Plus (434) | #1 | #1 |
| 4 | `Fruit Ninja` | any | exact title | 546 (first) | Fruit Ninja (546) | Fruit Ninja (546) | #1 | #1 |
| 5 | `Asphalt 4: Elite Racing HD` | any | exact title, punctuation | 421 (first) | Asphalt 4: Elite Racing HD (421) | Asphalt 4: Elite Racing HD (421) | #1 | #1 |
| 6 | `assassins creed` | any | punctuation | 505 (first) | none | Assassin's Creed (505) | missing (miss) | #1 |
| 7 | `tic tac toe` | any | punctuation | 429 (first) | none | Tic-Tac-Toe (429); Tic-Tac-Toe+ (Self-learning) (443); Astraware Boardgames (488) | missing (miss) | #1 |
| 8 | `x-plore` | any | punctuation | 164 (first) | X-Plore (164) | X-Plore (164); RunPy (55) | #1 | #1 |
| 9 | `2go` | any | short name | 146 (first) | 2go (146) | 2go (146) | #1 | #1 |
| 10 | `2gis` | any | short name | 211 (first) | 2GIS (211) | 2GIS (211) | #1 | #1 |
| 11 | `kana` | any | short name | 362 (first) | Kana (362) | Kana (362) | #1 | #1 |
| 12 | `2048` | any | number | 471 (first) | 2048 (471) | 2048 (471) | #1 | #1 |
| 13 | `angri birds` | any | typo | 448 (top 5) | none | Angry Birds Free with Magic (480); Angry Birds Seasons (475); Angry Birds (448) | missing (miss) | #3 |
| 14 | `tetirs` | any | typo | 561 (top 5) | none | Tetris (561); Brick Game Plus (434) | missing (miss) | #1 |
| 15 | `fruit ninjia` | any | typo | 546 (top 5) | none | Fruit Ninja (546) | missing (miss) | #1 |
| 16 | `asphlat 5` | any | typo | 502 (top 5) | none | Asphalt 5 HD (502); Asphalt 6 Adrenaline HD (504); Asphalt 6 Adrenaline HD NFC (447) | missing (miss) | #1 |
| 17 | `angry bir` | any | prefix | 448 (top 5) | Angry Birds Free with Magic (480); Angry Birds Seasons (475); Angry Birds (448) | Angry Birds Free with Magic (480); Angry Birds Seasons (475); Angry Birds (448) | #3 | #3 |
| 18 | `need for spe` | any | prefix | 543, 574, 576 (top 5) | Need for Speed Undercover (576); Need for Speed Most Wanted (574); Need for Speed Shift HD (543) | Need for Speed Undercover (576); Need for Speed Most Wanted (574); Need for Speed Shift HD (543) | #1 | #1 |
| 19 | `python scr` | any | prefix | 268 (top 5) | Python Script Shell 1.4.5 (268) | Python Script Shell 1.4.5 (268); BestDeCompiler (11); RunPy (55) | #1 | #1 |
| 20 | `rovio` | any | publisher | 448, 442, 475, 480 (top 5) | none | Angry Birds Free with Magic (480); Angry Birds Seasons (475); Angry Birds (448) | missing (miss) | #1 |
| 21 | `smartphoneware torch` | any | publisher + title | 86 (first) | none | Fun Torch (86); Fun Flash (80) | missing (miss) | #1 |
| 22 | `altair` | any | accented description | 505 (top 5) | none | Assassin's Creed (505) | missing (miss) | #1 |
| 23 | `aktas` | any | accented publisher | 354 (top 5) | none | EkranMaV2 (354) | missing (miss) | #1 |
| 24 | `flashlight` | any | description | - (-) | none | Night Flash (695); N-Torch Pro (275); BelleTorch (691) | 0 shown | 5 shown |
| 25 | `0x2005E857` | any | UID | 478 (first) | Cut the Rope (478) | Cut the Rope (478) | #1 | #1 |
| 26 | `0x2005e857` | any | UID, lower case | 478 (first) | Cut the Rope (478) | Cut the Rope (478) | #1 | #1 |
| 27 | `0x200600E6` | any | UID of a hidden item | 673 (no results) | none | none | pass | pass |
| 28 | `Turbo Flashlight` | any | hidden title | 673 (absent) | none | none | pass | pass |
| 29 | `snakes` | symbian3 | incompatible | 562 (absent) | none | AndroTaskman (701); TouchFX (674); QEffects (73) | pass | pass |
| 30 | `angry birds` | s60v3 | incompatible | 448, 442, 475, 480 (absent) | none | none | pass | pass |

Ranked search meets every target. The title search misses 11: it ranks the exact title "Angry Birds" third behind newer items, and it finds nothing for the typos, the punctuation variants, the publishers and the accented words.

Notes:

- A query made only of misspelled words matches every title with the same typo equally well, so the newest item wins the tie: for `angri birds` the exact title is third. That is within the typo target. The exact spelling puts it first.
- `snakes` on `symbian3` returns other items whose descriptions mention snakes and none of the `s60v3`-only "Snakes". `angry birds` on `s60v3` returns nothing, because every Angry Birds item is `symbian3`-only.
- Ranked search splits joined words such as "MyTorch", so `torch` finds 53 items and `camera` 38. That includes every item the title search finds.

No exceptions were needed.

## Timing

Each query in the table was run once to warm up, then 20 more times in turn, without UIDs: 540 requests each way. The host was a development workstation (AMD Ryzen 9 9950X3D, 32 threads) running the Compose stack with `WEB_CONCURRENCY=2`.

| Path | Median | p95 | Max |
| --- | --- | --- | --- |
| HTTP through the nginx proxy | 2.8 ms | 3.6 ms | 5.4 ms |
| In-process Flask test client | 2.0 ms | 2.7 ms | 4.4 ms |

That workstation is much faster than a typical store host. Repeat the measurement on the deployment host before relying on the margin. `processingTimeMs` in the engine's own answers was 0 to 1 ms.
