"""Turn the dicts db.py returns into JSON API representations.

The blueprint stays thin: views fetch rows through db.py and pass them here, so the
SQL stays in db.py and the field names and formats of the API live in one place.

Every URL is absolute (external_url_for), so clients never build paths. Links to API
views use the endpoint names in API_ENDPOINTS; those views must exist before a
serializer that links to them runs, or Flask raises a BuildError.
"""
import os
from datetime import timezone
from decimal import ROUND_HALF_UP, Decimal

from .helpers import external_url_for, get_download_url, get_file_size, report_mailto, review_report_mailto

API_ENDPOINTS = {
    'content': 'api.content_item',
    'related': 'api.content_related',
    'rating': 'api.content_rating',
    'reviews': 'api.content_reviews',
    'download': 'api.content_download',
    'news': 'api.news_item',
}


def iso(value):
    """Format a timestamptz as ISO 8601 in UTC with a Z and no fractional seconds."""
    if value is None:
        return None
    return value.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def text(value):
    """Strip a string field, turn Windows line breaks into \\n, and turn an empty string into None."""
    if not isinstance(value, str):
        return value
    value = value.replace('\r\n', '\n').strip()
    return value or None


def _content_file_url(folder, filename):
    return external_url_for('content', filename=os.path.join(folder, filename))


def download(item):
    """The download block of a content item; latest_url takes priority over the local file."""
    external = bool(item['latest_url'])
    # The size of a local file says nothing about what latest_url serves, and
    # get_file_size() returns 0 for a missing file, which a client would show as "0 B".
    size = None if external else get_file_size(item) or None

    return {
        'url': external_url_for(API_ENDPOINTS['download'], content_id=item['id']),
        'direct_url': get_download_url(item, external=True),
        'size': size,
        'external': external,
    }


def rating(item):
    """The rating block of a content item.

    rounded is what the web UI's stars show and what sort=rating uses; average is the
    exact mean to one decimal, None when nobody has rated the item. It rounds half up on
    the Decimal Postgres returns, like Postgres ROUND, so 4.25 gives 4.3, not round()'s 4.2.
    """
    count = item['rating_count']
    average = None
    if count:
        average = float(Decimal(item['rating_average']).quantize(Decimal('0.1'), rounding=ROUND_HALF_UP))
    return {
        'average': average,
        'count': count,
        'rounded': item['rating'],
    }


def rating_detail(item, distribution, mine, my_review=None):
    """GET /content/{id}/rating: the rating block plus the number of ratings per star.

    distribution maps star values (1-5) to counts; missing stars count as 0. mine is
    the token user's rating, None when anonymous or not rated. my_review is the
    caller's written review (own_review), None when they have none.
    """
    return {
        'content_id': item['id'],
        **rating(item),
        'distribution': {str(star): distribution.get(star, 0) for star in range(1, 6)},
        'mine': mine,
        'my_review': my_review,
    }


def public_review(row, item):
    """A review in db.get_public_reviews()' shape: public fields and a report link."""
    return {
        'id': row['id'],
        'username': row['username'],
        'rating': row['rating'],
        'text': text(row['text']),
        'updated_at': iso(row['updated_at']),
        'report_url': review_report_mailto(item, row['id']),
    }


def own_review(row):
    """The caller's own review from a db.get_rating_entry()/get_user_ratings() row, or None.

    hidden says an admin is holding it back; its text and edit date are unchanged.
    """
    if row is None or row['review_text'] is None:
        return None
    return {
        'text': row['review_text'],
        'updated_at': iso(row['review_updated_at']),
        'hidden': row['review_hidden'],
    }


def user_rating(row):
    """A rating from db.get_user_ratings(): the stars, when they were last given, and the item."""
    return {
        'rating': row['rating'],
        'rated_at': iso(row['updated_at']),
        'review': own_review(row),
        'content': content_summary(row['item']),
    }


def content_type(row):
    return {
        'id': row['id'],
        'name': row['name'],
        'prefix': row['prefix'],
        'show_icons': row['show_icons'],
        'show_categories': row['show_categories'],
    }


def platform(row):
    return {'id': row['id'], 'name': row['name']}


def category(row):
    """A category from db.get_categories(); content_count is None unless with_counts was passed."""
    return {
        'id': row['id'],
        'name': row['name'],
        'type_id': row['type_id'],
        'content_count': row.get('content_count'),
    }


def content_summary(item):
    """A content item as list rows show it, from db.get_content()."""
    item_type = item['content_type']
    return {
        'id': item['id'],
        'title': text(item['title']),
        'content_type': {'id': item_type['id'], 'name': item_type['name']} if item_type else None,
        'category': {'id': item['category']['id'], 'name': item['category']['name']},
        'publisher': text(item['publisher']),
        'version': text(item['version']),
        # icon defaults to Store.png, a real file, so this is never None.
        'icon_url': _content_file_url('icons', item['icon']),
        'rating': rating(item),
        'platforms': sorted(item['platforms'], key=lambda p: p['name']),
        'download': download(item),
        'created_at': iso(item['created_at']),
        'updated_at': iso(item['updated_at']),
        'links': {
            'self': external_url_for(API_ENDPOINTS['content'], content_id=item['id']),
            'web': external_url_for('store.item', content_id=item['id']),
        },
    }


def content_detail(item):
    """GET /content/{id}: the summary plus description, uid, screenshots and addon."""
    data = content_summary(item)

    addon_text = text(item['addon_text'])
    addon_file = item['addon_file']
    addon = None
    if addon_text or addon_file:
        addon = {
            'text': addon_text,
            'url': _content_file_url('files', addon_file) if addon_file else None,
        }

    data.update({
        'description': text(item['description']),
        'uid': text(item['uid']),
        # Objects rather than strings, so width and height can be added later.
        'screenshots': [{'url': _content_file_url('screenshots', name)} for name in item['screenshots']],
        'addon': addon,
    })
    data['links'].update({
        'related': external_url_for(API_ENDPOINTS['related'], content_id=item['id']),
        'rating': external_url_for(API_ENDPOINTS['rating'], content_id=item['id']),
        'reviews': external_url_for(API_ENDPOINTS['reviews'], content_id=item['id']),
        # A mailto: link to the legal contact, as the web item page's "Report this item".
        'report': report_mailto(item),
    })
    return data


def user(row):
    """A user account: from the users table or db.get_api_token_user(), never with secrets."""
    return {
        'id': row['id'],
        'username': row['username'],
        'email': row['email'],
        'role': row['role'],
        'created_at': iso(row['created_at']),
    }


def api_token(row, current_token_id):
    """A token from db.get_api_tokens(); current marks the one making the request."""
    return {
        'id': row['id'],
        'device_name': row['device_name'],
        'created_at': iso(row['created_at']),
        'last_used_at': iso(row['last_used_at']),
        'expires_at': iso(row['expires_at']),
        'current': row['id'] == current_token_id,
    }


def news(row):
    """A news item from db.get_news(); body is the HTML the web UI shows."""
    return {
        'id': row['id'],
        'title': text(row['title']),
        'created_at': iso(row['created_at']),
        'body': row['content'],
        'links': {
            'self': external_url_for(API_ENDPOINTS['news'], news_id=row['id']),
            'web': external_url_for('store.news', news_id=row['id']),
        },
    }
