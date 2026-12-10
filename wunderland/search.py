"""The Meilisearch index of published items: its documents, its settings and an HTTP client.

PostgreSQL owns the catalog; the index is a disposable copy of the public fields, rebuilt from
it at will (wunderland/search_index.py). The website asks the index only for ordered content
IDs and renders the current database rows (fetch_web_results). Nothing here imports the rest
of the package at import time, so the unit tests (tests/test_search.py) need no config.yaml or
database.
"""

import json
import re
import unicodedata
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from http.client import HTTPException
from urllib.parse import urlsplit

from markdown import markdown

INDEX_NAME = 'wunderland_content'

# The deepest result the index will page to. A page starting at or past it is empty, so the
# paginator redirects to page one as it does for any page past the end.
MAX_TOTAL_HITS = 10000

# The web search waits this long for the engine before falling back to the database search;
# the indexer and rebuild talk to it in the background and can wait longer.
SEARCH_TIMEOUT = 0.5
WRITER_TIMEOUT = 5

# Web sort choices (db.VALID_SORT_FIELDS) and the document field each sorts on. ID breaks ties.
SORT_FIELDS = {
    'updated_at': 'updated_at',
    'created_at': 'created_at',
    'id': 'id',
    'title': 'title_sort',
    'rating': 'rating',
}

INDEX_SETTINGS = {
    'searchableAttributes': ['title', 'publisher', 'description'],
    'filterableAttributes': ['platform_ids', 'all_platforms'],
    'sortableAttributes': sorted(set(SORT_FIELDS.values())),
    # Searches read only IDs; the pages are rendered from PostgreSQL.
    'displayedAttributes': ['id'],
    # sort comes first, so an explicit sort orders every match rather than only breaking
    # relevance ties. With no sort (Relevance), the newest ID wins the remaining ties.
    'rankingRules': ['sort', 'words', 'typo', 'proximity', 'attributeRank', 'wordPosition', 'exactness',
                     'id:desc'],
    'typoTolerance': {'disableOnNumbers': True},
    'pagination': {'maxTotalHits': MAX_TOTAL_HITS},
}

# A search must match every query term (prefix and typo matches count). With sort ahead of
# words, "last" would mix partial matches in among full ones under an explicit sort.
MATCHING_STRATEGY = 'all'

ROLE_KEYS = {
    'search': 'MEILISEARCH_SEARCH_KEY',    # the website: searches only
    'index': 'MEILISEARCH_INDEX_KEY',      # search-index run and status: document writes, no index creation
    'rebuild': 'MEILISEARCH_REBUILD_KEY',  # search-index rebuild: also creates, deletes and configures the index
}
ROLE_TIMEOUTS = {'search': SEARCH_TIMEOUT, 'index': WRITER_TIMEOUT, 'rebuild': WRITER_TIMEOUT}

# The engine's API key for each role, scoped to the index. A key's value is derived from the master
# key and its UID, so these fixed UIDs give the same keys again after the engine loses its data.
# wunderland/search_keys.py creates them; operators who made them by hand used the same definitions.
_WRITE_ACTIONS = ['documents.add', 'documents.delete', 'indexes.get', 'tasks.get']
KEY_DEFINITIONS = {
    'search': {'uid': '83d5dd12-a9e1-48bb-a526-57c7c593728e', 'description': 'Wunderland website',
               'actions': ['search']},
    'index': {'uid': '16bcabc1-b3a7-407b-b821-1dddeacc2d81', 'description': 'Wunderland indexer',
              'actions': _WRITE_ACTIONS},
    'rebuild': {'uid': '46976896-9da3-4426-9161-03a74f9b2479', 'description': 'Wunderland rebuild',
                'actions': _WRITE_ACTIONS + ['indexes.create', 'indexes.delete', 'settings.update']},
}

_ENGINE_CODE = re.compile(r"[a-z0-9_]{1,64}")


class SearchConfigError(ValueError):
    """The MEILISEARCH_* environment is incomplete or invalid. Never contains a key."""


class SearchUnavailable(Exception):
    """The engine can't answer: code is the engine's error code, or one of connection, timeout,
    invalid_response and http_<status>. The text never contains the URL or a key."""

    def __init__(self, code, status=None):
        self.code = code
        self.status = status
        super().__init__(f"search engine unavailable ({code})" if status is None
                         else f"search engine unavailable ({code}, HTTP {status})")


