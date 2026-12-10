import hashlib
import os
import secrets
import stat
from contextlib import contextmanager
from copy import deepcopy
from functools import lru_cache
from datetime import datetime, timezone, timedelta

import bcrypt
import psycopg
from markdown import markdown
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from .config import CONTENT_DIR, DATABASE
from .reviews import normalize_text

# Each worker owns a pool; keep idle connections low and cap concurrent queries.
pool = ConnectionPool(min_size=1, max_size=4, kwargs={
    **DATABASE,
    # Without it, connecting to an unreachable host waits on the OS TCP timeout.
    "connect_timeout": 5,
    "row_factory": dict_row,
})


@contextmanager
def _cursor(cursor=None):
    """Yield cursor if given, else a cursor on a pooled connection that commits on leaving."""
    if cursor is not None:
        yield cursor
        return
    with pool.connection() as connection:
        with connection.cursor() as new_cursor:
            yield new_cursor


VALID_SORT_FIELDS = {
    "updated_at": {"column": "content.updated_at", "label": "Updated"},
    "created_at": {"column": "content.created_at", "label": "Created"},
    "id": {"column": "content.id", "label": "ID"},
    "title": {"column": "content.title", "label": "Title"},
    "rating": {"column": "rating", "label": "Rating"}
}


def _format_content(results):
    total = results[0]['total'] if results else 0

    for i, result in enumerate(results):
        result['category'] = {
            'id': result.pop('category_id'),
            'name': result.pop('category_name'),
            'type_id': result.pop('category_type_id'),
        }

        result['platforms'] = [
            {'id': platform[0], 'name': platform[1]}
            for platform in (result.pop('platforms') or [])
        ]

        result['screenshots'] = [
            f"{result['screenshot_prefix']}{n}.jpg"
            for n in range(1, result['screenshot_count'] + 1)
        ]

        result['content_type'] = get_content_type_by_id(
            result['category']['type_id']
        )

        result['rating'] = int(result['rating'])
        result.pop('total')
        results[i] = result

    return results, total


def get_item(content_id, include_hidden=False):
    if content_id is None:
        return None
    results, _ = get_content(content_id=content_id, include_hidden=include_hidden)
    return results[0] if results else None


def get_items(content_ids, platforms=None):
    """The visible items with these IDs, in the order given; platforms as in get_content()."""
    if not content_ids:
        return []
    content_ids = [int(content_id) for content_id in content_ids if content_id is not None]
    if not content_ids:
        return []
    results, _ = get_content(content_ids=content_ids, platforms=platforms)
    by_id = {row['id']: row for row in results}
    # Explicit ID lists retain their order and repeated IDs, as individual lookups did.
    return [deepcopy(by_id[content_id]) for content_id in content_ids if content_id in by_id]


def get_one_news(news_id):
    if news_id is None:
        return None
    results, _ = get_news(news_id=news_id)
    return results[0] if results else None


def get_content_type_by_id(type_id):
    return next((row for row in get_content_types() if row['id'] == type_id), None)


def get_content_type_by_name(name):
    return next((row for row in get_content_types() if row['name'] == name), None)


def get_content_type_by_prefix(prefix):
    return next((row for row in get_content_types() if row['prefix'] == prefix), None)


def get_category(category_id):
    if category_id is None:
        return None
    results = get_categories(category_id=category_id)
    return results[0] if results else None


def get_platform(platform_id):
    if platform_id is None:
        return None
    results = get_platforms(platform_id=platform_id)
    return results[0] if results else None


def prefix_in_use(prefix, cursor=None):
    query = "SELECT 1 FROM content WHERE screenshot_prefix = %s OR icon = %s LIMIT 1"
    with _cursor(cursor) as cursor:
        cursor.execute(query, [prefix, f"{prefix}.png"])
        return cursor.fetchone() is not None


def upload(title, category_id, publisher, version, icon, screenshot_prefix, screenshot_count, file=None,
           latest_url=None, description=None, addon_text=None, addon_file=None, uid=None, platforms=None,
           visible=True, cursor=None):
    """Insert a content row and its platforms; returns the row.

    With cursor, it runs in that cursor's transaction, so publishing a submission can
    insert the item and mark the submission approved in one commit.
    """
    query = """
        INSERT INTO content (
            title, file, latest_url, category_id, description, publisher,
            version, icon, screenshot_prefix, screenshot_count,
            addon_text, addon_file, uid, visible
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING *
    """
    params = (title, file, latest_url, category_id, description, publisher, version, icon, screenshot_prefix,
              screenshot_count, addon_text, addon_file, uid, visible)

    with _cursor(cursor) as cursor:
        cursor.execute(query, params)
        result = cursor.fetchone()

        if platforms:
            cursor.executemany(
                "INSERT INTO content_platforms (content_id, platform_id) VALUES (%s, %s)",
                [(result['id'], platform_id) for platform_id in platforms]
            )

    return result


def get_content(content_id=None, content_type_id=None, category_id=None, platforms=None, search=None, title=None, limit=None, offset=None, start=None, sort_by="updated_at", sort_order="DESC", exclude_content_id=None, random_order=False, content_ids=None, uid=None, updated_since=None,
                uids=None, include_hidden=False, visible=None):

    sort_fields = {key: value["column"] for key, value in VALID_SORT_FIELDS.items()}

    query = """
        SELECT
            content.*,
            category.name AS category_name,
            category.type_id AS category_type_id,
            content_platform_data.platforms,
            COALESCE(content_rating.rating, 0) AS rating,
            content_rating.rating_average,
            content_rating.rating_count,
            COUNT(*) OVER() AS total
        FROM content
        LEFT JOIN categories AS category ON content.category_id = category.id
        LEFT JOIN LATERAL (
            SELECT ARRAY_AGG(DISTINCT (platform.id, platform.name)) AS platforms
            FROM content_platforms
            JOIN platforms AS platform ON content_platforms.platform_id = platform.id
            WHERE content_platforms.content_id = content.id
        ) AS content_platform_data ON TRUE
        LEFT JOIN LATERAL (
            SELECT ROUND(AVG(ratings.rating)) AS rating,
                   AVG(ratings.rating) AS rating_average,
                   COUNT(*) AS rating_count
            FROM ratings
            WHERE ratings.content_id = content.id
        ) AS content_rating ON TRUE
    """

    # include_hidden is for admins only: everywhere else a hidden item doesn't exist.
    where_clauses = [] if include_hidden else ["content.visible = TRUE"]
    params = []

    if visible is not None:
        # With include_hidden, list only visible or only hidden items.
        where_clauses.append("content.visible = %s")
        params.append(visible)

    if platforms is not None:
        where_clauses.append("""
            (EXISTS (
                SELECT 1 FROM content_platforms cp2
                WHERE cp2.content_id = content.id
                AND cp2.platform_id = ANY(%s)
            ) OR NOT EXISTS (
                SELECT 1 FROM content_platforms cp3
                WHERE cp3.content_id = content.id
            ))
        """)
        params.append(platforms)

    if content_id is not None:
        where_clauses.append("content.id = %s")
        params.append(content_id)

    if content_ids is not None:
        where_clauses.append("content.id = ANY(%s)")
        params.append(content_ids)

    if exclude_content_id is not None:
        where_clauses.append("content.id <> %s")
        params.append(exclude_content_id)

    if content_type_id is not None:
        where_clauses.append("category.type_id = %s")
        params.append(content_type_id)

    if category_id is not None:
        where_clauses.append("content.category_id = %s")
        params.append(category_id)

    if search is not None:
        where_clauses.append("content.title ILIKE %s")
        # PostgreSQL LIKE uses backslash to escape pattern metacharacters.
        search = search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        params.append(f"%{search}%")

    if title is not None:
        where_clauses.append("content.title = %s")
        params.append(title)

    if start is not None:
        where_clauses.append("content.id >= %s")
        params.append(start)

    if uid is not None:
        # UIDs are stored as 0x plus 8 hex digits, in either case.
        where_clauses.append("lower(content.uid) = lower(%s)")
        params.append(uid)

    if uids is not None:
        # Several UIDs in one query, matched case-insensitively like uid.
        where_clauses.append("lower(content.uid) = ANY(%s)")
        params.append([value.lower() for value in uids])

    if updated_since is not None:
        where_clauses.append("content.updated_at > %s")
        params.append(updated_since)

    if where_clauses:
        query += " WHERE " + " AND ".join(where_clauses)

    sort_column = sort_fields.get(sort_by, "content.updated_at")
    sort_order = "DESC" if sort_order.upper() == "DESC" else "ASC"
    if random_order:
        query += " ORDER BY random()"
    else:
        query += f" ORDER BY {sort_column} {sort_order}"
        if sort_column != "content.id":
            query += ", content.id DESC"

    if limit is not None:
        query += " LIMIT %s"
        params.append(limit)

    if offset is not None:
        query += " OFFSET %s"
        params.append(offset)

    with pool.connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(query, params)
            return _format_content(cursor.fetchall())


