"""Checks against a real Meilisearch engine, each class in an index of its own.

Opt-in, since it writes to the engine: point it at a disposable engine with its master key
(the tests create index-scoped keys with it and delete them afterwards).

    WUNDERLAND_SEARCH_TEST=1 WUNDERLAND_SEARCH_TEST_URL=http://127.0.0.1:7700 \\
        WUNDERLAND_SEARCH_TEST_KEY=... python -m unittest tests.test_search_integration

Without WUNDERLAND_SEARCH_TEST=1 every test is skipped. RankingTest, like tests/test_search.py,
needs no config.yaml or database: its documents come from rows written here. SyncTest runs the
indexer, rebuild and web search against a database too, and only with
WUNDERLAND_SEARCH_TEST_DATABASE=1 as well: point WUNDERLAND_CONFIG and the POSTGRES_* variables
at an empty, disposable database loaded from db/schema.sql (as for the smoke test). It refuses
to run if the tables it uses hold rows, and empties them when it finishes.
"""

import os
import secrets
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from wunderland import search

ENABLED = os.environ.get('WUNDERLAND_SEARCH_TEST') == '1'
DATABASE_ENABLED = ENABLED and os.environ.get('WUNDERLAND_SEARCH_TEST_DATABASE') == '1'
URL = os.environ.get('WUNDERLAND_SEARCH_TEST_URL', '')
KEY = os.environ.get('WUNDERLAND_SEARCH_TEST_KEY', '')

BASE = datetime(2026, 1, 1, tzinfo=timezone.utc)


def row(content_id, title, description=None, publisher='Publisher', rating=0, platforms=(), days=0):
    return {'id': content_id, 'title': title, 'publisher': publisher, 'description': description,
            'platform_ids': list(platforms), 'rating': rating,
            'created_at': BASE + timedelta(days=days), 'updated_at': BASE + timedelta(days=days)}


def wait_for(client, task_id):
    """Wait for an engine task to succeed."""
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        task = client.get_task(task_id)
        if task['status'] == 'succeeded':
            return
        if task['status'] in ('failed', 'canceled'):
            raise AssertionError(f"task {task_id} {task['status']}: {task.get('error')}")
        time.sleep(0.05)
    raise AssertionError(f"task {task_id} did not finish")


# Newer IDs win relevance ties, so every "older ID first" expectation below is ranking at work.
ROWS = [
    row(1, "Opera Mini"),
    row(2, "Browser Pack", "Includes Opera Mini and a download manager."),
    row(3, "Snake: Reloaded!"),
    row(4, "Retro Arcade", "A snake reloaded clone with *extra* levels."),
    row(5, "WhatsApp", "Messaging."),
    row(6, "Angry Birds Rio", publisher="Rovio"),
    row(7, "Kik"),
    row(8, "2048"),
    row(9, "2049 Puzzle"),
    row(10, "Kit Builder"),
    row(20, "Tie Game Alpha", rating=4, days=1, platforms=['s60v5']),
    row(21, "Tie Game Beta", rating=4, days=1),
    row(22, "Tie Game Gamma", rating=4, days=1, platforms=['s60']),
    row(23, "Tie Game Delta", rating=2, days=2),
    row(24, "tie game alpha", rating=4, days=3),
    row(25, "Tie Game Epsilon", rating=0, days=1),
]


