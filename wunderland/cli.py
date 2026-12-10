import logging
import os
import re
import time

import click

from . import db, editing, search, search_index, uploads
from .config import SEARCH, setting

logger = logging.getLogger(__name__)


@click.command()
def clean():
    """Delete expired unconfirmed users, sessions, API tokens and password reset links, old or orphaned staged
    submission files, and temp files a crash left in the content directory."""
    with db.pool.connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute("DELETE FROM users WHERE confirmation_token_expires_at < NOW()")
            users = cursor.rowcount
    sessions = db.delete_expired_sessions()
    api_tokens = db.delete_expired_api_tokens()
    resets = db.delete_expired_password_resets()
    logger.info("Deleted %d expired unconfirmed users, %d expired sessions, %d expired API tokens "
                "and %d expired password reset links", users, sessions, api_tokens, resets)

    drafts = db.delete_stale_drafts(setting('draft_retention_days'))
    for submission_id in drafts:
        uploads.delete_staged(submission_id)

    expired = db.get_expired_submissions(setting('submission_retention_days'))
    for submission_id in expired:
        with db.pool.connection() as connection, connection.cursor() as cursor:
            submission = db.lock_submission_state(cursor, submission_id)
            if submission and submission['status'] in ('rejected', 'withdrawn'):
                uploads.delete_staged(submission_id)
                db.delete_submission_files(submission_id, cursor=cursor)

    orphans = sweep_orphaned_staging()
    logger.info("Deleted %d stale drafts, the staged files of %d rejected or withdrawn submissions "
                "and %d staging directories without a submission", len(drafts), len(expired), orphans)

    temp_files = sweep_content_temp_files()
    logger.info("Deleted %d temp files older than a day in the content directory", temp_files)


# Temp and backup names editing.py writes: a leading dot, which no content name has, and .tmp.
TEMP_FILE_PATTERN = re.compile(r"\..+\.[0-9a-f]{16}\.tmp")
TEMP_FILE_AGE = 24 * 60 * 60


def sweep_content_temp_files():
    """Remove editing.py's temp files older than a day from files/, icons/, screenshots/ and news/; returns how many.

    A finished or failed action removes its own; only a crash in the middle leaves one.
    """
    removed = 0
    cutoff = time.time() - TEMP_FILE_AGE
    for directory in ('files', 'icons', 'screenshots', 'news'):
        path = os.path.join(editing.CONTENT_DIR, directory)
        try:
            entries = list(os.scandir(path))
        except FileNotFoundError:
            continue
        for entry in entries:
            if not TEMP_FILE_PATTERN.fullmatch(entry.name) or not entry.is_file(follow_symlinks=False):
                continue
            try:
                # Renames and hard links keep the old bytes' mtime, even when the backup is new.
                stat = entry.stat(follow_symlinks=False)
                if max(stat.st_mtime, stat.st_ctime) < cutoff:
                    os.remove(entry.path)
                    removed += 1
            except FileNotFoundError:
                pass
    return removed


def sweep_orphaned_staging():
    """Remove staging directories whose submission row is gone; returns how many."""
    try:
        names = os.listdir(uploads.SUBMISSIONS_DIR)
    except FileNotFoundError:
        return 0
    # Only names submission_dir() would make, so "007" or "²" can't point it at another directory.
    candidates = {int(name) for name in names if re.fullmatch(r"[1-9][0-9]{0,9}", name)
                  and int(name) < 2**31 and os.path.isdir(os.path.join(uploads.SUBMISSIONS_DIR, name))}
    known = db.get_submission_ids()
    removed = 0
    for submission_id in candidates - known:
        with db.pool.connection() as connection, connection.cursor() as cursor:
            if db.staging_directory_is_orphaned(cursor, submission_id):
                uploads.delete_staged(submission_id)
                removed += 1
    return removed


@click.group('search-index')
def search_index_group():
    """Keep the Meilisearch index in step with the catalog (MEILISEARCH_* environment variables)."""


def _search_client(role):
    try:
        return search.client_for(role, SEARCH)
    except search.SearchConfigError as error:
        raise click.ClickException(str(error)) from None


@search_index_group.command('run')
def search_index_run():
    """Write catalog changes to the index as they are queued (runs until stopped).

    Given MEILISEARCH_REBUILD_KEY too, it also rebuilds the index whenever it isn't ready.
    """
    client = _search_client('index')
    try:
        rebuild_client = search.client_for('rebuild', SEARCH)
    except search.SearchConfigError:
        rebuild_client = None
    search_index.run(client, rebuild_client=rebuild_client)


@search_index_group.command('rebuild')
def search_index_rebuild():
    """Recreate the index from the catalog and mark it ready."""
    client = _search_client('rebuild')
    try:
        search_index.rebuild(client)
    except search_index.WriterBusy as error:
        raise click.ClickException(f"{error}; try again later") from None
    except search.SearchUnavailable as error:
        detail = f"{error.operation}, {error}" if isinstance(error, search_index.IndexWriteFailed) else str(error)
        raise click.ClickException(f"rebuild failed ({detail}); ranked search stays off, run it again") from None
    click.echo("The search index is rebuilt and ready.")


@search_index_group.command('status')
def search_index_status():
    """Show whether the index is ready, whether the engine answers, and the queue."""
    status = search_index.get_status(_search_client('index'))
    oldest = status['oldest_queued_seconds']
    error = status['engine_error']
    click.echo(f"ready: {'yes' if status['ready'] else 'no'}")
    if error is None:
        engine = 'reachable'
    elif status['key_refused']:
        engine = f"refused MEILISEARCH_INDEX_KEY ({error})"
    elif status['engine_reachable']:
        engine = f"answered with an error ({error})"
    else:
        engine = f"unreachable ({error})"
    click.echo("engine: " + engine)
    click.echo("index: " + {True: 'present', False: 'missing', None: 'unknown'}[status['index_exists']])
    click.echo(f"queued: {status['queued']}")
    click.echo(f"oldest queued: {'-' if oldest is None else f'{oldest:.0f} s ago'}")
    if status['key_refused']:
        raise click.ClickException("the search engine refused the key; if it lost its data, recreate the keys "
                                   "and rebuild (docs/operations.md, Ranked search)")
    if error is not None:
        raise click.ClickException("the search engine can't be reached" if not status['engine_reachable']
                                   else "the search engine answered with an error")
