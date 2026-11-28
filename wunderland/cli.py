import logging
import os
import re

import click

from . import db, uploads
from .config import setting

logger = logging.getLogger(__name__)


@click.command()
def clean():
    """Delete expired unconfirmed users, expired sessions, and old or orphaned staged submission files."""
    with db.pool.connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute("DELETE FROM users WHERE confirmation_token_expires_at < NOW()")
            users = cursor.rowcount
            cursor.execute("DELETE FROM sessions WHERE expires_at < NOW()")
            sessions = cursor.rowcount
    logger.info("Deleted %d expired unconfirmed users and %d expired sessions", users, sessions)

    drafts = db.delete_stale_drafts(setting('draft_retention_days'))
    for submission_id in drafts:
        uploads.delete_staged(submission_id)

    expired = db.get_expired_submissions(setting('submission_retention_days'))
    for submission_id in expired:
        uploads.delete_staged(submission_id)
        db.delete_submission_files(submission_id)

    orphans = sweep_orphaned_staging()
    logger.info("Deleted %d stale drafts, the staged files of %d rejected or withdrawn submissions "
                "and %d staging directories without a submission", len(drafts), len(expired), orphans)


def sweep_orphaned_staging():
    """Remove staging directories whose submission row is gone; returns how many."""
    try:
        names = os.listdir(uploads.SUBMISSIONS_DIR)
    except FileNotFoundError:
        return 0
    # Only names submission_dir() would make, so "007" or "²" can't point it at another directory.
    candidates = [int(name) for name in names if re.fullmatch(r"[1-9][0-9]*", name)
                  and os.path.isdir(os.path.join(uploads.SUBMISSIONS_DIR, name))]
    # Read after listing: a submission's row is committed before its directory is made,
    # so a directory created in between still finds its row.
    known = db.get_submission_ids()
    orphans = [submission_id for submission_id in candidates if submission_id not in known]
    for submission_id in orphans:
        uploads.delete_staged(submission_id)
    return len(orphans)
