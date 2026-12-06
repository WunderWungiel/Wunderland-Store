"""Submissions: validation, naming, staging and publishing (docs/management-plan.md).

No Flask views here, so the submit and admin blueprints, and later the JSON API,
share one pipeline. Forms come in as Werkzeug MultiDicts (request.form, request.files).

Staged files live in SUBMISSIONS_DIR/<submission id>/<random token>, never under the
served content directory and never under the name the user sent. Publishing copies
them to their final names under CONTENT_DIR.
"""
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import struct
import unicodedata
from difflib import SequenceMatcher
from urllib.parse import urlsplit

from . import db
from .config import ALLOWED_FILE_EXTENSIONS, CONTENT_DIR, SUBMISSIONS_DIR, setting

logger = logging.getLogger(__name__)

CHUNK_SIZE = 1024 * 1024

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
JPEG_SIGNATURE = b"\xff\xd8\xff"
# The store shows icons at 66x66 and 46x46.
ICON_MAX_SIDE = 256

# Stricter than secure_filename, which allows dots and would let a prefix look like an extension.
PREFIX_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
FILE_NAME_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
UID_PATTERN = re.compile(r"0[xX]([0-9A-Fa-f]{8})")
SYMBIAN_VERSION_PATTERN = re.compile(r"\d+\.\d+\(\d+\)")
DOTTED_VERSION_PATTERN = re.compile(r"\d+(\.\d+)*")

# Metadata fields a form can carry, with their label and longest accepted value.
METADATA_FIELDS = {
    'title': ("Title", 200),
    'category_id': ("Category", None),
    'platforms': ("Platforms", None),
    'publisher': ("Publisher", 200),
    'version': ("Version", 50),
    'description': ("Description", 20000),
    'latest_url': ("Latest release URL", 2000),
    'uid': ("UID", None),
    'addon_text': ("Extra file text", 5000),
    'no_icon': ("This content has no icon", None),
    'submitter_note': ("Notes for the reviewers", 5000),
}
USER_FIELDS = tuple(METADATA_FIELDS)
# Admins see the submitter's note but don't edit it.
ADMIN_FIELDS = tuple(name for name in METADATA_FIELDS if name != 'submitter_note')
REQUIRED_FIELDS = ('title', 'category_id', 'publisher', 'version')
NAMING_FIELDS = {
    'prefix': "Prefix",
    'file_name': "Main file name",
    'addon_file_name': "Extra file name",
}

# File inputs: form name -> slot kind. Screenshots come as a list in 'screenshots', and a
# single screenshot is replaced through 'screenshot_<file id>'.
FILE_INPUTS = {'file': 'file', 'addon_file': 'addon', 'icon': 'icon'}
FILE_LABELS = {'file': "File", 'addon': "Extra file", 'icon': "Icon", 'screenshot': "Screenshot",
               'screenshots': "Screenshots"}
# Error keys for file slots match the form names.
SLOT_FIELDS = {'file': 'file', 'addon': 'addon_file', 'icon': 'icon', 'screenshot': 'screenshots'}
SLOT_DIRECTORIES = {'file': 'files', 'addon': 'files', 'icon': 'icons', 'screenshot': 'screenshots'}
ITEM_FILE_COLUMNS = {'file': 'file', 'addon': 'addon_file', 'icon': 'icon'}


class PublishError(Exception):
    """Approval failed; nothing was published. problems maps fields to messages."""

    def __init__(self, message, problems=None):
        super().__init__(message)
        self.problems = problems or {}


class UpdateFormConflict(Exception):
    """The update form is stale or editing would leave a pending proposal unchanged."""


# Reading forms

def _text(form, name, limit, single_line=True):
    value = form.get(name) or ''
    value = value.replace('\r\n', '\n').replace('\r', '\n')
    value = ' '.join(value.split()) if single_line else value.strip()
    if limit and len(value) > limit:
        return None, f"{METADATA_FIELDS[name][0]} can be at most {limit} characters long."
    return value or None, None


def normalize_uid(value):
    """'0X1234ABcd' -> '0x1234ABcd'; None for anything that isn't 0x and 8 hex digits."""
    match = UID_PATTERN.fullmatch(value or '')
    return f"0x{match.group(1)}" if match else None


def is_http_url(value):
    try:
        url = urlsplit(value)
    except ValueError:
        return False
    return url.scheme in ('http', 'https') and bool(url.hostname)


def clean_metadata(form, fields):
    """Read the metadata fields in fields from a form.

    Returns (values, platforms, errors): values holds every field that is valid, with
    empty ones as None; platforms is the list of platform IDs, or None when the form
    didn't carry valid ones; errors maps each invalid field to a message, and an
    invalid field is left out of values. An empty required field is not an error
    here: missing() reports it, and the caller decides whether that blocks a save.
    """
    values, errors = {}, {}
    platforms = None

    for name in fields:
        label, limit = METADATA_FIELDS[name]
        if name in ('title', 'publisher', 'version'):
            value, error = _text(form, name, limit)
        elif name in ('description', 'addon_text', 'submitter_note'):
            value, error = _text(form, name, limit, single_line=False)
        elif name == 'latest_url':
            value, error = _text(form, name, limit)
            if value and not is_http_url(value):
                value, error = None, "Latest release URL must start with http:// or https://."
        elif name == 'uid':
            raw = (form.get('uid') or '').strip()
            value, error = (normalize_uid(raw), None) if raw else (None, None)
            if raw and not value:
                error = "UID must be 0x followed by 8 hexadecimal digits, like 0x2001A5B3."
        elif name == 'category_id':
            raw = (form.get('category_id') or '').strip()
            value, error = None, None
            if raw:
                category = db.get_category(int(raw)) if raw.isdigit() and len(raw) < 10 else None
                if category:
                    value = category['id']
                else:
                    error = "Pick a category from the list."
        elif name == 'platforms':
            chosen = list(dict.fromkeys(value for value in form.getlist('platforms') if value))
            if all(db.get_platform(platform_id) for platform_id in chosen):
                platforms = chosen
            else:
                errors['platforms'] = "Pick platforms from the list."
            continue
        elif name == 'no_icon':
            value, error = bool(form.get('no_icon')), None
        else:
            raise ValueError(name)

        if error:
            errors[name] = error
        else:
            values[name] = value

    return values, platforms, errors


def version_warning(version):
    """A warning when the update checks can't compare a version, else None."""
    if not version or SYMBIAN_VERSION_PATTERN.fullmatch(version) or DOTTED_VERSION_PATTERN.fullmatch(version):
        return None
    return (f"Version {version!r} is neither a Symbian version like 1.02(3) nor a dotted one like 1.2.3, "
            "so the update checks can't compare it.")


def shows_icons(state):
    """Whether the submission's content type shows icons; True until a category is picked."""
    content_type = state.get('content_type')
    return content_type['show_icons'] if content_type else True


def types_without_icons():
    return [content_type['name'] for content_type in db.get_content_types() if not content_type['show_icons']]