def set_content_visible(content_id, visible, cursor=None):
    with _cursor(cursor) as cursor:
        cursor.execute("UPDATE content SET visible = %s WHERE id = %s", (visible, content_id))


# Columns editing.py may change through update_content.
CONTENT_EDIT_COLUMNS = (
    'title', 'category_id', 'publisher', 'version', 'description', 'latest_url', 'uid', 'addon_text',
)


def lock_content(cursor, content_id):
    """The raw content row with its platform IDs (sorted), locked until cursor's transaction ends; or None."""
    return get_content_row(cursor, content_id, for_update=True)


def get_content_row(cursor, content_id, *, for_update=False):
    query = "SELECT * FROM content WHERE id = %s"
    if for_update:
        query += " FOR UPDATE"
    cursor.execute(query, (content_id,))
    row = cursor.fetchone()
    if row:
        cursor.execute("SELECT platform_id FROM content_platforms WHERE content_id = %s ORDER BY platform_id",
                       (content_id,))
        row['platforms'] = [platform['platform_id'] for platform in cursor.fetchall()]
    return row


def update_content(content_id, values, platforms=None, cursor=None, *, names=None):
    """Set the given CONTENT_EDIT_COLUMNS and the platforms (a list, replacing the old ones).

    updated_at moves on even for a platforms-only change, since the update checks go by it.
    """
    unknown = set(values) - set(CONTENT_EDIT_COLUMNS)
    if unknown:
        raise ValueError(f"not editable content columns: {sorted(unknown)}")
    if names:
        unknown = set(names) - set(CONTENT_NAME_COLUMNS)
        if unknown:
            raise ValueError(f"not name columns: {sorted(unknown)}")
        values = {**values, **names}
    assignments = [f"{column} = %s" for column in values] + ["updated_at = NOW()"]
    with _cursor(cursor) as cursor:
        cursor.execute(f"UPDATE content SET {', '.join(assignments)} WHERE id = %s", [*values.values(), content_id])
        if platforms is not None:
            cursor.execute("DELETE FROM content_platforms WHERE content_id = %s", (content_id,))
            for platform_id in platforms:
                cursor.execute("INSERT INTO content_platforms (content_id, platform_id) VALUES (%s, %s)",
                               (content_id, platform_id))


# Name columns, by the slots that share them: a file name can be a main file and an extra file.
NAME_COLUMNS = {'files': ('file', 'addon_file'), 'icons': ('icon',), 'screenshots': ('screenshot_prefix',)}
_NAME_SELECT = ("SELECT id, title, visible, taken_down_at, file, addon_file, icon, latest_url, screenshot_prefix, "
                "screenshot_count FROM content")


def _name_condition(directory, names):
    columns = NAME_COLUMNS[directory]
    return " OR ".join(f"{column} = ANY(%s)" for column in columns), [list(names)] * len(columns)


def rows_using(directory, name, exclude_id=None, cursor=None):
    """id, title and taken_down_at of the items whose name columns for directory ('files', 'icons',
    'screenshots') hold name.

    For 'screenshots' the name is a screenshot prefix.
    """
    condition, params = _name_condition(directory, [name])
    query = f"SELECT id, title, taken_down_at FROM content WHERE ({condition})"
    if exclude_id is not None:
        query += " AND id <> %s"
        params.append(exclude_id)
    with _cursor(cursor) as cursor:
        cursor.execute(query + " ORDER BY id", params)
        return cursor.fetchall()


def lock_rows_using(cursor, content_id, directory, names):
    """Lock the item and every item using one of names in directory's columns, in id order (so two
    admins can't deadlock); returns their name columns keyed by id, or None when the item is gone.
    """
    condition, params = _name_condition(directory, [name for name in names if name])
    cursor.execute(f"{_NAME_SELECT} WHERE id = %s OR {condition} ORDER BY id FOR UPDATE", [content_id, *params])
    rows = {row['id']: row for row in cursor.fetchall()}
    return rows if content_id in rows else None


def lock_content_names(cursor, directory, names):
    """Serialize a repoint and post-commit deletion even when no item currently names the file."""
    for name in sorted(set(filter(None, names))):
        cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"{directory}/{name}",))


def lock_rows_sharing(cursor, content_id, names):
    """lock_rows_using() across directories: names is {directory: [name, ...]}."""
    conditions, params = ["id = %s"], [content_id]
    for directory, values in names.items():
        values = [value for value in values if value]
        if values:
            condition, extra = _name_condition(directory, values)
            conditions.append(condition)
            params += extra
    cursor.execute(f"{_NAME_SELECT} WHERE {' OR '.join(conditions)} ORDER BY id FOR UPDATE", params)
    rows = {row['id']: row for row in cursor.fetchall()}
    return rows if content_id in rows else None


def set_taken_down(cursor, content_id, reason):
    """Mark an item taken down with reason, and hide it; reason None restores it (still hidden)."""
    if reason is None:
        cursor.execute("UPDATE content SET taken_down_at = NULL, takedown_reason = NULL WHERE id = %s",
                       (content_id,))
    else:
        cursor.execute("UPDATE content SET visible = FALSE, taken_down_at = now(), takedown_reason = %s "
                       "WHERE id = %s", (reason, content_id))


CONTENT_NAME_COLUMNS = ('file', 'addon_file', 'icon', 'screenshot_prefix', 'screenshot_count')


def set_content_names(cursor, content_id, values):
    """Set name columns of one item (CONTENT_NAME_COLUMNS)."""
    unknown = set(values) - set(CONTENT_NAME_COLUMNS)
    if unknown:
        raise ValueError(f"not name columns: {sorted(unknown)}")
    assignments = ", ".join(f"{column} = %s" for column in values)
    cursor.execute(f"UPDATE content SET {assignments} WHERE id = %s", [*values.values(), content_id])


def rename_in_rows(cursor, directory, old, new):
    """Replace name old by new in every row's columns for directory; returns the changed rows' ids."""
    changed = set()
    for column in NAME_COLUMNS[directory]:
        cursor.execute(f"UPDATE content SET {column} = %s WHERE {column} = %s RETURNING id", (new, old))
        changed.update(row['id'] for row in cursor.fetchall())
    return sorted(changed)


def set_screenshot_count(cursor, prefix, count):
    """Set the screenshot count of every item using prefix; returns their ids."""
    cursor.execute("UPDATE content SET screenshot_count = %s WHERE screenshot_prefix = %s RETURNING id",
                   (count, prefix))
    return sorted(row['id'] for row in cursor.fetchall())


def touch_content(cursor, content_ids):
    """Move updated_at on, for items whose files changed under the same name."""
    cursor.execute("UPDATE content SET updated_at = NOW() WHERE id = ANY(%s)", (list(content_ids),))


def get_content_names():
    """id, title and the file name columns of every item, hidden ones too: for the missing-files check."""
    with pool.connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute("SELECT id, title, file, addon_file, icon, screenshot_prefix, screenshot_count, "
                           "taken_down_at FROM content")
            return cursor.fetchall()


def get_submissions_for_content(content_id):
    """The submissions an item came from (id, status, created_at, submitter's username), oldest first."""
    with pool.connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute("""
                SELECT submissions.id, submissions.status, submissions.created_at, users.username
                FROM submissions LEFT JOIN users ON users.id = submissions.user_id
                WHERE submissions.content_id = %s AND submissions.base IS NULL
                ORDER BY submissions.id
            """, (content_id,))
            return cursor.fetchall()


