"""The admin area: review submissions, fix them, approve or reject them."""
from flask import Blueprint, abort, flash, g, redirect, render_template, request, url_for

from .. import db, helpers, uploads
from ..access import admin_required
from ..config import ALLOWED_FILE_EXTENSIONS, setting
from .submit import flash_messages, platform_names

admin = Blueprint('admin', __name__)

# Filters on the submissions list: (statuses, oldest first).
LIST_FILTERS = {
    'pending': (('pending',), True),
    'draft': (('draft',), False),
    'approved': (('approved',), False),
    'rejected': (('rejected',), False),
    'withdrawn': (('withdrawn',), False),
    'all': (None, False),
}
EDITABLE_STATUSES = db.OPEN_STATUSES


def get_submission_or_404(submission_id):
    submission = db.get_submission(submission_id)
    if not submission:
        abort(404)
    return submission


def metadata_values(submission):
    if request.method == 'POST' and request.endpoint == 'admin.metadata':
        values = {name: request.form.get(name, '') for name in uploads.ADMIN_FIELDS}
        values['platforms'] = request.form.getlist('platforms')
        values['no_icon'] = bool(request.form.get('no_icon'))
        return values
    values = {name: submission.get(name) or '' for name in uploads.ADMIN_FIELDS}
    values['platforms'] = submission['platforms']
    values['no_icon'] = submission['no_icon']
    return values


def naming_values(submission):
    if request.method == 'POST' and request.endpoint == 'admin.naming':
        return {name: request.form.get(name, '') for name in uploads.NAMING_FIELDS}
    return {name: submission.get(name) or '' for name in uploads.NAMING_FIELDS}


def render_review(submission, errors=None, status=200):
    """The review page. errors maps fields to messages, from the form that was posted."""
    editable = submission['status'] in EDITABLE_STATUSES
    warnings = []
    if submission['version']:
        warning = uploads.version_warning(submission['version'])
        if warning:
            warnings.append(warning)
    warnings += uploads.name_warnings(submission)
    content = db.get_item(submission['content_id'], include_hidden=True) if submission['content_id'] else None
    return render_template(
        "admin/review.html",
        submission=submission,
        editable=editable,
        errors=errors or {},
        values=metadata_values(submission),
        naming=naming_values(submission),
        names=uploads.names(submission),
        final_paths=uploads.final_paths(submission),
        problems=uploads.approval_problems(submission) if submission['status'] == 'pending' else {},
        review_warnings=warnings,
        content=content,
        categories=db.get_categories(),
        platforms=db.get_platforms(),
        platform_names=platform_names(),
        types_without_icons=uploads.types_without_icons(),
        allowed_extensions=sorted(ALLOWED_FILE_EXTENSIONS),
        max_screenshots=setting('max_screenshots'),
    ), status


def editable_submission(submission_id):
    """The submission, or a redirect back to it when it's no longer editable."""
    submission = get_submission_or_404(submission_id)
    if submission['status'] not in EDITABLE_STATUSES:
        flash(f"This submission is {submission['status']} and can't be changed.", "danger")
        return submission, redirect(url_for('.review', submission_id=submission_id))
    return submission, None


def back(submission_id, anchor=None):
    return redirect(url_for('.review', submission_id=submission_id, _anchor=anchor))


@admin.route("/")
@admin_required
def dashboard():
    counts = {status: db.count_submissions([status]) for status in ('pending', 'draft')}
    return render_template("admin/dashboard.html", counts=counts)


@admin.route("/submissions")
@admin_required
def submissions():
    status = request.args.get('status', 'pending')
    if status not in LIST_FILTERS:
        abort(404)
    statuses, oldest_first = LIST_FILTERS[status]
    rows, pages, out_of_range = helpers.paginate(lambda offset, limit: db.get_submissions(
        statuses=statuses, offset=offset, limit=limit, oldest_first=oldest_first))
    if out_of_range:
        return out_of_range
    return render_template("admin/submissions.html", submissions=rows, pages=pages, status=status,
                           filters=LIST_FILTERS)


@admin.route("/submissions/<int:submission_id>")
@admin_required
def review(submission_id):
    return render_review(get_submission_or_404(submission_id))


