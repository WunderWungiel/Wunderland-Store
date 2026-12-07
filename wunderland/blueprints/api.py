import functools
import math
import os
import re
from datetime import datetime, timezone

from flask import Blueprint, current_app, g, jsonify, redirect, request
from werkzeug.exceptions import HTTPException

from .. import accounts, db
from .. import api_format as fmt
from ..config import config
from ..helpers import external_url_for, get_download_url, get_file_path, to_version

# JSON API for native clients, registered under /api/v1. It never uses the cookie
# session (see app.py): a user is known only from a Bearer token in Authorization,
# so there is no CSRF check either.
api = Blueprint('api', __name__)

# Requests are recognised by path rather than blueprint, because unknown /api/ URLs
# have no blueprint (or the legacy one, for /api/<number>) but must still get the
# JSON treatment.
API_PREFIX = '/api/'

API_VERSION = '1.0'
STORE_NAME = 'Wunderland Store'

PER_PAGE_MAX = 50
IDS_MAX = 50
SEARCH_MAX = 100
RELATED_DEFAULT = 10
RELATED_MAX = 20
# Every integer the API takes or returns fits in 32 bits (device parsers), and a
# bigger page would overflow OFFSET in Postgres.
INT_MAX = 2**31 - 1
SORT_ORDERS = {'asc': 'ASC', 'desc': 'DESC'}
BOOLEANS = {'true': True, 'false': False}
# ASCII digits only: str.isdigit() also accepts characters like '²' that int() rejects.
DIGITS = re.compile(r'[0-9]+')
# Stored UIDs are always 0x plus 8 hex digits.
UID = re.compile(r'0[xX][0-9a-fA-F]{8}')


class ApiError(HTTPException):
    """An error that carries its JSON envelope, so views and parsers can raise it."""

    def __init__(self, status, code, message, **details):
        body = {'error': {'status': status, 'code': code, 'message': message, 'details': details}}
        response = jsonify(body)
        response.status_code = status
        super().__init__(description=message, response=response)
        self.code = status


def api_error(status, code, message, **details):
    return ApiError(status, code, message, **details)


def invalid_parameter(name, message):
    return api_error(400, 'invalid_parameter', message, parameter=name)


def is_api_request():
    return request.path.startswith(API_PREFIX)


# Stable codes for the errors Werkzeug raises; the client switches on these.
ERROR_CODES = {
    400: 'bad_request',
    401: 'unauthorized',
    403: 'forbidden',
    404: 'not_found',
    405: 'method_not_allowed',
    409: 'conflict',
    413: 'payload_too_large',
    429: 'rate_limited',
    500: 'internal_error',
    503: 'service_unavailable',
}


def invalid_token():
    error = api_error(401, 'invalid_token', "the token is unknown, expired or revoked, or not a Bearer token")
    error.response.headers['WWW-Authenticate'] = 'Bearer error="invalid_token"'
    return error


def unauthorized():
    error = api_error(401, 'unauthorized', "this endpoint needs a token")
    error.response.headers['WWW-Authenticate'] = 'Bearer'
    return error


# Set by the method-override wrapper in app.py on a POST whose X-HTTP-Method-Override
# isn't PUT or DELETE. Reported here, so the error is the JSON envelope.
BAD_METHOD_OVERRIDE = 'wunderland.bad_method_override'


@api.before_app_request
def check_method_override():
    # App-wide, like finalize_response, and before routing errors are raised, so a bad
    # override is a 400 even where the URL or the method doesn't exist.
    if is_api_request() and BAD_METHOD_OVERRIDE in request.environ:
        raise api_error(400, 'bad_request', "X-HTTP-Method-Override must be PUT or DELETE")


@api.before_request
def load_token():
    """Set g.user and g.api_token_id from Authorization: Bearer <token>, or None without the header.

    A header that isn't a live Bearer token is an error rather than anonymous access, so a
    client never shows "logged in" to a server that treats it as a guest.
    """
    g.user = None
    g.api_token_id = None
    header = request.headers.get('Authorization')
    if header is None:
        return

    scheme, _, token = header.strip().partition(' ')
    token = token.strip()
    if scheme.lower() != 'bearer' or not token:
        raise invalid_token()
    user = db.get_api_token_user(token)
    if user is None:
        raise invalid_token()

    # Written at most once an hour, so reads don't all turn into writes.
    if user.pop('touch_due'):
        user['expires_at'] = db.touch_api_token(user['token_id']) or user['expires_at']
    g.user = user
    g.api_token_id = user['token_id']