def missing(state):
    """What a submission still needs before review, as {field: message}.

    state is a submission from db.get_submission(), or a proposed one shaped the same.
    """
    problems = {}
    for name in REQUIRED_FIELDS:
        if not state.get(name):
            problems[name] = f"{METADATA_FIELDS[name][0]} is required."
    base = state.get('base')
    if not state.get('platforms') and (base is None or base['platforms']):
        problems['platforms'] = "Pick at least one platform."
    files = state['files']
    if not files['file'] and not state.get('latest_url'):
        problems['file'] = "Upload a file or give a latest release URL."
    if shows_icons(state) and not files['icon'] and not state.get('no_icon'):
        problems['icon'] = "Upload an icon, or tick \"This content has no icon\"."
    if base is not None and not _update_edited(state):
        problems['update'] = "Change something before sending this update."
    return problems


# Checking uploaded files

def original_name(storage):
    # Old browsers send the whole client path.
    name = os.path.basename((storage.filename or '').replace('\\', '/')).strip()
    return name[:255] or 'upload'


def extension(name):
    """'game.n-gage' -> 'n-gage', lower-case, without the dot; '' without one."""
    return os.path.splitext(name)[1].lower().lstrip('.')


def _stream_size(stream):
    position = stream.tell()
    stream.seek(0, os.SEEK_END)
    size = stream.tell()
    stream.seek(position)
    return size


def _head(stream, length):
    stream.seek(0)
    data = stream.read(length)
    stream.seek(0)
    return data


def check_image(kind, head):
    """(error, warnings) for the first 24 bytes of an icon or screenshot."""
    if kind == 'icon':
        if len(head) < 24 or not head.startswith(PNG_SIGNATURE) or head[12:16] != b'IHDR':
            return "The icon must be a PNG image.", []
        width, height = struct.unpack('>II', head[16:24])
        warnings = []
        if width != height:
            warnings.append(f"The icon is {width}×{height}; a square one looks best.")
        if max(width, height) > ICON_MAX_SIDE:
            warnings.append(f"The icon is {width}×{height}; the store shows icons at 66×66, so "
                            f"{ICON_MAX_SIDE}×{ICON_MAX_SIDE} or smaller is plenty.")
        return None, warnings
    if not head.startswith(JPEG_SIGNATURE):
        return "Screenshots must be JPEG images.", []
    return None, []


def check_file(kind, storage):
    """(error, warnings) for an uploaded file in slot kind."""
    name = original_name(storage)
    label = FILE_LABELS[kind]
    if _stream_size(storage.stream) == 0:
        return f"{label}: {name} is empty.", []
    if kind in ('icon', 'screenshot'):
        error, warnings = check_image(kind, _head(storage.stream, 24))
        return (f"{name}: {error}" if error else None), warnings
    if extension(name) not in ALLOWED_FILE_EXTENSIONS:
        allowed = ', '.join(f".{ext}" for ext in sorted(ALLOWED_FILE_EXTENSIONS))
        return f"{label}: {name} isn't an accepted file type ({allowed}).", []
    return None, []


# Staging

def submission_dir(submission_id):
    return os.path.join(SUBMISSIONS_DIR, str(int(submission_id)))


def staged_path(submission_id, token):
    if not re.fullmatch(r"[0-9a-f]{32}", token):
        raise ValueError(f"not a staging token: {token!r}")
    return os.path.join(submission_dir(submission_id), token)


def _copy_hashing(source, destination):
    digest = hashlib.sha256()
    size = 0
    while chunk := source.read(CHUNK_SIZE):
        digest.update(chunk)
        destination.write(chunk)
        size += len(chunk)
    return size, digest.hexdigest()


def stage_file(submission_id, source, name):
    """Write a file object into the submission's staging directory under a new token.

    Returns {'token', 'size', 'sha256', 'original_name'}.
    """
    os.makedirs(submission_dir(submission_id), exist_ok=True)
    token = secrets.token_hex(16)
    path = staged_path(submission_id, token)
    try:
        with open(path, 'xb') as destination:
            source.seek(0)
            size, sha256 = _copy_hashing(source, destination)
    except BaseException:
        _remove(path)
        raise
    return {'token': token, 'size': size, 'sha256': sha256, 'original_name': name}


def _remove(path):
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    except OSError:
        logger.exception("Could not remove %s", path)


def delete_staged(submission_id, tokens=None):
    """Remove the given staged files, or the submission's whole staging directory."""
    if tokens is None:
        shutil.rmtree(submission_dir(submission_id), ignore_errors=True)
        return
    for token in tokens:
        if token:
            _remove(staged_path(submission_id, token))


def staged_file_path(submission_id, file_row):
    """The path of a staged file, or None when it's gone (swept, or already published)."""
    if file_row['token'] is None:
        return None
    path = staged_path(submission_id, file_row['token'])
    return path if os.path.isfile(path) else None


def live_path(kind, name):
    if not name or name in ('.', '..') or '/' in name or '\\' in name:
        return None
    return os.path.join(CONTENT_DIR, SLOT_DIRECTORIES[kind], name)


def submission_file_path(submission_id, row):
    if row['live_name'] is None:
        return staged_file_path(submission_id, row)
    path = live_path(row['kind'], row['live_name'])
    return path if path and os.path.isfile(path) else None


def live_row_for_item(row, item):
    """Resolve a live reference only to a file still associated with its target item."""
    if not item or item['taken_down_at']:
        return None
    kind, name = row['kind'], row['live_name']
    if kind == 'screenshot':
        names = {f"{item['screenshot_prefix']}{position}.jpg" for position in range(1, item['screenshot_count'] + 1)}
        return row if name in names else None
    name = item[ITEM_FILE_COLUMNS[kind]]
    if not name or (kind == 'icon' and name == 'Store.png'):
        return None
    return dict(row, live_name=name, original_name=name)


def snapshot_item(item):
    """Capture the metadata and file names behind the form, including missing files."""
    snapshot = {name: item[name] for name in db.CONTENT_EDIT_COLUMNS if name != 'category_id'}
    snapshot['category_id'] = item['category']['id'] if 'category' in item else item['category_id']
    snapshot['platforms'] = sorted(p['id'] if isinstance(p, dict) else p for p in item['platforms'])
    snapshot.update({name: item[name] for name in (*ITEM_FILE_COLUMNS.values(), 'screenshot_prefix',
                                                   'screenshot_count')})
    snapshot['sizes'] = {kind: {} for kind in SLOT_DIRECTORIES}
    for kind, _, name in _live_slots(snapshot):
        path = live_path(kind, name)
        try:
            snapshot['sizes'][kind][name] = os.path.getsize(path) if path else None
        except FileNotFoundError:
            snapshot['sizes'][kind][name] = None
    return snapshot


def _live_slots(snapshot):
    for kind, column in ITEM_FILE_COLUMNS.items():
        name = snapshot[column]
        if name and (kind != 'icon' or name != 'Store.png'):
            yield kind, 0, name
    for position in range(1, snapshot['screenshot_count'] + 1):
        yield 'screenshot', position, f"{snapshot['screenshot_prefix']}{position}.jpg"