@unittest.skipUnless(ENABLED, "set WUNDERLAND_SEARCH_TEST=1 and a disposable engine to run")
class RankingTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        if not URL or not KEY:
            raise unittest.SkipTest("set WUNDERLAND_SEARCH_TEST_URL and WUNDERLAND_SEARCH_TEST_KEY")
        cls.client = search.MeiliClient(URL, KEY, timeout=10,
                                        index_name=f"wunderland_test_{secrets.token_hex(6)}")
        cls.wait(cls.client.create_index())
        try:
            cls.wait(cls.client.set_settings(search.INDEX_SETTINGS))
            cls.wait(cls.client.replace_documents(search.make_document(r) for r in ROWS))
        except BaseException:
            cls.wait(cls.client.delete_index())
            raise

    @classmethod
    def tearDownClass(cls):
        cls.wait(cls.client.delete_index())

    @classmethod
    def wait(cls, task_id):
        wait_for(cls.client, task_id)

    def ids(self, query, *, offset=0, limit=20, platform_id=None, sort=None, order='DESC'):
        return self.client.search_ids(query, offset=offset, limit=limit, platform_id=platform_id,
                                      sort=sort, order=order)

    def test_exact_title_beats_a_description_match(self):
        self.assertEqual(self.ids("opera mini")[0][:2], [1, 2])

    def test_exact_title_with_punctuation_beats_a_description_match(self):
        self.assertEqual(self.ids("snake reloaded")[0][:2], [3, 4])

    def test_typo(self):
        self.assertEqual(self.ids("watsapp")[0][:1], [5])

    def test_last_word_prefix(self):
        self.assertEqual(self.ids("angry bir")[0][:1], [6])

    def test_publisher(self):
        self.assertEqual(self.ids("rovio")[0], [6])

    def test_short_names_take_no_typos(self):
        self.assertEqual(self.ids("kik")[0], [7])
        self.assertNotIn(7, self.ids("kit")[0])

    def test_numbers_take_no_typos(self):
        self.assertEqual(self.ids("2048"), ([8], 1))

    def test_every_word_must_match(self):
        self.assertEqual(self.ids("opera nonsenseword"), ([], 0))

    def test_platform_filter_keeps_unrestricted_items(self):
        found, total = self.ids("tie game", platform_id='s60')
        self.assertEqual(sorted(found), [21, 22, 23, 24, 25])
        self.assertEqual(total, 5)

    def pages(self, sort, order, limit=2):
        """Every page of "tie game" under one sort, joined, and the total of each page."""
        found, totals, offset = [], set(), 0
        while True:
            page, total = self.ids("tie game", offset=offset, limit=limit, sort=sort, order=order)
            totals.add(total)
            if not page:
                return found, totals
            found += page
            offset += limit

    def test_rating_sort_breaks_ties_by_id_across_pages(self):
        found, totals = self.pages('rating', 'DESC')
        self.assertEqual(found, [24, 22, 21, 20, 23, 25])
        self.assertEqual(totals, {6})
        found, _ = self.pages('rating', 'ASC')
        self.assertEqual(found, [25, 23, 24, 22, 21, 20])

    def test_updated_sort_breaks_ties_by_id_across_pages(self):
        found, _ = self.pages('updated_at', 'DESC', limit=3)
        self.assertEqual(found, [24, 23, 25, 22, 21, 20])

    def test_title_sort_is_case_insensitive_with_id_ties(self):
        found, _ = self.pages('title', 'ASC')
        self.assertEqual(found, [24, 20, 21, 23, 25, 22])

    def test_id_sort(self):
        found, _ = self.pages('id', 'ASC')
        self.assertEqual(found, [20, 21, 22, 23, 24, 25])

    def test_explicit_sort_applies_across_all_matches(self):
        # Sort precedes words: a description match sorts among title matches by the field alone.
        found, total = self.ids("opera mini", sort='id', order='ASC')
        self.assertEqual((found, total), ([1, 2], 2))

    def test_page_past_the_end_is_empty_with_the_total(self):
        self.assertEqual(self.ids("tie game", offset=10, limit=5), ([], 6))


# The tables SyncTest writes, children first; all must start empty.
SYNC_TABLES = ['search_queue', 'content_platforms', 'content', 'categories', 'content_types', 'platforms']


@unittest.skipUnless(DATABASE_ENABLED, "set WUNDERLAND_SEARCH_TEST=1, WUNDERLAND_SEARCH_TEST_DATABASE=1 and "
                                       "a disposable engine and database to run")