def token_required(view):
    """401 unauthorized for a request without a token. Put it under @api.route(...)."""
    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        if g.get('user') is None:
            raise unauthorized()
        return view(*args, **kwargs)
    return wrapped


def error_response(e):
    """Turn any HTTPException raised under /api/ into the JSON error envelope.

    app.py calls this from its error handlers, which also see the requests that matched
    no route (those never reach the blueprint's own handlers).
    """
    if isinstance(e, ApiError):
        return e.get_response()

    status = e.code or 500
    code = ERROR_CODES.get(status, 'bad_request' if status < 500 else 'internal_error')
    # Werkzeug's descriptions are generic English text and never include the cause.
    response = api_error(status, code, e.description or e.name).get_response()
    # 405 must say which methods are allowed; 429 and 503 may carry Retry-After.
    for name in ('Allow', 'Retry-After'):
        value = dict(e.get_headers()).get(name)
        if value:
            response.headers[name] = value
    return response


# Cache-Control per endpoint, set with @cache(...) under @api.route(...). Endpoints
# without it are fetched again every time (lists, detail, news).
DEFAULT_CACHE = 'no-cache'


def cache(*directives, max_age=None):
    """Set the Cache-Control of a view's 200 responses, e.g. @cache('public', max_age=3600)."""
    value = ', '.join(directives + ((f'max-age={max_age}',) if max_age is not None else ()))

    def decorator(view):
        view.cache_control = value
        return view
    return decorator


@api.after_app_request
def finalize_response(response):
    # Registered app-wide so that unknown /api/ URLs, which have no blueprint, get it too.
    if not is_api_request():
        return response

    if response.mimetype == 'application/json':
        response.content_type = 'application/json; charset=utf-8'

    if response.status_code != 200:
        # Errors and redirects (downloads) may change at any time.
        response.headers['Cache-Control'] = 'no-store'
    else:
        view = current_app.view_functions.get(request.endpoint)
        cache_control = getattr(view, 'cache_control', DEFAULT_CACHE)
        # The answer may depend on the user (their rating, /me): never for a shared cache.
        # no-store (e.g. a response carrying a new token) is stricter, so it stays.
        if g.get('api_token_id') is not None and cache_control != 'no-store':
            cache_control = 'private, no-cache'
        response.headers['Cache-Control'] = cache_control
    response.vary.add('Authorization')

    # Every 401 says which scheme to use, whatever raised it.
    if response.status_code == 401 and 'WWW-Authenticate' not in response.headers:
        response.headers['WWW-Authenticate'] = 'Bearer'

    return response


# Werkzeug's request.args.get(type=int) falls back to the default on bad input. The
# API reports bad input instead, so every parser below reads the raw string.

def _arg(name, default=None):
    """Return the raw value of ?<name>=, or default; a parameter given more than once is an error.

    request.args.get() reads only the first value, which would silently ignore the others.
    """
    values = request.args.getlist(name)
    if len(values) > 1:
        raise invalid_parameter(name, f"{name} must be given only once")
    return values[0] if values else default


def _parse_int(name, value, minimum=1, maximum=INT_MAX):
    # int() refuses more than 4300 digits (leading zeros included), so the length is
    # checked first, without leading zeros so 007 stays valid.
    digits = value.lstrip('0') or '0'
    if not DIGITS.fullmatch(value) or len(digits) > len(str(maximum)) or not minimum <= int(digits) <= maximum:
        raise invalid_parameter(name, f"{name} must be an integer from {minimum} to {maximum}")
    return int(digits)


def _split_list(name, value):
    items = value.split(',')
    if not all(items):
        raise invalid_parameter(name, f"{name} must be a comma-separated list without empty items")
    return items