def get_uploader_emails(content_id, exclude_user_id=None):
    """The e-mail addresses of the users whose approved submissions an item came from."""
    with _cursor() as cursor:
        cursor.execute("""
            SELECT DISTINCT users.email FROM submissions JOIN users ON users.id = submissions.user_id
            WHERE submissions.content_id = %s AND submissions.status = 'approved'
              AND users.id IS DISTINCT FROM %s
            ORDER BY users.email
        """, (content_id, exclude_user_id))
        return [row['email'] for row in cursor.fetchall()]


def get_rating_distribution(content_id):
    """The number of ratings per star value (1-5) of a content item; stars nobody gave are left out."""
    with pool.connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT rating, COUNT(*) AS count FROM ratings WHERE content_id = %s GROUP BY rating",
                (content_id,)
            )
            return {row['rating']: row['count'] for row in cursor.fetchall()}


def get_legacy_content_id(old_id, content_type_id):

    with pool.connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT new_id FROM content_legacy WHERE old_id = %s AND type_id = %s",
                (old_id, content_type_id)
            )
            result = cursor.fetchone()
            return result['new_id'] if result else None


# A stars-only write leaves the written review, its date and its hold as they are.
KEEP_REVIEW = object()


def rate(rating, content_id, user_id, *, review_text=KEEP_REVIEW):
    """Set a user's stars, and create, replace or clear the review text the caller passes.

    review_text left at KEEP_REVIEW leaves the text alone; None or blank text clears it.
    The text date moves only when the normalized text changes, and a hold survives
    every write, so a hidden review stays hidden until an admin restores it.
    """
    keep = review_text is KEEP_REVIEW
    text = None if keep else normalize_text(review_text)

    with pool.connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute("""
                INSERT INTO ratings (content_id, rating, user_id, review_text, review_updated_at)
                VALUES (%s, %s, %s, %s, CASE WHEN %s::text IS NULL THEN NULL ELSE now() END)
                ON CONFLICT (content_id, user_id) DO UPDATE SET
                    rating = EXCLUDED.rating,
                    review_text = CASE WHEN %s THEN ratings.review_text ELSE EXCLUDED.review_text END,
                    review_updated_at = CASE
                        WHEN %s THEN ratings.review_updated_at
                        WHEN EXCLUDED.review_text IS NULL THEN NULL
                        WHEN ratings.review_text IS DISTINCT FROM EXCLUDED.review_text THEN now()
                        ELSE ratings.review_updated_at
                    END
            """, (content_id, rating, user_id, text, text, keep, keep))


def unrate(content_id, user_id):
    """Take a user's rating of an item back; nothing happens if there is none."""
    with _cursor() as cursor:
        cursor.execute("DELETE FROM ratings WHERE content_id = %s AND user_id = %s", (content_id, user_id))


def get_user_rating(content_id, user_id):
    """A user's rating (1-5) of an item, or None."""
    with _cursor() as cursor:
        cursor.execute("SELECT rating FROM ratings WHERE content_id = %s AND user_id = %s", (content_id, user_id))
        row = cursor.fetchone()
        return row['rating'] if row else None


def get_rating_entry(content_id, user_id):
    """The owner's rating row with its review fields, or None when there is no rating."""
    with _cursor() as cursor:
        cursor.execute("""
            SELECT rating, review_text, review_updated_at, review_hidden
            FROM ratings WHERE content_id = %s AND user_id = %s
        """, (content_id, user_id))
        return cursor.fetchone()


def get_user_ratings(user_id, offset, limit):
    """A page of a user's ratings of visible items, last changed first, and their total.

    Returns ([{'rating', 'updated_at', 'review_text', 'review_updated_at', 'review_hidden', 'item'}],
    total), item in get_content()'s shape.
    """
    with _cursor() as cursor:
        cursor.execute("""
            SELECT ratings.content_id, ratings.rating, ratings.updated_at, ratings.review_text,
                   ratings.review_updated_at, ratings.review_hidden, COUNT(*) OVER() AS total
            FROM ratings JOIN content ON content.id = ratings.content_id AND content.visible
            WHERE ratings.user_id = %s
            ORDER BY ratings.updated_at DESC, ratings.id DESC
            LIMIT %s OFFSET %s
        """, (user_id, limit, offset))
        rows = cursor.fetchall()
    if not rows:
        return [], 0

    items, _ = get_content(content_ids=[row['content_id'] for row in rows])
    by_id = {item['id']: item for item in items}
    # An item hidden since the first query is left out of the page.
    return [{'rating': row['rating'], 'updated_at': row['updated_at'], 'review_text': row['review_text'],
             'review_updated_at': row['review_updated_at'], 'review_hidden': row['review_hidden'],
             'item': by_id[row['content_id']]}
            for row in rows if row['content_id'] in by_id], rows[0]['total']


def get_public_reviews(content_id, offset, limit, *, review_id=None):
    """A page of an item's published reviews and their total, newest text edit first.

    Returns ([{'id', 'username', 'rating', 'text', 'updated_at'}], total). Hidden text and
    reviews of hidden items are left out; the row carries the public username only.
    Pass a review ID to look up that review under the same visibility rules.
    """
    review_filter = "AND ratings.id = %s" if review_id is not None else ""
    params = (content_id,) if review_id is None else (content_id, review_id)
    with _cursor() as cursor:
        cursor.execute(f"""
            SELECT ratings.id, users.username, ratings.rating, ratings.review_text AS text,
                   ratings.review_updated_at AS updated_at, COUNT(*) OVER() AS total
            FROM ratings
            JOIN content ON content.id = ratings.content_id AND content.visible
            JOIN users ON users.id = ratings.user_id
            WHERE ratings.content_id = %s AND ratings.review_text IS NOT NULL AND NOT ratings.review_hidden
            {review_filter}
            ORDER BY ratings.review_updated_at DESC, ratings.id DESC
            LIMIT %s OFFSET %s
        """, (*params, limit, offset))
        rows = cursor.fetchall()
    if not rows:
        return [], 0
    total = rows[0].pop('total')
    return rows, total


def get_admin_reviews(content_id, offset, limit):
    """A page of an item's written reviews, hidden ones too, newest text edit first, and their total.

    Returns ([{'id', 'username', 'rating', 'text', 'updated_at', 'hidden'}], total). Unlike the
    public collection, a hidden item's reviews are listed too: its edit page is where they're moderated.
    """
    with _cursor() as cursor:
        cursor.execute("""
            SELECT ratings.id, users.username, ratings.rating, ratings.review_text AS text,
                   ratings.review_updated_at AS updated_at, ratings.review_hidden AS hidden,
                   COUNT(*) OVER() AS total
            FROM ratings JOIN users ON users.id = ratings.user_id
            WHERE ratings.content_id = %s AND ratings.review_text IS NOT NULL
            ORDER BY ratings.review_updated_at DESC, ratings.id DESC
            LIMIT %s OFFSET %s
        """, (content_id, limit, offset))
        rows = cursor.fetchall()
    if not rows:
        return [], 0
    total = rows[0].pop('total')
    return rows, total


def get_admin_review(content_id, review_id):
    """One of an item's written reviews, hidden or not, or None."""
    with _cursor() as cursor:
        cursor.execute("""
            SELECT ratings.id, users.username, ratings.rating, ratings.review_text AS text,
                   ratings.review_updated_at AS updated_at, ratings.review_hidden AS hidden
            FROM ratings JOIN users ON users.id = ratings.user_id
            WHERE ratings.content_id = %s AND ratings.id = %s AND ratings.review_text IS NOT NULL
        """, (content_id, review_id))
        return cursor.fetchone()


def moderate_review(content_id, review_id, hidden, viewed_at, user_id):
    """Hide or restore one written review whose form saw the current text.

    viewed_at is the text edit date the form carried. Returns 'changed', 'unchanged',
    'stale' when the text changed since, or None when the item has no such written review.
    The moderation flag changes; the stars and the text edit date stay as they are.
    """
    with pool.connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute("""
                SELECT review_text, review_updated_at, review_hidden
                FROM ratings WHERE id = %s AND content_id = %s
                FOR UPDATE
            """, (review_id, content_id))
            row = cursor.fetchone()
            if not row or row['review_text'] is None:
                return None
            if viewed_at is None or row['review_updated_at'] != viewed_at:
                return 'stale'
            if row['review_hidden'] == hidden:
                return 'unchanged'
            cursor.execute("UPDATE ratings SET review_hidden = %s WHERE id = %s", (hidden, review_id))
            log(cursor, user_id, 'hide' if hidden else 'restore', content_id=content_id,
                changes={'review': review_id})
            return 'changed'