def update_form_state(base):
    state = {name: base[name] for name in (*db.CONTENT_EDIT_COLUMNS, 'platforms')}
    state.update(base=base, no_icon=not base['icon'] or base['icon'] == 'Store.png',
                 files={'file': None, 'addon': None, 'icon': None, 'screenshots': []})
    for kind, position, name in _live_slots(base):
        row = {'kind': kind, 'position': position, 'live_name': name, 'original_name': name,
               'size': base['sizes'][kind][name], 'id': position, 'token': None}
        if kind == 'screenshot':
            state['files']['screenshots'].append(row)
        else:
            state['files'][kind] = row
    return state


def _update_edited(state):
    base = state['base']
    if any((state.get(name) or None) != (base[name] or None) for name in db.CONTENT_EDIT_COLUMNS):
        return True
    if sorted(state['platforms']) != base['platforms']:
        return True
    if state.get('addon_file_name') and state['addon_file_name'] != base['addon_file']:
        return True
    original = update_form_state(base)['files']
    for kind in ('file', 'addon', 'icon', 'screenshots'):
        before, after = original[kind], state['files'][kind]
        if kind == 'screenshots':
            if [row['live_name'] for row in before] != [row['live_name'] for row in after]:
                return True
        elif (before is None) != (after is None) or (
                before is not None and (not isinstance(after, dict) or before['live_name'] != after['live_name'])):
            return True
    return False


# Saving forms

def _proposal(submission, values, platforms, files):
    state = dict(submission)
    state.update(values)
    if platforms is not None:
        state['platforms'] = platforms
    category = db.get_category(state.get('category_id'))
    state['content_type'] = category['content_type'] if category else None
    state['files'] = files
    return state


def save_form(submission, form, files, user_id, fields, strict, *, cursor=None, starting_update=False):
    """Apply a submit, edit or admin form to a submission.

    fields names the metadata fields the form carries (none for a file-only form).
    File inputs (FILE_INPUTS, 'screenshots', 'screenshot_<id>') replace or add files;
    'remove_file', 'remove_addon', 'remove_icon' and 'remove_screenshot' (file IDs)
    remove them.

    Every valid field and file is saved; an invalid one isn't, and gets an error. With
    strict (a pending submission edited by its submitter), a change that would leave
    something required missing isn't saved either, so the submission stays complete.

    Returns (errors, notices, warnings): errors maps fields to messages.
    """
    submission_id = submission['id']
    values, platforms, errors = clean_metadata(form, fields)
    notices, warnings = [], []
    current = submission['files']
    if submission.get('base') is not None:
        # Preserve existing values that the form displayed as-is, including legacy metadata.
        for name in db.CONTENT_EDIT_COLUMNS:
            if name in fields and name != 'category_id':
                raw = (form.get(name) or '').replace('\r\n', '\n').replace('\r', '\n')
                if raw == (submission.get(name) or ''):
                    errors.pop(name, None)
                    values.pop(name, None)

    def screenshot_input(row):
        return row['position'] if starting_update else row['id']

    # Uploads, checked but not staged yet.
    uploads = {}
    for input_name, kind in FILE_INPUTS.items():
        storage = files.get(input_name)
        if storage and storage.filename:
            error, file_warnings = check_file(kind, storage)
            if error:
                errors[input_name] = error
            else:
                uploads[kind] = storage
                warnings += file_warnings

    screenshot_ids = {screenshot_input(row): row['id'] for row in current['screenshots']}
    replaced_screenshots = {}
    for row in current['screenshots']:
        storage = files.get(f"screenshot_{screenshot_input(row)}")
        if storage and storage.filename:
            error, _ = check_file('screenshot', storage)
            if error:
                errors['screenshots'] = error
            else:
                replaced_screenshots[row['id']] = storage

    new_screenshots = []
    for storage in files.getlist('screenshots'):
        if not storage or not storage.filename:
            continue
        error, _ = check_file('screenshot', storage)
        if error:
            errors['screenshots'] = error
        else:
            new_screenshots.append(storage)

    remove = {kind: bool(form.get(f"remove_{kind}")) and current[kind] is not None
              for kind in ('file', 'addon', 'icon')}
    removed_screenshots = set()
    for value in form.getlist('remove_screenshot'):
        if value.isdigit() and int(value) in screenshot_ids:
            removed_screenshots.add(screenshot_ids[int(value)])

    if submission.get('base') is not None:
        if (remove['addon'] or not current['addon']) and 'addon' not in uploads:
            values['addon_file_name'] = None
        elif 'addon_file_name' in form:
            requested = form['addon_file_name'].strip() or None
            error = name_error('addon_file_name', requested) if requested else None
            if error:
                errors['addon_file_name'] = error
            else:
                values['addon_file_name'] = requested

    def decide():
        """The state after the changes, with the icon rules applied to uploads and removals."""
        state = _proposal(submission, values, platforms, current)
        icons = shows_icons(state)
        no_icon = bool(state.get('no_icon')) and icons
        state['no_icon'] = no_icon
        icon_upload = uploads.get('icon')
        if icon_upload is not None and not icons:
            errors['icon'] = f"Icons aren't used for {state['content_type']['name']}, so the icon wasn't saved."
            icon_upload = None
        elif icon_upload is not None and no_icon:
            errors['icon'] = "Untick \"This content has no icon\" to upload an icon."
            icon_upload = None
        drop_icon = current['icon'] is not None and icon_upload is None and (
            remove['icon'] or not icons or no_icon)
        state['files'] = {
            'file': uploads.get('file') or (None if remove['file'] else current['file']),
            'addon': uploads.get('addon') or (None if remove['addon'] else current['addon']),
            'icon': icon_upload or (None if drop_icon else current['icon']),
            'screenshots': current['screenshots'],
        }
        return state, icon_upload, drop_icon

    state, icon_upload, drop_icon = decide()

    if strict:
        before = missing(submission)
        for name, message in missing(state).items():
            if name in before or name == 'update':
                continue  # it was missing already; this save didn't cause it
            errors[name] = message + " The change wasn't saved."
            if name == 'platforms':
                platforms = None
            elif name == 'file':
                values.pop('latest_url', None)
                remove['file'] = False
            elif name == 'icon':
                values.pop('no_icon', None)
                values.pop('category_id', None)
                remove['icon'] = False
            else:
                values.pop(name, None)
        state, icon_upload, drop_icon = decide()

    if drop_icon and not remove['icon']:
        if not shows_icons(state):
            notices.append(f"The icon was removed: {state['content_type']['name']} don't use icons.")
        else:
            notices.append("The icon was removed, since the content has no icon.")
    if icon_upload is None:
        uploads.pop('icon', None)
    if 'no_icon' in values:
        values['no_icon'] = state['no_icon']

    count = len(current['screenshots']) - len(removed_screenshots) + len(new_screenshots)
    if new_screenshots and count > setting('max_screenshots'):
        errors['screenshots'] = (f"At most {setting('max_screenshots')} screenshots; "
                                 "the new ones weren't saved.")
        new_screenshots = []

    if values.get('version'):
        warning = version_warning(values['version'])
        if warning:
            warnings.append(warning)

    # Stage first, so a failed write leaves the rows untouched.
    staged = []
    try:
        for kind, storage in uploads.items():
            staged.append((kind, 0, None, stage_file(submission_id, storage.stream, original_name(storage))))
        for file_id, storage in replaced_screenshots.items():
            staged.append(('screenshot', None, file_id,
                           stage_file(submission_id, storage.stream, original_name(storage))))
        for storage in new_screenshots:
            staged.append(('screenshot', None, None,
                           stage_file(submission_id, storage.stream, original_name(storage))))

        obsolete = []
        with db._cursor(cursor) as cursor:
            if submission.get('base') is not None and not starting_update:
                locked = db.lock_submission_state(cursor, submission_id)
                if (not locked or locked['status'] not in db.OPEN_STATUSES
                        or locked['updated_at'] != submission['updated_at']):
                    raise UpdateFormConflict("This update changed while you were editing. Review it and try again.")

            def remove_row(file_id):
                # None when another request removed it first.
                row = db.delete_submission_file(submission_id, file_id, cursor)
                obsolete.append(row['token'] if row else None)

            db.update_submission(submission_id, values, platforms=platforms, cursor=cursor)
            for kind in ('file', 'addon'):
                if remove[kind] and kind not in uploads:
                    remove_row(current[kind]['id'])
            if drop_icon:
                remove_row(current['icon']['id'])
            for file_id in removed_screenshots - set(replaced_screenshots):
                remove_row(file_id)
            positions = {row['id']: row['position'] for row in current['screenshots']}
            for kind, position, file_id, info in staged:
                if kind == 'screenshot':
                    if file_id is not None:
                        # Its position may have moved up when an earlier one was removed.
                        cursor.execute("SELECT position FROM submission_files WHERE id = %s", (file_id,))
                        row = cursor.fetchone()
                        position = row['position'] if row else positions[file_id]
                    else:
                        position = db.next_screenshot_position(submission_id, cursor)
                obsolete.append(db.set_submission_file(
                    submission_id, kind, position, info['token'], info['original_name'], info['size'],
                    info['sha256'], user_id, cursor=cursor))
            if strict and submission.get('base') is not None and not _update_edited(
                    db.get_submission(submission_id, cursor=cursor)):
                raise UpdateFormConflict("Change something before sending this update.")
    except UpdateFormConflict as error:
        delete_staged(submission_id, [info['token'] for _, _, _, info in staged])
        return {'update': str(error)}, [], []
    except BaseException:
        delete_staged(submission_id, [info['token'] for _, _, _, info in staged])
        raise

    delete_staged(submission_id, obsolete)
    return errors, notices, warnings