def parse_page():
    """Return (page, per_page, offset) from ?page= and ?per_page=."""
    page = _arg('page')
    page = 1 if page is None else _parse_int('page', page)

    per_page = _arg('per_page')
    if per_page is None:
        per_page = min(config['per_page'], PER_PAGE_MAX)
    else:
        per_page = _parse_int('per_page', per_page, maximum=PER_PAGE_MAX)

    # page * per_page stays far below Postgres' bigint OFFSET limit.
    return page, per_page, (page - 1) * per_page


def parse_platforms(name='platform'):
    """Return the list of platform IDs in ?platform=, or None for no filtering."""
    value = _arg(name)
    if value is None:
        return None

    platforms = _split_list(name, value)
    known = {platform['id'] for platform in db.get_platforms()}
    unknown = [platform for platform in platforms if platform not in known]
    if unknown:
        raise api_error(
            400, 'invalid_parameter', f"unknown platform: {', '.join(unknown)}", parameter=name, values=unknown
        )
    # Order and duplicates don't matter to the filter.
    return sorted(set(platforms))


def parse_sort():
    """Return (sort_by, sort_order) for db.get_content() from ?sort= and ?order=."""
    sort_by = _arg('sort', 'updated_at')
    if sort_by not in db.VALID_SORT_FIELDS:
        raise invalid_parameter('sort', f"sort must be one of: {', '.join(db.VALID_SORT_FIELDS)}")

    order = _arg('order', 'desc')
    if order not in SORT_ORDERS:
        raise invalid_parameter('order', f"order must be one of: {', '.join(SORT_ORDERS)}")

    return sort_by, SORT_ORDERS[order]


def parse_bool(name, default):
    value = _arg(name)
    if value is None:
        return default
    if value not in BOOLEANS:
        raise invalid_parameter(name, f"{name} must be true or false")
    return BOOLEANS[value]


def parse_ids(name='ids', maximum=IDS_MAX):
    """Return the list of IDs in ?ids=, in the given order with duplicates kept, or None."""
    value = _arg(name)
    if value is None:
        return None

    items = _split_list(name, value)
    if len(items) > maximum:
        raise invalid_parameter(name, f"{name} takes at most {maximum} IDs")
    return [_parse_int(name, item) for item in items]


def parse_timestamp(name):
    """Return the ISO 8601 timestamp in ?<name>= as an aware datetime in UTC, or None.

    The timestamp must carry a zone (Z or an offset): device clocks and zones are often
    wrong, and guessing one would silently shift the result.
    """
    value = _arg(name)
    if value is None:
        return None

    message = f"{name} must be an ISO 8601 timestamp with a zone, e.g. 2026-11-17T10:04:00Z"
    try:
        timestamp = datetime.fromisoformat(value)
    except ValueError:
        raise invalid_parameter(name, message) from None
    if timestamp.tzinfo is None:
        raise invalid_parameter(name, message)
    return timestamp.astimezone(timezone.utc)


def parse_content_type(name='type'):
    """Return the content type ID in ?<name>=, or None for no filtering."""
    value = _arg(name)
    if value is None:
        return None
    if db.get_content_type_by_id(value) is None:
        raise api_error(400, 'invalid_parameter', f"unknown content type: {value}", parameter=name, values=[value])
    return value


def parse_category(content_type_id):
    """Return the category ID in ?category=, or None; it must exist and belong to the type, if given."""
    value = _arg('category')
    if value is None:
        return None
    category_id = _parse_int('category', value)
    category = db.get_category(category_id)
    if category is None:
        raise api_error(400, 'invalid_parameter', f"unknown category: {category_id}", parameter='category')
    if content_type_id is not None and category['type_id'] != content_type_id:
        raise invalid_parameter('category', f"category {category_id} doesn't belong to type {content_type_id}")
    return category_id


def parse_search():
    """Return the trimmed title search in ?q=, or None."""
    value = _arg('q')
    if value is None:
        return None
    value = value.strip()
    if not value or len(value) > SEARCH_MAX:
        raise invalid_parameter('q', f"q must be 1 to {SEARCH_MAX} characters after trimming")
    return value