def increment_counter(content_id):

    with pool.connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute("""
                INSERT INTO content_stats (content_id, visited) VALUES (%s, 1)
                ON CONFLICT (content_id) DO UPDATE SET visited = content_stats.visited + 1
            """, (content_id,))


def get_categories(category_id=None, content_type_id=None, platform_id=None, only_with_content=False,
                   with_counts=False, platforms=None):
    """Categories ordered by type and name, each with its content_type.

    platforms is a list of platform IDs, content on any of which counts; platform_id
    is the same for one platform. Without with_counts, a platform filter lists only
    categories with visible content for it, as only_with_content does for any
    platform. With with_counts, each row gets content_count (visible items, on those
    platforms if given), and only only_with_content leaves out the empty ones.
    """
    where_clauses = []
    params = []

    if platform_id is not None:
        platforms = [platform_id]

    # Visible content of the category, on the platforms if given (untagged content runs anywhere).
    content_clause = """
        content.category_id = category.id
        AND content.visible = TRUE
    """
    content_params = []
    if platforms is not None:
        content_clause += """
            AND (EXISTS (
                SELECT 1 FROM content_platforms cp2
                WHERE cp2.content_id = content.id
                AND cp2.platform_id = ANY(%s)
            ) OR NOT EXISTS (
                SELECT 1 FROM content_platforms cp3
                WHERE cp3.content_id = content.id
            ))
        """
        content_params.append(platforms)

    query = """
        SELECT category.*,
               jsonb_build_object(
                   'id', content_types.id,
                   'name', content_types.name,
                   'prefix', content_types.prefix,
                   'show_categories', content_types.show_categories,
                   'show_icons', content_types.show_icons
               ) AS content_type
    """

    if with_counts:
        query += f"""
               , category_counts.content_count
            FROM categories AS category
            JOIN content_types ON category.type_id = content_types.id
            CROSS JOIN LATERAL (
                SELECT COUNT(*) AS content_count FROM content WHERE {content_clause}
            ) AS category_counts
        """
        params.extend(content_params)
        if only_with_content:
            where_clauses.append("category_counts.content_count > 0")
    else:
        query += """
            FROM categories AS category
            JOIN content_types ON category.type_id = content_types.id
        """
        if only_with_content or platforms is not None:
            where_clauses.append(f"EXISTS (SELECT 1 FROM content WHERE {content_clause})")
            params.extend(content_params)

    if category_id is not None:
        where_clauses.append("category.id = %s")
        params.append(category_id)

    if content_type_id is not None:
        where_clauses.append("category.type_id = %s")
        params.append(content_type_id)

    if where_clauses:
        query += " WHERE " + " AND ".join(where_clauses)

    query += " ORDER BY category.type_id ASC, category.name ASC"

    with pool.connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(query, params)
            return cursor.fetchall()


@lru_cache(maxsize=2)
def _get_reference_rows(table):
    # These tables change only during maintenance; restart workers to refresh.
    queries = {
        'platforms': "SELECT * FROM platforms ORDER BY name",
        'content_types': "SELECT * FROM content_types ORDER BY name ASC",
    }
    with pool.connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(queries[table])
            return cursor.fetchall()


def get_platforms(platform_id=None):
    rows = _get_reference_rows('platforms')
    if platform_id is not None:
        rows = [row for row in rows if row['id'] == platform_id]
    return deepcopy(rows)


def get_content_types():
    return deepcopy(_get_reference_rows('content_types'))


def render_markdown(text):
    """A news post's Markdown as HTML: the one call the public pages and the admin preview share."""
    return markdown(text)


def news_path(name):
    return os.path.join(CONTENT_DIR, "news", name)


@lru_cache(maxsize=128)
def _render_news(file_path, version):
    # version (inode, mtime, size) is part of the cache key, so edits invalidate rendered HTML. The inode
    # alone tells news.py's edits apart (each swaps in a new file), even two within one mtime tick.
    with open(file_path, "r", encoding="utf-8") as source:
        return render_markdown(source.read())