def create_submission(form, files, user_id):
    """Create a submission from the upload form.

    It's saved with every valid field and file. If nothing is wrong or missing it goes
    to review (pending); otherwise it stays a draft. Returns (submission_id, errors,
    notices, warnings), errors including what's missing.
    """
    values, platforms, _ = clean_metadata(form, USER_FIELDS)
    # Only valid values here; save_form below reports the errors and stores the rest.
    submission_id = db.create_submission(user_id, {'title': values.get('title')})
    try:
        submission = db.get_submission(submission_id)
        errors, notices, warnings = save_form(submission, form, files, user_id, USER_FIELDS, strict=False)
        submission = db.get_submission(submission_id)
        problems = missing(submission)
        if not errors and not problems:
            db.update_submission(submission_id, status='pending')
    except BaseException:
        delete_staged(submission_id)
        db.delete_submission(submission_id)
        raise
    for name, message in problems.items():
        errors.setdefault(name, message)
    return submission_id, errors, notices, warnings


def start_update(content_id, form, files, user_id, *, include_hidden=False, base=None):
    """Create and save an update in one transaction. Return None if the item is unavailable."""
    submission_id = None
    try:
        with db.pool.connection() as connection, connection.cursor() as cursor:
            item = db.lock_content(cursor, content_id)
            if not item or item['taken_down_at'] or (not item['visible'] and not include_hidden):
                return None
            if base is None:
                base = snapshot_item(item)
            initial = update_form_state(base)
            values = {name: initial[name] for name in (*db.CONTENT_EDIT_COLUMNS, 'no_icon')}
            submission_id = db.create_submission(user_id, values, platforms=base['platforms'], cursor=cursor,
                                                 content_id=content_id, base=base)
            db.lock_staging_directory(cursor, submission_id)
            for kind, position, name in _live_slots(base):
                db.set_submission_file(submission_id, kind, position, None, name, base['sizes'][kind][name],
                                       None, user_id, cursor=cursor, live_name=name)
            submission = db.get_submission(submission_id, cursor=cursor)
            errors, notices, warnings = save_form(submission, form, files, user_id, USER_FIELDS, strict=False,
                                                  cursor=cursor, starting_update=True)
            problems = missing(db.get_submission(submission_id, cursor=cursor))
            if not errors and not problems:
                db.update_submission(submission_id, status='pending', cursor=cursor)
    except BaseException:
        if submission_id is not None:
            delete_staged(submission_id)
        raise
    for name, message in problems.items():
        errors.setdefault(name, message)
    return submission_id, errors, notices, warnings


def send_for_review(submission_id):
    """Move a draft to pending if nothing is missing; returns what's missing."""
    with db.pool.connection() as connection, connection.cursor() as cursor:
        submission = db.get_submission(submission_id, cursor=cursor, for_update=True)
        if not submission or submission['status'] != 'draft':
            return {'update': "This submission is no longer a draft."}
        problems = missing(submission)
        if not problems:
            db.update_submission(submission_id, status='pending', cursor=cursor)
    return problems


def copy_submission(submission, user_id):
    """A new draft with a submission's metadata and the staged files still kept ("Submit again")."""
    fields = {name: submission[name] for name in db.SUBMISSION_FIELDS if name != 'reviewer_note'}
    base = submission['base']
    new_id = None
    try:
        with db.pool.connection() as connection, connection.cursor() as cursor:
            locked = db.lock_submission_state(cursor, submission['id'])
            if not locked or locked['status'] != 'rejected' or locked['updated_at'] != submission['updated_at']:
                raise UpdateFormConflict("This submission changed before it could be copied.")
            new_id = db.create_submission(user_id, fields, platforms=submission['platforms'], cursor=cursor,
                                          content_id=submission['content_id'] if base is not None else None, base=base)
            db.lock_staging_directory(cursor, new_id)
            rows = [row for kind in ('file', 'addon', 'icon') if (row := submission['files'][kind])]
            rows += submission['files']['screenshots']
            for row in rows:
                if row['live_name'] is not None:
                    db.set_submission_file(new_id, row['kind'], row['position'], None, row['original_name'],
                                           row['size'], None, row['uploaded_by'], cursor=cursor,
                                           live_name=row['live_name'])
                    continue
                path = staged_file_path(submission['id'], row)
                if not path:
                    continue
                with open(path, 'rb') as source:
                    info = stage_file(new_id, source, row['original_name'])
                db.set_submission_file(new_id, row['kind'], row['position'], info['token'], info['original_name'],
                                       info['size'], info['sha256'], row['uploaded_by'], cursor=cursor)
    except BaseException:
        if new_id is not None:
            delete_staged(new_id)
        raise
    return new_id


