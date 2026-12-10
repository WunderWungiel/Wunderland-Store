"""Unit tests for the Meilisearch adapter (wunderland/search.py), with a fake HTTP transport.

Run from the repo root: python -m unittest tests.test_search
They need no config.yaml, database or search engine.
"""

import contextlib
import io
import json
import os
import stat
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from wunderland import search, search_keys

URL = "http://search.internal:7700"
KEY = "secret-search-key-123"
DOCUMENT_FIELDS = {'id', 'title', 'publisher', 'description', 'platform_ids', 'all_platforms',
                   'title_sort', 'created_at', 'updated_at', 'rating'}


class FakeTransport:
    """Records requests and answers each with the next queued (status, body) or exception."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests = []

    def __call__(self, method, url, headers, body, timeout):
        self.requests.append({'method': method, 'url': url, 'headers': headers, 'timeout': timeout,
                              'body': None if body is None else json.loads(body)})
        response = self.responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        status, payload = response
        return status, payload if isinstance(payload, bytes) else json.dumps(payload).encode()


def client(*responses, timeout=0.5, index_name=search.INDEX_NAME):
    transport = FakeTransport(*responses)
    return search.MeiliClient(URL, KEY, timeout=timeout, index_name=index_name, transport=transport), transport


def hits(*ids, total=None):
    return 200, {'hits': [{'id': content_id} for content_id in ids],
                 'totalHits': len(ids) if total is None else total}


def error(status, code):
    return status, {'message': f"engine said {code} for {KEY}", 'code': code, 'type': 'invalid_request',
                    'link': 'https://docs.meilisearch.com/errors#' + code}


class SearchIdsTest(unittest.TestCase):

    def test_request_shape(self):
        meili, transport = client(hits(5, 3, total=42))
        self.assertEqual(meili.search_ids("  snake  ", offset=40, limit=20, platform_id=None,
                                          sort=None, order=None), ([5, 3], 42))
        request, = transport.requests
        self.assertEqual(request['method'], 'POST')
        self.assertEqual(request['url'], URL + "/indexes/wunderland_content/search")
        self.assertEqual(request['headers']['Authorization'], "Bearer " + KEY)
        self.assertEqual(request['headers']['Content-Type'], "application/json")
        self.assertEqual(request['timeout'], 0.5)
        self.assertEqual(request['body'], {
            'q': "  snake  ", 'page': 3, 'hitsPerPage': 20, 'matchingStrategy': 'all',
            'attributesToRetrieve': ['id'],
        })

    def test_first_page_probe_uses_numbered_pages(self):
        meili, transport = client(hits(total=0))
        self.assertEqual(meili.search_ids("x", offset=0, limit=1, platform_id=None, sort=None, order=None), ([], 0))
        self.assertEqual((transport.requests[0]['body']['page'], transport.requests[0]['body']['hitsPerPage']), (1, 1))

    def test_platform_filter_includes_unrestricted_items(self):
        meili, transport = client(hits(1))
        meili.search_ids("x", offset=0, limit=10, platform_id='s60v5', sort=None, order=None)
        self.assertEqual(transport.requests[0]['body']['filter'], 'platform_ids = "s60v5" OR all_platforms = true')

    def test_platform_filter_quotes_the_platform_id(self):
        # Platform IDs are text; quoted and escaped, any ID stays one value.
        for platform_id, quoted in (('7 OR 1 = 1', '"7 OR 1 = 1"'), ('a"b\\c', '"a\\"b\\\\c"')):
            with self.subTest(platform_id=platform_id):
                meili, transport = client(hits(1))
                meili.search_ids("x", offset=0, limit=10, platform_id=platform_id, sort=None, order=None)
                self.assertEqual(transport.requests[0]['body']['filter'],
                                 f"platform_ids = {quoted} OR all_platforms = true")

    def test_sorts(self):
        cases = [
            ('updated_at', 'DESC', ["updated_at:desc", "id:desc"]),
            ('created_at', 'asc', ["created_at:asc", "id:desc"]),
            ('title', 'ASC', ["title_sort:asc", "id:desc"]),
            ('rating', 'desc', ["rating:desc", "id:desc"]),
            ('id', 'ASC', ["id:asc"]),
            ('id', 'DESC', ["id:desc"]),
        ]
        for sort, order, expected in cases:
            with self.subTest(sort=sort, order=order):
                meili, transport = client(hits(1))
                meili.search_ids("x", offset=0, limit=10, platform_id=None, sort=sort, order=order)
                self.assertEqual(transport.requests[0]['body']['sort'], expected)

    def test_relevance_sends_no_sort(self):
        for sort in (None, 'relevance'):
            meili, transport = client(hits(1))
            meili.search_ids("x", offset=0, limit=10, platform_id=None, sort=sort, order='DESC')
            self.assertNotIn('sort', transport.requests[0]['body'])

    def test_rejects_unlisted_inputs_without_a_request(self):
        bad = [
            dict(sort='title; DROP', order='ASC'),
            dict(sort='description', order='ASC'),
            dict(sort='id', order='sideways'),
            dict(platform_id=True),
            dict(platform_id=7),
            dict(platform_id=''),
            dict(offset=5, limit=10),
            dict(offset=-10, limit=10),
            dict(offset=0, limit=0),
            dict(offset=0, limit=True),
        ]
        for overrides in bad:
            with self.subTest(**{key: repr(value) for key, value in overrides.items()}):
                meili, transport = client()
                arguments = dict(offset=0, limit=10, platform_id=None, sort=None, order=None)
                arguments.update(overrides)
                with self.assertRaises(ValueError):
                    meili.search_ids("x", **arguments)
                self.assertEqual(transport.requests, [])

    def test_offset_at_or_past_the_cap_is_empty_without_a_request(self):
        meili, transport = client()
        self.assertEqual(meili.search_ids("x", offset=search.MAX_TOTAL_HITS, limit=20, platform_id=None,
                                          sort=None, order=None), ([], 0))
        self.assertEqual(meili.search_ids("x", offset=search.MAX_TOTAL_HITS + 20, limit=20, platform_id=None,
                                          sort=None, order=None), ([], 0))
        self.assertEqual(transport.requests, [])

    def test_last_page_below_the_cap_is_asked(self):
        meili, transport = client(hits(1, total=search.MAX_TOTAL_HITS))
        meili.search_ids("x", offset=search.MAX_TOTAL_HITS - 20, limit=20, platform_id=None, sort=None, order=None)
        self.assertEqual(transport.requests[0]['body']['page'], search.MAX_TOTAL_HITS // 20)

    def test_invalid_responses(self):
        cases = {
            'not json': (200, b"<html>gateway</html>"),
            'not an object': (200, [1, 2]),
            'no hits': (200, {'totalHits': 1}),
            'hits not a list': (200, {'hits': {'id': 1}, 'totalHits': 1}),
            'hit not an object': (200, {'hits': [1], 'totalHits': 1}),
            'string id': (200, {'hits': [{'id': "1"}], 'totalHits': 1}),
            'float id': (200, {'hits': [{'id': 1.0}], 'totalHits': 1}),
            'bool id': (200, {'hits': [{'id': True}], 'totalHits': 1}),
            'missing id': (200, {'hits': [{}], 'totalHits': 1}),
            'non-positive id': (200, {'hits': [{'id': 0}], 'totalHits': 1}),
            'duplicate id': (200, {'hits': [{'id': 4}, {'id': 4}], 'totalHits': 2}),
            'no total': (200, {'hits': []}),
            'negative total': (200, {'hits': [], 'totalHits': -1}),
            'string total': (200, {'hits': [], 'totalHits': "3"}),
            'bool total': (200, {'hits': [], 'totalHits': False}),
            'total below the page': (200, {'hits': [{'id': 1}, {'id': 2}], 'totalHits': 1}),
            'more hits than asked': (200, {'hits': [{'id': n} for n in range(1, 12)], 'totalHits': 11}),
        }
        for name, response in cases.items():
            with self.subTest(name):
                meili, _ = client(response)
                with self.assertRaises(search.SearchUnavailable) as caught:
                    meili.search_ids("x", offset=0, limit=10, platform_id=None, sort=None, order=None)
                self.assertEqual(caught.exception.code, 'invalid_response')

    def test_engine_errors_are_safe(self):
        cases = [
            (error(404, 'index_not_found'), 'index_not_found'),
            (error(403, 'invalid_api_key'), 'invalid_api_key'),
            (error(401, 'missing_authorization_header'), 'missing_authorization_header'),
            ((502, b"Bad gateway"), 'http_502'),
            ((500, {'code': 7}), 'http_500'),
            ((503, {'code': 'has spaces in it'}), 'http_503'),
            (ConnectionRefusedError(f"refused {URL} {KEY}"), 'connection'),
            (TimeoutError(), 'timeout'),
            (OSError("network is down"), 'connection'),
        ]
        for response, code in cases:
            with self.subTest(code):
                meili, _ = client(response)
                with self.assertRaises(search.SearchUnavailable) as caught:
                    meili.search_ids("x", offset=0, limit=10, platform_id=None, sort=None, order=None)
                self.assertEqual(caught.exception.code, code)
                text = str(caught.exception) + repr(caught.exception)
                self.assertNotIn(KEY, text)
                self.assertNotIn("search.internal", text)
                # Tracebacks must not show the transport's own exception, which can name the host.
                self.assertIsNone(caught.exception.__cause__)
                self.assertTrue(caught.exception.__context__ is None or caught.exception.__suppress_context__)


class WriteMethodsTest(unittest.TestCase):

    def test_requests_and_task_ids(self):
        cases = [
            (lambda meili: meili.create_index(), 'POST', "/indexes", {'uid': 'wunderland_content', 'primaryKey': 'id'}),
            (lambda meili: meili.delete_index(), 'DELETE', "/indexes/wunderland_content", None),
            (lambda meili: meili.set_settings(search.INDEX_SETTINGS), 'PATCH',
             "/indexes/wunderland_content/settings", search.INDEX_SETTINGS),
            (lambda meili: meili.replace_documents([{'id': 1}, {'id': 2}]), 'POST',
             "/indexes/wunderland_content/documents", [{'id': 1}, {'id': 2}]),
            (lambda meili: meili.delete_documents([3, 4]), 'POST',
             "/indexes/wunderland_content/documents/delete-batch", [3, 4]),
        ]
        for call, method, path, body in cases:
            with self.subTest(path=path, method=method):
                meili, transport = client((202, {'taskUid': 81, 'status': 'enqueued'}), timeout=5)
                self.assertEqual(call(meili), 81)
                request, = transport.requests
                self.assertEqual((request['method'], request['url'], request['body']), (method, URL + path, body))
                self.assertEqual(request['headers']['Authorization'], "Bearer " + KEY)
                self.assertEqual(request['timeout'], 5)

    def test_index_name_is_used(self):
        meili, transport = client((202, {'taskUid': 1}), index_name="test_abc")
        meili.delete_documents([1])
        self.assertEqual(transport.requests[0]['url'], URL + "/indexes/test_abc/documents/delete-batch")

    def test_bad_task_ids(self):
        for payload in ({}, {'taskUid': "1"}, {'taskUid': True}, {'taskUid': -1}, [1]):
            with self.subTest(payload=payload):
                meili, _ = client((202, payload))
                with self.assertRaises(search.SearchUnavailable) as caught:
                    meili.delete_documents([1])
                self.assertEqual(caught.exception.code, 'invalid_response')

    def test_missing_index_write(self):
        meili, _ = client(error(404, 'index_not_found'))
        with self.assertRaises(search.SearchUnavailable) as caught:
            meili.replace_documents([{'id': 1}])
        self.assertEqual((caught.exception.code, caught.exception.status), ('index_not_found', 404))

    def test_get_task(self):
        task = {'uid': 9, 'status': 'failed', 'error': {'code': 'index_not_found'}}
        meili, transport = client((200, task))
        self.assertEqual(meili.get_task(9), task)
        self.assertEqual((transport.requests[0]['method'], transport.requests[0]['url']), ('GET', URL + "/tasks/9"))
        meili, _ = client((200, [task]))
        with self.assertRaises(search.SearchUnavailable):
            meili.get_task(9)
        meili, transport = client()
        with self.assertRaises(ValueError):
            meili.get_task("9/../keys")
        self.assertEqual(transport.requests, [])

    def test_index_exists(self):
        meili, transport = client((200, {'uid': 'wunderland_content', 'primaryKey': 'id'}))
        self.assertTrue(meili.index_exists())
        self.assertEqual((transport.requests[0]['method'], transport.requests[0]['url']),
                         ('GET', URL + "/indexes/wunderland_content"))
        meili, _ = client(error(404, 'index_not_found'))
        self.assertFalse(meili.index_exists())
        meili, _ = client(error(403, 'invalid_api_key'))
        with self.assertRaises(search.SearchUnavailable):
            meili.index_exists()

    def test_document_ids_are_checked(self):
        meili, transport = client()
        for ids in (["1"], [True], [0], [1.5]):
            with self.assertRaises(ValueError):
                meili.delete_documents(ids)
        self.assertEqual(transport.requests, [])

    def test_base_url_path_is_kept(self):
        transport = FakeTransport((200, {'uid': 'x'}))
        meili = search.MeiliClient("https://example.test/meili/", KEY, timeout=5, transport=transport)
        meili.index_exists()
        self.assertEqual(transport.requests[0]['url'], "https://example.test/meili/indexes/wunderland_content")


class IndexSettingsTest(unittest.TestCase):

    def test_settings(self):
        settings = search.INDEX_SETTINGS
        self.assertEqual(search.INDEX_NAME, 'wunderland_content')
        self.assertEqual(settings['searchableAttributes'], ['title', 'publisher', 'description'])
        self.assertEqual(set(settings['filterableAttributes']), {'platform_ids', 'all_platforms'})
        self.assertEqual(set(settings['sortableAttributes']),
                         {'updated_at', 'created_at', 'id', 'title_sort', 'rating'})
        self.assertEqual(settings['displayedAttributes'], ['id'])
        self.assertEqual(settings['rankingRules'][0], 'sort')
        self.assertEqual(settings['rankingRules'][-1], 'id:desc')
        self.assertEqual(settings['typoTolerance'], {'disableOnNumbers': True})
        self.assertEqual(settings['pagination'], {'maxTotalHits': 10000})
        self.assertEqual(search.MAX_TOTAL_HITS, 10000)


def row(**overrides):
    values = {
        'id': 12, 'title': "Snake EX", 'publisher': "Nokia", 'description': "A *classic* game.",
        'created_at': datetime(2009, 5, 1, 12, 0, 0, 250, tzinfo=timezone.utc),
        'updated_at': datetime(2010, 1, 2, 3, 4, 5, tzinfo=timezone(timedelta(hours=2))),
        'platform_ids': ['s60v5', 's60'], 'rating': 4,
        # Fields a row may carry that never belong in the index.
        'file': "snake.sis", 'latest_url': "https://example.test/x", 'icon': "snake.png",
        'uid': "0x12345678", 'username': "someone", 'email': "a@b.test", 'review': "great",
    }
    values.update(overrides)
    return values


class MakeDocumentTest(unittest.TestCase):

    def test_fields(self):
        document = search.make_document(row())
        self.assertEqual(set(document), DOCUMENT_FIELDS)
        self.assertEqual(document['id'], 12)
        self.assertEqual(document['title'], "Snake EX")
        self.assertEqual(document['publisher'], "Nokia")
        self.assertEqual(document['description'], "A classic game.")
        self.assertEqual(document['platform_ids'], ['s60', 's60v5'])
        self.assertIs(document['all_platforms'], False)
        self.assertEqual(document['rating'], 4)
        self.assertEqual(document['created_at'], 1241179200000250)
        self.assertEqual(document['updated_at'], 1262394245000000)
        json.dumps(document)

    def test_no_platforms_means_every_platform(self):
        document = search.make_document(row(platform_ids=[]))
        self.assertEqual(document['platform_ids'], [])
        self.assertIs(document['all_platforms'], True)

    def test_nulls(self):
        document = search.make_document(row(description=None, publisher=None, created_at=None,
                                            platform_ids=None, rating=None))
        self.assertIsNone(document['description'])
        self.assertIsNone(document['publisher'])
        self.assertIsNone(document['created_at'])
        self.assertEqual(document['platform_ids'], [])
        self.assertIs(document['all_platforms'], True)
        self.assertEqual(document['rating'], 0)
        self.assertEqual(set(document), DOCUMENT_FIELDS)

    def test_naive_dates_are_utc(self):
        document = search.make_document(row(created_at=datetime(1970, 1, 1, 0, 0, 1)))
        self.assertEqual(document['created_at'], 1000000)

    def test_title_sort(self):
        self.assertEqual(search.make_document(row(title="  Ångry   BIRDS ")).get('title_sort'), "ångry birds")
        self.assertEqual(search.make_document(row(title="STRASSE")).get('title_sort'),
                         search.make_document(row(title="Straße")).get('title_sort'))
        self.assertEqual(search.make_document(row(title="ｆｕｌｌ")).get('title_sort'), "full")

    def test_description_markdown_to_text(self):
        cases = [
            ("See [the site](https://evil.example/path) now", "See the site now"),
            ("Tom &amp; Jerry &lt;3 &#169;", "Tom & Jerry <3 ©"),
            ("Fish & chips < 5", "Fish & chips < 5"),
            ("# Title\n\nFirst para.\n\n* one\n* two", "Title First para. one two"),
            ("Line<br>break <b>bold</b>", "Line break bold"),
            ("<script>alert(1)</script>Safe <style>p{}</style>text", "Safe text"),
            ("![logo](icon.png) Żółć — 日本語", "Żółć — 日本語"),
            ("Visit <https://example.test/a.sis>", "Visit https://example.test/a.sis"),
            ("   ", ""),
        ]
        for source, expected in cases:
            with self.subTest(source=source):
                self.assertEqual(search.make_document(row(description=source))['description'], expected)

    def test_description_drops_link_targets(self):
        description = search.make_document(row(description="[Get it](http://files.example/snake.sisx)"))['description']
        self.assertEqual(description, "Get it")
        self.assertNotIn("files.example", description)


class SettingsTest(unittest.TestCase):

    def test_empty_url_disables_ranked_search(self):
        settings = search.read_settings({})
        self.assertIsNone(settings['url'])
        self.assertIsNone(search.client_for('search', settings))
        settings = search.read_settings({'MEILISEARCH_URL': "  ", 'MEILISEARCH_SEARCH_KEY': KEY})
        self.assertIsNone(search.client_for('search', settings))

    def test_roles_and_timeouts(self):
        settings = search.read_settings({
            'MEILISEARCH_URL': URL + "/", 'MEILISEARCH_SEARCH_KEY': "s", 'MEILISEARCH_INDEX_KEY': "i",
            'MEILISEARCH_REBUILD_KEY': "r",
        })
        for role, key, timeout in (('search', "s", 0.5), ('index', "i", 5), ('rebuild', "r", 5)):
            with self.subTest(role=role):
                meili = search.client_for(role, settings)
                self.assertEqual((meili.url, meili.api_key, meili.timeout, meili.index_name),
                                 (URL, key, timeout, search.INDEX_NAME))

    def test_role_needs_its_key(self):
        settings = search.read_settings({'MEILISEARCH_URL': URL, 'MEILISEARCH_SEARCH_KEY': KEY})
        for role, variable in (('index', 'MEILISEARCH_INDEX_KEY'), ('rebuild', 'MEILISEARCH_REBUILD_KEY')):
            with self.subTest(role=role):
                with self.assertRaises(search.SearchConfigError) as caught:
                    search.client_for(role, settings)
                self.assertIn(variable, str(caught.exception))
                self.assertNotIn(KEY, str(caught.exception))
        settings = search.read_settings({'MEILISEARCH_URL': URL, 'MEILISEARCH_INDEX_KEY': KEY})
        with self.assertRaises(search.SearchConfigError) as caught:
            search.client_for('search', settings)
        self.assertIn('MEILISEARCH_SEARCH_KEY', str(caught.exception))

    def test_writers_need_a_url(self):
        settings = search.read_settings({'MEILISEARCH_INDEX_KEY': KEY})
        with self.assertRaises(search.SearchConfigError) as caught:
            search.client_for('index', settings)
        self.assertIn('MEILISEARCH_URL', str(caught.exception))

    def test_unknown_role(self):
        with self.assertRaises(ValueError):
            search.client_for('admin', search.read_settings({'MEILISEARCH_URL': URL}))

    def test_bad_urls(self):
        for url in ("ftp://host", "search.internal:7700", "http://", "http://user:pw@host",
                    "http://key@host", "http://host?x=1", "http://host#frag", "http://host:notaport"):
            with self.subTest(url=url):
                with self.assertRaises(search.SearchConfigError) as caught:
                    search.read_settings({'MEILISEARCH_URL': url})
                self.assertIn('MEILISEARCH_URL', str(caught.exception))
                self.assertNotIn("pw", str(caught.exception))
                self.assertNotIn("key@", str(caught.exception))


class KeyFileTest(unittest.TestCase):

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = os.path.join(self.directory.name, "search.key")

    def test_file_is_read_when_the_variable_is_empty(self):
        with open(self.path, 'w') as file:
            file.write(" from-file\n")
        settings = search.read_settings({'MEILISEARCH_URL': URL, 'MEILISEARCH_SEARCH_KEY': "",
                                         'MEILISEARCH_SEARCH_KEY_FILE': self.path})
        self.assertEqual(search.client_for('search', settings).api_key, "from-file")

    def test_variable_wins_over_the_file(self):
        with open(self.path, 'w') as file:
            file.write("from-file")
        settings = search.read_settings({'MEILISEARCH_URL': URL, 'MEILISEARCH_SEARCH_KEY': KEY,
                                         'MEILISEARCH_SEARCH_KEY_FILE': self.path})
        self.assertEqual(search.client_for('search', settings).api_key, KEY)

    def test_missing_or_empty_file_is_no_key(self):
        settings = search.read_settings({'MEILISEARCH_URL': URL, 'MEILISEARCH_INDEX_KEY_FILE': self.path})
        with self.assertRaises(search.SearchConfigError) as caught:
            search.client_for('index', settings)
        self.assertIn('MEILISEARCH_INDEX_KEY_FILE', str(caught.exception))
        open(self.path, 'w').close()
        with self.assertRaises(search.SearchConfigError):
            search.client_for('index', settings)
        # The file is read when the client is made, so one written later is found.
        with open(self.path, 'w') as file:
            file.write("late")
        self.assertEqual(search.client_for('index', settings).api_key, "late")


class EnsureKeyTest(unittest.TestCase):

    def test_creates_the_key(self):
        meili, transport = client((201, {'key': "made", 'uid': search.KEY_DEFINITIONS['index']['uid']}), timeout=5)
        self.assertEqual(meili.ensure_key('index'), "made")
        request, = transport.requests
        self.assertEqual((request['method'], request['url']), ('POST', URL + "/keys"))
        self.assertEqual(request['body'], {**search.KEY_DEFINITIONS['index'], 'indexes': ['wunderland_content'],
                                           'expiresAt': None})

    def test_existing_key_is_read(self):
        uid = search.KEY_DEFINITIONS['search']['uid']
        meili, transport = client(error(409, 'api_key_already_exists'), (200, {'key': "old", 'uid': uid}))
        self.assertEqual(meili.ensure_key('search'), "old")
        self.assertEqual([(r['method'], r['url']) for r in transport.requests],
                         [('POST', URL + "/keys"), ('GET', URL + "/keys/" + uid)])

    def test_other_errors_and_bad_answers(self):
        meili, _ = client(error(403, 'invalid_api_key'))
        with self.assertRaises(search.SearchUnavailable) as caught:
            meili.ensure_key('rebuild')
        self.assertEqual(caught.exception.code, 'invalid_api_key')
        meili, _ = client((201, {'uid': "x"}))
        with self.assertRaises(search.SearchUnavailable) as caught:
            meili.ensure_key('rebuild')
        self.assertEqual(caught.exception.code, 'invalid_response')

    def test_definitions_match_the_roles(self):
        self.assertEqual(set(search.KEY_DEFINITIONS), set(search.ROLE_KEYS))
        self.assertEqual(search.KEY_DEFINITIONS['search']['actions'], ['search'])
        self.assertTrue(set(search.KEY_DEFINITIONS['index']['actions'])
                        < set(search.KEY_DEFINITIONS['rebuild']['actions']))


class SearchKeysCommandTest(unittest.TestCase):

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)

    def run_main(self, arguments, keys, environ=None):
        transport = FakeTransport(*[(201, {'key': key}) for key in keys])
        environ = {'MEILISEARCH_URL': URL, 'MEILI_MASTER_KEY': "master-key-1234567"} if environ is None else environ
        output = io.StringIO()
        with mock.patch.object(search_keys, 'MeiliClient',
                               lambda *args, **kwargs: search.MeiliClient(*args, **kwargs, transport=transport)), \
                contextlib.redirect_stdout(output):
            search_keys.main(arguments, environ)
        return transport, output.getvalue()

    def test_writes_each_key_to_its_file(self):
        paths = {role: os.path.join(self.directory.name, role) for role in ('search', 'rebuild')}
        transport, output = self.run_main([f"{role}={path}" for role, path in paths.items()], ["s1", "r1"])
        self.assertEqual(transport.requests[0]['headers']['Authorization'], "Bearer master-key-1234567")
        for role, key in (('search', "s1"), ('rebuild', "r1")):
            with open(paths[role]) as file:
                self.assertEqual(file.read(), key + "\n")
            self.assertEqual(stat.S_IMODE(os.stat(paths[role]).st_mode), 0o644)
        self.assertNotIn("s1", output)
        self.assertEqual(sorted(os.listdir(self.directory.name)), ['rebuild', 'search'])

    def test_prints_env_lines_without_arguments(self):
        _, output = self.run_main([], ["s", "i", "r"])
        self.assertEqual(output.splitlines(), ["MEILISEARCH_SEARCH_KEY=s", "MEILISEARCH_INDEX_KEY=i",
                                               "MEILISEARCH_REBUILD_KEY=r"])

    def test_needs_url_master_key_and_valid_targets(self):
        for arguments, environ in ((["search=/x"], {'MEILISEARCH_URL': URL}),
                                   (["search=/x"], {'MEILI_MASTER_KEY': "m"}),
                                   (["admin=/x"], None), (["search"], None), (["search="], None)):
            with self.subTest(arguments=arguments, environ=environ):
                with self.assertRaises(search.SearchConfigError):
                    self.run_main(arguments, [], environ)


if __name__ == '__main__':
    unittest.main()