class SyncTest(unittest.TestCase):
    """The indexer, rebuild and web search with the database, through index-scoped keys."""

    @classmethod
    def setUpClass(cls):
        if not URL or not KEY:
            raise unittest.SkipTest("set WUNDERLAND_SEARCH_TEST_URL and WUNDERLAND_SEARCH_TEST_KEY")
        # Imported here: they need config.yaml and the database, which RankingTest doesn't.
        global db, search_index, app
        from wunderland import db, search_index
        from wunderland.app import app

        busy = [table for table in SYNC_TABLES if cls.sql(f"SELECT EXISTS (SELECT 1 FROM {table}) AS e")[0]['e']]
        if busy:
            raise RuntimeError(f"refusing to run: {', '.join(busy)} already hold rows; "
                               "use an empty database loaded from db/schema.sql")
        if db.search_index_ready():
            raise RuntimeError("refusing to run: search_index_state says an index is ready")

        cls.index_name = f"wunderland_test_{secrets.token_hex(6)}"
        cls.master = search.MeiliClient(URL, KEY, timeout=10, index_name=cls.index_name)
        cls.key_uids = []
        try:
            cls.clients = {
                'search': cls.scoped_client(['search'], search.SEARCH_TIMEOUT),
                'index': cls.scoped_client(['documents.add', 'documents.delete', 'indexes.get', 'tasks.get'],
                                           search.WRITER_TIMEOUT),
                'rebuild': cls.scoped_client(['documents.add', 'documents.delete', 'indexes.get', 'tasks.get',
                                              'indexes.create', 'indexes.delete', 'settings.update'],
                                             search.WRITER_TIMEOUT),
            }
            cls.seed()
        except BaseException:
            cls.tearDownClass()
            raise

    @classmethod
    def tearDownClass(cls):
        try:
            if cls.master.index_exists():
                wait_for(cls.master, cls.master.delete_index())
        finally:
            for uid in cls.key_uids:
                # 204 with no body, which the client's JSON reader refuses.
                status, _ = search.urllib_transport('DELETE', f"{cls.master.url}/keys/{uid}",
                                                    {'Authorization': f"Bearer {KEY}"}, None, 10)
                if status != 204:
                    raise AssertionError(f"deleting test key {uid}: HTTP {status}")
            db.set_search_index_ready(False)
            for table in SYNC_TABLES:
                cls.sql(f"DELETE FROM {table}")

    @classmethod
    def sql(cls, query, params=()):
        with db.pool.connection() as connection, connection.cursor() as cursor:
            cursor.execute(query, params)
            return cursor.fetchall() if cursor.description else None

    @classmethod
    def scoped_client(cls, actions, timeout):
        """A client with a new key that may do only actions, on this class's index only."""
        created = cls.master._request('POST', "/keys", {
            'actions': actions, 'indexes': [cls.index_name], 'expiresAt': None,
            'description': "wunderland test key"})
        cls.key_uids.append(created['uid'])
        return search.MeiliClient(URL, created['key'], timeout=timeout, index_name=cls.index_name)

    @classmethod
    def seed(cls):
        cls.sql("INSERT INTO platforms (id, name) VALUES ('s60', 'S60'), ('s60v5', 'S60v5')")
        cls.sql("INSERT INTO content_types (id, name, prefix, show_icons) "
                "VALUES ('apps', 'Applications', 'apps', true)")
        category_id = cls.sql("INSERT INTO categories (name, type_id) VALUES ('Tools', 'apps') RETURNING id")[0]['id']

        def item(title, *, platforms=(), visible=True):
            content_id = cls.sql("""
                INSERT INTO content (title, file, category_id, description, publisher, version, visible)
                VALUES (%s, 'test.sis', %s, 'An *opera* house guide.', 'Test Publisher', '1.0', %s)
                RETURNING id""", (title, category_id, visible))[0]['id']
            for platform_id in platforms:
                cls.sql("INSERT INTO content_platforms (content_id, platform_id) VALUES (%s, %s)",
                        (content_id, platform_id))
            return content_id

        cls.mini = item("Opera Mini", platforms=['s60'])
        cls.mobile = item("Opera Mobile")
        cls.touch = item("Opera Touch", platforms=['s60v5'])
        cls.hidden = item("Opera Hidden", visible=False)

    def setUp(self):
        # Every test starts from a freshly rebuilt index and an empty queue.
        search_index.rebuild(self.clients['rebuild'])
        self.assertTrue(db.search_index_ready())
        self.assertEqual(db.get_search_queue_status()['queued'], 0)

    def found(self, query, platform_id=None):
        ids, _ = self.clients['search'].search_ids(query, offset=0, limit=20, platform_id=platform_id,
                                                   sort='id', order='ASC')
        return ids

    def retitle(self, content_id, title):
        old = self.sql("SELECT title FROM content WHERE id = %s", (content_id,))[0]['title']
        self.addCleanup(self.sql, "UPDATE content SET title = %s WHERE id = %s", (old, content_id))
        self.sql("UPDATE content SET title = %s WHERE id = %s", (title, content_id))

    def set_visible(self, content_id, visible):
        self.addCleanup(self.sql, "UPDATE content SET visible = true WHERE id = %s", (content_id,))
        self.sql("UPDATE content SET visible = %s WHERE id = %s", (visible, content_id))

    def page(self, query, client=None):
        """GET /search with the website's engine client replaced, and the response text."""
        with mock.patch.object(search, '_web_client', client or self.clients['search']):
            response = app.test_client().get('/search', query_string={'query': query, 'sort': 'id', 'order': 1})
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def test_rebuild_indexes_public_items_only(self):
        self.assertEqual(self.found("opera"), [self.mini, self.mobile, self.touch])
        # An item without platform rows matches every platform.
        self.assertEqual(self.found("opera", platform_id='s60'), [self.mini, self.mobile])

    def test_keys_allow_only_their_role(self):
        # The engine answers a key without the action with 403 before queueing a task.
        for role, call in (('search', lambda c: c.replace_documents([])),
                           ('search', lambda c: c.get_task(0)),
                           ('index', lambda c: c.create_index()),
                           ('index', lambda c: c.delete_index()),
                           ('index', lambda c: c.set_settings({'displayedAttributes': ['*']}))):
            with self.subTest(role=role):
                with self.assertRaises(search.SearchUnavailable) as caught:
                    call(self.clients[role])
                self.assertEqual(caught.exception.status, 403)
        self.assertTrue(self.master.index_exists())

    def test_worker_writes_committed_changes(self):
        self.retitle(self.mini, "Opera Mini Next")
        self.set_visible(self.mobile, False)
        self.assertEqual(search_index.sync_once(self.clients['index']), 2)
        self.assertEqual(db.get_search_queue_status()['queued'], 0)
        self.assertEqual(self.found("next"), [self.mini])
        self.assertEqual(self.found("opera"), [self.mini, self.touch])
        self.set_visible(self.mobile, True)
        search_index.sync_once(self.clients['index'])
        self.assertEqual(self.found("opera"), [self.mini, self.mobile, self.touch])

    def test_a_failed_engine_task_is_reported_with_its_code(self):
        # The engine accepts the batch and fails it later; the write reports the task's error.
        with self.assertRaises(search_index.IndexWriteFailed) as caught:
            search_index._write(self.clients['index'], 'replace', self.clients['index'].replace_documents,
                                [{'id': 'not a valid id!'}], seconds=30)
        self.assertEqual(caught.exception.code, 'invalid_document_id')
        self.assertIsInstance(caught.exception.task_id, int)
        # The index is unharmed, and the worker carries on.
        self.retitle(self.touch, "Opera Touch Next")
        self.assertEqual(search_index.sync_once(self.clients['index']), 1)
        self.assertEqual(self.found("next"), [self.touch])

    def test_a_lost_index_turns_ranking_off_until_a_rebuild(self):
        wait_for(self.master, self.master.delete_index())  # as after losing the engine's volume
        self.retitle(self.mini, "Opera Mini Lost")
        with self.assertRaises(search.SearchUnavailable) as caught:
            search_index.sync_once(self.clients['index'])
        self.assertEqual(caught.exception.code, 'index_not_found')
        self.assertFalse(db.search_index_ready())
        # The index key can't create the index, so nothing half-configured appears.
        self.assertFalse(self.master.index_exists())
        self.assertEqual(db.get_search_queue_status()['queued'], 1)
        page = self.page("opera")
        self.assertIn("Ranked search is unavailable", page)
        self.assertIn("Opera Mini Lost", page)

        search_index.rebuild(self.clients['rebuild'])
        self.assertTrue(db.search_index_ready())
        self.assertEqual(self.found("lost"), [self.mini])
        self.assertNotIn("Ranked search is unavailable", self.page("lost"))

    def test_an_unreachable_engine_falls_back_and_recovers(self):
        # Nothing listens on port 9 of the loopback address.
        down = {role: search.MeiliClient("http://127.0.0.1:9", client.api_key, timeout=client.timeout,
                                         index_name=self.index_name)
                for role, client in self.clients.items()}
        self.retitle(self.mini, "Opera Mini Offline")
        with self.assertRaises(search.SearchUnavailable) as caught:
            search_index.sync_once(down['index'])
        self.assertEqual(caught.exception.code, 'connection')
        # A connection failure leaves the change queued and the index ready.
        self.assertTrue(db.search_index_ready())
        self.assertEqual(db.get_search_queue_status()['queued'], 1)
        page = self.page("opera", down['search'])
        self.assertIn("Ranked search is unavailable", page)
        self.assertIn("Opera Mini Offline", page)
        self.assertNotIn("Opera Hidden", page)

        self.assertEqual(search_index.sync_once(self.clients['index']), 1)
        self.assertEqual(self.found("offline"), [self.mini])
        page = self.page("offline")
        self.assertNotIn("Ranked search is unavailable", page)
        self.assertIn("Opera Mini Offline", page)

    def test_an_item_hidden_after_the_engine_answers_never_renders(self):
        client = self.clients['search']
        real = client.search_ids

        def search_then_hide(*args, **kwargs):
            answer = real(*args, **kwargs)
            self.set_visible(self.mini, False)  # commits between the engine's answer and hydration
            return answer

        with mock.patch.object(client, 'search_ids', search_then_hide):
            self.assertIn(self.mini, real("opera mini", offset=0, limit=20, platform_id=None, sort=None,
                                          order='DESC')[0])
            with mock.patch.object(search, '_web_client', client):
                with self.assertRaises(search.SearchUnavailable) as caught:
                    search.fetch_web_results("opera", platform_id=None, offset=0, limit=10, sort='id',
                                             order='ASC')
                self.assertEqual(caught.exception.code, 'stale_hit')
                self.sql("UPDATE content SET visible = true WHERE id = %s", (self.mini,))
                page = self.page("opera", client)
        self.assertIn("Ranked search is unavailable", page)
        self.assertNotIn("Opera Mini", page)
        self.assertIn("Opera Mobile", page)


if __name__ == '__main__':
    unittest.main()