def withdraw(submission):
    """Withdraw a pending submission; a draft is deleted with its files."""
    submission_id = submission['id']
    with db.pool.connection() as connection, connection.cursor() as cursor:
        locked = db.lock_submission_state(cursor, submission_id)
        if not locked or locked['status'] != submission['status'] or locked['status'] not in db.OPEN_STATUSES:
            return False
        if locked['status'] == 'draft':
            db.delete_submission(submission_id, cursor=cursor)
        else:
            db.update_submission(submission_id, status='withdrawn', cursor=cursor)
    if locked['status'] == 'draft':
        delete_staged(submission_id)
    return True


# Naming

def suggest_prefix(title):
    """A prefix from a title: 'Nokia Maps 3.0' -> 'NokiaMaps'."""
    text = unicodedata.normalize('NFKD', title or '').encode('ascii', 'ignore').decode()
    words = re.findall(r"[A-Za-z0-9]+", text)
    # Trailing numbers are usually the version.
    while len(words) > 1 and words[-1].isdigit():
        words.pop()
    prefix = ''.join(word[:1].upper() + word[1:] for word in words)[:64]
    return prefix or 'Content'


def prefix_taken(prefix, cursor=None):
    """Whether an item uses prefix, or files with its icon or first screenshot name exist."""
    return (db.prefix_in_use(prefix, cursor=cursor)
            or os.path.lexists(os.path.join(CONTENT_DIR, 'icons', f"{prefix}.png"))
            or os.path.lexists(os.path.join(CONTENT_DIR, 'screenshots', f"{prefix}1.jpg")))


def file_name_taken(name, cursor=None):
    return db.file_name_in_use(name, cursor=cursor) or os.path.lexists(os.path.join(CONTENT_DIR, 'files', name))


def default_prefix(submission, cursor=None):
    """suggest_prefix of the title, with a number added if that one is taken."""
    base = suggest_prefix(submission.get('title'))
    for number in range(1, 100):
        prefix = base if number == 1 else f"{base[:62]}{number}"
        if not prefix_taken(prefix, cursor):
            return prefix
    return base


def names(submission, cursor=None):
    """The prefix and file names approval will use: the admin's, else the defaults."""
    prefix = submission.get('prefix') or default_prefix(submission, cursor)
    files = submission['files']
    file_name = submission.get('file_name')
    if not file_name and files['file']:
        file_name = f"{prefix}.{extension(files['file']['original_name'])}"
    addon_file_name = submission.get('addon_file_name')
    if not addon_file_name and files['addon']:
        addon_file_name = f"{prefix}_addon.{extension(files['addon']['original_name'])}"
    return {
        'prefix': prefix,
        'file_name': file_name if files['file'] else None,
        'addon_file_name': addon_file_name if files['addon'] else None,
    }


def has_icon(submission):
    return shows_icons(submission) and not submission.get('no_icon') and submission['files']['icon'] is not None


def final_paths(submission, cursor=None):
    """Where approval will put each staged file, as a list of
    {'label', 'path' (under content_dir), 'file' (the staged row), 'taken'}.
    """
    chosen = names(submission, cursor)
    prefix = chosen['prefix']
    files = submission['files']
    slots = []
    if files['file']:
        slots.append(("File", f"files/{chosen['file_name']}", files['file']))
    if files['addon']:
        slots.append(("Extra file", f"files/{chosen['addon_file_name']}", files['addon']))
    if has_icon(submission):
        slots.append(("Icon", f"icons/{prefix}.png", files['icon']))
    for number, row in enumerate(files['screenshots'], 1):
        slots.append((f"Screenshot {number}", f"screenshots/{prefix}{number}.jpg", row))

    prefix_in_use = prefix_taken(prefix, cursor)
    result = []
    for label, path, row in slots:
        if path.startswith('files/'):
            taken = file_name_taken(path[len('files/'):], cursor)
        else:
            taken = prefix_in_use or os.path.lexists(os.path.join(CONTENT_DIR, path))
        result.append({'label': label, 'path': path, 'file': row, 'taken': taken})
    return result


def clean_names(form, fields=NAMING_FIELDS):
    """Read the naming form: (values, errors). Empty means "use the default"."""
    values, errors = {}, {}
    for name in fields:
        value = (form.get(name) or '').strip()
        if not value:
            values[name] = None
            continue
        error = name_error(name, value)
        if error:
            errors[name] = error
        else:
            values[name] = value
    return values, errors


def name_error(name, value):
    label = NAMING_FIELDS[name]
    if name == 'prefix':
        if not PREFIX_PATTERN.fullmatch(value):
            return (f"{label}: up to 64 letters, digits, _ and -, starting with a letter or digit.")
        return None
    if not FILE_NAME_PATTERN.fullmatch(value):
        return f"{label}: up to 128 letters, digits, ., _ and -, starting with a letter or digit."
    if extension(value) not in ALLOWED_FILE_EXTENSIONS:
        allowed = ', '.join(f".{ext}" for ext in sorted(ALLOWED_FILE_EXTENSIONS))
        return f"{label} must end in one of {allowed}."
    return None


def name_warnings(submission):
    """Warnings for file names whose extension differs from the uploaded file's."""
    warnings = []
    chosen = names(submission)
    for kind, name_key in (('file', 'file_name'), ('addon', 'addon_file_name')):
        row = submission['files'][kind]
        if row and chosen[name_key] and extension(chosen[name_key]) != extension(row['original_name']):
            warnings.append(f"{NAMING_FIELDS[name_key]} {chosen[name_key]} has a different extension "
                            f"than the uploaded {row['original_name']}.")
    return warnings


def update_file_plan(submission, item, cursor=None):
    """Resolve the names and sources for one item update, without writing any files."""
    from . import editing  # editing uses the upload validators

    files = submission['files']
    content_id = item['id']
    plan = {}
    for kind in ('file', 'addon', 'icon'):
        old = editing.current_name(kind, item)
        row = files[kind] if kind != 'icon' or has_icon(submission) else None
        directory = SLOT_DIRECTORIES[kind]
        others = db.rows_using(directory, old, exclude_id=content_id, cursor=cursor) if old else []
        other_column = 'addon_file' if kind == 'file' else 'file'
        shared = bool(others) or (kind in ('file', 'addon') and old is not None and item[other_column] == old)
        requested = submission.get('addon_file_name') if kind == 'addon' and row else None
        name = None
        if row:
            ext = extension(row['original_name'])
            if requested:
                name = requested
            elif row['live_name'] is not None:
                # Kept slots follow the current published filename.
                name = old
            elif not old or shared:
                name = editing.default_name(kind, item, ext, cursor)
            elif kind == 'icon' or extension(old) == ext:
                name = old
            else:
                name = f"{os.path.splitext(old)[0]}.{ext}"
        plan[kind] = {'old': old, 'name': name, 'row': row, 'others': others, 'shared': shared,
                      'changed': name != old or bool(row and row['token'])}

    prefix = item['screenshot_prefix']
    count = item['screenshot_count']
    current = [editing.screenshot_name(prefix, number) for number in range(1, count + 1)]
    rows = files['screenshots']
    changed = current != [row['live_name'] for row in rows]
    others = db.rows_using('screenshots', prefix, exclude_id=content_id, cursor=cursor) if changed and prefix else []
    target_prefix = editing.default_screenshot_prefix(item, cursor) if rows and (not count or others) else prefix
    plan['screenshots'] = {'old': current, 'prefix': target_prefix, 'rows': rows, 'others': others,
                           'changed': changed}
    return plan