def parse_uid():
    """Return the Symbian UID in ?uid=, or None."""
    value = _arg('uid')
    if value is None:
        return None
    if not UID.fullmatch(value):
        raise invalid_parameter('uid', "uid must be 0x plus 8 hex digits, e.g. 0x2001C3A2")
    return value


JSON_BODY_MAX = 16 * 1024


def parse_json_body(max_size=JSON_BODY_MAX):
    """Return the request body as a dict: it must be a JSON object, else bad_request; 413 over max_size bytes.

    Any Content-Type is accepted: some device HTTP stacks can't set it. Report a bad field
    with invalid_parameter(<field name>, ...).
    """
    request.max_content_length = max_size
    body = request.get_json(force=True, silent=True)
    if not isinstance(body, dict):
        raise api_error(400, 'bad_request', 'the body must be a JSON object')
    return body


def body_string(body, name, required=True):
    """The string field <name> of a JSON body.

    Required, it must be a non-empty string; otherwise a string, or None when missing or null.
    """
    value = body.get(name)
    if value is None and not required:
        return None
    if not isinstance(value, str) or (required and not value):
        raise invalid_parameter(name, f"{name} must be a {'non-empty ' if required else ''}string")
    return value


def not_found(what):
    return api_error(404, 'not_found', f"{what} not found")


# Path IDs are 32-bit, like every integer the API takes (bigger ones would make Postgres fail).
ID = f'int(max={INT_MAX})'


# Endpoints.

def envelope(data):
    """A single resource or an unpaginated collection (reference data with a handful of rows)."""
    return jsonify({'data': data})


def page_envelope(data, page, per_page, total):
    total_pages = max(1, math.ceil(total / per_page))
    return jsonify({
        'data': data,
        'meta': {'page': page, 'per_page': per_page, 'total': total, 'total_pages': total_pages},
    })


def fetch_page(fetch):
    """Fetch the page that ?page= and ?per_page= ask for, as (rows, page, per_page, total).

    fetch(offset, limit) returns (rows, total). A page past the end comes back empty
    with the real total, so clients can stop at the first empty page.
    """
    page, per_page, offset = parse_page()
    rows, total = fetch(offset, per_page)
    # Past the end the query returns no rows, so it can't report the total either.
    if not rows and page > 1:
        _, total = fetch(0, 1)
    return rows, page, per_page, total


@api.route('/')
def index():
    # No DB access without a token, so it doubles as a cheap reachability check for clients.
    return envelope({
        'name': STORE_NAME,
        'api_version': API_VERSION,
        'server_time': fmt.iso(datetime.now(timezone.utc)),
        'per_page_default': min(config['per_page'], PER_PAGE_MAX),
        'per_page_max': PER_PAGE_MAX,
        'sort_fields': list(db.VALID_SORT_FIELDS),
        # Links are added here as their endpoints are built.
        'links': {
            'content_types': external_url_for('api.content_types'),
            'platforms': external_url_for('api.platforms'),
            'categories': external_url_for('api.categories'),
            'content': external_url_for('api.content'),
            # The web store's home page: the newest content of every type.
            'latest': external_url_for('api.content', sort='created_at'),
            'news': external_url_for('api.news'),
            'clients': external_url_for('api.clients'),
            # Accounts; me and my_ratings need a token.
            'token': external_url_for('api.auth_token'),
            'register': external_url_for('api.auth_register'),
            'password_reset': external_url_for('api.auth_password_reset'),
            'me': external_url_for('api.me'),
            'my_ratings': external_url_for('api.me_ratings'),
            'web': external_url_for('store.root'),
            # Web pages. A client that registers users shows the terms and privacy links first.
            'terms': external_url_for('store.terms'),
            'privacy': external_url_for('store.privacy'),
            'copyright': external_url_for('store.copyright'),
        },
    })


@api.route('/content-types')
@cache('public', max_age=3600)
def content_types():
    return envelope([fmt.content_type(row) for row in db.get_content_types()])


@api.route('/content-types/<type_id>')
@cache('public', max_age=3600)
def content_type_item(type_id):
    row = db.get_content_type_by_id(type_id)
    if row is None:
        raise not_found("content type")
    return envelope(fmt.content_type(row))


