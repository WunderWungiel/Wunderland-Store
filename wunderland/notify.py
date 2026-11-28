"""Emails to submitters when their submission is reviewed (notify_submitters in the config)."""
from flask import current_app
from markupsafe import escape

from . import db, mail
from .config import setting
from .helpers import external_url_for


def submission_reviewed(submission_id):
    """Tell the submitter their submission was published or rejected.

    Call it after the decision is saved. It does nothing when notify_submitters is off, when
    the submitter reviewed their own upload or no longer exists, and while the item is hidden
    (admin.show sends it then). A failure is logged, never raised: the decision stands.
    """
    if not setting('notify_submitters'):
        return
    submission = db.get_submission(submission_id)
    if not submission or not submission['submitter_email'] or submission['user_id'] == submission['reviewed_by']:
        return

    title = submission['title']
    if submission['status'] == 'approved':
        content = db.get_item(submission['content_id']) if submission['content_id'] else None
        if not content:  # hidden, or deleted since
            return
        url = external_url_for('store.item', content_id=content['id'])
        subject = f"{title} is in Wunderland Store"
        lines = [f"Your submission \"{title}\" was approved and is now in the store:", url]
    elif submission['status'] == 'rejected':
        url = external_url_for('submit.view', submission_id=submission_id)
        subject = f"{title} wasn't accepted"
        lines = [f"Your submission \"{title}\" wasn't accepted. The reviewer wrote:", "",
                 submission['reviewer_note'] or '', "",
                 "You can see it, and submit it again with changes, here:", url]
    else:
        return
    lines += ["", "Thank you for contributing to Wunderland Store."]

    text = "\n".join(lines)
    html = "<br>".join(
        f'<a href="{escape(line)}">{escape(line)}</a>' if line == url else str(escape(line)).replace("\n", "<br>")
        for line in lines)
    try:
        mail.send_email(subject, text, html, submission['submitter_email'])
    except Exception:
        current_app.logger.exception("Failed to send the review email for submission %s", submission_id)