def update_revision(submission, item, plan):
    """A review form identifies the proposal, live state and destination names it showed."""
    values = [submission['updated_at'].isoformat(), item['updated_at'].isoformat(),
              snapshot_item(item), {kind: plan[kind]['name'] for kind in ITEM_FILE_COLUMNS},
              plan['screenshots']['prefix']]
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def _line_changes(old, new):
    before, after = (old or '').splitlines(), (new or '').splitlines()
    lines = []
    for tag, start, end, new_start, new_end in SequenceMatcher(None, before, after).get_opcodes():
        if tag == 'equal':
            continue
        lines.extend(('-', line) for line in before[start:end])
        lines.extend(('+', line) for line in after[new_start:new_end])
    return lines


def proposed_metadata(submission):
    """The metadata fields (and 'platforms') an update changes: those that differ from its snapshot.

    The others keep whatever the live item has at approval, even if it changed since the update started.
    """
    base = submission['base']
    proposed = {name for name in db.CONTENT_EDIT_COLUMNS if (submission[name] or None) != (base[name] or None)}
    if sorted(submission['platforms']) != base['platforms']:
        proposed.add('platforms')
    return proposed


def update_changes(submission, item, plan=None):
    """Compare the fields the update changes to the current item, flagging differences from its snapshot."""
    if item is None:
        return []
    current = snapshot_item(item)
    base = submission['base']
    proposed = proposed_metadata(submission)
    changes = []
    for name in (*db.CONTENT_EDIT_COLUMNS, 'platforms'):
        if name not in proposed:
            continue
        old, new = current[name], submission[name]
        if name == 'platforms':
            new = sorted(new)
        if (old or None) != (new or None):
            changes.append({'key': name, 'label': METADATA_FIELDS[name][0], 'old': old, 'new': new,
                            'conflict': (old or None) != (base[name] or None),
                            'lines': _line_changes(old, new) if name in ('description', 'addon_text') else []})

    plan = plan if plan is not None else update_file_plan(submission, item)
    for kind, label in (('file', 'Main file'), ('addon', 'Extra file'), ('icon', 'Icon')):
        slot = plan[kind]
        if not slot['changed']:
            continue
        old = slot['old']
        row = slot['row']
        changes.append(dict(slot, key=kind, label=label, size=current['sizes'][kind].get(old),
                            staged=bool(row and row['token']),
                            conflict=current[ITEM_FILE_COLUMNS[kind]] != base[ITEM_FILE_COLUMNS[kind]]
                            or current['sizes'][kind] != base['sizes'][kind]))
    shots = plan['screenshots']
    if shots['changed']:
        old_numbers = {name: index for index, name in enumerate(shots['old'], 1)}
        kept = [old_numbers[row['live_name']] for row in shots['rows'] if row['live_name'] in old_numbers]
        removed = [number for number in old_numbers.values() if number not in kept]
        changes.append(dict(shots, key='screenshots', label='Screenshots', kept=kept, removed=removed,
                            added=sum(row['token'] is not None for row in shots['rows']),
                            conflict=current['screenshot_prefix'] != base['screenshot_prefix']
                            or current['sizes']['screenshot'] != base['sizes']['screenshot']))
    return changes


# Approval

def approval_problems(submission, cursor=None, *, item=None, plan=None):
    """Everything that blocks approval, as {field: message}: what's missing, values
    that no longer validate, staged files that are gone or no longer valid, and final
    names that are invalid or taken."""
    problems = dict(missing(submission))
    update = submission['base'] is not None
    if update and item is None:
        item = db.get_item(submission['content_id'], include_hidden=True)

    if submission.get('uid') and not normalize_uid(submission['uid']):
        problems['uid'] = "UID must be 0x followed by 8 hexadecimal digits."
    if submission.get('latest_url') and not is_http_url(submission['latest_url']):
        problems['latest_url'] = "Latest release URL must start with http:// or https://."
    if any(not db.get_platform(platform_id) for platform_id in submission['platforms']):
        problems['platforms'] = "A platform no longer exists."

    files = submission['files']
    rows = [row for kind in ('file', 'addon', 'icon') if (row := files[kind])] + files['screenshots']
    if len(files['screenshots']) > setting('max_screenshots') and (
            not update or len(files['screenshots']) > submission['base']['screenshot_count']):
        problems['screenshots'] = f"At most {setting('max_screenshots')} screenshots."
    for row in rows:
        field = SLOT_FIELDS[row['kind']]
        if row['kind'] == 'icon' and not has_icon(submission):
            continue  # not published
        if row['live_name'] is not None:
            needs_source = row['kind'] == 'screenshot' or (row['kind'] == 'addon' and submission['addon_file_name'])
            live_row = live_row_for_item(row, item) if needs_source else None
            if needs_source and (not live_row or not submission_file_path(submission['id'], live_row)):
                if row['kind'] == 'screenshot':
                    number = next((position for kind, position, name in _live_slots(submission['base'])
                                   if kind == 'screenshot' and name == row['live_name']), row['position'])
                    problems[field] = f"Screenshot {number} of the live item is missing; remove it from the update."
                else:
                    problems[field] = f"{row['live_name']} is missing from the live item; remove or replace it."
            continue
        path = staged_file_path(submission['id'], row)
        if not path:
            problems[field] = f"{row['original_name']} is no longer stored; upload it again."
        elif row['kind'] in ('icon', 'screenshot'):
            with open(path, 'rb') as source:
                error, _ = check_image(row['kind'], source.read(24))
            if error:
                problems[field] = f"{row['original_name']}: {error}"

    if update:
        if item is None:
            problems['update'] = "The item no longer exists."
        elif item['taken_down_at']:
            problems['update'] = "This item is taken down. Restore it before applying this update."
        else:
            plan = plan if plan is not None else update_file_plan(submission, item, cursor)
            problems.update(_update_name_problems(submission, item, plan, cursor))
        return problems

    chosen = names(submission, cursor)
    for name in NAMING_FIELDS:
        if chosen[name]:
            error = name_error(name, chosen[name])
            if error:
                problems[name] = error
    if chosen['file_name'] and chosen['file_name'] == chosen['addon_file_name']:
        problems['addon_file_name'] = "The main and extra file need different names."
    if prefix_taken(chosen['prefix'], cursor):
        problems.setdefault('prefix', f"Prefix {chosen['prefix']} is already used by another item.")
    for slot in final_paths(submission, cursor):
        if slot['taken']:
            field = {'File': 'file_name', 'Extra file': 'addon_file_name'}.get(slot['label'], 'prefix')
            problems.setdefault(field, f"{slot['path']} is already taken.")
    return problems