def read_settings(environ):
    """The search settings from an environment mapping: url (None when unset or blank, which
    turns ranked search off), the three keys (None when unset or blank), and for each the file
    named by its variable with a _FILE suffix (None when unset), read only when the key is unset."""
    url = (environ.get('MEILISEARCH_URL') or '').strip() or None
    if url is not None:
        try:
            parts = urlsplit(url)
            parts.port
        except ValueError:
            parts = None
        if (parts is None or parts.scheme not in ('http', 'https') or not parts.hostname
                or parts.username is not None or parts.password is not None or parts.query or parts.fragment
                or '#' in url or '?' in url):
            raise SearchConfigError("MEILISEARCH_URL must be an HTTP(S) base URL without credentials, "
                                    "query or fragment")
        url = url.rstrip('/')
    settings = {'url': url}
    for role, variable in ROLE_KEYS.items():
        settings[role + '_key'] = (environ.get(variable) or '').strip() or None
        settings[role + '_key_file'] = (environ.get(variable + '_FILE') or '').strip() or None
    return settings


def _read_key_file(path):
    """The key in the file at path, or None when it is missing, unreadable or empty."""
    try:
        with open(path, encoding='utf-8') as file:
            return file.read().strip() or None
    except (OSError, UnicodeDecodeError):
        return None


def client_for(role, settings):
    """A MeiliClient with the key and timeout of role (search, index or rebuild).

    None for the website when no URL is set; the writers can't run without one.
    """
    if role not in ROLE_KEYS:
        raise ValueError(f"unknown search role: {role!r}")
    if settings['url'] is None:
        if role == 'search':
            return None
        raise SearchConfigError("set MEILISEARCH_URL to the search engine's address")
    key = settings[role + '_key']
    if key is None and settings.get(role + '_key_file'):
        key = _read_key_file(settings[role + '_key_file'])
    if key is None:
        raise SearchConfigError(f"set {ROLE_KEYS[role]} (or a readable {ROLE_KEYS[role]}_FILE) to use the "
                                "search engine at MEILISEARCH_URL")
    return MeiliClient(settings['url'], key, timeout=ROLE_TIMEOUTS[role])


_web_client = None


class _KeylessClient:
    """The website's client while ranked search is on but its key isn't there yet: every search
    falls back to the database."""

    def search_ids(self, *args, **kwargs):
        raise SearchUnavailable('no_key')


def web_client():
    """The website's search client, made on first use from the config; None when ranked search is off.

    Not at import: the indexer and rebuild import the app too, and have no search key. While there
    is no key, a client whose searches all fail, not kept, so a key file that appears later
    (written by the search-keys service) is picked up.
    """
    global _web_client
    if _web_client is None:
        from .config import SEARCH
        try:
            _web_client = client_for('search', SEARCH)
        except SearchConfigError:
            return _KeylessClient()
    return _web_client


def fetch_web_results(query, *, platform_id, offset, limit, sort, order):
    """(the visible database rows of one page of ranked results, in rank order, the engine's total).

    Raises SearchUnavailable when the page can't be trusted: no engine, an index that isn't
    ready, an engine error, or a hit that is no longer public or on platform_id. The caller
    then searches the database instead, for every page, never only this one.
    """
    from . import db

    client = web_client()
    if client is None:
        raise SearchUnavailable('not_configured')
    if not db.search_index_ready():
        raise SearchUnavailable('not_ready')
    ids, total = client.search_ids(query, offset=offset, limit=limit, platform_id=platform_id, sort=sort,
                                   order=order)
    rows = db.get_items(ids, platforms=[platform_id] if platform_id else None)
    if len(rows) != len(ids):
        # Hidden, deleted or moved off the platform since the index was written.
        raise SearchUnavailable('stale_hit')
    return rows, total


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # A redirect would carry the key to another address.
    def redirect_request(self, *args, **kwargs):
        return None


# No proxies from the environment either: the engine is on the private network.
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)


