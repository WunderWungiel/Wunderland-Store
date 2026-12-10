"""Keep the Meilisearch index in step with the catalog: the worker, rebuilds and status.

Catalog writes queue the IDs they change (search_queue, filled by triggers in the writing
transaction). The worker reads a batch of the queue, writes the current public state of those
items to the index, waits until the engine has applied every task, and only then acknowledges
the entries it read; anything that goes wrong leaves them queued, and the next attempt writes
them again from fresh database state. A rebuild recreates the index from the whole catalog.

One writer at a time: the worker (for one batch) and a rebuild (for all of it) hold a session
advisory lock on a connection of their own, never inside a catalog transaction. The worker
writes only while search_index_state says the index is ready; a rebuild clears that first and
sets it last, and the worker clears it when it finds the index gone, since its index key can't
create one. Given the rebuild key too, the worker rebuilds an index that isn't ready itself.
"""

import logging
import time
from contextlib import contextmanager

import psycopg

from . import db
from .search import INDEX_SETTINGS, SearchUnavailable, make_document

logger = logging.getLogger(__name__)

BATCH_SIZE = 250
IDLE_SECONDS = 2               # the worker's poll of an empty queue
RETRY_MIN_SECONDS = 2          # retry delays double from here after each failed attempt ...
RETRY_MAX_SECONDS = 60         # ... up to this
TASK_SECONDS = 60              # how long the worker waits for one engine task
BUILD_TASK_SECONDS = 10 * 60   # how long a rebuild waits for one engine task
CATCH_UP_SECONDS = 2 * 60      # a rebuild's time for the changes made while it ran
LOCK_WAIT = 5 * 60             # how long a rebuild waits for the worker to finish a batch
POLL_MIN_SECONDS = 0.05
POLL_MAX_SECONDS = 1

# Tests replace these to run without waiting.
_clock = time.monotonic
_sleep = time.sleep


class WriterBusy(Exception):
    """Another index writer holds the writer lock."""


class IndexWriteFailed(SearchUnavailable):
    """An index write the engine refused, failed or didn't finish in time (code task_timeout),
    with the operation and, once the engine accepted it, the task ID."""

    def __init__(self, code, operation, task_id=None, status=None):
        super().__init__(code, status)
        self.operation = operation
        self.task_id = task_id


@contextmanager
def writer_lock(wait=0, connection=None):
    """Hold the index writer lock, waiting up to wait seconds for it; raises WriterBusy after that.

    The lock is taken on connection (from db.connect_search_writer(), kept open by the caller),
    or on a connection of its own, closed on exit. A connection whose release fails is closed,
    which releases the lock, so a caller's connection never holds it twice.
    """
    own = connection is None
    if own:
        connection = db.connect_search_writer()
    try:
        if not db.take_search_writer_lock(connection, wait):
            raise WriterBusy("another search index writer is running")
        try:
            yield
        finally:
            try:
                db.release_search_writer_lock(connection)
            except psycopg.Error:
                connection.close()
    finally:
        if own:
            connection.close()


def _wait(client, operation, task_id, seconds):
    """Poll a task until it succeeds; raises IndexWriteFailed if it fails or outlasts seconds."""
    deadline = _clock() + seconds
    interval = POLL_MIN_SECONDS
    while True:
        task = client.get_task(task_id)
        status = task.get('status')
        if status == 'succeeded':
            return
        if status in ('failed', 'canceled'):
            error = task.get('error')
            code = error.get('code') if isinstance(error, dict) else None
            raise IndexWriteFailed(code if isinstance(code, str) and code else f"task_{status}", operation, task_id)
        if _clock() >= deadline:
            raise IndexWriteFailed('task_timeout', operation, task_id)
        _sleep(interval)
        interval = min(POLL_MAX_SECONDS, interval * 2)


def _write(client, operation, submit, *args, seconds):
    """Submit one write and wait until the engine has applied it."""
    try:
        task_id = submit(*args)
    except SearchUnavailable as error:
        raise IndexWriteFailed(error.code, operation, None, error.status) from None
    _wait(client, operation, task_id, seconds)


def _apply(client, entries, seconds):
    """Write the current state of the queued items: public ones replaced whole, the rest deleted."""
    content_ids = sorted({entry['content_id'] for entry in entries})
    rows = db.get_search_rows(content_ids)
    if rows:
        _write(client, 'replace', client.replace_documents, [make_document(row) for row in rows], seconds=seconds)
    gone = sorted(set(content_ids) - {row['id'] for row in rows})
    if gone:
        _write(client, 'delete', client.delete_documents, gone, seconds=seconds)


def _mark_missing():
    db.set_search_index_ready(False)
    logger.error("The search index is missing; ranked search is off until a rebuild recreates it")


def sync_once(client, *, batch_size=BATCH_SIZE, connection=None):
    """Write one batch of queued changes to the index; returns how many entries it acknowledged.

    0 when the queue is empty or the index isn't ready. Raises WriterBusy while another writer
    runs or waits for the lock, and SearchUnavailable (or a database error) when the batch
    failed, leaving it queued. connection is the lock connection, as for writer_lock().
    """
    with writer_lock(connection=connection):
        if not db.search_index_ready():
            return 0
        entries = db.get_search_queue(batch_size)
        if not entries:
            return 0
        try:
            _apply(client, entries, TASK_SECONDS)
        except SearchUnavailable as error:
            if error.code == 'index_not_found':
                _mark_missing()
            raise
        # A change committed since the read has a newer revision, which stays queued.
        db.acknowledge_search_queue(entries)
        return len(entries)