@admin.route("/submissions/<int:submission_id>/metadata", methods=['POST'])
@admin_required
def metadata(submission_id):
    submission, refused = editable_submission(submission_id)
    if refused:
        return refused
    errors, notices, warnings = uploads.save_form(
        submission, request.form, request.files, g.user['id'], uploads.ADMIN_FIELDS, strict=False)
    flash_messages(notices, warnings)
    if errors:
        flash("Some fields weren't saved; see below.", "danger")
        return render_review(db.get_submission(submission_id), errors, 400)
    flash("Saved.", "success")
    return back(submission_id, 'metadata')


@admin.route("/submissions/<int:submission_id>/naming", methods=['POST'])
@admin_required
def naming(submission_id):
    submission, refused = editable_submission(submission_id)
    if refused:
        return refused
    values, errors = uploads.clean_names(request.form)
    if errors:
        flash("The names weren't saved; see below.", "danger")
        return render_review(submission, errors, 400)
    db.update_submission(submission_id, values)
    flash("Names saved.", "success")
    return back(submission_id, 'naming')


@admin.route("/submissions/<int:submission_id>/files", methods=['POST'])
@admin_required
@helpers.accepts_uploads
def files(submission_id):
    """Replace, add or remove files: the same inputs as the user's edit form."""
    submission, refused = editable_submission(submission_id)
    if refused:
        return refused
    errors, notices, warnings = uploads.save_form(
        submission, request.form, request.files, g.user['id'], (), strict=False)
    flash_messages(notices, warnings)
    if errors:
        flash("Not every file was saved; see below.", "danger")
        return render_review(db.get_submission(submission_id), errors, 400)
    flash("Files updated.", "success")
    return back(submission_id, 'files')


@admin.route("/submissions/<int:submission_id>/screenshots/<int:file_id>/move", methods=['POST'])
@admin_required
def move_screenshot(submission_id, file_id):
    submission, refused = editable_submission(submission_id)
    if refused:
        return refused
    offset = -1 if request.form.get('direction') == 'up' else 1
    if not db.move_screenshot(submission_id, file_id, offset):
        flash("That screenshot can't move further.", "danger")
    return back(submission_id, 'files')


@admin.route("/submissions/<int:submission_id>/approve", methods=['POST'])
@admin_required
def approve(submission_id):
    get_submission_or_404(submission_id)
    visible = not request.form.get('hide')
    try:
        content = uploads.publish(submission_id, g.user['id'], visible=visible)
    except uploads.PublishError as error:
        flash(str(error), "danger")
        return render_review(get_submission_or_404(submission_id), error.problems, 400)
    flash("Published." if visible else "Published, hidden: only admins can see it until you show it.", "success")
    return redirect(url_for('store.item', content_id=content['id']))


@admin.route("/submissions/<int:submission_id>/reject", methods=['POST'])
@admin_required
def reject(submission_id):
    submission = get_submission_or_404(submission_id)
    reason = (request.form.get('reason') or '').strip()
    if submission['status'] != 'pending':
        flash("Only pending submissions can be rejected.", "danger")
        return back(submission_id)
    if not reason:
        flash("Give a reason; the submitter sees it.", "danger")
        return render_review(submission, {'reason': "A reason is required."}, 400)
    uploads.reject(submission, g.user['id'], reason[:5000])
    flash("Rejected.", "success")
    return redirect(url_for('.submissions'))


@admin.route("/submissions/<int:submission_id>/reopen", methods=['POST'])
@admin_required
def reopen(submission_id):
    submission = get_submission_or_404(submission_id)
    if submission['status'] != 'rejected':
        flash("Only rejected submissions can be reopened.", "danger")
        return back(submission_id)
    uploads.reopen(submission)
    flash("Reopened: it's pending again.", "success")
    return back(submission_id)


@admin.route("/submissions/<int:submission_id>/show", methods=['POST'])
@admin_required
def show(submission_id):
    """Make the item of an approved, hidden submission visible."""
    submission = get_submission_or_404(submission_id)
    if submission['status'] != 'approved' or not submission['content_id']:
        abort(404)
    db.set_content_visible(submission['content_id'], True)
    flash("It's in the store now.", "success")
    return redirect(url_for('store.item', content_id=submission['content_id']))