@api.route('/platforms')
@cache('public', max_age=3600)
def platforms():
    return envelope([fmt.platform(row) for row in db.get_platforms()])


@api.route('/platforms/<platform_id>')
@cache('public', max_age=3600)
def platform_item(platform_id):
    row = db.get_platform(platform_id)
    if row is None:
        raise not_found("platform")
    return envelope(fmt.platform(row))


@api.route('/categories')
@cache('public', max_age=3600)
def categories():
    rows = db.get_categories(
        content_type_id=parse_content_type(),
        platforms=parse_platforms(),
        only_with_content=parse_bool('non_empty', True),
        with_counts=True,
    )
    return envelope([fmt.category(row) for row in rows])


@api.route(f'/categories/<{ID}:category_id>')
@cache('public', max_age=3600)
def category_item(category_id):
    # content_count is over all platforms, or over ?platform= if given.
    rows = db.get_categories(category_id=category_id, platforms=parse_platforms(), with_counts=True)
    if not rows:
        raise not_found("category")
    return envelope(fmt.category(rows[0]))


def get_visible_item(content_id):
    """The visible content item, or a 404 (hidden items don't reveal that they exist)."""
    item = db.get_item(content_id)
    if item is None:
        raise not_found("content")
    return item


# Filters of /content that ?ids= can't be combined with (it ignores page and sort only).
CONTENT_FILTERS = ('type', 'category', 'platform', 'q', 'uid', 'updated_since')


@api.route('/content')
def content():
    ids = parse_ids()
    if ids is not None:
        combined = [name for name in CONTENT_FILTERS if name in request.args]
        if combined:
            raise invalid_parameter('ids', f"ids can't be combined with: {', '.join(combined)}")
        # Unknown and hidden IDs are left out; order and duplicates are kept.
        items = [fmt.content_summary(item) for item in db.get_items(ids)]
        return page_envelope(items, 1, max(1, len(items)), len(items))

    content_type_id = parse_content_type()
    filters = {
        'content_type_id': content_type_id,
        'category_id': parse_category(content_type_id),
        'platforms': parse_platforms(),
        'search': parse_search(),
        'uid': parse_uid(),
        'updated_since': parse_timestamp('updated_since'),
    }
    sort_by, sort_order = parse_sort()
    rows, page, per_page, total = fetch_page(lambda offset, limit: db.get_content(
        **filters, sort_by=sort_by, sort_order=sort_order, offset=offset, limit=limit))
    return page_envelope([fmt.content_summary(item) for item in rows], page, per_page, total)


@api.route(f'/content/<{ID}:content_id>')
def content_item(content_id):
    item = get_visible_item(content_id)
    data = fmt.content_detail(item)
    # As on the web item page, admins' views don't count. A HEAD isn't a view.
    if request.method == 'GET' and not (g.user and g.user['role'] == 'admin'):
        db.increment_counter(content_id)
    return envelope(data)


@api.route(f'/content/<{ID}:content_id>/related')
@cache('no-store')
def content_related(content_id):
    item = get_visible_item(content_id)
    limit = _arg('limit')
    limit = RELATED_DEFAULT if limit is None else _parse_int('limit', limit, maximum=RELATED_MAX)
    # As on the web item page: same category, random order, so it can't be paged.
    rows, _ = db.get_content(
        content_type_id=item['category']['type_id'],
        category_id=item['category']['id'],
        platforms=parse_platforms(),
        exclude_content_id=content_id,
        random_order=True,
        limit=limit,
    )
    return jsonify({'data': [fmt.content_summary(row) for row in rows], 'meta': {'total': len(rows)}})


@api.route(f'/content/<{ID}:content_id>/download')
def content_download(content_id):
    item = get_visible_item(content_id)
    # latest_url takes priority; a local file must exist, or the client gets a 404 page as the download.
    if not item['latest_url']:
        path = get_file_path(item)
        if not path or not os.path.isfile(path):
            raise not_found("file")
    # 302: Symbian download managers and Qt 4 clients follow it reliably.
    return redirect(get_download_url(item, external=True), 302)