def check_index(client, connection=None):
    """Whether the index is ready and exists; marks a ready index that's gone as not ready."""
    with writer_lock(connection=connection):
        if not db.search_index_ready():
            return False
        if client.index_exists():
            return True
        _mark_missing()
        return False


def rebuild(client, *, wait=LOCK_WAIT, connection=None):
    """Recreate the index from the catalog, then mark it ready.

    Readiness stays false if anything fails; running it again starts over. Queued changes are
    kept while it scans, then written in a catch-up pass of at most CATCH_UP_SECONDS; what is
    left after that stays queued for the worker. wait and connection are as for writer_lock().
    """
    with writer_lock(wait=wait, connection=connection):
        db.set_search_index_ready(False)
        if client.index_exists():
            _write(client, 'delete_index', client.delete_index, seconds=BUILD_TASK_SECONDS)
        _write(client, 'create_index', client.create_index, seconds=BUILD_TASK_SECONDS)
        _write(client, 'settings', client.set_settings, INDEX_SETTINGS, seconds=BUILD_TASK_SECONDS)

        indexed, after_id = 0, 0
        while rows := db.get_search_row_batch(after_id, BATCH_SIZE):
            _write(client, 'replace', client.replace_documents, [make_document(row) for row in rows],
                   seconds=BUILD_TASK_SECONDS)
            indexed += len(rows)
            after_id = rows[-1]['id']

        deadline = _clock() + CATCH_UP_SECONDS
        while _clock() < deadline and (entries := db.get_search_queue(BATCH_SIZE)):
            _apply(client, entries, TASK_SECONDS)
            db.acknowledge_search_queue(entries)

        db.set_search_index_ready(True)
    logger.info("Rebuilt the search index with %d items", indexed)
    backlog = db.get_search_queue_status()['queued']
    if backlog:
        logger.warning("%d queued changes were left for the worker after the rebuild", backlog)


# Engine error codes for a key it doesn't accept: after losing its data, the engine has no keys.
KEY_ERRORS = {'invalid_api_key', 'missing_authorization_header'}


def get_status(client):
    """Readiness, whether the engine answers and has the index, and the queue's length and age.

    engine_reachable is whether the engine answered at all; engine_error is its error code (or
    connection or timeout), and key_refused whether that error says the key isn't valid.
    """
    queue = db.get_search_queue_status()
    status = {
        'ready': db.search_index_ready(),
        'engine_reachable': True,
        'engine_error': None,
        'key_refused': False,
        'index_exists': None,
        'queued': queue['queued'],
        'oldest_queued_seconds': queue['oldest_queued_seconds'],
    }
    try:
        status['index_exists'] = client.index_exists()
    except SearchUnavailable as error:
        status['engine_reachable'] = error.status is not None
        status['engine_error'] = error.code
        status['key_refused'] = error.code in KEY_ERRORS or error.status in (401, 403)
    return status


def run(client, *, rebuild_client=None, stop=lambda: False):
    """The worker: write queued changes as they come, retrying failures with growing delays.

    With rebuild_client (a client with the rebuild key), it rebuilds the index whenever it finds
    it not ready: on a new store, after the engine lost the index, or after a failed rebuild. It
    keeps one connection for the writer lock, and opens a new one only after it is lost.
    """
    if rebuild_client is None and not db.search_index_ready():
        logger.warning("The search index is not ready; run `flask --app wunderland.app search-index rebuild`")
    checked = False
    delay = 0
    connection = None
    try:
        while not stop():
            try:
                if connection is None or connection.closed:
                    connection = db.connect_search_writer()
                if not checked:
                    check_index(client, connection)
                    checked = True
                if rebuild_client is not None and not db.search_index_ready():
                    logger.info("The search index is not ready; rebuilding it")
                    # Without waiting: a rebuild started by hand holds the lock, and readiness
                    # is checked again after it.
                    rebuild(rebuild_client, wait=0, connection=connection)
                    count = 1
                else:
                    count = sync_once(client, connection=connection)
            except WriterBusy:
                pause = IDLE_SECONDS
            except (SearchUnavailable, psycopg.Error) as error:
                delay = min(RETRY_MAX_SECONDS, delay * 2) if delay else RETRY_MIN_SECONDS
                pause = delay
                if isinstance(error, SearchUnavailable):
                    logger.warning("Search index %s failed (task %s, %s); retrying in %d s",
                                   getattr(error, 'operation', 'request'), getattr(error, 'task_id', None),
                                   error.code, delay)
                else:
                    logger.warning("Search index sync failed (database error %s); retrying in %d s",
                                   type(error).__name__, delay)
                    # It may be the lock connection that failed: start the next attempt on a new one.
                    if connection is not None:
                        connection.close()
            else:
                delay = 0
                pause = 0 if count else IDLE_SECONDS
            if pause:
                _sleep(pause)
    finally:
        if connection is not None:
            connection.close()