def _update_name_problems(submission, item, plan, cursor):
    from . import editing

    problems = {}
    requested = submission['addon_file_name']
    if requested and (addon := plan['addon']['row']):
        error = name_error('addon_file_name', requested)
        if error:
            problems['addon_file_name'] = error
        elif extension(requested) != extension((plan['addon']['old'] if addon['live_name'] else
                                                addon['original_name']) or ''):
            problems['addon_file_name'] = "The extra file name must have the same extension as the file."
        elif requested == plan['addon']['old']:
            if addon['token'] and plan['addon']['shared']:
                problems['addon_file_name'] = f"{requested} is already used by another file slot."

    main, addon = plan['file'], plan['addon']
    if not main['name'] and not submission['latest_url']:
        problems['file'] = "Upload a file or give a latest release URL."
    if main['name'] and main['name'] == addon['name'] and (main['changed'] or addon['changed'] or requested):
        problems.setdefault('addon_file_name', "The main and extra file need different names.")
    if requested and requested == item['file']:
        problems.setdefault('addon_file_name', f"{requested} is already used by the item's main file.")

    for kind in ('file', 'addon', 'icon'):
        slot = plan[kind]
        if not slot['changed'] or not slot['name']:
            continue
        field = 'addon_file_name' if kind == 'addon' else SLOT_FIELDS[kind]
        if not live_path(kind, slot['name']):
            problems.setdefault(field, "The destination file name is invalid.")
        elif slot['name'] != slot['old'] and not editing.name_is_free(SLOT_DIRECTORIES[kind], slot['name'], cursor):
            problems.setdefault(field, f"{slot['name']} is already taken.")

    screenshots = plan['screenshots']
    if screenshots['changed'] and screenshots['rows']:
        prefix = screenshots['prefix']
        if not live_path('screenshot', editing.screenshot_name(prefix, 1)):
            problems['screenshots'] = "The destination screenshot prefix is invalid."
        elif prefix != item['screenshot_prefix'] and db.rows_using('screenshots', prefix, cursor=cursor):
            problems['screenshots'] = f"Screenshot prefix {prefix} is already taken."
        else:
            first_new = len(screenshots['old']) + 1 if prefix == item['screenshot_prefix'] else 1
            for number in range(first_new, len(screenshots['rows']) + 1):
                name = editing.screenshot_name(prefix, number)
                if os.path.lexists(editing.screenshot_path(prefix, number)):
                    problems['screenshots'] = f"{name} is already taken."
                    break
    return problems


def publish(submission_id, admin_id, visible=True):
    """Publish a pending submission as a new content item; returns the content row.

    In one transaction: lock the submission, check it again, copy the staged files to
    their final names, insert the item and mark the submission approved. If anything
    fails before the commit, the copied files are deleted and PublishError (or the
    original error) is raised, so nothing is half-published. The staged files are
    removed after the commit; their rows stay as the record of what was published.
    """
    written = []
    try:
        with db.pool.connection() as connection, connection.cursor() as cursor:
            submission = db.get_submission(submission_id, cursor=cursor, for_update=True)
            if not submission:
                raise PublishError("This submission no longer exists.")
            if submission['base'] is not None:
                raise PublishError("This submission is an update to an existing item.")
            if submission['status'] == 'approved':
                raise PublishError("This submission is already approved.")
            if submission['status'] != 'pending':
                raise PublishError(f"Only pending submissions can be approved; this one is {submission['status']}.")

            problems = approval_problems(submission, cursor)
            if problems:
                raise PublishError("The submission can't be approved yet.", problems)

            chosen = names(submission, cursor)
            for slot in final_paths(submission, cursor):
                destination_path = os.path.join(CONTENT_DIR, slot['path'])
                with open(staged_path(submission_id, slot['file']['token']), 'rb') as source:
                    try:
                        destination = open(destination_path, 'xb')
                    except FileExistsError:
                        raise PublishError(f"{slot['path']} was taken in the meantime.") from None
                    with destination:
                        written.append(destination_path)
                        shutil.copyfileobj(source, destination, CHUNK_SIZE)

            content = db.upload(
                title=submission['title'],
                category_id=submission['category_id'],
                publisher=submission['publisher'],
                version=submission['version'],
                icon=f"{chosen['prefix']}.png" if has_icon(submission) else 'Store.png',
                screenshot_prefix=chosen['prefix'],
                screenshot_count=len(submission['files']['screenshots']),
                file=chosen['file_name'],
                latest_url=submission['latest_url'],
                description=submission['description'],
                addon_text=submission['addon_text'],
                addon_file=chosen['addon_file_name'],
                uid=submission['uid'],
                platforms=submission['platforms'],
                visible=visible,
                cursor=cursor,
            )
            db.update_submission(submission_id, chosen, status='approved', reviewed_by=admin_id, cursor=cursor)
            db.set_content_id(submission_id, content['id'], cursor=cursor)
            db.log(cursor, admin_id, 'approve', content_id=content['id'], submission_id=submission_id,
                   changes={'visible': visible})
    except BaseException:
        for path in written:
            _remove(path)
        raise

    delete_staged(submission_id)
    return content


def _write_staged(submission_id, row, destination_path):
    """Copy the staged file while confirming that its recorded bytes are still present."""
    source_path = staged_path(submission_id, row['token'])
    created = False
    try:
        with open(source_path, 'rb') as source, open(destination_path, 'xb') as destination:
            created = True
            size, sha256 = _copy_hashing(source, destination)
            if (size, sha256) != (row['size'], row['sha256']):
                raise PublishError(f"{row['original_name']} has changed in staging. Upload it again.")
    except BaseException:
        if created:
            _remove(destination_path)
        raise
    return size, sha256


def _apply_file_slots(submission, plan, undo, after):
    from . import editing

    names, changes = {}, []
    for kind, column in ITEM_FILE_COLUMNS.items():
        slot = plan[kind]
        if not slot['changed']:
            continue
        directory, field = SLOT_DIRECTORIES[kind], SLOT_FIELDS[kind]
        old, new, row = slot['old'], slot['name'], slot['row']
        size = sha256 = None
        if new and row['token']:
            def write(path):
                return _write_staged(submission['id'], row, path)

            size, sha256 = editing.install_file(directory, new, write, field, undo, after, replace=new == old)
        elif new:
            source = live_path(kind, old)
            if not source or not os.path.isfile(source):
                raise PublishError(f"{old or row['live_name']} is missing from the live item.")
            editing.link_file(source, editing.content_path(directory, new), field, undo)
            size = os.path.getsize(source)
        if old and old != new:
            editing.remove_unused_file(directory, old, after)
        names[column] = new if new or kind != 'icon' else editing.DEFAULT_ICON
        changes.append({'slot': kind, 'old_name': old, 'new_name': new, 'sha256': sha256, 'size': size})
    return names, changes


