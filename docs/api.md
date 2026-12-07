# Wunderland Store JSON API (v1)

A JSON API for native Symbian store clients (Qt 4.x, Symbian C++). It covers browsing, search, item details,
ratings and written reviews, downloads, news, update checks and old Ovi Store links, and, with an account, logging
in and rating and reviewing items.

The examples below are real responses from a test server with example data. Long ones are shortened where marked.

Contents:

1. [Basics](#1-basics)
2. [Responses](#2-responses)
3. [Errors](#3-errors)
4. [Common parameters](#4-common-parameters)
5. [Objects](#5-objects)
6. [Endpoints](#6-endpoints)
7. [Recipes](#7-recipes)

---

## 1. Basics

### Base URL

```
http://ovi.wunderwungiel.pl/api/v1
```

All paths below are relative to it. Plain HTTP works for every endpoint, and every URL the API returns uses the
scheme of your request, so a client that can't do modern TLS never gets sent to HTTPS by the store itself. (Downloads
hosted elsewhere are the exception; see [`download.external`](#download).)

A trailing slash is optional: `/api/v1/content` and `/api/v1/content/` are the same.

### Versioning

- `v1` won't change in a breaking way. A breaking change gets a new prefix (`/api/v2`), served next to v1.
- New fields and new endpoints can appear in v1 at any time. **Ignore fields you don't know.**
- Don't rely on the order of keys in an object. (Today they come in alphabetical order.)

### Methods

Browsing is `GET` (and `HEAD`), plus [`POST /updates`](#post-updates), which changes nothing. The account endpoints
use `POST`, `PUT` and `DELETE`; see the [endpoint list](#6-endpoints). Apart from those, the only thing a request
changes is the view counter of [`GET /content/{id}`](#get-contentid).

**Method override.** Some device HTTP stacks and operator proxies drop `PUT` and `DELETE`. Send a `POST` with the
header `X-HTTP-Method-Override: PUT` (or `DELETE`) instead, and it's handled as that method. Only on `POST`, and only
those two values, in capitals; anything else is `400 bad_request`.

### Authentication

Most endpoints work without an account. Logging in ([`POST /auth/token`](#post-authtoken)) gives a token; send it
with every request from then on:

```
Authorization: Bearer 6hT0yC1n0Q4m9rK2vS8xZ3pL5wE7aB1dF0gH2jK4lM6
```

- **Without the header** the request is anonymous: everything public works, and the endpoints marked *token* below
  answer `401 unauthorized`.
- **With a token that isn't valid** (unknown, expired, revoked, mistyped, or another scheme such as `Basic`) every
  endpoint answers `401 invalid_token`, even public ones. The server never treats it as anonymous, so a client never
  shows "logged in" while the server sees a guest. On `invalid_token`, drop the stored token and ask the user to log
  in again. Don't send the old header with the login request either: it would get the same `401`.
- Every `401` carries a `WWW-Authenticate: Bearer` header (`Bearer error="invalid_token"` for a bad token).
- **A token lasts 90 days from its last use.** Each request with it pushes the expiry to 90 days from now (written
  at most once an hour, so `expires_at` may lag by up to an hour). A client that calls [`GET /me`](#get-me) on
  launch stays logged in for as long as it's used. There is no refresh token.
- A token ends when the user logs out ([`DELETE /auth/token`](#delete-authtoken)), revokes it in the list of their
  devices ([`/me/tokens`](#get-metokens)), or changes the password (on the web or through the API), which ends every
  other token and web login of the account. [Resetting a forgotten password](#post-authpassword-reset) ends all of
  them.
- Tokens are opaque strings. Store them as they come and don't parse them.
- **Plain HTTP carries the token in the clear**, like any password sent that way. Use HTTPS where the device can.

The API never sets cookies and ignores the ones you send, so a web login doesn't log in the API, nor the other way
round. There is no rate limit on logins yet; a `429 rate_limited` may appear later.

### Compression

Send `Accept-Encoding: gzip` and JSON responses come back gzipped. Qt 4.7's `QNetworkAccessManager` sends the
header and decompresses on its own. JSON with many repeated keys compresses well, which matters on GPRS/EDGE.

---

## 2. Responses

### Envelope

A single object:

```json
{"data": {...}}
```

A list that isn't paginated (reference data, clients, update results):

```json
{"data": [...]}
```

A paginated list (`/content`, `/content/{id}/reviews`, `/news`, `/me/ratings`):

```json
{
  "data": [...],
  "meta": {"page": 2, "per_page": 10, "total": 57, "total_pages": 6}
}
```

An error, for every `4xx` and `5xx` (see [Errors](#3-errors)):

```json
{"error": {"status": 404, "code": "not_found", "message": "content not found", "details": {}}}
```

### Field rules

These hold for every object in every response, so a simple parser can rely on them:

- **Every documented key is always present.** A missing value is `null`, an empty list is `[]`. Keys are never left
  out.
- **Each field has one type.** A field that is a string is never a number, and the other way round. The only mix is
  "type or `null`", as listed in the tables below.
- **Integers fit in 32 bits** (signed). That includes IDs, counts and file sizes.
- **IDs are not all numbers.** Content, category and news IDs are integers; content type and platform IDs are
  strings (`"apps"`, `"s60v3"`). Store them as they come.
- **Strings are trimmed** of leading and trailing whitespace. An empty string becomes `null`. Line breaks in text are
  `\n`, never `\r\n`.
- **Timestamps** are ISO 8601 in UTC, always in this exact form: `"2026-11-17T10:04:00Z"` (a `Z`, no fractional
  seconds). Each is 20 characters long, so you can parse it with a fixed format.
- **URLs are absolute.** Never build paths yourself: follow the URLs in `links`, `download`, `icon_url` and so on.
  The file layout on the server may change.
- Nesting is at most two levels deep in list items.

### Encoding

The body is UTF-8 with `Content-Type: application/json; charset=utf-8`. Today every non-ASCII character is escaped
as `\uXXXX` (`"Gra \u017c\u00f3\u0142w"`), so the bytes on the wire are plain ASCII. This may switch to raw UTF-8
later. Both are valid JSON, so **decode `\uXXXX` escapes, including surrogate pairs (`\ud83d\ude00` for 😀), and
accept raw UTF-8 too**.

### Caching

Each response carries a `Cache-Control` header:

| Responses | `Cache-Control` |
|---|---|
| `/content-types`, `/platforms`, `/categories` and their single items | `public, max-age=3600` |
| `/content/{id}/related` (random order), `POST /updates`, `POST /auth/token`, `POST /auth/register`, `POST /auth/password-reset` and `POST /me/password` | `no-store` |
| Errors and redirects | `no-store` |
| Everything else (`/`, content lists and items, ratings, reviews, news, clients, legacy lookups) | `no-cache` |
| Any other `200` to a request with a token | `private, no-cache` |

`no-cache` means "you may store it, but check with the server before reusing it". The API sends no `ETag` or
`Last-Modified`, so in practice that is a new request each time. Reference data can be kept for an hour.

Every response carries `Vary: Authorization`, and every answer to a token is `private`, so a shared cache (an
operator proxy) never hands one user's `/me` or rating to another.

---

## 3. Errors

Every error under `/api/` has the JSON envelope, including unknown paths (`404`) and wrong methods (`405`):

```json
{
  "error": {
    "code": "invalid_parameter",
    "details": {"parameter": "sort"},
    "message": "sort must be one of: updated_at, created_at, id, title, rating",
    "status": 400
  }
}
```

- `status` repeats the HTTP status code.
- `code` is a stable string. **Switch on `code`, not on `message`.**
- `message` is English text for logs and bug reports. It may change, and it isn't meant for users.
- `details` is always an object, often empty. For `invalid_parameter` it has `parameter`: the name of the bad query
  parameter or body field. For an unknown content type or platform in a query parameter it also has `values`, the
  unknown IDs:

```json
{
  "error": {
    "code": "invalid_parameter",
    "details": {"parameter": "platform", "values": ["s60v9"]},
    "message": "unknown platform: s60v9",
    "status": 400
  }
}
```

Codes:

| Status | `code` | When |
|---|---|---|
| 400 | `invalid_parameter` | A query parameter or body field has a bad value. `details.parameter` names it. |
| 400 | `bad_request` | The request as a whole is wrong (for example a body that isn't a JSON object, or a bad `X-HTTP-Method-Override`). |
| 401 | `unauthorized` | The endpoint needs a token and the request has none. |
| 401 | `invalid_token` | The token is unknown, expired or revoked, or the `Authorization` header isn't `Bearer <token>`. |
| 401 | `invalid_credentials` | Wrong email or password at login, or wrong current password when changing it. |
| 403 | `email_not_confirmed` | Right password, but the account isn't confirmed yet (the link is in the confirmation email). |
| 404 | `not_found` | Unknown path, unknown ID, or a hidden item. |
| 405 | `method_not_allowed` | Wrong method for the path. The `Allow` header lists the right ones. |
| 409 | `conflict` | Registering with an email or username that's taken. `details.field` is `email` or `username`. |
| 413 | `payload_too_large` | A body over its limit: 64 KiB for `POST /updates`, 16 KiB for the others. |
| 500 | `internal_error` | A bug on the server. |
| 503 | `mail_unavailable` | Registering: the confirmation email couldn't be sent. No account was created; try again later. |
| 503 | `service_unavailable` | The server is temporarily down. May carry `Retry-After`. |

Reserved for later versions: `403 forbidden`, `429 rate_limited`.

The server never answers a bad parameter with a redirect or a silent fallback: a typo in your client shows up as a
`400` at once. An unknown filter value (type, platform, category) is a `400` as well, never an empty list.

**Not every error is JSON.** A proxy in front of the app (or your operator's proxy) can answer `502`/`504` with an
HTML page, and some operator proxies replace error bodies. If the body doesn't parse or has no `error` key, fall back
to the HTTP status.

---

## 4. Common parameters

Values in the query string are case-sensitive: `apps`, not `Apps`; `true`, not `True`.

Give each parameter the endpoint reads at most once. A repeated one (`?platform=s60v3&platform=s60v5`) is a
`400 invalid_parameter`; for several platforms or IDs, use one comma-separated value (`?platform=s60v3,s60v5`).

### Pagination

`/content`, `/content/{id}/reviews`, `/news` and `/me/ratings` are paginated.

| Parameter | Default | Allowed |
|---|---|---|
| `page` | `1` | an integer, 1 or more |
| `per_page` | `per_page_default` from [`/`](#get-) (10 today) | an integer from 1 to `per_page_max` (50) |

- Anything outside those ranges (`0`, `-1`, `abc`, `51`) is a `400 invalid_parameter`.
- `meta.total` is the number of matching items; `meta.total_pages` is at least 1, also when nothing matches.
- A page past the end isn't an error: it returns `200` with `"data": []` and the real `meta`. So a client can simply
  read pages until it gets an empty one.

```json
{"data": [], "meta": {"page": 9, "per_page": 10, "total": 3, "total_pages": 1}}
```

### Platform filter

The store doesn't remember the device's platform: send `?platform=` on every request that should be filtered
(`/content`, `/categories`, `/categories/{id}`, `/content/{id}/related`, and `platform` in the `POST /updates` body).

- Platform IDs come from [`/platforms`](#get-platforms).
- Several are allowed, comma-separated: `?platform=s60v3,s60v5` matches items for either.
- An unknown ID is a `400 invalid_parameter` with the unknown ones in `details.values`.
- Without `platform` nothing is filtered.
- **An item with no platforms runs everywhere.** Its `platforms` list is `[]`, and it matches every platform filter.
  Show it as "all platforms".
- Matching is exact: an item matches only the platforms it's tagged with.

### Sorting

`/content` takes:

| Parameter | Default | Allowed |
|---|---|---|
| `sort` | `updated_at` | `updated_at`, `created_at`, `id`, `title`, `rating` (also in `sort_fields` of [`/`](#get-)) |
| `order` | `desc` | `asc`, `desc` |

- Anything else is a `400 invalid_parameter`.
- Ties are broken by ID, highest first, so pages don't overlap or skip items.
- `sort=rating` sorts by `rating.rounded` (the 0–5 stars the web store shows), not by the exact average.

### Booleans, lists and timestamps

- Booleans are `true` or `false`, nothing else.
- Lists are comma-separated, without spaces or empty items: `1,2,3` (`1,,3` and `1,` are a `400`).
- Timestamps are ISO 8601 **with a zone**: `2026-11-17T10:04:00Z` or `2026-11-17T12:04:00%2B02:00`. A timestamp without
  a zone, or a bare date, is a `400`: device clocks and zones are often wrong, so the server won't guess.
- In a query string `+` decodes to a space, so a `+` offset must be sent as `%2B`: a raw `+02:00` is a
  `400 invalid_parameter`, and the server won't turn the space back into `+`. Prefer the `Z` form.

---

## 5. Objects

### Content summary

How items appear in every list (`/content`, related items, clients, update results, legacy lookups).

| Field | Type | Notes |
|---|---|---|
| `id` | integer | |
| `title` | string | |
| `content_type` | object | `{"id": string, "name": string}` |
| `category` | object | `{"id": integer, "name": string}` |
| `publisher` | string | |
| `version` | string or `null` | As the publisher wrote it: Symbian style `2.10(4)` or dotted `1.4.0`. Show it as it is. |
| `icon_url` | string | Always set; items without their own icon get the store's default icon. PNG. |
| `rating` | object | See [Rating](#rating). |
| `platforms` | list | `[{"id": string, "name": string}]`, sorted by name. `[]` means all platforms. |
| `download` | object | See [Download](#download). |
| `created_at` | timestamp | When the item was added. |
| `updated_at` | timestamp | When the item's record last changed. **Not** the same as "new version": an edit to the description changes it too. Use [`POST /updates`](#post-updates) to check for new versions. |
| `links` | object | `self`: the item's detail URL in the API. `web`: the item's page on the web store. |

```json
{
  "category": {"id": 3, "name": "Productivity"},
  "content_type": {"id": "apps", "name": "Applications"},
  "created_at": "2024-03-02T18:11:00Z",
  "download": {
    "direct_url": "http://ovi.wunderwungiel.pl/static/content/files/handynotes.sis",
    "external": false,
    "size": 184320,
    "url": "http://ovi.wunderwungiel.pl/api/v1/content/128/download"
  },
  "icon_url": "http://ovi.wunderwungiel.pl/static/content/icons/handynotes.png",
  "id": 128,
  "links": {
    "self": "http://ovi.wunderwungiel.pl/api/v1/content/128",
    "web": "http://ovi.wunderwungiel.pl/item/128"
  },
  "platforms": [
    {"id": "s60v3", "name": "S60 3rd Edition"},
    {"id": "s60v5", "name": "S60 5th Edition"}
  ],
  "publisher": "Example Soft",
  "rating": {"average": 4.2, "count": 12, "rounded": 4},
  "title": "Handy Notes",
  "updated_at": "2026-10-01T09:00:00Z",
  "version": "2.10(4)"
}
```

### Content detail

What [`GET /content/{id}`](#get-contentid) returns: every summary field, plus:

| Field | Type | Notes |
|---|---|---|
| `description` | string or `null` | Plain text with `\n` line breaks, not HTML. |
| `uid` | string or `null` | The Symbian UID of the installed app, as `0x` plus 8 hex digits (`0x2001C3A2`). Compare case-insensitively. |
| `screenshots` | list | `[{"url": string}]`, JPEG, in display order. Objects so that more fields (size) can be added. |
| `addon` | object or `null` | Extra notes and/or an extra file. `null` when there's neither. Inside it, `text` (string or `null`) and `url` (string or `null`) can each be `null`. |
| `links` | object | The summary's `self` and `web`, plus `related`, `rating` and `reviews` (the item's sub-resources) and `report`. |

`links.report` is a `mailto:` URL, not an HTTP one: an email to the store's legal contact, with the item named in
the subject and its web page in the body, as the web store's "Report this item" link. Offer it on the item screen
for reporting an infringing or broken item; a client that can't send email can show the address after `mailto:`.

### Rating

| Field | Type | Notes |
|---|---|---|
| `average` | number or `null` | Exact mean to one decimal, rounded half up (`4.25` gives `4.3`). `null` when nobody has rated the item. |
| `count` | integer | Number of ratings. |
| `rounded` | integer | 0–5: the stars the web store shows (the exact mean, not `average`, rounded to the nearest whole star, half up: `4.2` gives `4`, `4.5` and `4.9` give `5`, so a mean of 4.45 gives `average: 4.5` but `rounded: 4`), and what `sort=rating` uses. `0` when unrated. To show half stars, round `average` to the nearest 0.5 on the client. |

```json
{"average": 4.2, "count": 12, "rounded": 4}
```

### Review

A written review attached to a rating. Only reviews with text are public.

| Field | Type | Notes |
|---|---|---|
| `id` | integer | The rating's ID. Use it in a report. |
| `username` | string | The author's public username. The email is never shown. |
| `rating` | integer | The author's stars, 1 to 5. |
| `text` | string | Plain text with `\n` line breaks, never HTML. At most 2,000 Unicode code points. |
| `updated_at` | timestamp | When the author last changed the text (not when they last changed the stars). |
| `report_url` | string | A `mailto:` URL, not an HTTP one: an email to the store's legal contact naming the item and review. Like `links.report`, a client that can't send email can show the address after `mailto:`. |

```json
{
  "id": 57,
  "rating": 4,
  "report_url": "mailto:legal@example.com?subject=Report%3A%20review%2057%20of%20item%20128%2C%20Handy%20Notes&body=...",
  "text": "Works well on my E72.\nThe search is very fast.",
  "updated_at": "2026-12-04T10:00:00Z",
  "username": "nokiafan1"
}
```

A review hidden by an admin is left out of the public list, as is the review of an item that has been hidden, and
its author is not shown publicly. Its author still sees it in `my_review` and `/me/ratings`, marked `hidden: true`;
editing it again doesn't make it public until an admin restores it. Publish text only if you're willing to make your
username, stars, review text and text edit date public.

### Own review

Your own written review, from [`GET /content/{id}/rating`](#get-contentidrating) (`my_review`) and
[`GET /me/ratings`](#get-meratings) (`review`). `null` when you have no rating or your rating has no text.

| Field | Type | Notes |
|---|---|---|
| `text` | string | As you wrote it, with `\n` line breaks. |
| `updated_at` | timestamp | When you last changed the text. `null` only if the text was cleared, in which case the whole object is `null`. |
| `hidden` | boolean | `true` while an admin is holding the review back. Only you see this; the public list leaves it out either way. |

```json
{"hidden": false, "text": "Works well on my E72.\nThe search is very fast.", "updated_at": "2026-12-04T10:00:00Z"}
```

### Download

| Field | Type | Notes |
|---|---|---|
| `url` | string | **Use this one.** [`GET /content/{id}/download`](#get-contentiddownload): redirects to the file. |
| `direct_url` | string | Where that redirect leads today. Shown for information; it may change. |
| `size` | integer or `null` | In bytes. `null` when the file is hosted elsewhere (`external`) or is missing on the server. |
| `external` | boolean | `true` when the file is hosted on another site (often a "latest release" link). Such hosts may need HTTPS with modern TLS, which many Symbian devices can't do: warn the user, or offer to open the item's `links.web` page instead. |

An item hosted elsewhere:

```json
{
  "direct_url": "https://github.com/example/pocketcalc/releases/latest/download/pocketcalc.sis",
  "external": true,
  "size": null,
  "url": "http://ovi.wunderwungiel.pl/api/v1/content/131/download"
}
```

### Content type

| Field | Type | Notes |
|---|---|---|
| `id` | string | `apps`, `games`, `themes`, ... |
| `name` | string | |
| `prefix` | string | The type's prefix in old Ovi Store URLs; only needed for [`/legacy`](#get-legacyprefixold_id). |
| `show_icons` | boolean | Whether the web store shows item icons for this type. |
| `show_categories` | boolean | Whether the web store has a categories page for this type. If `false`, browse the type's items directly. |

### Platform

| Field | Type | Notes |
|---|---|---|
| `id` | string | `s60v3`, `symbian3`, ... |
| `name` | string | |

### Category

| Field | Type | Notes |
|---|---|---|
| `id` | integer | |
| `name` | string | |
| `type_id` | string | The content type it belongs to. |
| `content_count` | integer | Visible items in it, for the `platform` filter of the request if given. |

### User

| Field | Type | Notes |
|---|---|---|
| `id` | integer | |
| `username` | string | |
| `email` | string | Lowercase. |
| `role` | string | `user` or `admin`. An admin's token has no extra powers in v1. |
| `created_at` | timestamp | When the account was registered. |

```json
{"created_at": "2026-11-02T18:40:12Z", "email": "nokiafan@example.com", "id": 7, "role": "user", "username": "nokiafan1"}
```

### Token

One device the user is logged in on, from [`GET /me/tokens`](#get-metokens). The token itself is never shown again
after login.

| Field | Type | Notes |
|---|---|---|
| `id` | integer | For [`DELETE /me/tokens/{id}`](#delete-metokensid). |
| `device_name` | string or `null` | What the client sent at login, else its `User-Agent`, cut to 64 characters. |
| `created_at` | timestamp | When the user logged in. |
| `last_used_at` | timestamp | Updated at most once an hour. |
| `expires_at` | timestamp | 90 days after `last_used_at`. |
| `current` | boolean | `true` for the token making this request. |

### News item

| Field | Type | Notes |
|---|---|---|
| `id` | integer | |
| `title` | string | |
| `created_at` | timestamp | |
| `body` | string | HTML rendered from Markdown (paragraphs, links, lists, emphasis and the like), the same the web store shows. Qt 4's rich text (`QLabel`, `QTextBrowser`) can show it. Links and images are absolute URLs. |
| `links` | object | `self`: the API URL. `web`: the news page on the web store. |

---

## 6. Endpoints

| Method | Path | Returns |
|---|---|---|
| GET | [`/`](#get-) | Server info, limits and links |
| GET | [`/content-types`](#get-content-types), `/content-types/{id}` | Content types |
| GET | [`/platforms`](#get-platforms), `/platforms/{id}` | Platforms |
| GET | [`/categories`](#get-categories), `/categories/{id}` | Categories with item counts |
| GET | [`/content`](#get-content) | Browse, search and look up items (paginated) |
| GET | [`/content/{id}`](#get-contentid) | Item detail |
| GET | [`/content/{id}/related`](#get-contentidrelated) | Items from the same category |
| GET | [`/content/{id}/rating`](#get-contentidrating) | Rating with the number of ratings per star, and your own |
| GET | [`/content/{id}/reviews`](#get-contentidreviews) | Published written reviews (paginated) |
| PUT, DELETE | [`/content/{id}/rating`](#put-contentidrating) | Rate an item, write or clear a review, or take both back (token) |
| GET | [`/content/{id}/download`](#get-contentiddownload) | Redirect to the file |
| POST | [`/updates`](#post-updates) | Update check for installed apps |
| GET | [`/news`](#get-news), `/news/{id}` | News (paginated) |
| GET | [`/clients`](#get-clients) | Downloadable store clients |
| GET | [`/legacy/{prefix}/{old_id}`](#get-legacyprefixold_id) | Item for an old Ovi Store link |
| POST | [`/auth/token`](#post-authtoken) | Log in: get a token |
| DELETE | [`/auth/token`](#delete-authtoken) | Log out (token) |
| POST | [`/auth/register`](#post-authregister) | Create an account |
| POST | [`/auth/password-reset`](#post-authpassword-reset) | Forgot password: mail a reset link |
| GET | [`/me`](#get-me) | Your account (token) |
| POST | [`/me/password`](#post-mepassword) | Change your password (token) |
| GET | [`/me/tokens`](#get-metokens), DELETE `/me/tokens/{id}` | The devices you're logged in on (token) |
| GET | [`/me/ratings`](#get-meratings) | Your ratings (token, paginated) |

"(token)" means the endpoint needs an `Authorization: Bearer` header; without one it's `401 unauthorized` (see
[Authentication](#authentication)). Every endpoint that takes a body wants a JSON object, at most 16 KiB (64 KiB for
`POST /updates`), with any `Content-Type`.

For every `{id}` in a path: an unknown ID, a hidden item, an ID that isn't a number and an ID over 2147483647 are
all the same `404 not_found`. A hidden item looks exactly like one that never existed.

### `GET /`

Server info. Without a token it doesn't touch the database, so it's also a cheap check that the store is
reachable.

```json
{
  "data": {
    "api_version": "1.0",
    "links": {
      "categories": "http://ovi.wunderwungiel.pl/api/v1/categories",
      "clients": "http://ovi.wunderwungiel.pl/api/v1/clients",
      "content": "http://ovi.wunderwungiel.pl/api/v1/content",
      "content_types": "http://ovi.wunderwungiel.pl/api/v1/content-types",
      "copyright": "http://ovi.wunderwungiel.pl/copyright",
      "latest": "http://ovi.wunderwungiel.pl/api/v1/content?sort=created_at",
      "me": "http://ovi.wunderwungiel.pl/api/v1/me",
      "my_ratings": "http://ovi.wunderwungiel.pl/api/v1/me/ratings",
      "news": "http://ovi.wunderwungiel.pl/api/v1/news",
      "password_reset": "http://ovi.wunderwungiel.pl/api/v1/auth/password-reset",
      "platforms": "http://ovi.wunderwungiel.pl/api/v1/platforms",
      "privacy": "http://ovi.wunderwungiel.pl/privacy",
      "register": "http://ovi.wunderwungiel.pl/api/v1/auth/register",
      "terms": "http://ovi.wunderwungiel.pl/terms",
      "token": "http://ovi.wunderwungiel.pl/api/v1/auth/token",
      "web": "http://ovi.wunderwungiel.pl/home"
    },
    "name": "Wunderland Store",
    "per_page_default": 10,
    "per_page_max": 50,
    "server_time": "2026-11-21T09:10:29Z",
    "sort_fields": ["updated_at", "created_at", "id", "title", "rating"]
  }
}
```

- `server_time` is the server's clock. Old phones often have the wrong date; compare it with the device clock before
  showing "updated 3 days ago" or building an `updated_since` value.
- `links` may gain entries as endpoints are added.
- `links.terms`, `links.privacy` and `links.copyright` are the web store's terms of use, privacy policy and
  copyright (takedown) pages. They are web pages, not API resources: open them in the browser. A client that offers
  [registration](#post-authregister) links to the first two there, and a client should link to all three from an
  "About" or settings screen.
- `links.latest` is the newest content of every type, newest first: what the web store shows on its home page, and
  the suggested home screen for clients. Add `&platform=` to it (see [Platform filter](#platform-filter)) and
  `&page=` to page through it.

### `GET /content-types`

All content types, by name. Not paginated. `GET /content-types/{id}` returns one, or `404`.

```json
{
  "data": [
    {"id": "apps", "name": "Applications", "prefix": "applications", "show_categories": true, "show_icons": true},
    {"id": "games", "name": "Games", "prefix": "games", "show_categories": true, "show_icons": true},
    {"id": "themes", "name": "Themes", "prefix": "themes", "show_categories": false, "show_icons": true}
  ]
}
```

### `GET /platforms`

All platforms, by name. Not paginated. `GET /platforms/{id}` returns one, or `404`.

```json
{
  "data": [
    {"id": "s60v3", "name": "S60 3rd Edition"},
    {"id": "s60v5", "name": "S60 5th Edition"},
    {"id": "symbian3", "name": "Symbian^3"}
  ]
}
```

### `GET /categories`

Categories, by content type and then name. Not paginated.

| Parameter | Meaning |
|---|---|
| `type` | Only categories of this content type. Unknown type → `400`. |
| `platform` | Count only items for these platforms ([Platform filter](#platform-filter)). |
| `non_empty` | `true` (default): leave out categories with no visible items, counted for `platform` if given. `false`: list every category, with its count (which may be 0). |

`GET /categories?type=apps&platform=s60v3`:

```json
{
  "data": [
    {"content_count": 2, "id": 3, "name": "Productivity", "type_id": "apps"},
    {"content_count": 1, "id": 5, "name": "Tools", "type_id": "apps"}
  ]
}
```

`GET /categories/{id}` returns one category, or `404`. It takes `platform` for its `content_count`; without it, the
count is over all platforms. It's returned even when the count is 0.

### `GET /content`

The one list of items, for browsing, category pages, search and lookups. Returns [summaries](#content-summary),
paginated. Hidden items never appear.

| Parameter | Meaning |
|---|---|
| `type` | Content type ID. Unknown → `400`. |
| `category` | Category ID. Unknown → `400`; a category of another type than `type` → `400`. |
| `platform` | [Platform filter](#platform-filter). |
| `q` | Search in titles: case-insensitive, matches anywhere in the title (`notes` finds "Handy Notes"). Trimmed; 1 to 100 characters after trimming, else `400`. |
| `uid` | Items with this Symbian UID, case-insensitive. Must be `0x` plus 8 hex digits, else `400`. |
| `updated_since` | Items whose `updated_at` is later than this timestamp. |
| `sort`, `order` | [Sorting](#sorting). |
| `page`, `per_page` | [Pagination](#pagination). |
| `ids` | Comma-separated content IDs, at most 50. See below. |

All filters combine: `?type=games&platform=s60v5&q=chess` searches the games for S60 5th Edition.

`GET /content?type=apps&per_page=2` (the first item shortened):

```json
{
  "data": [
    {"id": 3, "title": "Wunderland Store", "updated_at": "2026-11-02T19:20:00Z", "...": "..."},
    {
      "category": {"id": 3, "name": "Productivity"},
      "content_type": {"id": "apps", "name": "Applications"},
      "created_at": "2024-03-02T18:11:00Z",
      "download": {
        "direct_url": "http://ovi.wunderwungiel.pl/static/content/files/handynotes.sis",
        "external": false,
        "size": 184320,
        "url": "http://ovi.wunderwungiel.pl/api/v1/content/128/download"
      },
      "icon_url": "http://ovi.wunderwungiel.pl/static/content/icons/handynotes.png",
      "id": 128,
      "links": {
        "self": "http://ovi.wunderwungiel.pl/api/v1/content/128",
        "web": "http://ovi.wunderwungiel.pl/item/128"
      },
      "platforms": [
        {"id": "s60v3", "name": "S60 3rd Edition"},
        {"id": "s60v5", "name": "S60 5th Edition"}
      ],
      "publisher": "Example Soft",
      "rating": {"average": 4.2, "count": 12, "rounded": 4},
      "title": "Handy Notes",
      "updated_at": "2026-10-01T09:00:00Z",
      "version": "2.10(4)"
    }
  ],
  "meta": {"page": 1, "per_page": 2, "total": 3, "total_pages": 2}
}
```

**`ids`**: fetches given items in one request, for example a list of favourites the client keeps.

- Items come back **in the order you gave**, duplicates included.
- Unknown and hidden IDs are left out, without an error. Compare the returned `id`s with yours to see which are gone.
- `ids` can't be combined with the filters above (`type`, `category`, `platform`, `q`, `uid`, `updated_since`):
  that's a `400`. `page`, `per_page`, `sort` and `order` are ignored.
- `meta` says page 1 of 1, with `per_page` and `total` both the number of items returned.

`GET /content?ids=131,999,3` (999 doesn't exist; items shortened):

```json
{
  "data": [
    {"id": 131, "title": "Pocket Calc", "...": "..."},
    {"id": 3, "title": "Wunderland Store", "...": "..."}
  ],
  "meta": {"page": 1, "per_page": 2, "total": 2, "total_pages": 1}
}
```

### `GET /content/{id}`

One item as a [detail](#content-detail). Each `GET` counts as a view of the item (as on the web store); `HEAD`
doesn't, nor does a `GET` with an admin's token.

```json
{
  "data": {
    "addon": {
      "text": "Dictionary for the spell checker",
      "url": "http://ovi.wunderwungiel.pl/static/content/files/handynotes-dict.zip"
    },
    "category": {"id": 3, "name": "Productivity"},
    "content_type": {"id": "apps", "name": "Applications"},
    "created_at": "2024-03-02T18:11:00Z",
    "description": "Quick notes with folders and search.\nWorks offline.",
    "download": {
      "direct_url": "http://ovi.wunderwungiel.pl/static/content/files/handynotes.sis",
      "external": false,
      "size": 184320,
      "url": "http://ovi.wunderwungiel.pl/api/v1/content/128/download"
    },
    "icon_url": "http://ovi.wunderwungiel.pl/static/content/icons/handynotes.png",
    "id": 128,
    "links": {
      "rating": "http://ovi.wunderwungiel.pl/api/v1/content/128/rating",
      "related": "http://ovi.wunderwungiel.pl/api/v1/content/128/related",
      "reviews": "http://ovi.wunderwungiel.pl/api/v1/content/128/reviews",
      "report": "mailto:legal@example.com?subject=Report%3A%20item%20128%2C%20Handy%20Notes&body=Item%20page%3A%20https%3A%2F%2Fovi.wunderwungiel.pl%2Fitem%2F128%0A%0AWhat%20is%20wrong%20with%20it%2C%20and%20who%20you%20are%20%28if%20you%20hold%20rights%20in%20it%29%3A%0A",
      "self": "http://ovi.wunderwungiel.pl/api/v1/content/128",
      "web": "http://ovi.wunderwungiel.pl/item/128"
    },
    "platforms": [
      {"id": "s60v3", "name": "S60 3rd Edition"},
      {"id": "s60v5", "name": "S60 5th Edition"}
    ],
    "publisher": "Example Soft",
    "rating": {"average": 4.2, "count": 12, "rounded": 4},
    "screenshots": [
      {"url": "http://ovi.wunderwungiel.pl/static/content/screenshots/handynotes1.jpg"},
      {"url": "http://ovi.wunderwungiel.pl/static/content/screenshots/handynotes2.jpg"}
    ],
    "title": "Handy Notes",
    "uid": "0x2001C3A2",
    "updated_at": "2026-10-01T09:00:00Z",
    "version": "2.10(4)"
  }
}
```

### `GET /content/{id}/related`

Other items from the same category, in random order, as [summaries](#content-summary). For a "you may also like"
row on the item page.

| Parameter | Meaning |
|---|---|
| `platform` | [Platform filter](#platform-filter). |
| `limit` | How many, 1 to 20 (default 10). |

Not paginated, since the order changes each time. `meta.total` is the number returned.

```json
{
  "data": [
    {"id": 131, "title": "Pocket Calc", "...": "..."}
  ],
  "meta": {"total": 1}
}
```

### `GET /content/{id}/rating`

The item's [rating](#rating) plus the number of ratings per star. `distribution` always has all five keys, as strings
(JSON object keys are always strings). `mine` is your own rating, 1 to 5, with a token; `null` when you haven't rated
the item or send no token. `my_review` is your own [review](#own-review) with a token, `null` when you send no token,
haven't rated the item or wrote no text. It's private to you: it's shown even while an admin holds it back
(`hidden: true`), and nobody else sees it there.

```json
{
  "data": {
    "average": 4.2,
    "content_id": 128,
    "count": 12,
    "distribution": {"1": 0, "2": 1, "3": 1, "4": 4, "5": 6},
    "mine": 4,
    "my_review": {"hidden": false, "text": "Works well on my E72.\nThe search is very fast.", "updated_at": "2026-12-04T10:00:00Z"},
    "rounded": 4
  }
}
```

A star-only rating has `"my_review": null` even though `mine` is set.

### `GET /content/{id}/reviews`

The item's published written reviews, newest text edit first; ties are broken by rating ID, highest first. Paginated
([Pagination](#pagination)). Each row is a [review](#review).

Only text counts: a star-only rating never appears here and its author stays private. A review an admin has hidden is
left out, as is every review of a hidden item (which is a `404`, like the item itself). It works without a token.

`GET /content/128/reviews?per_page=2`:

```json
{
  "data": [
    {
      "id": 57,
      "rating": 4,
      "report_url": "mailto:legal@example.com?subject=Report%3A%20review%2057%20of%20item%20128%2C%20Handy%20Notes&body=...",
      "text": "Works well on my E72.\nThe search is very fast.",
      "updated_at": "2026-12-04T10:00:00Z",
      "username": "nokiafan1"
    },
    {
      "id": 42,
      "rating": 5,
      "report_url": "mailto:legal@example.com?subject=Report%3A%20review%2042%20of%20item%20128%2C%20Handy%20Notes&body=...",
      "text": "Exactly what I needed.",
      "updated_at": "2026-11-20T08:30:00Z",
      "username": "e72user"
    }
  ],
  "meta": {"page": 1, "per_page": 2, "total": 9, "total_pages": 5}
}
```

### `PUT /content/{id}/rating`

Token. Rates the item, or changes your rating of it. Body:

```json
{"rating": 4}
```

`rating` is required and must be an integer from 1 to 5: `4.0`, `"4"` and `true` are `400 invalid_parameter`. The
answer is the whole rating object of [`GET /content/{id}/rating`](#get-contentidrating), with the new average, `mine`
and `my_review`, so you can redraw without another request. A hidden or unknown item is `404`.

`review_text` is optional and is the written review to publish with the stars:

| `review_text` | Effect |
|---|---|
| omitted (or the key absent) | Your stars change; any written review stays exactly as it is. Older clients that only send stars keep working, and keep the review they wrote earlier. |
| `null` or a blank/whitespace-only string | Your written review is cleared; the stars are kept. |
| a non-blank string | Your review is created, or replaced if you already had one. |

Text is plain text: line endings become `\n`, leading and trailing whitespace is trimmed, and internal line breaks
stay. It must be at most 2,000 Unicode code points, may not contain a NUL, and must be valid Unicode (no unpaired
surrogates); anything else is `400 invalid_parameter` with `details.parameter` = `"review_text"`. A refused request
changes nothing, neither the stars nor the review.

Publishing text makes your **public username**, stars, review text and text edit date public immediately, on the web
store and in [`GET /content/{id}/reviews`](#get-contentidreviews). Publish text only if you're willing to share them.
The ID is the rating's ID, which is what a report names.

Posting a review:

```json
{"rating": 4, "review_text": "Works well on my E72.\nThe search is very fast."}
```

Changing only the stars, and leaving the review alone:

```json
{"rating": 5}
```

Clearing the review but keeping the stars:

```json
{"rating": 4, "review_text": null}
```

### `DELETE /content/{id}/rating`

Token. Takes your rating back: your stars **and** your written review are removed together, as is any moderation
state. The answer is the rating object with `"mine": null` and `"my_review": null`; taking back a rating you never
gave is fine and gives the same answer. A later rating is a new entry, without the old text.

Both work through `POST` with `X-HTTP-Method-Override` (see [Methods](#methods)).

### `GET /content/{id}/download`

Redirects to the file with `302 Found`. The `Location` header is the file's URL (the same as `download.direct_url`).

```
HTTP/1.1 302 FOUND
Location: http://ovi.wunderwungiel.pl/static/content/files/handynotes.sis
Cache-Control: no-store
```

- Use this rather than `direct_url`: later versions may count downloads here or serve files hosted elsewhere through
  the store.
- **Qt 4's `QNetworkAccessManager` doesn't follow redirects by itself.** Read the `Location` header and request it.
  The redirect's own body is a short HTML page, not JSON; ignore it.
- If the item has no file on the server, the answer is a JSON `404` instead of a redirect, so you don't save an error
  page as the download. Files hosted elsewhere (`external`) aren't checked.
- The file itself is served with a `Content-Type` the device's installer recognises: `.sis` as
  `application/vnd.symbian.install`, `.sisx` as `x-epoc/x-sisx-app`, `.jar` as `application/java-archive`, `.jad`
  as `text/vnd.sun.j2me.app-descriptor`. Local files support `Range` requests, so an interrupted download can resume.

### `POST /updates`

The update check: send the UIDs and versions of the apps installed on the device, get back which ones have a newer
version in the store. It's a `POST` because the list can be long; it changes nothing.

Request body, JSON:

```json
{
  "platform": "s60v3",
  "installed": [
    {"uid": "0x2001c3a2", "version": "2.09(0)"},
    {"uid": "0xE0001234", "version": "0.9.2"},
    {"uid": "0xE0009999", "version": "1.0"}
  ]
}
```

| Field | Type | Notes |
|---|---|---|
| `platform` | string, optional | One platform ID. Only items for that platform are matched (items with no platforms always match). Unknown → `400 invalid_parameter`. |
| `installed` | list, required | At most 100 entries. |
| `installed[n].uid` | string | `0x` plus 8 hex digits, any case. |
| `installed[n].version` | string | 1 to 64 characters, Symbian (`2.09(0)`) or dotted (`1.4.0`) style. |

Unknown keys are ignored. The `Content-Type` header isn't checked (send `application/json` if you can); the body is
read as JSON whatever it says.

Response, one entry per `installed` entry, in the same order (duplicates kept):

```json
{
  "data": [
    {
      "comparison": "numeric",
      "content": {"id": 128, "title": "Handy Notes", "version": "2.10(4)", "...": "..."},
      "installed_version": "2.09(0)",
      "uid": "0x2001c3a2",
      "update_available": true
    },
    {
      "comparison": "numeric",
      "content": {"id": 3, "title": "Wunderland Store", "version": "0.9.2", "...": "..."},
      "installed_version": "0.9.2",
      "uid": "0xE0001234",
      "update_available": false
    },
    {
      "comparison": null,
      "content": null,
      "installed_version": "1.0",
      "uid": "0xE0009999",
      "update_available": false
    }
  ]
}
```

| Field | Type | Notes |
|---|---|---|
| `uid` | string | As you sent it. |
| `installed_version` | string | As you sent it. |
| `content` | [summary](#content-summary) or `null` | The store's item with that UID, or `null` if there's none (for the platform). If several items share a UID, the most recently updated one. |
| `comparison` | string or `null` | How the versions were compared: `"numeric"`, `"string"`, or `null` when `content` or its `version` is `null`. |
| `update_available` | boolean | See below. |

How versions are compared:

- Both versions are parsed as Symbian style (`a.b(c)`, so `2.09(0)` is 2.9.0) or dotted style (`2.9.0`), and compared
  number by number. Missing parts count as 0, so `1.2` equals `1.2.0`. This is `"comparison": "numeric"`, and
  `update_available` is `true` only when the store's version is **higher**.
- If either version can't be parsed (`1.0 beta`, `r1234`), they're compared as strings after trimming. This is
  `"comparison": "string"`, and `update_available` is `true` when they **differ**. The store's version may then be
  older, so word it as "a different version is available", not "update available".
- With no matching item, `update_available` is `false`.
- With a matching item that has no version (`content.version` is `null`), `update_available` is `false` and
  `comparison` is `null`; `content` is still set.

Errors:

| Status | `code` | When |
|---|---|---|
| 400 | `bad_request` | The body isn't JSON, isn't an object, has no `installed` list, or lists more than 100 entries. |
| 400 | `invalid_parameter` | One bad entry. `details.parameter` is its path, with 0-based indexes: `installed[3]` (not an object), `installed[3].uid`, `installed[3].version`, or `platform`. |
| 413 | `payload_too_large` | The body is over 64 KiB. |

```json
{
  "error": {
    "code": "invalid_parameter",
    "details": {"parameter": "installed[0].version"},
    "message": "installed[0].version must be a string of 1 to 64 characters",
    "status": 400
  }
}
```

### `GET /news`

News, newest first, paginated ([Pagination](#pagination)). `GET /news/{id}` returns one [news item](#news-item), or
`404`.

```json
{
  "data": [
    {
      "body": "<p>Twelve new games are in the store this week.</p>\n<p>See the <a href=\"http://ovi.wunderwungiel.pl/content/games\">games list</a>.</p>",
      "created_at": "2026-11-01T12:00:00Z",
      "id": 7,
      "links": {
        "self": "http://ovi.wunderwungiel.pl/api/v1/news/7",
        "web": "http://ovi.wunderwungiel.pl/news/7"
      },
      "title": "Winter update"
    }
  ],
  "meta": {"page": 1, "per_page": 10, "total": 1, "total_pages": 1}
}
```

**A page can be shorter than `per_page`** even when it isn't the last one (a news item whose text is missing on the
server is left out but still counted in `total`). Don't treat a short page as the end: use `page < total_pages`, or
read until an empty page.

### `GET /clients`

The store's own client apps that users can download (the web store's "Download" page), as
[summaries](#content-summary) in the store's chosen order. Not paginated; may be `[]`.

A client can look for its own UID here, or simply check for its own update with [`POST /updates`](#post-updates).

```json
{
  "data": [
    {"id": 3, "title": "Wunderland Store", "version": "0.9.2", "...": "..."}
  ]
}
```

### `GET /legacy/{prefix}/{old_id}`

Finds the store item for an old Ovi Store link, for a client that opens old URLs or QR codes. For a link like
`/applications/4242`, `prefix` is the content type's [`prefix`](#content-type) (`applications`) and `old_id` the old
number (`4242`).

`GET /legacy/applications/4242` (the summary shortened):

```json
{
  "data": {
    "content": {"id": 128, "title": "Handy Notes", "...": "..."},
    "content_id": 128
  }
}
```

`content` is the item's [summary](#content-summary). It's a normal `200`, not a redirect. An unknown prefix, an unknown
old ID and an item that's been hidden are all the same `404`.

### `POST /auth/token`

Log in. Body:

```json
{"device_name": "Nokia N8", "email": "nokiafan@example.com", "password": "..."}
```

- `email` and `password` are required strings. The email is trimmed and compared lowercase.
- `device_name` is optional, at most 64 characters after trimming. It names the device in
  [`/me/tokens`](#get-metokens); without one, the `User-Agent` stands in for it.

```json
{
  "data": {
    "expires_at": "2027-03-04T10:00:00Z",
    "token": "6hT0yC1n0Q4m9rK2vS8xZ3pL5wE7aB1dF0gH2jK4lM6",
    "token_type": "Bearer",
    "user": {"created_at": "2026-11-02T18:40:12Z", "email": "nokiafan@example.com", "id": 7, "role": "user", "username": "nokiafan1"}
  }
}
```

The token is shown only here: store it. `expires_at` is by the server's clock; compare it with `server_time` from
[`GET /`](#get-) if the device clock may be wrong. `user` is a [user](#user).

| Status | `code` | When |
|---|---|---|
| 400 | `invalid_parameter` | `email` or `password` missing or not a string, or `device_name` not a string or too long. |
| 401 | `invalid_credentials` | Wrong email or password (the same answer for both). |
| 403 | `email_not_confirmed` | The password is right, but the account isn't confirmed yet. |

### `DELETE /auth/token`

Token. Logs out: revokes the token of this request. Answers `{"data": {"revoked": true}}`. Other devices stay logged
in.

### `POST /auth/register`

Creates an account and sends the confirmation email. Body:

```json
{"email": "nokiafan@example.com", "password": "...", "username": "nokiafan1"}
```

The rules are the web store's: the username is at least 7 letters and digits, the password at most 72 bytes in
UTF-8, and the email a valid address (stored trimmed and lowercase).

```json
{
  "data": {
    "confirmation_required": true,
    "user": {"created_at": "2026-12-04T10:00:00Z", "email": "nokiafan@example.com", "id": 7, "role": "user", "username": "nokiafan1"}
  }
}
```

Before sending it, show the same notice as the web store's form, with `links.terms` and `links.privacy` from
[`GET /`](#get-) as links: "By registering you accept the terms of use. The privacy policy says what we keep about
you." Registering through the API means accepting the terms just as on the web.

There is no token yet: the user opens the link in the email (a web page) to confirm the account, then logs in. An
account not confirmed within 24 hours is deleted, and the user can register again.

| Status | `code` | When |
|---|---|---|
| 400 | `invalid_parameter` | A field is missing, not a string, or breaks a rule; `details.parameter` names it. For a broken rule, `message` is the web store's explanation. |
| 409 | `conflict` | The email or the username is taken; `details.field` says which. |
| 503 | `mail_unavailable` | The email couldn't be sent. No account was created; try again later. |

### `POST /auth/password-reset`

For "Forgot password?". Mails a link to choose a new password. Body:

```json
{"email": "nokiafan@example.com"}
```

The email is trimmed and compared lowercase. Answers `{"data": {"requested": true}}`, the same whether or not the
email belongs to an account, so it doesn't tell strangers who is registered. Tell the user: "If an account with that
e-mail address exists, we've sent it a link to reset the password."

Only a confirmed account gets the email. The link is a web page that works once, for an hour; asking again replaces
it, but no new email goes out within five minutes of the last one. Choosing the new password there logs the account
out everywhere, so every token of the account stops working (`401 invalid_token`) and the user logs in again.

| Status | `code` | When |
|---|---|---|
| 400 | `invalid_parameter` | `email` is missing, blank or not a string. |

### `GET /me`

Token. Your account, as a [user](#user). Call it on launch: it checks the token and keeps it alive (see
[Authentication](#authentication)).

### `POST /me/password`

Token. Changes the password. Body:

```json
{"current_password": "...", "new_password": "..."}
```

Logs out every web login and every other device of the account; this token keeps working. `revoked_sessions` is
how many were logged out.

```json
{"data": {"changed": true, "revoked_sessions": 3}}
```

| Status | `code` | When |
|---|---|---|
| 400 | `invalid_parameter` | A field is missing or empty, or the new password is over 72 bytes in UTF-8. |
| 401 | `invalid_credentials` | Wrong current password. The token is still fine. |

### `GET /me/tokens`

Token. The devices you're logged in on, as [tokens](#token), most recently used first. Not paginated.

```json
{
  "data": [
    {"created_at": "2026-11-20T08:00:00Z", "current": true, "device_name": "Nokia N8", "expires_at": "2027-03-04T10:00:00Z", "id": 12, "last_used_at": "2026-12-04T10:00:00Z"},
    {"created_at": "2026-10-01T17:30:00Z", "current": false, "device_name": "Nokia E72", "expires_at": "2027-01-15T19:02:00Z", "id": 9, "last_used_at": "2026-10-17T19:02:00Z"}
  ]
}
```

### `DELETE /me/tokens/{id}`

Token. Logs one of your devices out. Answers `{"data": {"revoked": true}}`. Another user's token is `404`, like
one that doesn't exist. Revoking the current token is the same as logging out.

### `GET /me/ratings`

Token. Your ratings, the last changed first, paginated ([Pagination](#pagination)). Ratings of items that have been
hidden are left out and not counted.

| Field | Type | Notes |
|---|---|---|
| `rating` | integer | 1 to 5. |
| `rated_at` | timestamp | When you last gave or changed it. |
| `review` | object or `null` | Your [own review](#own-review), the same object as `my_review` of [`GET /content/{id}/rating`](#get-contentidrating); `null` when you wrote none. |
| `content` | object | The item's [summary](#content-summary). |

```json
{
  "data": [
    {
      "content": {"id": 128, "title": "Handy Notes", "...": "..."},
      "rated_at": "2026-12-04T10:00:00Z",
      "rating": 4,
      "review": {"hidden": false, "text": "Works well on my E72.\nThe search is very fast.", "updated_at": "2026-12-04T10:00:00Z"}
    }
  ],
  "meta": {"page": 1, "per_page": 10, "total": 1, "total_pages": 1}
}
```

---

## 7. Recipes

**First start.** `GET /` to check the server and read the limits, then `GET /content-types` and `GET /platforms`
(cache both for an hour). Let the user pick the platform once, or map the device model to it, and send it with every
filtered request from then on.

**Browsing.** `GET /categories?type=apps&platform=s60v3` for the category list with counts, then
`GET /content?category=3&platform=s60v3&page=1` for its items. If the type's `show_categories` is `false`, go
straight to `GET /content?type=themes&platform=s60v3`.

**Search.** `GET /content?q=notes&platform=s60v3`. Add `type=` to search one type only.

**Item page.** `GET /content/{id}` (from the summary's `links.self`), then `links.related` for the row below it.
Load the icon and screenshots lazily; on slow links, only when the user scrolls to them. If the item has written
reviews, offer `links.reviews` below the description.

**Download.** Request `download.url`, read `Location` from the `302`, request that, and hand the file to the
installer. Check `download.external` first and warn the user when it's `true`.

**Update check.** List the installed apps' UIDs and versions (from the Symbian installer API), send them in batches
of up to 100 to `POST /updates` with the device's platform, and show the entries with `update_available: true`.

**What's new since last time.** Remember the `server_time` of your last check and send it as
`GET /content?updated_since=2026-11-01T12:00:00Z&platform=s60v3`. Remember: a newer `updated_at` means the item
changed, not necessarily that its version did.

**Logging in.** On launch, if a token is stored, `GET /me` with it: a `200` shows the user as logged in (and keeps
the token alive), a `401 invalid_token` means it's gone: drop it and show the login form. Log in with
`POST /auth/token`, sending the phone model as `device_name`, and store the token. To log out,
`DELETE /auth/token`, then drop the token.

**Registering.** `POST /auth/register`, then tell the user to open the link in the email. Logging in before that
gives `403 email_not_confirmed`; say so rather than "wrong password".

**Rating and reviews.** On the item page, `GET` the item's `links.rating` with the token to show the stars, `mine`
and your own review in `my_review`. When the user picks a value, `PUT` it there (or `POST` with
`X-HTTP-Method-Override: PUT`) and redraw from the answer. Send `review_text` to publish or change a written review,
`null` to clear it, or leave the key out to change only the stars. Load `links.reviews` for the public list; each row
has a `report_url` for reporting it.

**Error handling.** Parse the JSON body and switch on `error.code`. If the body isn't JSON (a proxy answered), fall
back to the HTTP status. A `404` on an item you had saved means it's gone or hidden: drop it from favourites.
