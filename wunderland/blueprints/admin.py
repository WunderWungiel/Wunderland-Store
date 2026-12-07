"""The admin area: review submissions, fix them, approve or reject them; edit published content and news."""
import os
from datetime import datetime

from flask import Blueprint, abort, flash, g, redirect, render_template, request, url_for
from psycopg.errors import UniqueViolation

from .. import db, editing, helpers, news, notify, uploads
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


ACTION_LABELS = {
    'approve': "Approved", 'reject': "Rejected", 'reopen': "Reopened", 'show': "Shown in the store",
    'hide': "Hidden", 'edit': "Edited", 'replace': "File replaced", 'rename': "File renamed",
    'repoint': "File name changed", 'remove': "File removed", 'screenshots': "Screenshots changed",
    'takedown': "Taken down", 'restore': "Restored after a takedown",
    'update': "Update applied",
    'news_create': "Written", 'news_edit': "Edited", 'news_delete': "Deleted",
}


def _shorten(value, limit=80):
    text = '' if value is None else str(value)
    return text if len(text) <= limit else text[:limit - 1] + '…'


def _change_value(value):
    if isinstance(value, list):
        value = ', '.join(str(part) for part in value)
    return _shorten(value) or '(empty)'


def change_label(key):
    if key in uploads.METADATA_FIELDS:
        return uploads.METADATA_FIELDS[key][0]
    return key.replace('_', ' ').capitalize()


def describe_changes(action, changes):
    """Lines for one log row's changes, for the History list."""
    changes = changes or {}
    if action == 'approve':
        return [] if changes.get('visible', True) else ["hidden at first"]
    if action == 'reject':
        return [f"Reason: {_shorten(changes.get('reason'), 200)}"]
    if action == 'takedown':
        lines = [f"Reason: {_shorten(changes.get('reason'), 200)}"]
        for key, label in (('moved', "Moved out"), ('kept', "Kept, used by other items"), ('missing', "Missing")):
            if changes.get(key):
                lines.append(f"{label}: {_change_value(changes[key])}")
        return lines
    lines = []
    for key, value in changes.items():
        if action == 'update' and key == 'files':
            for entry in value:
                label = uploads.FILE_LABELS[entry['slot']]
                lines.append(f"{label}: {_change_value(entry['old_name'])} → {_change_value(entry['new_name'])}")
        elif key == 'text' and value is True:
            lines.append("Text changed")
        elif key == 'id':
            lines.append(f"ID: {value}")
        elif isinstance(value, list) and len(value) == 2:
            lines.append(f"{change_label(key)}: {_change_value(value[0])} → {_change_value(value[1])}")
        else:
            lines.append(f"{change_label(key)}: {_change_value(value)}")
    return lines


def history(content_id=None, submission_id=None, news_id=None):
    """The newest admin log rows for the History section, with a label and change lines each."""
    rows = []
    for row in db.get_log(content_id=content_id, submission_id=submission_id, news_id=news_id):
        changes = row['changes'] or {}
        label = ACTION_LABELS.get(row['action'], row['action'])
        if 'review' in changes:
            label = "Review hidden" if row['action'] == 'hide' else "Review restored"
        rows.append(dict(row, label=label, lines=describe_changes(row['action'], changes)))
    return rows


