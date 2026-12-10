import logging
import math
import os
import re
from urllib.parse import quote, urlencode, urlsplit

from flask import current_app, flash, has_request_context, redirect, request, url_for
from markupsafe import Markup, escape

from .config import CANONICAL_URL, CONTENT_DIR, LEGAL, config

logger = logging.getLogger(__name__)

# A Symbian UID as the store keeps it: 0x plus 8 hex digits, in either case.
UID = re.compile(r'0[xX][0-9a-fA-F]{8}')


def external_url_for(endpoint, **values):
    """Build a public URL on base_url's host, never the request's Host header.

    The store serves both HTTP (old Symbian devices that can't do modern TLS) and
    HTTPS, so inside a request the link keeps the scheme the visitor used, as
    passed on by the proxy. base_url's scheme applies only outside a request.
    """
    base = urlsplit(config['base_url'])
    scheme = request.scheme if has_request_context() else base.scheme
    adapter = current_app.url_map.bind(base.netloc, script_name=base.path or '/', url_scheme=scheme)
    return adapter.build(endpoint, values, force_external=True)


def canonical_url_for(endpoint, **values):
    """Build the URL search engines should index, on canonical_url's scheme and host.

    Unlike external_url_for, the scheme never follows the request, so a page fetched
    over HTTP still names its HTTPS address. Use it only for canonical links, og:url,
    the sitemap and structured data; emails, the feed and client links need
    external_url_for.
    """
    adapter = current_app.url_map.bind(CANONICAL_URL.netloc, script_name=CANONICAL_URL.path or '/',
                                       url_scheme=CANONICAL_URL.scheme)
    return adapter.build(endpoint, values, force_external=True)


def _positive_arg(name):
    value = request.args.get(name, type=int)
    return value if value is not None and value > 0 else None


# The query args each listing reads to pick what it shows. Every other page, and every
# other arg (sort, order, query, junk), is left out of its canonical URL.
CANONICAL_ARGS = {
    'store.content': ('category_id', 'page'),
    'store.reviews': ('page',),
    'store.root': ('page',),
    'store.news_list': ('page',),
}


def canonical_for_request():
    """The canonical URL of the current page, or None outside a matched route.

    Keeps the path and only the query args in CANONICAL_ARGS for its endpoint, with
    page left out on the first page, so every ordering of a listing points at one URL.
    """
    if not has_request_context() or request.url_rule is None:
        return None
    values = dict(request.view_args or {})
    for name in CANONICAL_ARGS.get(request.endpoint, ()):
        value = _positive_arg(name)
        if value and not (name == 'page' and value == 1):
            values[name] = value
    return canonical_url_for(request.endpoint, **values)


def og_image_for(item=None):
    """The canonical URL of a page's share image: the item's first screenshot, else its
    icon, else the store logo."""
    if item and item.get('screenshots'):
        return canonical_url_for('content', filename='screenshots/' + item['screenshots'][0])
    if item and item.get('icon'):
        return canonical_url_for('content', filename='icons/' + item['icon'])
    return canonical_url_for('static', filename='img/logo_wunderland.png')


def accepts_uploads(view):
    """Mark a view as taking uploads up to max_upload_size (app.limit_upload_size).

    Apply it below the access decorators: functools.wraps carries the mark up to them.
    """
    view.accepts_uploads = True
    return view


def report_mailto(item):
    """A mailto: link that starts a report of a published item to the legal contact address."""
    subject = f"Report: item {item['id']}, {item['title']}"
    body = (f"Item page: {canonical_url_for('store.item', content_id=item['id'])}\n\n"
            "What is wrong with it, and who you are (if you hold rights in it):\n")
    return f"mailto:{LEGAL['email']}?" + urlencode({'subject': subject, 'body': body}, quote_via=quote)


