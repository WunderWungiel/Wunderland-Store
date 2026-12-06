"""The user side of submissions: upload content, then follow and change it until it's reviewed."""
from flask import Blueprint, abort, current_app, flash, g, redirect, render_template, request, send_file, url_for
from itsdangerous import BadSignature, URLSafeSerializer
from psycopg.errors import UniqueViolation

from .. import db, helpers, uploads
from ..access import is_admin, login_required
from ..config import ALLOWED_FILE_EXTENSIONS, setting

submit = Blueprint('submit', __name__)

STATUS_LABELS = {
    'draft': "Draft: not sent for review yet",
    'pending': "Waiting for review",
    'approved': "Published",
    'rejected': "Rejected",
    'withdrawn': "Withdrawn",
}

# Served inline only as these types, and only for the slots whose signature was checked.
INLINE_TYPES = {'icon': 'image/png', 'screenshot': 'image/jpeg'}


@submit.app_template_global()
def submission_status(status):
    return STATUS_LABELS.get(status, status)


def platform_names():
    return {platform['id']: platform['name'] for platform in db.get_platforms()}


def own_submission(submission_id):
    """The current user's submission, or a 404, also for someone else's."""
    submission = db.get_submission(submission_id)
    if not submission or submission['user_id'] != g.user['id']:
        abort(404)
    return submission


def flash_messages(notices=(), warnings=()):
    for message in notices:
        flash(message, "info")
    for message in warnings:
        flash(message, "warning")


def form_values(submission=None):
    """The values to show in the form: what was posted, else the saved submission."""
    if request.method == 'POST':
        values = {name: request.form.get(name, '') for name in uploads.USER_FIELDS}
        values['platforms'] = request.form.getlist('platforms')
        values['no_icon'] = bool(request.form.get('no_icon'))
        values['addon_file_name'] = request.form.get('addon_file_name', '')
        return values
    if submission is None:
        return {'platforms': [], 'no_icon': False}
    values = {name: submission.get(name) or '' for name in uploads.USER_FIELDS}
    values['platforms'] = submission['platforms']
    values['no_icon'] = submission['no_icon']
    values['addon_file_name'] = submission.get('addon_file_name') or ''
    return values


def update_snapshot_signer():
    return URLSafeSerializer(current_app.secret_key, salt='submission-update-snapshot')


def render_form(submission=None, errors=None, status=200, *, item=None):
    initial = uploads.update_form_state(uploads.snapshot_item(item)) if item else None
    update_item = item
    if submission and submission['base'] is not None:
        update_item = db.get_item(submission['content_id'], include_hidden=is_admin())
    return render_template(
        "submit/form.html",
        submission=submission,
        update_item=update_item,
        initial=initial,
        update_snapshot=(update_snapshot_signer().dumps([g.user['id'], item['id'], initial['base']])
                         if initial else None),
        values=form_values(submission or initial),
        errors=errors or {},
        still_missing=uploads.missing(submission) if submission and submission['status'] == 'draft' else {},
        categories=db.get_categories(),
        platforms=db.get_platforms(),
        types_without_icons=uploads.types_without_icons(),
        allowed_extensions=sorted(ALLOWED_FILE_EXTENSIONS),
        max_screenshots=setting('max_screenshots'),
    ), status


def open_submission_limit_reached():
    if is_admin():
        return False
    return db.count_submissions(db.OPEN_STATUSES, user_id=g.user['id']) >= setting('max_pending_submissions')


def limit_message():
    return (f"You already have {setting('max_pending_submissions')} drafts and submissions waiting for review. "
            "Finish or withdraw one before starting another.")


@submit.route("/content/upload", methods=['GET', 'POST'])
@login_required
@helpers.accepts_uploads
def upload():
    if open_submission_limit_reached():
        flash(limit_message(), "danger")
        return redirect(url_for('.submissions'))

    if request.method == 'GET':
        return render_form()

    submission_id, errors, notices, warnings = uploads.create_submission(request.form, request.files, g.user['id'])
    flash_messages(notices, warnings)
    if errors:
        flash("Your upload was saved as a draft. Fix what's marked below, then send it for review.", "danger")
        return render_form(db.get_submission(submission_id), errors, 400)

    if is_admin() and request.form.get('publish_now'):
        try:
            content = uploads.publish(submission_id, g.user['id'])
        except uploads.PublishError as error:
            flash(f"{error} It's waiting for review instead.", "danger")
            return redirect(url_for('admin.review', submission_id=submission_id))
        flash("Published.", "success")
        return redirect(url_for('store.item', content_id=content['id']))

    flash("Thanks! Your submission is waiting for review.", "success")
    return redirect(url_for('.view', submission_id=submission_id))


@submit.route("/content/<int:content_id>/update", methods=['GET', 'POST'])
@login_required
@helpers.accepts_uploads
def update(content_id):
    item = db.get_item(content_id, include_hidden=is_admin())
    if not item or item['taken_down_at']:
        abort(404)
    if update_id := db.get_open_update(g.user['id'], content_id):
        return redirect(url_for('.edit', submission_id=update_id))
    if open_submission_limit_reached():
        flash(limit_message(), "danger")
        return redirect(url_for('.submissions'))
    if request.method == 'GET':
        return render_form(item=item)

    base = None
    if token := request.form.get('update_snapshot'):
        try:
            user_id, item_id, base = update_snapshot_signer().loads(token)
        except BadSignature:
            abort(400)
        if (user_id, item_id) != (g.user['id'], content_id):
            abort(400)
    try:
        result = uploads.start_update(content_id, request.form, request.files, g.user['id'],
                                      include_hidden=is_admin(), base=base)
    except UniqueViolation as error:
        if error.diag.constraint_name != 'submissions_open_update_idx':
            raise
        update_id = db.get_open_update(g.user['id'], content_id)
        return redirect(url_for('.edit', submission_id=update_id) if update_id else url_for('.submissions'))
    if result is None:
        abort(404)
    submission_id, errors, notices, warnings = result
    flash_messages(notices, warnings)
    if errors:
        flash("Your update was saved as a draft. Fix what's marked below, then send it for review.", "danger")
        return render_form(db.get_submission(submission_id), errors, 400)
    flash("Thanks! Your update is waiting for review.", "success")
    return redirect(url_for('.view', submission_id=submission_id))