def urllib_transport(method, url, headers, body, timeout):
    """Send one request and return (status, body bytes); an HTTP error status is returned, not raised."""
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with _opener.open(request, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        with error:
            return error.code, error.read()


def _filter_string(value):
    """value as a double-quoted filter string, so nothing in it can end the value."""
    return '"' + value.replace('\\', '\\\\').replace('"', '\\"') + '"'


def _is_id(value):
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


class MeiliClient:
    """The few Meilisearch calls the store makes, on one index. Write calls return task IDs."""

    def __init__(self, url, api_key, *, timeout, index_name=INDEX_NAME, transport=urllib_transport):
        self.url = url.rstrip('/')
        self.api_key = api_key
        self.timeout = timeout
        self.index_name = index_name
        self.transport = transport

    def __repr__(self):
        return f"<MeiliClient index={self.index_name!r}>"

    def _request(self, method, path, body=None):
        headers = {'Authorization': f"Bearer {self.api_key}", 'Accept': 'application/json'}
        data = None
        if body is not None:
            headers['Content-Type'] = 'application/json'
            data = json.dumps(body, ensure_ascii=False).encode('utf-8')
        try:
            status, payload = self.transport(method, self.url + path, headers, data, self.timeout)
        except TimeoutError:
            raise SearchUnavailable('timeout') from None
        except urllib.error.URLError as error:
            code = 'timeout' if isinstance(error.reason, TimeoutError) else 'connection'
            raise SearchUnavailable(code) from None
        except (OSError, HTTPException):
            raise SearchUnavailable('connection') from None

        try:
            result = json.loads(payload)
        except ValueError:
            result = None
        if not 200 <= status < 300:
            code = result.get('code') if isinstance(result, dict) else None
            if not (isinstance(code, str) and _ENGINE_CODE.fullmatch(code)):
                code = f"http_{status}"
            raise SearchUnavailable(code, status)
        if result is None and payload.strip() != b'null':
            raise SearchUnavailable('invalid_response', status)
        return result

    def _task(self, method, path, body=None):
        result = self._request(method, path, body)
        task_id = result.get('taskUid') if isinstance(result, dict) else None
        if not (isinstance(task_id, int) and not isinstance(task_id, bool) and task_id >= 0):
            raise SearchUnavailable('invalid_response')
        return task_id

    def search_ids(self, query, *, offset, limit, platform_id, sort, order):
        """(content IDs in rank order, total matches) for one page of results.

        offset must be a multiple of limit (the store's pages); the total is capped at
        MAX_TOTAL_HITS, and a page at or past the cap is ([], 0). platform_id (text, as in the
        platforms table) keeps items for that platform and items with no platform rows. sort is
        a key of SORT_FIELDS, or None or 'relevance' for rank order; order is ASC or DESC.
        """
        if not _is_id(limit) or not isinstance(offset, int) or isinstance(offset, bool) or offset < 0 \
                or offset % limit:
            raise ValueError("offset and limit must be a page-aligned offset and a positive page size")
        body = {'q': query, 'page': offset // limit + 1, 'hitsPerPage': limit,
                'matchingStrategy': MATCHING_STRATEGY, 'attributesToRetrieve': ['id']}
        if platform_id is not None:
            if not isinstance(platform_id, str) or not platform_id:
                raise ValueError("platform_id must be a platform ID string")
            body['filter'] = f"platform_ids = {_filter_string(platform_id)} OR all_platforms = true"
        if sort not in (None, 'relevance'):
            if sort not in SORT_FIELDS:
                raise ValueError("unknown sort")
            direction = str(order).lower()
            if direction not in ('asc', 'desc'):
                raise ValueError("order must be ASC or DESC")
            body['sort'] = [f"{SORT_FIELDS[sort]}:{direction}"]
            if sort != 'id':
                body['sort'].append('id:desc')
        if offset >= MAX_TOTAL_HITS:
            return [], 0

        result = self._request('POST', f"/indexes/{self.index_name}/search", body)
        if not isinstance(result, dict):
            raise SearchUnavailable('invalid_response')
        found, total = result.get('hits'), result.get('totalHits')
        if not isinstance(found, list) or not isinstance(total, int) or isinstance(total, bool) \
                or len(found) > limit or (found and total < offset + len(found)) or total < 0:
            raise SearchUnavailable('invalid_response')
        ids = [hit.get('id') if isinstance(hit, dict) else None for hit in found]
        if not all(_is_id(content_id) for content_id in ids) or len(set(ids)) != len(ids):
            raise SearchUnavailable('invalid_response')
        return ids, total

    def create_index(self):
        return self._task('POST', "/indexes", {'uid': self.index_name, 'primaryKey': 'id'})

    def delete_index(self):
        return self._task('DELETE', f"/indexes/{self.index_name}")

    def set_settings(self, settings):
        return self._task('PATCH', f"/indexes/{self.index_name}/settings", settings)

    def replace_documents(self, documents):
        """Add documents, replacing whole any with the same ID."""
        return self._task('POST', f"/indexes/{self.index_name}/documents", list(documents))

    def delete_documents(self, ids):
        ids = list(ids)
        if not all(_is_id(content_id) for content_id in ids):
            raise ValueError("document IDs must be positive integers")
        return self._task('POST', f"/indexes/{self.index_name}/documents/delete-batch", ids)

    def get_task(self, task_id):
        if not isinstance(task_id, int) or isinstance(task_id, bool) or task_id < 0:
            raise ValueError("task_id must be a task number")
        task = self._request('GET', f"/tasks/{task_id}")
        if not isinstance(task, dict):
            raise SearchUnavailable('invalid_response')
        return task

    def ensure_key(self, role):
        """The value of role's API key (KEY_DEFINITIONS), creating the key if the engine lacks it.

        Needs the master key. An existing key is kept as it is.
        """
        definition = dict(KEY_DEFINITIONS[role], indexes=[self.index_name], expiresAt=None)
        try:
            result = self._request('POST', "/keys", definition)
        except SearchUnavailable as error:
            if error.code != 'api_key_already_exists':
                raise
            result = self._request('GET', f"/keys/{definition['uid']}")
        key = result.get('key') if isinstance(result, dict) else None
        if not isinstance(key, str) or not key:
            raise SearchUnavailable('invalid_response')
        return key

    def index_exists(self):
        try:
            self._request('GET', f"/indexes/{self.index_name}")
        except SearchUnavailable as error:
            if error.code == 'index_not_found':
                return False
            raise
        return True


# Documents

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_BLOCK_TAGS = {'address', 'article', 'aside', 'blockquote', 'br', 'dd', 'div', 'dl', 'dt', 'figcaption',
               'figure', 'footer', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'header', 'hr', 'li', 'ol', 'p',
               'pre', 'section', 'table', 'td', 'th', 'tr', 'ul'}
_HIDDEN_TAGS = {'script', 'style', 'template', 'noscript'}


class _TextExtractor(HTMLParser):
    """The text a browser would show for some HTML: no tags, attributes or scripts, entities decoded."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in _HIDDEN_TAGS:
            self.hidden += 1
        elif tag in _BLOCK_TAGS:
            self.parts.append(' ')

    def handle_endtag(self, tag):
        if tag in _HIDDEN_TAGS:
            self.hidden = max(0, self.hidden - 1)
        elif tag in _BLOCK_TAGS:
            self.parts.append(' ')

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def plain_text(source):
    """Markdown (and any HTML in it) as the plain text it displays, whitespace collapsed."""
    if source is None:
        return None
    extractor = _TextExtractor()
    extractor.feed(markdown(source))
    extractor.close()
    return ' '.join(''.join(extractor.parts).split())


def title_sort_key(title):
    """The Title sort key: NFKC-normalized, case-folded, whitespace collapsed.

    The engine compares these strings lexically, code point by code point, so the order can
    differ from the PostgreSQL collation the database search sorts titles with.
    """
    return ' '.join(unicodedata.normalize('NFKC', title or '').casefold().split())


def _microseconds(value):
    """A timestamp as microseconds since the Unix epoch, UTC; a naive one is taken as UTC."""
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return (value - _EPOCH) // timedelta(microseconds=1)


def make_document(row):
    """The index document for a search row (db.get_search_rows): public catalog fields only."""
    platform_ids = sorted(str(platform_id) for platform_id in row.get('platform_ids') or [])
    return {
        'id': int(row['id']),
        'title': row['title'],
        'publisher': row.get('publisher'),
        'description': plain_text(row.get('description')),
        'platform_ids': platform_ids,
        # An item without platform rows runs on every platform.
        'all_platforms': not platform_ids,
        'title_sort': title_sort_key(row['title']),
        'created_at': _microseconds(row.get('created_at')),
        'updated_at': _microseconds(row.get('updated_at')),
        'rating': int(row.get('rating') or 0),
    }