def rating_response(content_id):
    """The rating object of a visible item, with the token user's own rating as mine."""
    item = get_visible_item(content_id)
    entry = db.get_rating_entry(content_id, g.user['id']) if g.user else None
    mine = entry['rating'] if entry else None
    return envelope(fmt.rating_detail(item, db.get_rating_distribution(content_id), mine, fmt.own_review(entry)))


@api.route(f'/content/<{ID}:content_id>/reviews')
def content_reviews(content_id):
    # Public text only, of visible items, newest text edit first.
    item = get_visible_item(content_id)
    rows, page, per_page, total = fetch_page(
        lambda offset, limit: db.get_public_reviews(content_id, offset, limit))
    return page_envelope([fmt.public_review(row, item) for row in rows], page, per_page, total)


@api.route(f'/content/<{ID}:content_id>/rating')
def content_rating(content_id):
    return rating_response(content_id)


@api.route(f'/content/<{ID}:content_id>/rating', methods=['PUT'])
@token_required
def content_rating_put(content_id):
    get_visible_item(content_id)
    body = parse_json_body()
    value = body.get('rating')
    # bool is an int in Python, and 4.0 or "4" isn't an integer to a client either.
    if type(value) is not int or not 1 <= value <= 5:
        raise invalid_parameter('rating', "rating must be an integer from 1 to 5")
    # No review_text key leaves the written review alone, as an older client expects;
    # null or blank clears it, and a string creates or replaces it.
    if 'review_text' in body:
        try:
            db.rate(value, content_id, g.user['id'], review_text=body['review_text'])
        except ValueError as error:
            raise invalid_parameter('review_text', str(error)) from None
    else:
        db.rate(value, content_id, g.user['id'])
    # The new aggregate too, so the client redraws without another request.
    return rating_response(content_id)


@api.route(f'/content/<{ID}:content_id>/rating', methods=['DELETE'])
@token_required
def content_rating_delete(content_id):
    get_visible_item(content_id)
    # Taking back a rating that doesn't exist gives the same answer.
    db.unrate(content_id, g.user['id'])
    return rating_response(content_id)


@api.route('/news')
def news():
    # Rows whose Markdown file is missing are left out but still counted, so a page may be short.
    rows, page, per_page, total = fetch_page(lambda offset, limit: db.get_news(offset=offset, limit=limit))
    return page_envelope([fmt.news(row) for row in rows], page, per_page, total)


@api.route(f'/news/<{ID}:news_id>')
def news_item(news_id):
    row = db.get_one_news(news_id)
    if row is None:
        raise not_found("news")
    return envelope(fmt.news(row))


@api.route('/clients')
def clients():
    # The web /download page: in config order, hidden and unknown IDs left out.
    return envelope([fmt.content_summary(item) for item in db.get_items(config['clients'])])


@api.route(f'/legacy/<prefix>/<{ID}:old_id>')
def legacy(prefix, old_id):
    # An old Ovi Store link (/applications/4242) as data, not a redirect: Qt 4 clients
    # don't follow redirects to JSON reliably.
    content_type = db.get_content_type_by_prefix(prefix)
    content_id = content_type and db.get_legacy_content_id(old_id, content_type['id'])
    if not content_id:
        raise not_found("legacy content")
    item = get_visible_item(content_id)
    return envelope({'content_id': item['id'], 'content': fmt.content_summary(item)})


UPDATES_MAX = 100
VERSION_MAX = 64
# Far above 100 entries of UID and version; nginx doesn't cap request bodies (uploads).
UPDATES_BODY_MAX = 64 * 1024
SYMBIAN_VERSION = re.compile(r'[0-9]+\.[0-9]+\([0-9]+\)')
DOTTED_VERSION = re.compile(r'[0-9]+(\.[0-9]+)*')


def parse_version(value):
    """A Symbian (1.02(3)) or dotted (1.2.3) version as a tuple of integers, or None."""
    value = value.strip()
    if SYMBIAN_VERSION.fullmatch(value):
        value = to_version(value)
    elif not DOTTED_VERSION.fullmatch(value):
        return None
    return tuple(int(part) for part in value.split('.'))


