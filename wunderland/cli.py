import logging
import os
import re
import time

import click

from . import db, editing, uploads
from .config import setting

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