def _apply_screenshots(submission, item, shots, undo, after):
    from . import editing

    old_prefix, new_prefix = item['screenshot_prefix'], shots['prefix']
    old_names = shots['old']
    old_numbers = {name: number for number, name in enumerate(old_names, 1)}
    mapping, prepared, changes = {}, {}, []
    kept_names = {row['live_name'] for row in shots['rows']}
    for number, row in enumerate(shots['rows'], 1):
        new = editing.screenshot_name(new_prefix, number)
        old = row['live_name']
        size = sha256 = None
        if old:
            source = live_path('screenshot', old)
            if not source or not os.path.isfile(source):
                raise PublishError(f"{old} is missing from the live item.")
            if new_prefix == old_prefix and old in old_numbers:
                mapping[number] = old_numbers[old]
            else:
                prepared[new] = editing.prepare_link('screenshots', new, source, 'screenshots', undo, after)
            size = os.path.getsize(source)
        else:
            temp, (size, sha256) = editing.prepare_file(
                'screenshots', new, lambda path: _write_staged(submission['id'], row, path), undo, after)
            prepared[new] = temp
            # A staged replacement in the same position also records what it took the place of.
            if number <= len(old_names) and old_names[number - 1] not in kept_names:
                old = old_names[number - 1]
        if old != new or sha256:
            changes.append({'slot': 'screenshot', 'old_name': old, 'new_name': new, 'sha256': sha256, 'size': size})

    if new_prefix == old_prefix and not shots['others']:
        editing.renumber_screenshots(old_prefix, len(old_names), mapping, undo, after)
    elif old_names:
        editing.remove_unused_screenshots(old_prefix, len(old_names), after)
    for name, temp in prepared.items():
        editing.link_file(temp, editing.content_path('screenshots', name), 'screenshots', undo)

    recorded = {change['old_name'] for change in changes} | kept_names
    changes.extend({'slot': 'screenshot', 'old_name': name, 'new_name': None, 'sha256': None, 'size': None}
                   for name in old_names if name not in recorded)
    return {'screenshot_prefix': new_prefix, 'screenshot_count': len(shots['rows'])}, changes


def apply_update(submission_id, admin_id, *, reviewed_revision=None):
    """Approve a pending update against its current item, with one transaction and rollback journal."""
    from . import editing

    submission = db.get_submission(submission_id)
    content_id = submission['content_id'] if submission else None
    try:
        with editing.file_transaction(f"item {content_id}") as (cursor, undo, after):
            submission = db.get_submission(submission_id, cursor=cursor, for_update=True)
            if not submission or submission['base'] is None:
                raise PublishError("This update no longer exists.")
            if submission['status'] != 'pending':
                raise PublishError(f"Only pending submissions can be approved; this one is {submission['status']}.")
            content_id = submission['content_id']
            before_lock = db.get_content_row(cursor, content_id)
            if before_lock is None:
                raise PublishError("The item no longer exists.")
            before_plan = update_file_plan(submission, before_lock, cursor)
            sharing = editing.sharing_names(before_lock)
            for kind, directory in SLOT_DIRECTORIES.items():
                if kind != 'screenshot':
                    slot = before_plan[kind]
                    sharing[directory].append(slot['name'])
                    if slot['row']:
                        sharing[directory].append(slot['row']['live_name'])
            sharing['screenshots'].extend([before_plan['screenshots']['prefix'],
                                           submission['base']['screenshot_prefix']])
            if db.lock_rows_sharing(cursor, content_id, sharing) is None:
                raise PublishError("The item no longer exists.")
            item = db.lock_content(cursor, content_id)
            if any(item[name] != before_lock[name] for name in db.CONTENT_NAME_COLUMNS):
                raise PublishError("The item's files changed while approving. Check the update and try again.")
            plan = update_file_plan(submission, item, cursor)
            if any(plan[kind]['name'] != before_plan[kind]['name'] for kind in ITEM_FILE_COLUMNS) or (
                    plan['screenshots']['prefix'] != before_plan['screenshots']['prefix']):
                raise PublishError("A destination name changed while approving. Check the update and try again.")
            problems = approval_problems(submission, cursor, item=item, plan=plan)
            if problems:
                raise PublishError("The update can't be approved yet.", problems)
            if reviewed_revision is not None and reviewed_revision != update_revision(submission, item, plan):
                raise PublishError("This update or the item changed after you opened the review. "
                                   "Check it and try again.")

            changes = update_changes(submission, item, plan)
            metadata = {change['key']: [change['old'], change['new']] for change in changes
                        if change['key'] in (*db.CONTENT_EDIT_COLUMNS, 'platforms')}
            new_names, files = _apply_file_slots(submission, plan, undo, after)
            if plan['screenshots']['changed']:
                screenshot_names, screenshot_changes = _apply_screenshots(
                    submission, item, plan['screenshots'], undo, after)
                new_names.update(screenshot_names)
                files.extend(screenshot_changes)
            values = {name: metadata[name][1] for name in db.CONTENT_EDIT_COLUMNS if name in metadata}
            platforms = metadata['platforms'][1] if 'platforms' in metadata else None
            db.update_content(content_id, values, platforms=platforms, cursor=cursor, names=new_names)
            db.update_submission(submission_id, status='approved', reviewed_by=admin_id, cursor=cursor)
            if files:
                metadata['files'] = files
            db.log(cursor, admin_id, 'update', content_id=content_id, submission_id=submission_id, changes=metadata)
    except editing.FileError as error:
        raise PublishError(str(error), error.fields) from error
    except FileNotFoundError as error:
        raise PublishError("A file disappeared while approving. Check the update and try again.") from error

    delete_staged(submission_id)
    return {'id': content_id}


def _change_status(submission_id, admin_id, action, from_status, to_status, fields=None, changes=None):
    """Move a submission from from_status to to_status and log it, under a lock on its row.

    Raises ValueError when its status isn't from_status (any more).
    """
    with db.pool.connection() as connection, connection.cursor() as cursor:
        submission = db.get_submission(submission_id, cursor=cursor, for_update=True)
        if not submission or submission['status'] != from_status:
            status = submission['status'] if submission else 'deleted'
            raise ValueError(f"can't {action} a submission that is {status}")
        db.update_submission(submission_id, fields, status=to_status,
                             reviewed_by=admin_id if action == 'reject' else None, cursor=cursor)
        db.log(cursor, admin_id, action, content_id=submission['content_id'], submission_id=submission_id,
               changes=changes)


def reject(submission, admin_id, reason):
    _change_status(submission['id'], admin_id, 'reject', 'pending', 'rejected', {'reviewer_note': reason},
                   {'reason': reason})


def reopen(submission, admin_id):
    _change_status(submission['id'], admin_id, 'reopen', 'rejected', 'pending')
