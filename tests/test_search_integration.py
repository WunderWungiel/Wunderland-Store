"""Ranking checks against a real Meilisearch engine, in an index of their own.

Opt-in, since it writes to the engine: point it at a disposable engine with a key that can
create and delete indexes (the master key of a throwaway container will do).

    WUNDERLAND_SEARCH_TEST=1 WUNDERLAND_SEARCH_TEST_URL=http://127.0.0.1:7700 \\
        WUNDERLAND_SEARCH_TEST_KEY=... python -m unittest tests.test_search_integration

Without WUNDERLAND_SEARCH_TEST=1 every test is skipped. Like tests/test_search.py, it needs no
config.yaml or database: the documents come from rows written here.
"""

import os
import secrets
import time
import unittest
from datetime import datetime, timedelta, timezone

from wunderland import search

ENABLED = os.environ.get('WUNDERLAND_SEARCH_TEST') == '1'
URL = os.environ.get('WUNDERLAND_SEARCH_TEST_URL', '')
KEY = os.environ.get('WUNDERLAND_SEARCH_TEST_KEY', '')

BASE = datetime(2026, 1, 1, tzinfo=timezone.utc)


def row(content_id, title, description=None, publisher='Publisher', rating=0, platforms=(), days=0):
    return {'id': content_id, 'title': title, 'publisher': publisher, 'description': description,
            'platform_ids': list(platforms), 'rating': rating,
            'created_at': BASE + timedelta(days=days), 'updated_at': BASE + timedelta(days=days)}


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
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            task = cls.client.get_task(task_id)
            if task['status'] == 'succeeded':
                return
            if task['status'] in ('failed', 'canceled'):
                raise AssertionError(f"task {task_id} {task['status']}: {task.get('error')}")
            time.sleep(0.05)
        raise AssertionError(f"task {task_id} did not finish")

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


if __name__ == '__main__':
    unittest.main()