def render_review(submission, errors=None, status=200):
    """The review page. errors maps fields to messages, from the form that was posted."""
    editable = submission['status'] in EDITABLE_STATUSES
    warnings = []
    if submission['version']:
        warning = uploads.version_warning(submission['version'])
        if warning:
            warnings.append(warning)
    update = submission['base'] is not None
    if not update:
        warnings += uploads.name_warnings(submission)
    content = db.get_item(submission['content_id'], include_hidden=True)
    plan = uploads.update_file_plan(submission, content) if update and content and editable else None
    return render_template(
        "admin/review.html",
        submission=submission,
        editable=editable,
        errors=errors or {},
        values=metadata_values(submission),
        naming=naming_values(submission),
        names=uploads.names(submission) if not update else {},
        final_paths=uploads.final_paths(submission) if not update else [],
        changes=(uploads.update_changes(submission, content, plan)
                 if update and submission['status'] != 'approved' else []),
        problems=(uploads.approval_problems(submission, item=content, plan=plan)
                  if submission['status'] == 'pending' else {}),
        update_revision=uploads.update_revision(submission, content, plan) if plan else None,
        review_warnings=warnings,
        content=content,
        history=history(submission_id=submission['id']),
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
    pending, _ = db.get_submissions(statuses=('pending',), limit=5, oldest_first=True)
    return render_template("admin/dashboard.html", counts=counts, pending=pending, news_count=db.count_news())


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
        return render_review(get_submission_or_404(submission_id), errors, 400)
    flash("Saved.", "success")
    return back(submission_id, 'metadata')


@admin.route("/submissions/<int:submission_id>/naming", methods=['POST'])
@admin_required
def naming(submission_id):
    submission, refused = editable_submission(submission_id)
    if refused:
        return refused
    update = submission['base'] is not None
    if update and not submission['files']['addon']:
        flash("This update has no extra file to name.", "danger")
        return back(submission_id, 'naming')
    fields = ('addon_file_name',) if update else uploads.NAMING_FIELDS
    values, errors = uploads.clean_names(request.form, fields)
    if errors:
        flash("The names weren't saved; see below.", "danger")
        return render_review(submission, errors, 400)
    with db.pool.connection() as connection, connection.cursor() as cursor:
        locked = db.lock_submission_state(cursor, submission_id)
        if not locked or locked['status'] not in EDITABLE_STATUSES or locked['updated_at'] != submission['updated_at']:
            flash("This submission changed before the names could be saved.", "danger")
            return back(submission_id, 'naming')
        db.update_submission(submission_id, values, cursor=cursor)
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
        return render_review(get_submission_or_404(submission_id), errors, 400)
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
    submission = get_submission_or_404(submission_id)
    update = submission['base'] is not None
    visible = not request.form.get('hide')
    try:
        if update:
            content = uploads.apply_update(submission_id, g.user['id'],
                                           reviewed_revision=request.form.get('reviewed_revision'))
        else:
            content = uploads.publish(submission_id, g.user['id'], visible=visible)
    except uploads.PublishError as error:
        flash(str(error), "danger")
        return render_review(get_submission_or_404(submission_id), error.problems, 400)
    notify.submission_reviewed(submission_id)
    if update:
        flash("Update applied.", "success")
    else:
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
    try:
        uploads.reject(submission, g.user['id'], reason[:5000])
    except ValueError:
        flash("Only pending submissions can be rejected.", "danger")  # its status changed meanwhile
        return back(submission_id)
    notify.submission_reviewed(submission_id)
    flash("Rejected.", "success")
    return redirect(url_for('.submissions'))


@admin.route("/submissions/<int:submission_id>/reopen", methods=['POST'])
@admin_required
def reopen(submission_id):
    submission = get_submission_or_404(submission_id)
    if submission['status'] != 'rejected':
        flash("Only rejected submissions can be reopened.", "danger")
        return back(submission_id)
    try:
        uploads.reopen(submission, g.user['id'])
    except UniqueViolation as error:
        if error.diag.constraint_name != 'submissions_open_update_idx':
            raise
        flash("The submitter already has an open update for this item.", "danger")
        return back(submission_id)
    except ValueError:
        flash("Only rejected submissions can be reopened.", "danger")
        return back(submission_id)
    flash("Reopened: it's pending again.", "success")
    return back(submission_id)


def preview_item(submission, content=None):
    """The item page as it would look after approval, with the proposal's files.

    Returns None without a category, which the page needs.
    """
    if not submission['category']:
        return None
    submission_id = submission['id']
    files = submission['files']

    def file_url(row):
        return url_for('submit.file', submission_id=submission_id, file_id=row['id']) if row else None

    plan = uploads.update_file_plan(submission, content) if content else None
    if uploads.has_icon(submission) and (not plan or plan['icon']['name']):
        icon_url = file_url(files['icon'])
    elif uploads.shows_icons(submission):
        icon_url = url_for('content', filename='icons/Store.png')  # what approval falls back to
    else:
        icon_url = None
    names = platform_names()
    # An update leaves the fields it doesn't change as they are on the live item now.
    proposed = uploads.proposed_metadata(submission) if content else None

    def value(name, column=None):
        return submission[name] if proposed is None or (column or name) in proposed else content[name]

    item = {name: value(name) for name in ('title', 'description', 'publisher', 'version', 'latest_url', 'addon_text')}
    item.update(category=value('category', 'category_id'), content_type=value('content_type', 'category_id'))
    platform_ids = (submission['platforms'] if proposed is None or 'platforms' in proposed
                    else [platform['id'] for platform in content['platforms']])
    file_name = plan['file']['name'] if plan else uploads.names(submission)['file_name']
    if plan and plan['file']['old'] == file_name and not plan['file']['changed']:
        size = uploads.snapshot_item(content)['sizes']['file'].get(file_name)
    else:
        size = files['file']['size'] if files['file'] else None
    item.update(
        id=f"preview-{submission_id}",
        visible=True,
        rating=0,
        meta_description='',
        platforms=[{'id': platform_id, 'name': names.get(platform_id, platform_id)}
                   for platform_id in platform_ids],
        file=file_name,
        size=size,
        file_url=file_url(files['file']) if file_name else None,
        addon_url=file_url(files['addon']) if not plan or plan['addon']['name'] else None,
        icon_url=icon_url,
        screenshots=[row['original_name'] for row in files['screenshots']],
        screenshot_urls=[file_url(row) for row in files['screenshots']],
        page_url=url_for('.preview', submission_id=submission_id),
        images_url=url_for('.preview_images', submission_id=submission_id),
        rate_url=None,
        update_preview=content is not None,
    )
    return item


def preview_or_back(submission_id):
    """(item, None), or (None, a redirect) when the submission can't be previewed."""
    submission = get_submission_or_404(submission_id)
    if submission['status'] == 'approved':
        # Its staged files are gone; the item itself is the preview now.
        if submission['content_id']:
            return None, redirect(url_for('store.item', content_id=submission['content_id']))
        flash("This submission was published and its item deleted, so there's nothing to preview.", "danger")
        return None, back(submission_id)
    content = None
    if submission['base'] is not None:
        content = db.get_item(submission['content_id'], include_hidden=True)
        if not content:
            flash("The item no longer exists.", "danger")
            return None, back(submission_id)
    item = preview_item(submission, content)
    if not item:
        flash("Pick a category first: the preview needs it.", "danger")
        return None, back(submission_id)
    return item, None


@admin.route("/submissions/<int:submission_id>/preview")
@admin_required
def preview(submission_id):
    item, redirect_response = preview_or_back(submission_id)
    if redirect_response:
        return redirect_response
    return render_template("item.html", item=item, recommended=None, preview=submission_id)


@admin.route("/submissions/<int:submission_id>/preview/images")
@admin_required
def preview_images(submission_id):
    item, redirect_response = preview_or_back(submission_id)
    if redirect_response:
        return redirect_response
    if not item['screenshot_urls']:
        return redirect(item['page_url'])
    return render_template("images.html", item=item, preview=submission_id)


@admin.route("/submissions/<int:submission_id>/show", methods=['POST'])
@admin_required
def show(submission_id):
    """Make the item of an approved, hidden submission visible."""
    submission = get_submission_or_404(submission_id)
    if submission['base'] is not None or submission['status'] != 'approved' or not submission['content_id']:
        abort(404)
    item = db.get_item(submission['content_id'], include_hidden=True)
    if item and item['taken_down_at']:
        flash("It's taken down: restore it on its edit page first.", "danger")
        return redirect(url_for('.edit', content_id=item['id'], _anchor='takedown'))
    was_hidden = db.get_item(submission['content_id']) is None
    with db.pool.connection() as connection, connection.cursor() as cursor:
        db.set_content_visible(submission['content_id'], True, cursor=cursor)
        if was_hidden:
            db.log(cursor, g.user['id'], 'show', content_id=submission['content_id'], submission_id=submission_id)
    if was_hidden:
        notify.submission_reviewed(submission_id)
    flash("It's in the store now.", "success")
    return redirect(url_for('store.item', content_id=submission['content_id']))


# Published content (docs/management-phase2.md)

VISIBILITY_FILTERS = {'all': None, 'visible': True, 'hidden': False}


@admin.route("/content")
@admin_required
def content_list():
    """Every item, hidden ones too, with search and filters."""
    search = (request.args.get('q') or '').strip()[:200] or None
    types = {content_type['id']: content_type for content_type in db.get_content_types()}
    type_id = request.args.get('type') if request.args.get('type') in types else None
    category_id = request.args.get('category', type=int)
    category = db.get_category(category_id) if category_id else None
    if category and type_id and category['type_id'] != type_id:
        category = None
    visibility = request.args.get('visibility') if request.args.get('visibility') in VISIBILITY_FILTERS else 'all'
    only_missing = request.args.get('missing') == '1'
    content_ids = editing.ids_with_missing_files() if only_missing else None

    rows, pages, out_of_range = helpers.paginate(lambda offset, limit: db.get_content(
        include_hidden=True, visible=VISIBILITY_FILTERS[visibility], search=search, content_type_id=type_id,
        category_id=category['id'] if category else None, content_ids=content_ids, offset=offset, limit=limit))
    if out_of_range:
        return out_of_range
    for row in rows:
        row['missing'] = editing.missing_files(row)
    filters = {'q': search or '', 'type': type_id or '', 'category': category['id'] if category else '',
               'visibility': visibility, 'missing': '1' if only_missing else ''}
    return render_template(
        "admin/content_list.html", items=rows, pages=pages, filters=filters,
        page_args={name: value for name, value in filters.items() if value and value != 'all'},
        types=list(types.values()), categories=db.get_categories(content_type_id=type_id))


def get_content_or_404(content_id):
    item = db.get_item(content_id, include_hidden=True)
    if not item:
        abort(404)
    return item


def render_edit(item, errors=None, status=200):
    """The edit page of a published item. errors maps fields to messages from the metadata form."""
    if errors is not None and request.endpoint == 'admin.edit_metadata':
        values = {name: request.form.get(name, '') for name in editing.EDIT_FIELDS}
        values['platforms'] = request.form.getlist('platforms')
    else:
        values = editing.form_values(item)
    missing = editing.missing_files(item)
    slots = []
    for slot, spec in editing.SLOTS.items():
        name = editing.current_name(slot, item)
        path = editing.content_path(spec['directory'], name) if name else None
        on_disk = bool(path) and os.path.isfile(path)
        if request.endpoint == 'admin.edit_files' and request.form.get('slot') == slot:
            typed = request.form.get(f'{slot}_name', '')
        else:
            typed = name or ''
        slots.append({
            'slot': slot,
            'label': spec['label'],
            'directory': spec['directory'],
            'name': name,
            'typed': typed,
            'on_disk': on_disk,
            'size': os.path.getsize(path) if on_disk else None,
            'users': db.rows_using(spec['directory'], name, exclude_id=item['id']) if name else [],
            # An empty slot's upload gets a default name; for files it depends on the upload's extension.
            'placeholder': editing.default_name(slot, item, 'png') if slot == 'icon' and not name else '',
            'removable': bool(name) and (slot != 'file' or bool(item['latest_url'])),
            'accept': '.png,image/png' if slot == 'icon' else '',
        })
    prefix = item['screenshot_prefix']
    screenshots = []
    for number in range(1, item['screenshot_count'] + 1):
        on_disk = bool(prefix) and os.path.isfile(editing.screenshot_path(prefix, number))
        screenshots.append({'number': number, 'name': editing.screenshot_name(prefix, number), 'on_disk': on_disk})
    if request.endpoint == 'admin.edit_screenshots' and request.form.get('action') == 'prefix':
        typed_prefix = request.form.get('screenshot_prefix', '')
    else:
        typed_prefix = prefix or ''
    return render_template(
        "admin/content.html",
        item=item,
        screenshots=screenshots,
        screenshot_extras=[editing.screenshot_name(prefix, number) for number in editing.screenshot_extras(item)],
        prefix_users=db.rows_using('screenshots', prefix, exclude_id=item['id']) if prefix else [],
        typed_prefix=typed_prefix,
        prefix_placeholder='' if prefix else editing.default_screenshot_prefix(item),
        max_screenshots=setting('max_screenshots'),
        values=values,
        errors=errors or {},
        slots=slots,
        default_icon=editing.DEFAULT_ICON,
        missing=missing,
        version_warning=uploads.version_warning(item['version']),
        submissions=db.get_submissions_for_content(item['id']),
        takedown_plan=None if item['taken_down_at'] else editing.takedown_plan(item),
        taken_down_files=editing.taken_down_files(item['id']) if item['taken_down_at'] else [],
        uploaders=db.get_uploader_emails(item['id']),
        history=history(content_id=item['id']),
        categories=db.get_categories(),
        platforms=db.get_platforms(),
    ), status


def back_to_content(content_id, anchor=None):
    return redirect(url_for('.edit', content_id=content_id, _anchor=anchor))


@admin.route("/content/<int:content_id>")
@admin_required
def edit(content_id):
    return render_edit(get_content_or_404(content_id))


@admin.route("/content/<int:content_id>/metadata", methods=['POST'])
@admin_required
def edit_metadata(content_id):
    result = editing.save_metadata(content_id, request.form, g.user['id'])
    if result is None:
        abort(404)
    errors, changes = result
    if errors:
        flash("Nothing was saved; see below.", "danger")
        return render_edit(get_content_or_404(content_id), errors, 400)
    if not changes:
        flash("Nothing changed.", "info")
    else:
        flash("Saved.", "success")
        warning = uploads.version_warning(request.form.get('version'))
        if warning and 'version' in changes:
            flash(warning, "warning")
    return back_to_content(content_id, 'metadata')


@admin.route("/content/<int:content_id>/visibility", methods=['POST'])
@admin_required
def visibility(content_id):
    visible = request.form.get('visible') == '1'
    if visible and get_content_or_404(content_id)['taken_down_at']:
        flash("It's taken down: restore it first.", "danger")
        return back_to_content(content_id, 'takedown')
    changed = editing.set_visible(content_id, visible, g.user['id'])
    if changed is None:
        abort(404)
    if changed:
        flash("It's in the store now." if visible else "Hidden: only admins can see it now.", "success")
    else:
        flash("It already was " + ("visible." if visible else "hidden."), "info")
    return back_to_content(content_id, 'metadata')


@admin.route("/content/<int:content_id>/files", methods=['POST'])
@admin_required
@helpers.accepts_uploads
def edit_files(content_id):
    """One file slot (main file, extra file, icon): save a new name and/or upload, or remove it."""
    slot = request.form.get('slot')
    if slot not in editing.SLOTS:
        abort(400)
    if request.form.get('action') == 'remove':
        result = editing.remove_file(content_id, slot, g.user['id'])
        if result is None:
            abort(404)
        (errors, message), warnings = result, []
    else:
        result = editing.save_file(content_id, slot, request.form, request.files, g.user['id'])
        if result is None:
            abort(404)
        errors, message, warnings = result
    if errors:
        flash("Nothing was changed; see below.", "danger")
        return render_edit(get_content_or_404(content_id), errors, 400)
    flash_messages([], warnings)
    flash(message, "info" if message == "Nothing changed." else "success")
    return back_to_content(content_id, 'files')


def screenshot_result(content_id, result):
    if result is None:
        abort(404)
    errors, message, warnings = result
    if errors:
        flash("Nothing was changed; see below.", "danger")
        return render_edit(get_content_or_404(content_id), errors, 400)
    flash_messages([], warnings)
    flash(message, "info" if message == "Nothing changed." else "success")
    return back_to_content(content_id, 'screenshots')


@admin.route("/content/<int:content_id>/screenshots", methods=['POST'])
@admin_required
@helpers.accepts_uploads
def edit_screenshots(content_id):
    """Change the prefix, add screenshots, or include one on disk past the count."""
    action = request.form.get('action')
    if action not in ('prefix', 'add', 'include'):
        abort(400)
    return screenshot_result(content_id, editing.save_screenshots(
        content_id, action, request.form, request.files, g.user['id']))


@admin.route("/content/<int:content_id>/screenshots/<int:number>/<any(move, replace, remove):action>",
             methods=['POST'])
@admin_required
@helpers.accepts_uploads
def edit_screenshot(content_id, number, action):
    return screenshot_result(content_id, editing.save_screenshots(
        content_id, action, request.form, request.files, g.user['id'], number=number))


@admin.route("/content/<int:content_id>/takedown", methods=['POST'])
@admin_required
def takedown(content_id):
    """Take an item down (a copyright notice, say), or restore one taken down."""
    item = get_content_or_404(content_id)
    if request.form.get('action') == 'restore':
        result = editing.restore(content_id, g.user['id'])
        if result is None:
            abort(404)
        (errors, message), warnings = result, []
    else:
        reason = request.form.get('takedown_reason')
        result = editing.take_down(content_id, reason, g.user['id'])
        if result is None:
            abort(404)
        errors, message, warnings = result
        if not errors and request.form.get('notify'):
            sent = notify.item_taken_down(content_id, item['title'], reason.strip(), g.user['id'])
            message += f" E-mailed {sent} uploader{'' if sent == 1 else 's'}." if sent else " No e-mail was sent."
    if errors:
        flash("Nothing was changed; see below.", "danger")
        return render_edit(get_content_or_404(content_id), errors, 400)
    flash_messages([], warnings)
    flash(message, "success")
    return back_to_content(content_id, 'takedown')


# Written reviews (docs/api.md): hide or restore the text; the stars always stay.

def render_reviews(item, status=200, selected=None, lookup_id=None):
    """The moderation page of an item's written reviews, hidden ones included."""
    reviews, pages, out_of_range = helpers.paginate(
        lambda offset, limit: db.get_admin_reviews(item['id'], offset, limit))
    if out_of_range:
        return out_of_range
    return render_template(
        "admin/reviews.html",
        item=item,
        reviews=reviews,
        pages=pages,
        selected=selected,
        lookup_id=lookup_id,
        history=history(content_id=item['id']),
    ), status


@admin.route("/content/<int:content_id>/reviews")
@admin_required
def content_reviews(content_id):
    """An item's written reviews, hidden ones too, for hiding and restoring their text."""
    item = get_content_or_404(content_id)
    lookup_id = request.args.get('review', type=int)
    selected = db.get_admin_review(content_id, lookup_id) if lookup_id else None
    return render_reviews(item, selected=selected, lookup_id=lookup_id)


@admin.route("/content/<int:content_id>/reviews/<int:review_id>/moderate", methods=['POST'])
@admin_required
def moderate_review(content_id, review_id):
    """Hide a written review's text or restore it; its stars keep counting either way."""
    item = get_content_or_404(content_id)
    action = request.form.get('action')
    if action not in ('hide', 'restore'):
        abort(400)
    try:
        viewed_at = datetime.fromisoformat(request.form.get('review_updated_at', ''))
    except (TypeError, ValueError):
        viewed_at = None  # an old or hand-made form has no text date to match
    result = db.moderate_review(content_id, review_id, action == 'hide', viewed_at, g.user['id'])
    if result is None:
        abort(404)
    if result == 'stale':
        flash("This review changed while you had the form open; nothing was changed. Its current text is below.",
              "danger")
        return render_reviews(item, status=409, selected=db.get_admin_review(content_id, review_id),
                              lookup_id=review_id)
    if result == 'unchanged':
        flash(f"It was already {'hidden' if action == 'hide' else 'visible'}.", "info")
    elif action == 'hide':
        flash("Review hidden: its text is off the site, its stars still count.", "success")
    else:
        flash("Review restored.", "success")
    return redirect(url_for('.content_reviews', content_id=content_id))


# News (docs/management-phase4.md)

@admin.route("/news")
@admin_required
def news_list():
    posts, pages, out_of_range = helpers.paginate(
        lambda offset, limit: db.get_news_admin(limit=limit, offset=offset))
    if out_of_range:
        return out_of_range
    return render_template("admin/news_list.html", posts=posts, pages=pages)


def get_news_or_404(news_id):
    row = db.get_news_row(news_id)
    if not row:
        abort(404)
    return row


def render_news(post, values, updated_at=None, errors=None, status=200, preview=None, current=None):
    """The write or edit page. post is the news row (None for a new post); values the title and text in the
    form; updated_at the version the form was filled from; current the post as saved, after a refused save."""
    return render_template(
        "admin/news_edit.html",
        post=post,
        values=values,
        updated_at=updated_at,
        errors=errors or {},
        preview=preview,
        current=current,
        file_missing=bool(post) and not os.path.isfile(db.news_path(post['file'])),
        history=history(news_id=post['id']) if post else [],
        title_max=news.TITLE_MAX,
    ), status


def save_news(post):
    """A POST of the write or edit form: Preview renders the text, Save saves it."""
    values, errors = news.clean(request.form)
    updated_at = request.form.get('updated_at', '') if post else None
    if (request.form.get('action') or '').lower() != 'save':
        # Anything but Save previews, so Enter in the title field never publishes.
        preview = db.render_markdown(values['text']) if 'text' not in errors else None
        return render_news(post, values, updated_at, errors, preview=preview)
    if errors:
        flash("Nothing was saved; see below.", "danger")
        return render_news(post, values, updated_at, errors, 400)
    if post is None:
        try:
            news_id = news.create(values['title'], values['text'], g.user['id'])
        except news.NewsError as error:
            flash("Nothing was saved; see below.", "danger")
            return render_news(None, values, errors=error.fields, status=400)
        flash("Saved: it's on the news page now.", "success")
        return redirect(url_for('.news_edit', news_id=news_id))
    unchanged = values['title'] == post['title'] and values['text'] == news.source(post)
    try:
        found = news.edit(post['id'], values['title'], values['text'], updated_at, g.user['id'])
    except news.NewsError as error:
        current = db.get_news_row(post['id'])
        if not current:
            return deleted_meanwhile(values)
        flash("Nothing was saved; see below.", "danger")
        if 'stale' not in error.fields:
            return render_news(post, values, updated_at, error.fields, 400)
        # The form now carries the current version, so saving again replaces it on purpose.
        return render_news(current, values, news.stamp(current), error.fields, 409, current={
            'title': current['title'], 'html': db.render_markdown(news.source(current))})
    if not found:
        return deleted_meanwhile(values)
    flash("Nothing changed." if unchanged else "Saved.", "info" if unchanged else "success")
    return redirect(url_for('.news_edit', news_id=post['id']))


def deleted_meanwhile(values):
    """The admin's text, in the form for a new post, after the post they edited was deleted."""
    return render_news(None, values, errors={'stale': "This post was deleted while you edited it. Your text is "
                                                      "below: Save makes it a new post."}, status=404)


@admin.route("/news/new", methods=['GET', 'POST'])
@admin_required
def news_new():
    if request.method == 'POST':
        return save_news(None)
    return render_news(None, {'title': '', 'text': ''})


@admin.route("/news/<int:news_id>", methods=['GET', 'POST'])
@admin_required
def news_edit(news_id):
    if request.method == 'POST':
        post = db.get_news_row(news_id)
        if not post:
            return deleted_meanwhile(news.clean(request.form)[0])
        return save_news(post)
    post = get_news_or_404(news_id)
    return render_news(post, {'title': post['title'], 'text': news.source(post)}, news.stamp(post))


@admin.route("/news/<int:news_id>/delete", methods=['POST'])
@admin_required
def news_delete(news_id):
    post = get_news_or_404(news_id)
    if request.form.get('confirm') != '1':
        flash("Nothing was deleted; see below.", "danger")
        return render_news(post, {'title': post['title'], 'text': news.source(post)}, news.stamp(post),
                           {'confirm': "Tick the box to delete this post."}, 400)
    if not news.delete(news_id, g.user['id']):
        abort(404)
    flash(f"Deleted “{post['title']}”.", "success")
    return redirect(url_for('.news_list'))