@submit.route("/submissions")
@login_required
def submissions():
    rows, pages, out_of_range = helpers.paginate(lambda offset, limit: db.get_submissions(
        user_id=g.user['id'], offset=offset, limit=limit))
    if out_of_range:
        return out_of_range
    return render_template("submit/list.html", submissions=rows, pages=pages)


@submit.route("/submissions/<int:submission_id>")
@login_required
def view(submission_id):
    submission = own_submission(submission_id)
    return render_template("submit/view.html", submission=submission, platform_names=platform_names(),
                           still_missing=uploads.missing(submission) if submission['status'] == 'draft' else {})


@submit.route("/submissions/<int:submission_id>/edit", methods=['GET', 'POST'])
@login_required
@helpers.accepts_uploads
def edit(submission_id):
    submission = own_submission(submission_id)
    if submission['status'] not in db.OPEN_STATUSES:
        flash("This submission can't be changed any more.", "danger")
        return redirect(url_for('.view', submission_id=submission_id))

    if request.method == 'GET':
        return render_form(submission)

    strict = submission['status'] == 'pending'
    errors, notices, warnings = uploads.save_form(
        submission, request.form, request.files, g.user['id'], uploads.USER_FIELDS, strict=strict)
    flash_messages(notices, warnings)
    submission = db.get_submission(submission_id)

    if not submission:
        abort(404)
    if errors:
        return render_form(submission, errors, 400)

    if submission['status'] == 'draft' and request.form.get('send'):
        problems = uploads.send_for_review(submission_id)
        if problems:
            flash("Your draft was saved, but it can't be sent for review until everything below is filled in.",
                  "danger")
            return render_form(submission, problems, 400)
        flash("Thanks! Your submission is waiting for review.", "success")
        return redirect(url_for('.view', submission_id=submission_id))

    flash("Saved.", "success")
    if submission['status'] == 'draft':
        return redirect(url_for('.edit', submission_id=submission_id))
    return redirect(url_for('.view', submission_id=submission_id))


@submit.route("/submissions/<int:submission_id>/withdraw", methods=['POST'])
@login_required
def withdraw(submission_id):
    submission = own_submission(submission_id)
    if submission['status'] not in db.OPEN_STATUSES:
        flash("Only drafts and submissions waiting for review can be withdrawn.", "danger")
        return redirect(url_for('.view', submission_id=submission_id))
    if not uploads.withdraw(submission):
        flash("This submission changed before it could be withdrawn.", "danger")
        return redirect(url_for('.submissions'))
    flash("Draft deleted." if submission['status'] == 'draft' else "Submission withdrawn.", "success")
    return redirect(url_for('.submissions'))


@submit.route("/submissions/<int:submission_id>/again", methods=['POST'])
@login_required
def again(submission_id):
    submission = own_submission(submission_id)
    if submission['status'] != 'rejected':
        abort(404)
    if submission['base'] is not None and not db.get_item(submission['content_id'], include_hidden=True):
        flash("The item this update was for no longer exists, so it can't be submitted again.", "danger")
        return redirect(url_for('.view', submission_id=submission_id))
    if submission['base'] is not None and (update_id := db.get_open_update(g.user['id'], submission['content_id'])):
        return redirect(url_for('.edit', submission_id=update_id))
    if open_submission_limit_reached():
        flash(limit_message(), "danger")
        return redirect(url_for('.view', submission_id=submission_id))
    try:
        new_id = uploads.copy_submission(submission, g.user['id'])
    except uploads.UpdateFormConflict as error:
        flash(str(error), "danger")
        return redirect(url_for('.submissions'))
    except UniqueViolation as error:
        if error.diag.constraint_name != 'submissions_open_update_idx':
            raise
        flash("You already have an open update for this item.", "danger")
        return redirect(url_for('.submissions'))
    flash("A new draft was made from your submission. Change what the reviewers asked for, then send it.", "success")
    return redirect(url_for('.edit', submission_id=new_id))


@submit.route("/submissions/<int:submission_id>/files/<int:file_id>")
@login_required
def file(submission_id, file_id):
    """A submission's file, for its submitter and for admins. Never cached by shared caches."""
    submission = db.get_submission(submission_id)
    if not submission or (submission['user_id'] != g.user['id'] and not is_admin()):
        abort(404)
    files = submission['files']
    rows = [row for kind in ('file', 'addon', 'icon') if (row := files[kind])] + files['screenshots']
    row = next((row for row in rows if row['id'] == file_id), None)
    if row and row['live_name'] is not None:
        item = db.get_item(submission['content_id'], include_hidden=True)
        row = uploads.live_row_for_item(row, item)
    path = uploads.submission_file_path(submission_id, row) if row else None
    if not path:
        abort(404)

    inline_type = INLINE_TYPES.get(row['kind'])
    response = send_file(
        path,
        mimetype=inline_type or 'application/octet-stream',
        as_attachment=inline_type is None,
        download_name=row['original_name'],
        max_age=0,
    )
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['Cache-Control'] = 'private, no-cache'
    return response
