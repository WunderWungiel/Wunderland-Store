"""Emails to submitters when their submission is reviewed (notify_submitters in the config), or taken down."""
from flask import current_app
from markupsafe import escape

from . import db, mail
from .config import LEGAL, setting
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

    update = submission['base'] is not None
    title = submission['base']['title'] if update else submission['title']
    if submission['status'] == 'approved':
        content = db.get_item(submission['content_id']) if submission['content_id'] else None
        if not content and not update:  # a hidden new item is announced once it is shown
            return
        url = (external_url_for('store.item', content_id=content['id']) if content else
               external_url_for('submit.view', submission_id=submission_id))
        if update:
            subject = f"Your update to {title} was approved"
            lines = [f'Your update to "{title}" was approved.', url]
        else:
            subject = f"{title} is in Wunderland Store"
            lines = [f"Your submission \"{title}\" was approved and is now in the store:", url]
    elif submission['status'] == 'rejected':
        url = external_url_for('submit.view', submission_id=submission_id)
        subject = f"Your update to {title} wasn't accepted" if update else f"{title} wasn't accepted"
        proposal = "update to" if update else "submission"
        lines = [f"Your {proposal} \"{title}\" wasn't accepted. The reviewer wrote:", "",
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


def item_taken_down(content_id, title, reason, admin_id):
    """Tell the uploaders of an item that it was taken down, and why. Returns how many were told.

    Unlike the review e-mails, it doesn't depend on notify_submitters: people are owed the reason when
    their content is removed (the admin may still choose not to send it). Not to the admin who took it
    down. A failure is logged, never raised: the takedown stands.
    """
    lines = [f"Your upload \"{title}\" was removed from Wunderland Store. The reason:", "", reason, "",
             f"If you think this is a mistake, or you have the right to share it, write to {LEGAL['email']} "
             "and explain why. How this works:", external_url_for('store.copyright')]
    text = "\n".join(lines)
    html = "<br>".join(str(escape(line)).replace("\n", "<br>") for line in lines)
    sent = 0
    for email in db.get_uploader_emails(content_id, exclude_user_id=admin_id):
        try:
            mail.send_email(f"{title} was removed from Wunderland Store", text, html, email)
            sent += 1
        except Exception:
            current_app.logger.exception("Failed to send the takedown email for item %s", content_id)
    return sent