def compare_versions(stored, installed):
    """Return (update_available, comparison) for a stored and an installed version string.

    Numeric when both parse; trailing zeros don't count, so 1.2 equals 1.2.0. Otherwise
    the strings are compared for inequality, so the client says "different", not "newer".
    """
    stored_parts, installed_parts = parse_version(stored), parse_version(installed)
    if stored_parts is None or installed_parts is None:
        return stored.strip() != installed.strip(), 'string'
    length = max(len(stored_parts), len(installed_parts))
    stored_parts += (0,) * (length - len(stored_parts))
    installed_parts += (0,) * (length - len(installed_parts))
    return stored_parts > installed_parts, 'numeric'


def parse_updates_body():
    """Return (platforms, entries) from the JSON body of POST /updates.

    A body that isn't a JSON object with an "installed" list, or that lists too many
    entries, is a bad_request; one bad field is an invalid_parameter named by its path,
    e.g. installed[3].version, with 0-based indexes.
    """
    body = parse_json_body(UPDATES_BODY_MAX)
    if not isinstance(body.get('installed'), list):
        raise api_error(400, 'bad_request', 'the body must be a JSON object with an "installed" list')
    installed = body['installed']
    if len(installed) > UPDATES_MAX:
        raise api_error(400, 'bad_request', f'"installed" takes at most {UPDATES_MAX} entries')

    platforms = None
    platform_id = body.get('platform')
    if platform_id is not None:
        if not isinstance(platform_id, str) or db.get_platform(platform_id) is None:
            raise api_error(400, 'invalid_parameter', f"unknown platform: {platform_id}", parameter='platform')
        platforms = [platform_id]

    entries = []
    for index, entry in enumerate(installed):
        path = f'installed[{index}]'
        if not isinstance(entry, dict):
            raise invalid_parameter(path, f"{path} must be an object with uid and version")
        uid, version = entry.get('uid'), entry.get('version')
        if not isinstance(uid, str) or not UID.fullmatch(uid):
            raise invalid_parameter(f'{path}.uid', f"{path}.uid must be 0x plus 8 hex digits, e.g. 0x2001C3A2")
        if not isinstance(version, str) or not version.strip() or len(version) > VERSION_MAX:
            raise invalid_parameter(f'{path}.version', f"{path}.version must be a string of 1 to {VERSION_MAX} "
                                    "characters")
        entries.append((uid, version))
    return platforms, entries


@api.route('/updates', methods=['POST'])
@cache('no-store')
def updates():
    # The update check by UID, which is what an installed app knows. POST because the
    # list can be long; it changes nothing.
    platforms, entries = parse_updates_body()

    latest = {}
    if entries:
        rows, _ = db.get_content(uids=sorted({uid for uid, _ in entries}), platforms=platforms)
        # Newest first (the default sort), so the first row per UID is the most recently updated one.
        for row in rows:
            latest.setdefault(row['uid'].lower(), row)

    data = []
    for uid, version in entries:
        item = latest.get(uid.lower())
        # A blank stored version shows as null in content, so there is nothing to compare it with.
        if item is None or fmt.text(item['version']) is None:
            update_available, comparison = False, None
        else:
            update_available, comparison = compare_versions(item['version'], version)
        data.append({
            'uid': uid,
            'installed_version': version,
            'update_available': update_available,
            'comparison': comparison,
            'content': fmt.content_summary(item) if item else None,
        })
    return envelope(data)


# Accounts: logging in for a token, logging out, registering and resetting a password.

DEVICE_NAME_MAX = 64


def parse_device_name(body):
    """The trimmed device_name of a login, else the User-Agent cut to DEVICE_NAME_MAX, else None."""
    name = (body_string(body, 'device_name', required=False) or '').strip()
    if len(name) > DEVICE_NAME_MAX:
        raise invalid_parameter('device_name', f"device_name must be at most {DEVICE_NAME_MAX} characters")
    # Without one, /me/tokens still shows something to tell the devices apart.
    return name or request.headers.get('User-Agent', '').strip()[:DEVICE_NAME_MAX] or None