def review_report_mailto(item, review_id):
    """A mailto: link that starts a report of one written review to the legal contact address."""
    subject = f"Report: review {review_id} of item {item['id']}, {item['title']}"
    review_url = canonical_url_for('store.reviews', content_id=item['id'], review_id=review_id)
    body = (f"Review: {review_url}#review-{review_id}\n"
            f"Item page: {canonical_url_for('store.item', content_id=item['id'])}\n\n"
            "What is wrong with it, and who you are (if you hold rights in it):\n")
    return f"mailto:{LEGAL['email']}?" + urlencode({'subject': subject, 'body': body}, quote_via=quote)


def nl2br(text):
    """Escape text and turn its newlines into <br/> tags."""
    if not text:
        return text
    return Markup("<br/>").join(escape(line) for line in text.split("\n"))

def generate_pages(page, total_pages):

    return {
        'current': page,
        'next': page + 1 if page < total_pages else None,
        'previous': page - 1 if page > 1 else None,
        'total': total_pages
    }


# PostgreSQL's OFFSET is a bigint; a larger one is an error, not an empty page.
MAX_OFFSET = 2**63 - 1


def _redirect_to_page(page, message):
    flash(message, "danger")
    request_args = request.args.to_dict()
    request_args['page'] = page
    return redirect(url_for(request.endpoint, **request.view_args, **request_args))


def paginate(fetch, per_page=None):
    """Fetch the page that ?page= asks for.

    fetch(offset, limit) returns (rows, total). Returns (rows, pages, None), or
    (None, None, redirect) when the page is out of range. per_page defaults to the config's.
    """
    page = request.args.get('page', 1, type=int)
    per_page = per_page or config['per_page']

    if page < 1:
        return None, None, _redirect_to_page(1, "Invalid page. Redirected to the first page.")

    offset = (page - 1) * per_page
    rows, total = fetch(offset, per_page) if offset <= MAX_OFFSET else ([], 0)

    # Past the end the query returns no rows, so it can't report the total either.
    if not rows and page > 1:
        _, total = fetch(0, 1)

    total_pages = max(1, math.ceil(total / per_page))

    if page > total_pages:
        return None, None, _redirect_to_page(total_pages, "Invalid page. Redirected to the last page.")

    return rows, generate_pages(page, total_pages), None


def to_version(symbian_version):
    match = re.match(r"(\d+)\.(\d+)\((\d+)\)", symbian_version)
    if not match:
        logger.debug("Not a Symbian version string: %r", symbian_version)
        raise ValueError(f"Invalid Symbian version format: {symbian_version!r}")
    
    major, minor, patch = match.groups()
    if len(minor) == 2 and minor.startswith("0"):
        minor = minor[1]

    return f"{major}.{minor}.{patch}"

def to_symbian_version(version):
    parts = version.split(".")
    if len(parts) != 3:
        raise ValueError("Invalid version format")

    major, minor, patch = parts

    if len(minor) < 2:
        minor = minor.zfill(2)

    return f"{major}.{minor}({patch})"


def get_file_path(item):
    if not item['file']:
        return None
    return os.path.join(CONTENT_DIR, "files", item['file'])

def get_file_url(item, external=False):
    if not item['file']:
        return None
    builder = external_url_for if external else url_for
    return builder('content', filename=os.path.join("files", item['file']))

def add_page_urls(item):
    """Set the URLs item.html and images.html link to, for a published item.

    The admin preview sets the same keys to staged files instead (admin.preview_item).
    """
    item['icon_url'] = url_for('content', filename='icons/' + item['icon'])
    item['file_url'] = get_file_url(item)
    item['addon_url'] = url_for('content', filename='files/' + item['addon_file']) if item['addon_file'] else None
    item['screenshot_urls'] = [url_for('content', filename='screenshots/' + name) for name in item['screenshots']]
    item['page_url'] = url_for('store.item', content_id=item['id'])
    item['images_url'] = url_for('store.images', content_id=item['id'])
    item['rate_url'] = url_for('store.rate', content_id=item['id'])
    return item


def get_download_url(item, external=False):
    # Clients that take a single link get latest_url when set
    return item['latest_url'] or get_file_url(item, external)

def get_file_size(item):
    # Size of the local file only; a remote latest_url has no known size
    path = get_file_path(item)
    if not path:
        return None
    return os.path.getsize(path) if os.path.isfile(path) else 0