def get_news(news_id=None, limit=None, offset=None):
    """News, newest first, as (rows, total).

    Rows whose Markdown file is missing are left out, but total still counts them, so a
    page can come back short.
    """
    query = "SELECT *, COUNT(*) OVER() AS total FROM news"
    where_clauses = []
    params = []

    if news_id is not None:
        where_clauses.append("id = %s")
        params.append(news_id)

    if where_clauses:
        query += " WHERE " + " AND ".join(where_clauses)

    query += " ORDER BY news.created_at DESC, news.id DESC"

    if limit is not None:
        query += " LIMIT %s"
        params.append(limit)

    if offset is not None:
        query += " OFFSET %s"
        params.append(offset)

    with pool.connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(query, params)
            rows = cursor.fetchall()

    total = rows[0]['total'] if rows else 0
    results = []

    for row in rows:
        file_path = news_path(row['file'])

        try:
            file_stat = os.stat(file_path)
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(file_stat.st_mode):
            continue

        html_content = _render_news(file_path, (file_stat.st_ino, file_stat.st_mtime_ns, file_stat.st_size))

        results.append({
            'id': row['id'],
            'title': row['title'],
            'content': html_content,
            'created_at': row['created_at'],
            'updated_at': row['updated_at'],
            # RFC 1123, for the RSS feed and the templates.
            'date': row['created_at'].astimezone(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")
        })

    return results, total


def get_sitemap_entries():
    """IDs and timestamps for the sitemap, without get_content's aggregation.

    Returns (items, news): visible items with updated_at and whether they have
    screenshots, and news rows with updated_at. News whose file is missing is left
    out, as get_news does, since its page would be a 404.
    """
    with pool.connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute("""
                SELECT id, updated_at, screenshot_count > 0 AS has_screenshots
                FROM content
                WHERE visible = TRUE
                ORDER BY id
            """)
            items = cursor.fetchall()
            cursor.execute("SELECT id, file, updated_at FROM news ORDER BY id")
            news = cursor.fetchall()

    news = [row for row in news if os.path.isfile(news_path(row['file']))]
    return items, news


# The search index (wunderland/search_index.py)

# What the search index holds of a public item: its text, dates, sorted platform IDs
# and rounded rating (0 when unrated, as in get_content). Hidden, taken-down and
# deleted items have no row, so the index deletes them.
_SEARCH_ROW_SELECT = """
    SELECT content.id, content.title, content.publisher, content.description,
           content.created_at, content.updated_at,
           COALESCE((SELECT ARRAY_AGG(content_platforms.platform_id ORDER BY content_platforms.platform_id)
                     FROM content_platforms WHERE content_platforms.content_id = content.id),
                    '{}') AS platform_ids,
           COALESCE((SELECT ROUND(AVG(ratings.rating)) FROM ratings
                     WHERE ratings.content_id = content.id), 0)::integer AS rating
    FROM content
    WHERE content.visible = TRUE
"""


def search_index_ready():
    """Whether the search index is complete enough to answer searches."""
    with _cursor() as cursor:
        cursor.execute("SELECT ready FROM search_index_state")
        row = cursor.fetchone()
    return bool(row and row['ready'])


def set_search_index_ready(ready):
    with _cursor() as cursor:
        cursor.execute("UPDATE search_index_state SET ready = %s", (bool(ready),))


def get_search_queue(limit):
    """The oldest queued changes: dicts with content_id and revision, in revision order."""
    with _cursor() as cursor:
        cursor.execute("SELECT content_id, revision FROM search_queue ORDER BY revision LIMIT %s", (int(limit),))
        return cursor.fetchall()


def acknowledge_search_queue(entries):
    """Remove the given queue entries, but only where the revision is still the one read.

    An item changed again since then has a newer revision, which stays queued.
    """
    entries = list(entries)
    if not entries:
        return
    with _cursor() as cursor:
        cursor.execute("""
            DELETE FROM search_queue
            USING unnest(%s::integer[], %s::bigint[]) AS done (content_id, revision)
            WHERE search_queue.content_id = done.content_id AND search_queue.revision = done.revision
        """, ([int(entry['content_id']) for entry in entries], [int(entry['revision']) for entry in entries]))


def get_search_rows(content_ids):
    """The search rows of those of content_ids that are public, in ID order."""
    content_ids = [int(content_id) for content_id in content_ids]
    if not content_ids:
        return []
    with _cursor() as cursor:
        cursor.execute(_SEARCH_ROW_SELECT + " AND content.id = ANY(%s) ORDER BY content.id", (content_ids,))
        return cursor.fetchall()


def get_search_row_batch(after_id, limit):
    """Up to limit public search rows with IDs above after_id (None or 0 for the start), in ID order."""
    with _cursor() as cursor:
        cursor.execute(_SEARCH_ROW_SELECT + " AND content.id > %s ORDER BY content.id LIMIT %s",
                       (int(after_id or 0), int(limit)))
        return cursor.fetchall()



def get_search_queue_status():
    """How many items wait for the index, and the age in seconds of the oldest entry (None when empty)."""
    with _cursor() as cursor:
        cursor.execute("""
            SELECT count(*) AS queued, EXTRACT(EPOCH FROM now() - min(queued_at))::float AS oldest_queued_seconds
            FROM search_queue
        """)
        return cursor.fetchone()


# The session advisory lock that lets one index writer (the worker or a rebuild) run at a time.
SEARCH_WRITER_LOCK = 0x5755_4E44_5345_4152  # an arbitrary constant key


def connect_search_writer():
    """A connection of its own for the writer lock: outside the pool, so the session holding the
    lock is the one that releases it, and in autocommit, so it never holds a transaction open."""
    return psycopg.connect(**DATABASE, connect_timeout=5, autocommit=True, row_factory=dict_row)


def take_search_writer_lock(connection, wait=0):
    """Take the writer lock on connection, waiting up to wait seconds; returns whether it was taken.

    With wait, the request joins PostgreSQL's queue for the lock, and a later try (wait=0) by
    another session fails while it waits, so a busy worker can't keep a rebuild out.
    """
    if wait <= 0:
        return connection.execute("SELECT pg_try_advisory_lock(%s) AS taken",
                                  (SEARCH_WRITER_LOCK,)).fetchone()['taken']
    try:
        # A session lock outlives the transaction; the transaction only scopes lock_timeout.
        with connection.transaction():
            connection.execute("SELECT set_config('lock_timeout', %s, true)", (f"{max(1, round(wait * 1000))}ms",))
            connection.execute("SELECT pg_advisory_lock(%s)", (SEARCH_WRITER_LOCK,))
    except psycopg.errors.LockNotAvailable:
        return False
    return True


def release_search_writer_lock(connection):
    connection.execute("SELECT pg_advisory_unlock(%s)", (SEARCH_WRITER_LOCK,))

# Writing news (wunderland/news.py)

def get_news_admin(limit=None, offset=None):
    """Every news row, newest first, as (rows, total), each with file_missing; nothing is rendered."""
    with pool.connection() as connection, connection.cursor() as cursor:
        cursor.execute("""
            SELECT *, COUNT(*) OVER() AS total FROM news
            ORDER BY created_at DESC, id DESC
            LIMIT %s OFFSET %s
        """, (limit, offset or 0))
        rows = cursor.fetchall()
    for row in rows:
        row['file_missing'] = not os.path.isfile(news_path(row['file']))
    return rows, rows[0]['total'] if rows else 0


def get_news_row(news_id, cursor=None, lock=False):
    """The raw news row, or None; lock takes a row lock (needs the caller's cursor)."""
    with _cursor(cursor) as cursor:
        cursor.execute(f"SELECT * FROM news WHERE id = %s{' FOR UPDATE' if lock else ''}", (news_id,))
        return cursor.fetchone()


def count_news():
    with pool.connection() as connection, connection.cursor() as cursor:
        cursor.execute("SELECT COUNT(*) AS count FROM news")
        return cursor.fetchone()['count']


def next_news_id(cursor):
    """Take a news ID from the sequence before the row exists, so the file can be named after it."""
    cursor.execute("SELECT nextval('news_id_seq') AS id")
    return cursor.fetchone()['id']


def insert_news(cursor, news_id, title, file):
    cursor.execute("INSERT INTO news (id, title, file) VALUES (%s, %s, %s)", (news_id, title, file))
    return news_id


def update_news_title(cursor, news_id, title):
    cursor.execute("UPDATE news SET title = %s WHERE id = %s", (title, news_id))


def touch_news(cursor, news_id):
    """A no-op update, so the trigger moves updated_at when only the text changed."""
    cursor.execute("UPDATE news SET title = title WHERE id = %s", (news_id,))


def delete_news(cursor, news_id):
    cursor.execute("DELETE FROM news WHERE id = %s", (news_id,))


def news_file_in_use(cursor, file, except_id=None):
    cursor.execute("SELECT EXISTS (SELECT 1 FROM news WHERE file = %s AND id IS DISTINCT FROM %s) AS used",
                   (file, except_id))
    return cursor.fetchone()['used']


def generate_password(password):
    password = password.encode('utf-8')
    salt = bcrypt.gensalt()

    password_hash = bcrypt.hashpw(password, salt)
    return password_hash.decode('utf-8')


def get_user_by_id(user_id):
    query = "SELECT * FROM users WHERE id = %s"
    with pool.connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(query, [user_id])
            return cursor.fetchone()


def get_user_by_username(username):
    query = "SELECT * FROM users WHERE username = %s"
    with pool.connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(query, [username])
            return cursor.fetchone()


def get_user_by_email(email):
    query = "SELECT * FROM users WHERE email = %s"
    with pool.connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(query, [email])
            return cursor.fetchone()


def check_confirmation_token(confirmation_token):

    query = "SELECT * FROM users WHERE confirmation_token = %s"
    params = [confirmation_token]

    with pool.connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(query, params)
            return cursor.fetchone()


def confirm_user(user_id):

    query = "UPDATE users SET confirmed = TRUE, confirmation_token = NULL, confirmation_token_expires_at = NULL WHERE id = %s"
    params = [user_id]

    with pool.connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(query, params)


def register(email, password, username):

    confirmation_token = secrets.token_urlsafe(32)
    confirmation_token_expires_at = datetime.now(timezone.utc) + timedelta(hours=24)

    query = "INSERT INTO users (email, username, password, confirmed, confirmation_token, confirmation_token_expires_at) VALUES (%s, %s, %s, %s, %s, %s) RETURNING *"
    params = [email, username, generate_password(password), False, confirmation_token, confirmation_token_expires_at]

    with pool.connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(query, params)
            result = cursor.fetchone()

    if result:
        result.pop('password', None)

    return result


def delete_user(user_id):
    """Delete a user, with their drafts, and withdraw their pending submissions.

    Their other submissions stay, without a submitter, as the history of published
    content. The staged files left behind are swept by `flask clean`: the drafts'
    directories have no row any more, and withdrawn submissions expire.
    """
    with pool.connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute("DELETE FROM submissions WHERE user_id = %s AND status = 'draft'", (user_id,))
            cursor.execute("UPDATE submissions SET status = 'withdrawn' WHERE user_id = %s AND status = 'pending'",
                           (user_id,))
            cursor.execute("DELETE FROM users WHERE id = %s", (user_id,))


def change_password(user_id, password, current_token=None, current_api_token_id=None):
    """Set a new password and log out everywhere else; returns how many sessions and tokens were revoked.

    current_token (a web session) or current_api_token_id (an API token) is the one making the request,
    which stays logged in.
    """
    password_hash = generate_password(password)

    with pool.connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute("UPDATE users SET password = %s WHERE id = %s", (password_hash, user_id))
            # A reset link mailed before the change must not undo it.
            cursor.execute("DELETE FROM password_resets WHERE user_id = %s", (user_id,))
            return revoke_user_sessions(user_id, keep_session_token=current_token,
                                        keep_api_token_id=current_api_token_id, cursor=cursor)


# Password resets: the links "Forgot password?" mails. Like sessions, only the SHA-256 of a
# link's token is stored. A link works once, for PASSWORD_RESET_LIFETIME; a user has at most
# one, and gets no new one within PASSWORD_RESET_INTERVAL of the last, so the form can't be
# used to flood someone's inbox.
PASSWORD_RESET_LIFETIME = timedelta(hours=1)
PASSWORD_RESET_INTERVAL = timedelta(minutes=5)


def create_password_reset(user_id):
    """Replace user_id's reset link with a new one; returns its token, or None within PASSWORD_RESET_INTERVAL."""
    token = secrets.token_urlsafe(32)
    with _cursor() as cursor:
        # Locking the user makes two requests at once take turns, so only one link is made.
        cursor.execute("SELECT 1 FROM users WHERE id = %s FOR UPDATE", (user_id,))
        if cursor.fetchone() is None:
            return None
        cursor.execute("SELECT 1 FROM password_resets WHERE user_id = %s AND created_at > now() - %s",
                       (user_id, PASSWORD_RESET_INTERVAL))
        if cursor.fetchone() is not None:
            return None
        cursor.execute("DELETE FROM password_resets WHERE user_id = %s", (user_id,))
        cursor.execute("INSERT INTO password_resets (user_id, token_hash, expires_at) VALUES (%s, %s, now() + %s)",
                       (user_id, hash_token(token), PASSWORD_RESET_LIFETIME))
    return token


def password_reset_valid(token):
    """Whether token is a live reset link (of a confirmed user)."""
    with _cursor() as cursor:
        cursor.execute("""
            SELECT 1 FROM password_resets JOIN users ON users.id = password_resets.user_id
            WHERE password_resets.token_hash = %s AND password_resets.expires_at > now() AND users.confirmed
        """, (hash_token(token),))
        return cursor.fetchone() is not None


def delete_password_reset(token):
    """Take a reset link back, as when its email couldn't be sent."""
    with _cursor() as cursor:
        cursor.execute("DELETE FROM password_resets WHERE token_hash = %s", (hash_token(token),))


def reset_password(token, password):
    """Use up a reset link: set the password and log out everywhere; returns the user's ID, or None if the
    link is unknown, used or expired."""
    password_hash = generate_password(password)  # bcrypt is slow: before the transaction
    with _cursor() as cursor:
        # Deleting the row claims it, so a link sent twice at once works only once.
        cursor.execute("DELETE FROM password_resets WHERE token_hash = %s AND expires_at > now() RETURNING user_id",
                       (hash_token(token),))
        row = cursor.fetchone()
        if row is None:
            return None
        cursor.execute("UPDATE users SET password = %s WHERE id = %s AND confirmed", (password_hash, row['user_id']))
        if cursor.rowcount != 1:
            return None
        revoke_user_sessions(row['user_id'], cursor=cursor)
        return row['user_id']


def delete_expired_password_resets():
    """Delete expired reset links; returns how many."""
    with _cursor() as cursor:
        cursor.execute("DELETE FROM password_resets WHERE expires_at < now()")
        return cursor.rowcount


# Sessions and tokens: web sessions (the token in the login cookie) and API tokens (bearer
# tokens for native clients). Only the SHA-256 of a token is stored, so a database dump or
# backup holds no working login; the token itself is returned once and never read again.

def hash_token(token):
    """The SHA-256 of a session or API token, as stored in the database.

    The same bytes as Postgres sha256(convert_to(token, 'UTF8')), which migration 003 used.
    """
    return hashlib.sha256(token.encode('utf-8')).digest()


# A web session lasts SESSION_LIFETIME from login.
SESSION_LIFETIME = timedelta(days=30)


def create_session(user_id):
    """Create a web session for user_id; returns its token, for the cookie."""
    token = secrets.token_urlsafe(32)
    with _cursor() as cursor:
        cursor.execute("INSERT INTO sessions (user_id, token_hash, expires_at) VALUES (%s, %s, now() + %s)",
                       (user_id, hash_token(token), SESSION_LIFETIME))
    return token


def get_session(token):
    """The user of a live web session (id, username, email, role, user_id, expires_at), or None."""
    with _cursor() as cursor:
        cursor.execute("""
            SELECT users.id, users.username, users.email, users.role, sessions.user_id, sessions.expires_at
            FROM sessions JOIN users ON users.id = sessions.user_id
            WHERE sessions.token_hash = %s AND sessions.expires_at > now()
        """, (hash_token(token),))
        return cursor.fetchone()


def delete_session(token):
    """Log a web session out."""
    with _cursor() as cursor:
        cursor.execute("DELETE FROM sessions WHERE token_hash = %s", (hash_token(token),))


def delete_expired_sessions():
    """Delete expired web sessions; returns how many."""
    with _cursor() as cursor:
        cursor.execute("DELETE FROM sessions WHERE expires_at < now()")
        return cursor.rowcount


# An API token expires API_TOKEN_LIFETIME after it was last used: touch_api_token() pushes the expiry.
API_TOKEN_LIFETIME = timedelta(days=90)
_API_TOKEN_COLUMNS = "id, device_name, created_at, last_used_at, expires_at"


def create_api_token(user_id, device_name):
    """Create a token for user_id; returns (token, row). The token is not stored and can't be read again."""
    token = secrets.token_urlsafe(32)
    with _cursor() as cursor:
        cursor.execute(f"""
            INSERT INTO api_tokens (user_id, token_hash, device_name, expires_at)
            VALUES (%s, %s, %s, now() + %s)
            RETURNING {_API_TOKEN_COLUMNS}
        """, (user_id, hash_token(token), device_name, API_TOKEN_LIFETIME))
        return token, cursor.fetchone()


def get_api_token_user(token):
    """The user a live token belongs to, with token_id, last_used_at and expires_at; None if unknown or expired.

    touch_due says the token was last used over an hour ago, so touch_api_token() should push its expiry.
    """
    with _cursor() as cursor:
        cursor.execute("""
            SELECT users.id, users.username, users.email, users.role, users.created_at,
                   api_tokens.id AS token_id, api_tokens.last_used_at, api_tokens.expires_at,
                   api_tokens.last_used_at < now() - interval '1 hour' AS touch_due
            FROM api_tokens JOIN users ON users.id = api_tokens.user_id
            WHERE api_tokens.token_hash = %s AND api_tokens.expires_at > now()
        """, (hash_token(token),))
        return cursor.fetchone()


def touch_api_token(token_id):
    """Mark a token as used now and push its expiry to API_TOKEN_LIFETIME from now; returns the new expiry."""
    with _cursor() as cursor:
        cursor.execute("""
            UPDATE api_tokens SET last_used_at = now(), expires_at = now() + %s
            WHERE id = %s RETURNING expires_at
        """, (API_TOKEN_LIFETIME, token_id))
        row = cursor.fetchone()
        return row['expires_at'] if row else None


def get_api_tokens(user_id):
    """A user's live tokens, most recently used first."""
    with _cursor() as cursor:
        cursor.execute(f"""
            SELECT {_API_TOKEN_COLUMNS} FROM api_tokens
            WHERE user_id = %s AND expires_at > now()
            ORDER BY last_used_at DESC, id DESC
        """, (user_id,))
        return cursor.fetchall()


def revoke_api_token(token_id, user_id):
    """Delete one of user_id's tokens; False if user_id has no token with that ID."""
    with _cursor() as cursor:
        cursor.execute("DELETE FROM api_tokens WHERE id = %s AND user_id = %s", (token_id, user_id))
        return cursor.rowcount == 1


def revoke_user_sessions(user_id, keep_session_token=None, keep_api_token_id=None, cursor=None):
    """Delete a user's web sessions and API tokens, except the ones to keep; returns how many went."""
    keep_hash = hash_token(keep_session_token) if keep_session_token else None
    with _cursor(cursor) as cursor:
        cursor.execute("DELETE FROM sessions WHERE user_id = %s AND token_hash IS DISTINCT FROM %s",
                       (user_id, keep_hash))
        revoked = cursor.rowcount
        cursor.execute("DELETE FROM api_tokens WHERE user_id = %s AND id IS DISTINCT FROM %s",
                       (user_id, keep_api_token_id))
        return revoked + cursor.rowcount


def delete_expired_api_tokens():
    """Delete expired API tokens; returns how many."""
    with _cursor() as cursor:
        cursor.execute("DELETE FROM api_tokens WHERE expires_at < now()")
        return cursor.rowcount


def check_credentials(email, password):

    if len(password.encode('utf-8')) > 72:
        return None

    user = get_user_by_email(email)

    if not user or not bcrypt.checkpw(password.encode('utf-8'), user['password'].encode('utf-8')):
        return None

    return user


# Submissions: uploads waiting for review. Their files are staged under SUBMISSIONS_DIR
# (see uploads.py); these functions only keep the rows.

SUBMISSION_STATUSES = ('draft', 'pending', 'approved', 'rejected', 'withdrawn')
# Statuses that still hold staged files the user can change.
OPEN_STATUSES = ('draft', 'pending')

# Columns create_submission and update_submission may set.
SUBMISSION_FIELDS = (
    'title', 'category_id', 'description', 'publisher', 'version', 'uid', 'latest_url', 'addon_text', 'no_icon',
    'prefix', 'file_name', 'addon_file_name', 'submitter_note', 'reviewer_note',
)

_SUBMISSION_SELECT = """
    SELECT submissions.*,
           submitter.username AS submitter_name,
           submitter.email AS submitter_email,
           reviewer.username AS reviewer_name,
           category.name AS category_name,
           category.type_id AS category_type_id,
           COALESCE((
               SELECT ARRAY_AGG(platform_id ORDER BY platform_id)
               FROM submission_platforms WHERE submission_id = submissions.id
           ), '{}') AS platforms,
           (
               SELECT id FROM submission_files
               WHERE submission_id = submissions.id AND kind = 'icon'
           ) AS icon_file_id,
           published.icon AS published_icon,
           COUNT(*) OVER() AS total
    FROM submissions
    LEFT JOIN users AS submitter ON submitter.id = submissions.user_id
    LEFT JOIN users AS reviewer ON reviewer.id = submissions.reviewed_by
    LEFT JOIN categories AS category ON category.id = submissions.category_id
    LEFT JOIN content AS published ON published.id = submissions.content_id
"""


def _format_submission(row):
    row.pop('total', None)
    category_id = row['category_id']
    row['category'] = {
        'id': category_id,
        'name': row.pop('category_name'),
        'type_id': row.pop('category_type_id'),
    } if category_id is not None else None
    row['content_type'] = get_content_type_by_id(row['category']['type_id']) if row['category'] else None
    return row


def _check_fields(fields):
    unknown = set(fields) - set(SUBMISSION_FIELDS)
    if unknown:
        raise ValueError(f"not submission fields: {', '.join(sorted(unknown))}")


def _set_submission_platforms(cursor, submission_id, platforms):
    cursor.execute("DELETE FROM submission_platforms WHERE submission_id = %s", (submission_id,))
    if platforms:
        cursor.executemany(
            "INSERT INTO submission_platforms (submission_id, platform_id) VALUES (%s, %s)",
            [(submission_id, platform_id) for platform_id in dict.fromkeys(platforms)]
        )


def create_submission(user_id, fields, platforms=None, status='draft', cursor=None, *, content_id=None, base=None):
    """Insert a submission with the given SUBMISSION_FIELDS; returns its ID."""
    _check_fields(fields)
    columns = ['user_id', 'status', 'content_id', 'base', *fields]
    placeholders = ', '.join(['%s'] * len(columns))
    with _cursor(cursor) as cursor:
        cursor.execute(
            f"INSERT INTO submissions ({', '.join(columns)}) VALUES ({placeholders}) RETURNING id",
            [user_id, status, content_id, Jsonb(base) if base is not None else None, *fields.values()]
        )
        submission_id = cursor.fetchone()['id']
        _set_submission_platforms(cursor, submission_id, platforms)
    return submission_id


def get_open_update(user_id, content_id):
    with _cursor(None) as cursor:
        cursor.execute("""
            SELECT id FROM submissions
            WHERE user_id = %s AND content_id = %s AND base IS NOT NULL AND status IN ('draft', 'pending')
        """, (user_id, content_id))
        row = cursor.fetchone()
        return row['id'] if row else None


def get_submission(submission_id, cursor=None, for_update=False):
    """A submission with its category, platforms (IDs) and files, or None.

    files is {'file': row or None, 'addon': ..., 'icon': ..., 'screenshots': [rows by position]}.
    for_update locks the row until cursor's transaction ends; it needs a cursor.
    """
    if submission_id is None:
        return None
    if for_update and cursor is None:
        raise ValueError("for_update needs the cursor of the transaction that holds the lock")
    query = _SUBMISSION_SELECT + " WHERE submissions.id = %s"
    with _cursor(cursor) as cursor:
        if for_update:
            # FOR UPDATE can't lock rows of a query with a window function, so lock first.
            cursor.execute("SELECT 1 FROM submissions WHERE id = %s FOR UPDATE", (submission_id,))
        cursor.execute(query, (submission_id,))
        row = cursor.fetchone()
        if not row:
            return None
        cursor.execute(
            "SELECT * FROM submission_files WHERE submission_id = %s ORDER BY kind, position", (submission_id,))
        file_rows = cursor.fetchall()
    row = _format_submission(row)
    files = {'file': None, 'addon': None, 'icon': None, 'screenshots': []}
    for file_row in file_rows:
        if file_row['kind'] == 'screenshot':
            files['screenshots'].append(file_row)
        else:
            files[file_row['kind']] = file_row
    row['files'] = files
    return row


def lock_submission_state(cursor, submission_id):
    cursor.execute("SELECT status, updated_at FROM submissions WHERE id = %s FOR UPDATE", (submission_id,))
    return cursor.fetchone()


def lock_staging_directory(cursor, submission_id):
    """Keep cleanup away from staged files whose submission is still being created."""
    cursor.execute("SELECT pg_advisory_xact_lock(1, %s)", (submission_id,))


def staging_directory_is_orphaned(cursor, submission_id):
    cursor.execute("SELECT pg_try_advisory_xact_lock(1, %s) AS locked", (submission_id,))
    if not cursor.fetchone()['locked']:
        return False
    cursor.execute("SELECT 1 FROM submissions WHERE id = %s", (submission_id,))
    return cursor.fetchone() is None


def get_submissions(statuses=None, user_id=None, offset=None, limit=None, oldest_first=False):
    """Submissions without their files, newest first unless oldest_first, as (rows, total)."""
    where_clauses = []
    params = []
    if statuses is not None:
        where_clauses.append("submissions.status = ANY(%s)")
        params.append(list(statuses))
    if user_id is not None:
        where_clauses.append("submissions.user_id = %s")
        params.append(user_id)

    query = _SUBMISSION_SELECT
    if where_clauses:
        query += " WHERE " + " AND ".join(where_clauses)
    order = "ASC" if oldest_first else "DESC"
    query += f" ORDER BY submissions.created_at {order}, submissions.id {order}"
    if limit is not None:
        query += " LIMIT %s"
        params.append(limit)
    if offset is not None:
        query += " OFFSET %s"
        params.append(offset)

    with pool.connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(query, params)
            rows = cursor.fetchall()
    total = rows[0]['total'] if rows else 0
    return [_format_submission(row) for row in rows], total


def update_submission(submission_id, fields=None, platforms=None, status=None, reviewed_by=None, cursor=None):
    """Set the given SUBMISSION_FIELDS, the platforms (a list, replacing the old ones) and the status.

    reviewed_by also sets reviewed_at. Every update bumps updated_at through the trigger.
    """
    fields = dict(fields or {})
    _check_fields(fields)
    assignments = [f"{column} = %s" for column in fields]
    params = list(fields.values())
    if status is not None:
        assignments.append("status = %s")
        params.append(status)
    if reviewed_by is not None:
        assignments += ["reviewed_by = %s", "reviewed_at = NOW()"]
        params.append(reviewed_by)
    # A platforms-only change still counts as a change for the draft retention.
    assignments.append("updated_at = NOW()")
    with _cursor(cursor) as cursor:
        cursor.execute(f"UPDATE submissions SET {', '.join(assignments)} WHERE id = %s", [*params, submission_id])
        if platforms is not None:
            _set_submission_platforms(cursor, submission_id, platforms)


def set_content_id(submission_id, content_id, cursor=None):
    with _cursor(cursor) as cursor:
        cursor.execute("UPDATE submissions SET content_id = %s WHERE id = %s", (content_id, submission_id))


def touch_submission(cursor, submission_id):
    cursor.execute("UPDATE submissions SET updated_at = NOW() WHERE id = %s", (submission_id,))


def set_submission_file(submission_id, kind, position, token, original_name, size, sha256, uploaded_by,
                        cursor=None, *, live_name=None):
    """Put a staged or live file in its slot (kind, position), replacing what was there.

    Returns the token of the replaced file, whose staged copy the caller deletes, or None.
    """
    with _cursor(cursor) as cursor:
        cursor.execute("""
            SELECT token FROM submission_files
            WHERE submission_id = %s AND kind = %s AND position = %s
            FOR UPDATE
        """, (submission_id, kind, position))
        old = cursor.fetchone()
        cursor.execute("""
            INSERT INTO submission_files (submission_id, kind, position, token, original_name, size, sha256,
                                          uploaded_by, live_name)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (submission_id, kind, position) DO UPDATE SET
                token = EXCLUDED.token, original_name = EXCLUDED.original_name, size = EXCLUDED.size,
                sha256 = EXCLUDED.sha256, uploaded_by = EXCLUDED.uploaded_by, live_name = EXCLUDED.live_name,
                created_at = NOW()
        """, (submission_id, kind, position, token, original_name, size, sha256, uploaded_by, live_name))
        touch_submission(cursor, submission_id)
    return old['token'] if old else None


def next_screenshot_position(submission_id, cursor=None):
    with _cursor(cursor) as cursor:
        cursor.execute("""
            SELECT COALESCE(MAX(position), 0) + 1 AS position FROM submission_files
            WHERE submission_id = %s AND kind = 'screenshot'
        """, (submission_id,))
        return cursor.fetchone()['position']


def _renumber_screenshots(cursor, submission_id, file_ids):
    # Through negative positions, so no two rows ever share a slot.
    cursor.execute("""
        UPDATE submission_files SET position = -position
        WHERE submission_id = %s AND kind = 'screenshot'
    """, (submission_id,))
    cursor.executemany(
        "UPDATE submission_files SET position = %s WHERE id = %s AND submission_id = %s",
        [(position, file_id, submission_id) for position, file_id in enumerate(file_ids, 1)]
    )


def delete_submission_file(submission_id, file_id, cursor=None):
    """Remove a file from its slot, closing the gap in the screenshot numbering.

    Returns the removed row, whose staged copy the caller deletes, or None.
    """
    with _cursor(cursor) as cursor:
        cursor.execute("DELETE FROM submission_files WHERE id = %s AND submission_id = %s RETURNING *",
                       (file_id, submission_id))
        row = cursor.fetchone()
        if row and row['kind'] == 'screenshot':
            cursor.execute("""
                SELECT id FROM submission_files WHERE submission_id = %s AND kind = 'screenshot' ORDER BY position
            """, (submission_id,))
            _renumber_screenshots(cursor, submission_id, [r['id'] for r in cursor.fetchall()])
        if row:
            touch_submission(cursor, submission_id)
    return row


def move_screenshot(submission_id, file_id, offset, cursor=None):
    """Move a screenshot offset places (-1 up, 1 down); returns False if it can't move."""
    with _cursor(cursor) as cursor:
        submission = lock_submission_state(cursor, submission_id)
        if not submission or submission['status'] not in OPEN_STATUSES:
            return False
        cursor.execute("""
            SELECT id FROM submission_files WHERE submission_id = %s AND kind = 'screenshot'
            ORDER BY position FOR UPDATE
        """, (submission_id,))
        file_ids = [row['id'] for row in cursor.fetchall()]
        if file_id not in file_ids:
            return False
        index = file_ids.index(file_id)
        target = index + offset
        if not 0 <= target < len(file_ids):
            return False
        file_ids[index], file_ids[target] = file_ids[target], file_ids[index]
        _renumber_screenshots(cursor, submission_id, file_ids)
        touch_submission(cursor, submission_id)
    return True


def delete_submission_files(submission_id, cursor=None):
    """Forget every staged file of a submission (after its directory is removed)."""
    with _cursor(cursor) as cursor:
        cursor.execute("DELETE FROM submission_files WHERE submission_id = %s AND token IS NOT NULL",
                       (submission_id,))


def delete_submission(submission_id, cursor=None):
    with _cursor(cursor) as cursor:
        cursor.execute("DELETE FROM submissions WHERE id = %s", (submission_id,))


def count_submissions(statuses, user_id=None):
    query = "SELECT COUNT(*) AS count FROM submissions WHERE status = ANY(%s)"
    params = [list(statuses)]
    if user_id is not None:
        query += " AND user_id = %s"
        params.append(user_id)
    with pool.connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(query, params)
            return cursor.fetchone()['count']


def file_name_in_use(name, cursor=None):
    """Whether a content row already uses name as its main or add-on file."""
    with _cursor(cursor) as cursor:
        cursor.execute("SELECT 1 FROM content WHERE file = %s OR addon_file = %s LIMIT 1", (name, name))
        return cursor.fetchone() is not None


def get_submission_ids():
    """Every submission ID, for sweeping staged directories that have no row."""
    with pool.connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute("SELECT id FROM submissions")
            return {row['id'] for row in cursor.fetchall()}


def delete_stale_drafts(days):
    """Delete drafts unchanged for days; returns their IDs, whose staged files the caller removes."""
    with pool.connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute("""
                DELETE FROM submissions
                WHERE status = 'draft' AND updated_at < NOW() - make_interval(days => %s)
                RETURNING id
            """, (days,))
            return [row['id'] for row in cursor.fetchall()]


def get_expired_submissions(days):
    """IDs of submissions rejected or withdrawn more than days ago that still list staged files.

    Both are read-only, so updated_at is when the status last changed.
    """
    with pool.connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute("""
                SELECT id FROM submissions
                WHERE status IN ('rejected', 'withdrawn')
                  AND updated_at < NOW() - make_interval(days => %s)
                  AND EXISTS (SELECT 1 FROM submission_files
                              WHERE submission_id = submissions.id AND token IS NOT NULL)
            """, (days,))
            return [row['id'] for row in cursor.fetchall()]


# Admin log: one row per admin action, written in the transaction of the change it records.

LOG_ACTIONS = (
    'approve', 'reject', 'reopen', 'show', 'hide', 'edit', 'replace', 'rename', 'repoint', 'remove', 'screenshots',
    'takedown', 'restore', 'update', 'news_create', 'news_edit', 'news_delete',
)


def log(cursor, user_id, action, content_id=None, submission_id=None, changes=None, news_id=None):
    """Record an admin action. changes is a JSON-able dict: [old, new] per metadata field, or what a file action did."""
    if action not in LOG_ACTIONS:
        raise ValueError(f"unknown admin log action: {action!r}")
    cursor.execute(
        "INSERT INTO admin_log (user_id, content_id, submission_id, news_id, action, changes) "
        "VALUES (%s, %s, %s, %s, %s, %s)",
        (user_id, content_id, submission_id, news_id, action, Jsonb(changes) if changes is not None else None))


def get_log(content_id=None, submission_id=None, news_id=None, limit=20):
    """The newest log rows of an item, a submission or a news post (exactly one), with the admin's username."""
    given = [(column, value) for column, value in
             (('content_id', content_id), ('submission_id', submission_id), ('news_id', news_id)) if value is not None]
    if len(given) != 1:
        raise ValueError("give exactly one of content_id, submission_id and news_id")
    (column, value), = given
    with pool.connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(f"""
                SELECT admin_log.*, users.username
                FROM admin_log LEFT JOIN users ON users.id = admin_log.user_id
                WHERE admin_log.{column} = %s
                ORDER BY admin_log.created_at DESC, admin_log.id DESC
                LIMIT %s
            """, (value, limit))
            return cursor.fetchall()