@api.route('/auth/token', methods=['POST'])
@cache('no-store')
def auth_token():
    body = parse_json_body()
    email = accounts.normalize_email(body_string(body, 'email'))
    password = body_string(body, 'password')
    device_name = parse_device_name(body)

    # The same answer for an unknown email and a wrong password.
    user = db.check_credentials(email, password)
    if user is None:
        raise api_error(401, 'invalid_credentials', "wrong email or password")
    # Only after the password check, so it doesn't tell strangers which emails are registered.
    if not user['confirmed']:
        raise api_error(403, 'email_not_confirmed', "the account isn't confirmed yet: follow the link in the "
                        "confirmation email")

    token, row = db.create_api_token(user['id'], device_name)
    return envelope({
        'token': token,
        'token_type': 'Bearer',
        'expires_at': fmt.iso(row['expires_at']),
        'user': fmt.user(user),
    })


@api.route('/auth/token', methods=['DELETE'])
@token_required
def auth_token_delete():
    db.revoke_api_token(g.api_token_id, g.user['id'])
    return envelope({'revoked': True})


@api.route('/auth/register', methods=['POST'])
@cache('no-store')
def auth_register():
    # The same checks and confirmation email as the web form (auth.register).
    body = parse_json_body()
    fields = {name: body_string(body, name) for name in ('email', 'username', 'password')}
    errors = accounts.validate_registration(**fields)
    if errors:
        field, message = errors[0]
        raise invalid_parameter(field, message)

    try:
        user = accounts.register(**fields)
    except accounts.AccountExists as error:
        raise api_error(409, 'conflict', f"the {error.field} is already taken", field=error.field) from None

    # The confirmation link stays a web page.
    confirm_url = external_url_for('auth.confirm', token=user['confirmation_token'])
    try:
        accounts.send_confirmation(user, confirm_url)
    except accounts.MailFailed:
        raise api_error(503, 'mail_unavailable', "the confirmation email couldn't be sent, so no account was "
                        "created; try again later") from None

    return envelope({'user': fmt.user(user), 'confirmation_required': True})


@api.route('/auth/password-reset', methods=['POST'])
@cache('no-store')
def auth_password_reset():
    # The same as the web form (auth.forgot_password): the link in the email is a web page, and the answer is
    # the same whether or not the email is registered.
    body = parse_json_body()
    email = body_string(body, 'email')
    if not accounts.normalize_email(email):
        raise invalid_parameter('email', "email must be a non-empty string")
    accounts.request_password_reset(email, lambda token: external_url_for('auth.reset_password', token=token))
    return envelope({'requested': True})


# The account of the token.

@api.route('/me')
@token_required
def me():
    # Clients call it on launch: it checks the token and pushes its expiry (load_token).
    return envelope(fmt.user(g.user))


@api.route('/me/password', methods=['POST'])
@token_required
@cache('no-store')
def me_password():
    body = parse_json_body()
    current_password = body_string(body, 'current_password')
    new_password = body_string(body, 'new_password')
    if accounts.password_too_long(new_password):
        raise invalid_parameter('new_password', accounts.PASSWORD_TOO_LONG)
    if not db.check_credentials(g.user['email'], current_password):
        raise api_error(401, 'invalid_credentials', "wrong current password")

    # Logs out every web session and every other token; this one keeps working.
    revoked = db.change_password(g.user['id'], new_password, current_api_token_id=g.api_token_id)
    return envelope({'changed': True, 'revoked_sessions': revoked})


@api.route('/me/ratings')
@token_required
def me_ratings():
    # Last changed first; ratings of hidden items are left out and not counted.
    rows, page, per_page, total = fetch_page(
        lambda offset, limit: db.get_user_ratings(g.user['id'], offset, limit))
    return page_envelope([fmt.user_rating(row) for row in rows], page, per_page, total)


@api.route('/me/tokens')
@token_required
def me_tokens():
    # The devices the user is logged in on: a handful of rows, so unpaginated.
    return envelope([fmt.api_token(row, g.api_token_id) for row in db.get_api_tokens(g.user['id'])])


@api.route(f'/me/tokens/<{ID}:token_id>', methods=['DELETE'])
@token_required
def me_token_delete(token_id):
    # Another user's token is a 404, like one that doesn't exist. Revoking the current
    # one is logging out.
    if not db.revoke_api_token(token_id, g.user['id']):
        raise not_found("token")
    return envelope({'revoked': True})
