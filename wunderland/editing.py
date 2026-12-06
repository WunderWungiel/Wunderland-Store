"""Editing published content from the admin area (docs/management-phase2.md).

No Flask views here, like uploads.py: the admin blueprint calls it now, and the JSON
API's PATCH /content/{id} will later. Every change runs in one transaction that locks
the item's row and writes its admin_log row.
"""
import errno
import logging
import os
import secrets
import shutil
from contextlib import contextmanager

from . import db, uploads
from .config import CONTENT_DIR, TAKEDOWN_DIR, setting

logger = logging.getLogger(__name__)

# The metadata the edit page changes: the submission form's, without the icon tick
# (the icon is a file slot here) and the submitter's note.
EDIT_FIELDS = (
    'title', 'category_id', 'platforms', 'publisher', 'version', 'description', 'latest_url', 'uid', 'addon_text',
)


def form_values(item):
    """The edit form's values for an item from db.get_item()."""
    values = {name: item.get(name) or '' for name in EDIT_FIELDS if name not in ('category_id', 'platforms')}
    values['category_id'] = item['category']['id']
    values['platforms'] = [platform['id'] for platform in item['platforms']]
    return values


def _category_label(category_id):
    category = db.get_category(category_id) if category_id is not None else None
    return f"{category['content_type']['name']} / {category['name']}" if category else None


def save_metadata(content_id, form, admin_id):
    """Validate the metadata in form and save what changed.

    Returns (errors, changes): errors maps fields to messages and means nothing was saved;
    changes maps each changed field to [old, new] and is empty when nothing differed, in
    which case the row isn't touched (so updated_at doesn't move). Returns None for a
    missing item.
    """
    values, platforms, errors = uploads.clean_metadata(form, EDIT_FIELDS)
    for name in uploads.REQUIRED_FIELDS:
        if name in values and not values[name]:
            errors[name] = f"{uploads.METADATA_FIELDS[name][0]} is required."
            del values[name]

    with db.pool.connection() as connection, connection.cursor() as cursor:
        row = db.lock_content(cursor, content_id)
        if not row:
            return None
        # An item already on no platforms (shown for every one) may stay that way.
        if platforms == [] and row['platforms']:
            errors['platforms'] = "Pick at least one platform."
        # The content_file_or_latest_url check, as a field error instead of a database one.
        if 'latest_url' in values and not values['latest_url'] and not row['file']:
            errors['latest_url'] = "This item has no file, so it needs a latest release URL."
        if errors:
            return errors, {}

        changed = {name: value for name, value in values.items() if row[name] != value}
        new_platforms = None
        if platforms is not None and sorted(platforms) != row['platforms']:
            new_platforms = platforms
        if not changed and new_platforms is None:
            return {}, {}

        db.update_content(content_id, changed, new_platforms, cursor=cursor)
        changes = {name: [row[name], value] for name, value in changed.items() if name != 'category_id'}
        if 'category_id' in changed:
            changes['category'] = [_category_label(row['category_id']), _category_label(changed['category_id'])]
        if new_platforms is not None:
            changes['platforms'] = [row['platforms'], sorted(new_platforms)]
        db.log(cursor, admin_id, 'edit', content_id=content_id, changes=changes)
    return {}, changes


def set_visible(content_id, visible, admin_id):
    """Show or hide an item. Returns True when that changed it, False when it already was, None if it's gone."""
    with db.pool.connection() as connection, connection.cursor() as cursor:
        row = db.lock_content(cursor, content_id)
        if not row:
            return None
        if row['visible'] == visible:
            return False
        db.set_content_visible(content_id, visible, cursor=cursor)
        db.log(cursor, admin_id, 'show' if visible else 'hide', content_id=content_id)
    return True


# Files on disk

def content_path(directory, name):
    return os.path.join(CONTENT_DIR, directory, name)


def _remove(path):
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    except OSError:
        logger.exception("Could not remove %s", path)


def missing_files(row):
    """What a content row names that isn't on disk, as labels ("file", "icon", "screenshot 2"...).

    Nothing for an item taken down: its files are meant to be away, in TAKEDOWN_DIR.
    """
    if row.get('taken_down_at'):
        return []
    missing = []
    for label, directory, name in (('file', 'files', row['file']), ('extra file', 'files', row['addon_file']),
                                   ('icon', 'icons', row['icon'])):
        if name and not os.path.isfile(content_path(directory, name)):
            missing.append(label)
    prefix = row['screenshot_prefix']
    for number in range(1, (row['screenshot_count'] or 0) + 1):
        if not prefix or not os.path.isfile(content_path('screenshots', f"{prefix}{number}.jpg")):
            missing.append(f"screenshot {number}")
    return missing


def ids_with_missing_files():
    """IDs of the items, hidden ones too, that name a file missing on disk. One stat per name."""
    return [row['id'] for row in db.get_content_names() if missing_files(row)]


# File slots: replace, rename, re-point, remove (docs/management-phase2.md, 3.2-3.5)

DEFAULT_ICON = 'Store.png'
SLOTS = {
    'file': {'label': "Main file", 'column': 'file', 'directory': 'files', 'naming': 'file_name'},
    'addon': {'label': "Extra file", 'column': 'addon_file', 'directory': 'files', 'naming': 'addon_file_name'},
    'icon': {'label': "Icon", 'column': 'icon', 'directory': 'icons', 'naming': None},
}


class FileError(Exception):
    """A refused file action; nothing was changed. fields maps form fields to messages."""

    def __init__(self, message, field, **extra):
        super().__init__(message)
        self.fields = {field: message, **extra}


def current_name(slot, row):
    """The slot's file name, or None when it has none (an icon on the default counts as none)."""
    name = row[SLOTS[slot]['column']]
    return None if slot == 'icon' and name == DEFAULT_ICON else name


def name_error(slot, name):
    if slot == 'icon':
        if not uploads.FILE_NAME_PATTERN.fullmatch(name) or not name.endswith('.png'):
            return "Icon: up to 128 letters, digits, ., _ and -, starting with a letter or digit and ending in .png."
        return None
    return uploads.name_error(SLOTS[slot]['naming'], name)


def users_of(rows, directory, name, exclude_id):
    """The locked rows other than exclude_id that use name."""
    return [row for row in rows.values() if row['id'] != exclude_id
            and name in (row[column] for column in db.NAME_COLUMNS[directory])]


def name_is_free(directory, name, cursor=None):
    if directory == 'icons' and name == DEFAULT_ICON:
        return False
    return not os.path.lexists(content_path(directory, name)) and not db.rows_using(directory, name, cursor=cursor)


def default_name(slot, row, ext, cursor=None):
    """A free name for a slot that has none: from the screenshot prefix, else the title."""
    base = (row['screenshot_prefix'] or '').rstrip('-_') or uploads.suggest_prefix(row['title'])
    pattern = {'file': "{}.{}", 'addon': "{}_addon.{}", 'icon': "{}.png"}[slot]
    name = pattern.format(base, ext)
    for number in range(2, 100):
        if name_is_free(SLOTS[slot]['directory'], name, cursor):
            break
        name = pattern.format(f"{base[:62]}{number}", ext)
    return name


def _write_new(path, storage):
    """Stream an upload into a new file at path; (size, sha256)."""
    try:
        with open(path, 'xb') as destination:
            storage.stream.seek(0)
            return uploads._copy_hashing(storage.stream, destination)
    except FileExistsError:
        raise
    except BaseException:
        _remove(path)
        raise


def _remove_if_unused(directory, name):
    """After a commit: delete a file that no item names any more (asked again, in case another admin
    pointed an item at it since)."""
    with db.pool.connection() as connection, connection.cursor() as cursor:
        db.lock_content_names(cursor, directory, [name])
        if not db.rows_using(directory, name, cursor=cursor):
            _remove(content_path(directory, name))


def _temp_path(directory, name):
    # A leading dot: no content name can look like this (FILE_NAME_PATTERN), and flask clean sweeps *.tmp.
    return content_path(directory, f".{name}.{secrets.token_hex(8)}.tmp")


def _link(source, destination, field):
    """os.link that refuses to overwrite and never falls back to copying."""
    try:
        os.link(source, destination)
    except FileExistsError:
        raise FileError(f"{os.path.basename(destination)} was created in the meantime; try again.", field) from None
    except OSError as error:
        if error.errno in (errno.EXDEV, errno.EPERM):
            raise FileError(f"Can't hard-link {os.path.basename(source)} ({error.strerror}); the content directory "
                            "must be one filesystem that allows links.", field) from None
        raise


def link_file(source, destination, field, undo):
    """Create a hard link and register its removal if the transaction fails."""
    _link(source, destination, field)
    undo.append(lambda: _remove(destination))


def prepare_file(directory, name, write, undo, after):
    """Write beside the destination, keeping the temporary file until commit or rollback."""
    temp = _temp_path(directory, name)
    result = write(temp)
    undo.append(lambda: _remove(temp))
    after.append(lambda: _remove(temp))
    return temp, result


def prepare_link(directory, name, source, field, undo, after):
    temp, _ = prepare_file(directory, name, lambda path: _link(source, path, field), undo, after)
    return temp


def install_file(directory, name, write, field, undo, after, *, replace=False):
    """Write a new file, optionally swapping it in place with a rollback copy of the old one."""
    path = content_path(directory, name)
    if not replace:
        try:
            result = write(path)
        except FileExistsError:
            raise FileError(f"{directory}/{name} was created in the meantime; try again.", field) from None
        undo.append(lambda: _remove(path))
        return result

    temp, result = prepare_file(directory, name, write, undo, after)
    if os.path.lexists(path):
        backup = _temp_path(directory, name)
        link_file(path, backup, field, undo)
        os.replace(temp, path)
        undo.append(lambda: os.replace(backup, path))
        after.append(lambda: _remove(backup))
    else:
        link_file(temp, path, field, undo)
    return result


def remove_unused_file(directory, name, after):
    """Schedule removal after commit if no published slot still names this file."""
    after.append(lambda: _remove_if_unused(directory, name))


@contextmanager
def file_transaction(label):
    """Keep row locks through file rollback and run cleanup after committing.

    label names what changes ("item 12", "news 3") in the log message of an undo that fails.
    """
    undo, after = [], []
    with db.pool.connection() as connection, connection.cursor() as cursor:
        try:
            yield cursor, undo, after
            connection.commit()
        except BaseException:
            for action in reversed(undo):
                try:
                    action()
                except OSError:
                    logger.exception("Could not undo a file change for %s", label)
            raise
    for action in after:
        action()


def _transaction(content_id, directory, names, work):
    """Run work(cursor, rows, undo, after) in a transaction that locks the item and every item using
    one of names. undo holds callables that reverse disk changes if anything fails before the commit;
    after holds the ones that run once it's committed (deleting old files). Returns work's result,
    {field: message} for a FileError (everything undone), or None when the item is gone.
    An item taken down is refused: its files are in TAKEDOWN_DIR until it is restored.
    """
    # Every item without an icon uses the default; it's never renamed or replaced, so needs no lock.
    names = [name for name in names if name and name != DEFAULT_ICON]
    def lock(cursor):
        db.lock_content_names(cursor, directory, names)
        return db.lock_rows_using(cursor, content_id, directory, names)

    return _locked(content_id, lock, work)


def _locked(content_id, lock, work, taken_down_ok=False):
    """_transaction with lock(cursor) choosing the rows to lock."""
    try:
        with file_transaction(f"item {content_id}") as (cursor, undo, after):
            rows = lock(cursor)
            if rows is None:
                return None
            if rows[content_id]['taken_down_at'] and not taken_down_ok:
                raise FileError("This item is taken down: restore it before changing its files.", 'takedown')
            return work(cursor, rows, undo, after)
    except FileError as error:
        return error.fields


def _file_info(slot, old_name, new_name, size=None, sha256=None):
    info = {'slot': slot, 'old_name': old_name, 'new_name': new_name}
    if sha256:
        info.update(size=size, sha256=sha256)
    return info


def save_file(content_id, slot, form, files, admin_id):
    """The Files form of one slot: a name field ('<slot>_name'), an upload ('<slot>_upload') and the
    share tick ('<slot>_share').

    - An upload under the current name replaces the bytes, for every item using it; a main or extra
      file with another extension is also renamed to <stem>.<new extension>, for all of them.
    - An upload under another name (or into an empty slot) is written there for this item only.
    - A new name without an upload re-points this item when that file exists, and renames the
      current file (for every item using it) when it doesn't.

    Returns (errors, message, warnings): errors maps form fields to messages and means nothing changed.
    Returns None when the item is gone.
    """
    spec = SLOTS[slot]
    column, directory = spec['column'], spec['directory']
    field = f'{slot}_name'
    typed = (form.get(field) or '').strip()
    storage = files.get(f'{slot}_upload')
    if storage is not None and not storage.filename:
        storage = None
    share = bool(form.get(f'{slot}_share'))

    warnings = []
    if storage:
        error, warnings = uploads.check_file(slot, storage)
        if error:
            return {field: error}, None, []
    if typed and typed != DEFAULT_ICON:
        error = name_error(slot, typed)
        if error:
            return {field: error}, None, []
    if not storage and not typed:
        return {field: "Give a file name, or upload a file."}, None, []
    if slot == 'icon' and typed == DEFAULT_ICON:
        return {field: f"{DEFAULT_ICON} is the default icon; use Remove to go back to it."}, None, []

    item = db.get_item(content_id, include_hidden=True)
    if not item:
        return None
    seen = item[column]

    def work(cursor, rows, undo, after):
        row = rows[content_id]
        if row[column] != seen:
            raise FileError("The item changed meanwhile; check it and try again.", field)
        old = current_name(slot, row)
        if storage:
            return _upload(cursor, rows, row, old, undo, after)
        return _rename_or_repoint(cursor, rows, row, old, undo, after)

    def _upload(cursor, rows, row, old, undo, after):
        ext = uploads.extension(uploads.original_name(storage))
        new = typed or old or default_name(slot, row, ext, cursor)
        rename_all = False
        if slot != 'icon' and new == old and uploads.extension(new) != ext:
            new = f"{os.path.splitext(new)[0]}.{ext}"
            rename_all = True
        if slot != 'icon' and uploads.extension(new) != ext:
            warnings.append(f"{new} has a different extension than the uploaded {uploads.original_name(storage)}.")
        path = content_path(directory, new)

        def write(destination):
            return _write_new(destination, storage)

        if new == old:
            size, sha256 = install_file(directory, new, write, field, undo, after, replace=True)
            ids = [content_id] + [user['id'] for user in users_of(rows, directory, new, content_id)]
            db.touch_content(cursor, ids)
            for target in ids:
                db.log(cursor, admin_id, 'replace', content_id=target,
                       changes=_file_info(slot, new, new, size, sha256))
            shared = f" for {len(ids)} items" if len(ids) > 1 else ""
            return {}, f"{spec['label']} replaced{shared}.", warnings

        if not name_is_free(directory, new, cursor):
            if os.path.isfile(path):
                raise FileError(f"{directory}/{new} already exists. To point this item at it, leave the upload "
                                "empty; to upload, pick another name.", field)
            raise FileError(f"{directory}/{new} is taken by another item.", field)
        size, sha256 = install_file(directory, new, write, field, undo, after)
        if rename_all:
            ids = db.rename_in_rows(cursor, directory, old, new)
        else:
            db.set_content_names(cursor, content_id, {column: new})
            ids = [content_id]
        logged_old = old if rename_all else row[column]
        for target in ids:
            db.log(cursor, admin_id, 'replace', content_id=target,
                   changes=_file_info(slot, logged_old, new, size, sha256))
        if old and (rename_all or not users_of(rows, directory, old, content_id)):
            remove_unused_file(directory, old, after)
        if old is None:
            message = f"{spec['label']} added as {directory}/{new}."
        elif rename_all:
            message = f"{spec['label']} replaced and renamed to {new}" + (
                f" for {len(ids)} items." if len(ids) > 1 else ".")
        else:
            message = f"{spec['label']} uploaded as {directory}/{new} for this item."
        return {}, message, warnings

    def _rename_or_repoint(cursor, rows, row, old, undo, after):
        new = typed
        if new == row[column]:
            return {}, "Nothing changed.", []
        path = content_path(directory, new)
        new_users = users_of(rows, directory, new, content_id)
        if os.path.isfile(path):
            if new_users and not share:
                titles = ', '.join(user['title'] for user in new_users)
                raise FileError(f"{directory}/{new} is used by {titles}. Tick \"Share it\" to use it here too.",
                                field, **{f'{slot}_share': titles})
            db.set_content_names(cursor, content_id, {column: new})
            db.log(cursor, admin_id, 'repoint', content_id=content_id, changes=_file_info(slot, row[column], new))
            return {}, f"{spec['label']} now points at {directory}/{new}.", []
        if new_users:
            raise FileError(f"{directory}/{new} is used by {new_users[0]['title']} but missing on disk.", field)
        if os.path.lexists(path):
            raise FileError(f"{directory}/{new} exists but isn't a regular file.", field)
        if old is None:
            raise FileError(f"There's no {directory}/{new}: upload a file under that name.", field)
        old_path = content_path(directory, old)
        if not os.path.isfile(old_path):
            raise FileError(f"The current file, {directory}/{old}, is missing: pick a file that exists, "
                            "or upload one.", field)
        link_file(old_path, path, field, undo)
        ids = db.rename_in_rows(cursor, directory, old, new)
        for target in ids:
            db.log(cursor, admin_id, 'rename', content_id=target, changes=_file_info(slot, old, new))
        remove_unused_file(directory, old, after)
        return {}, f"Renamed to {directory}/{new}" + (f" for {len(ids)} items." if len(ids) > 1 else "."), []

    result = _transaction(content_id, directory, [seen, typed], work)
    return result if result is None or isinstance(result, tuple) else (result, None, [])


def remove_file(content_id, slot, admin_id):
    """Clear a slot (an icon goes back to the default) and delete the file if no other item uses it.

    The main file can go only when the item has a latest release URL. Returns (errors, message),
    or None when the item is gone.
    """
    spec = SLOTS[slot]
    column, directory = spec['column'], spec['directory']
    field = f'{slot}_name'
    item = db.get_item(content_id, include_hidden=True)
    if not item:
        return None
    seen = item[column]

    def work(cursor, rows, undo, after):
        row = rows[content_id]
        if row[column] != seen:
            raise FileError("The item changed meanwhile; check it and try again.", field)
        old = current_name(slot, row)
        if old is None:
            raise FileError(f"There's no {spec['label'].lower()} to remove.", field)
        if slot == 'file' and not row['latest_url']:
            raise FileError("The main file can only be removed when the item has a latest release URL.", field)
        db.set_content_names(cursor, content_id, {column: DEFAULT_ICON if slot == 'icon' else None})
        db.log(cursor, admin_id, 'remove', content_id=content_id, changes=_file_info(slot, old, None))
        others = users_of(rows, directory, old, content_id)
        if not others:
            remove_unused_file(directory, old, after)
            return {}, f"{spec['label']} removed and {directory}/{old} deleted."
        return {}, f"{spec['label']} removed; {directory}/{old} stays, since other items use it."

    result = _transaction(content_id, directory, [seen], work)
    return result if result is None or isinstance(result, tuple) else (result, None)


# Screenshots: screenshots/<prefix><n>.jpg for n = 1..screenshot_count (docs/management-phase2.md, 3.5)

SCREENSHOT_ACTIONS = ('prefix', 'add', 'include', 'move', 'replace', 'remove')


def screenshot_name(prefix, number):
    return f"{prefix}{number}.jpg"


def screenshot_path(prefix, number):
    return content_path('screenshots', screenshot_name(prefix, number))


def screenshot_extras(row):
    """Numbers past the count whose files are on disk (consecutive from count + 1): not shown in the store."""
    extras = []
    prefix = row['screenshot_prefix']
    number = (row['screenshot_count'] or 0) + 1
    while prefix and os.path.isfile(screenshot_path(prefix, number)):
        extras.append(number)
        number += 1
    return extras


def default_screenshot_prefix(row, cursor=None):
    """A free prefix for an item without one: its icon's name, else one from the title."""
    icon = row['icon'] if row['icon'] != DEFAULT_ICON else None
    base = os.path.splitext(icon)[0] if icon and uploads.PREFIX_PATTERN.fullmatch(os.path.splitext(icon)[0]) \
        else uploads.suggest_prefix(row['title'])
    prefix = base
    for number in range(2, 100):
        if not db.rows_using('screenshots', prefix, cursor=cursor) and not os.path.lexists(screenshot_path(prefix, 1)):
            break
        prefix = f"{base[:62]}{number}"
    return prefix


def renumber_screenshots(prefix, count, mapping, undo, after):
    """Put screenshot old_number at new_number for each {new_number: old_number}; old numbers left out
    are deleted after the commit. Every file whose number changes first goes to a temp name, so a crash
    leaves temp files or a gap, never two files for one number. Missing files are skipped.
    """
    kept = set(mapping.values())
    moving = sorted({old for new, old in mapping.items() if new != old} | (set(range(1, count + 1)) - kept))
    temps = {}
    for old in moving:
        source = screenshot_path(prefix, old)
        if not os.path.isfile(source):
            continue
        temp = _temp_path('screenshots', screenshot_name(prefix, old))
        os.rename(source, temp)
        temps[old] = temp
        undo.append(lambda source=source, temp=temp: os.rename(temp, source))
    for new, old in sorted(mapping.items()):
        if new == old or old not in temps:
            continue
        destination = screenshot_path(prefix, new)
        if os.path.lexists(destination):
            raise FileError(f"screenshots/{screenshot_name(prefix, new)} is in the way; try again.", 'screenshots')
        os.rename(temps[old], destination)
        undo.append(lambda destination=destination, temp=temps[old]: os.rename(destination, temp))
    for old in set(temps) - kept:
        after.append(lambda temp=temps[old]: _remove(temp))


def remove_unused_screenshots(prefix, count, after):
    def remove_old():
        with db.pool.connection() as connection, connection.cursor() as cursor:
            db.lock_content_names(cursor, 'screenshots', [prefix])
            if prefix and not db.rows_using('screenshots', prefix, cursor=cursor):
                for number in range(1, count + 1):
                    _remove(screenshot_path(prefix, number))

    after.append(remove_old)


def save_screenshots(content_id, action, form, files, admin_id, number=None):
    """One action of the Screenshots section:

    - prefix: a new prefix ('screenshot_prefix') renames the files (all of them must be on disk) for
      every item using the prefix, or re-points this item when <new prefix>1.jpg exists ('screenshots_share'
      needed when other items use it). With no screenshots, a re-point takes the files that are there.
    - add: append the uploads in 'screenshots'; an item without a prefix gets one.
    - include: count the first file past the count, which is on disk but not shown.
    - move (number, form 'direction' up/down), replace (number, upload 'screenshot'), remove (number):
      a missing file can be removed, which only renumbers the rest.

    Changes apply to every item using the prefix: they share the files, so they share the count too.
    Returns (errors, message, warnings), or None when the item is gone.
    """
    if action not in SCREENSHOT_ACTIONS:
        raise ValueError(action)
    field = 'screenshots'
    warnings = []
    typed = (form.get('screenshot_prefix') or '').strip()
    uploads_list = [storage for storage in files.getlist('screenshots') if storage.filename]
    replacement = files.get('screenshot')
    if action == 'prefix':
        field = 'screenshot_prefix'
        if not typed:
            return {field: "Give a prefix."}, None, []
        if not uploads.PREFIX_PATTERN.fullmatch(typed):
            return {field: "Prefix: up to 64 letters, digits, _ and -, starting with a letter or digit."}, None, []
    if action == 'add':
        if not uploads_list:
            return {field: "Choose one or more JPEG screenshots."}, None, []
        for storage in uploads_list:
            error, _ = uploads.check_file('screenshot', storage)
            if error:
                return {field: error}, None, []
    if action == 'replace':
        if not replacement or not replacement.filename:
            return {field: "Choose a JPEG screenshot."}, None, []
        error, _ = uploads.check_file('screenshot', replacement)
        if error:
            return {field: error}, None, []

    item = db.get_item(content_id, include_hidden=True)
    if not item:
        return None
    seen = (item['screenshot_prefix'], item['screenshot_count'])

    def work(cursor, rows, undo, after):
        row = rows[content_id]
        if (row['screenshot_prefix'], row['screenshot_count']) != seen:
            raise FileError("The screenshots changed meanwhile; check them and try again.", field)
        prefix, count = seen
        sharers = [content_id] + [user['id'] for user in users_of(rows, 'screenshots', prefix, content_id)] \
            if prefix else [content_id]
        if number is not None and (not prefix or not 1 <= number <= count):
            raise FileError(f"There's no screenshot {number}.", field)

        def log_all(ids, **changes):
            for target in ids:
                db.log(cursor, admin_id, 'screenshots', content_id=target, changes={'prefix': prefix, **changes})

        if action == 'prefix':
            return _prefix(cursor, rows, row, prefix, count, undo, after)

        if action == 'add':
            new_prefix = prefix or default_screenshot_prefix(row, cursor)
            if count + len(uploads_list) > setting('max_screenshots'):
                raise FileError(f"Up to {setting('max_screenshots')} screenshots in all.", field)
            if os.path.lexists(screenshot_path(new_prefix, count + 1)):
                raise FileError(f"screenshots/{screenshot_name(new_prefix, count + 1)} is already on disk but not "
                                "shown: include it first, or pick another prefix.", field)
            for offset, storage in enumerate(uploads_list, 1):
                path = screenshot_path(new_prefix, count + offset)
                try:
                    _write_new(path, storage)
                except FileExistsError:
                    raise FileError(f"screenshots/{screenshot_name(new_prefix, count + offset)} is in the way.",
                                    field) from None
                undo.append(lambda path=path: _remove(path))
            new_count = count + len(uploads_list)
            if prefix:
                ids = db.set_screenshot_count(cursor, prefix, new_count)
            else:
                db.set_content_names(cursor, content_id, {'screenshot_prefix': new_prefix,
                                                          'screenshot_count': new_count})
                ids = [content_id]
            for target in ids:
                db.log(cursor, admin_id, 'screenshots', content_id=target, changes={
                    'prefix': new_prefix, 'operation': 'add', 'count': [count, new_count]})
            return {}, f"Added {len(uploads_list)} screenshot{'s' if len(uploads_list) > 1 else ''}.", []

        if action == 'include':
            if not prefix or not os.path.isfile(screenshot_path(prefix, count + 1)):
                raise FileError("There's no screenshot past the last one to include.", field)
            ids = db.set_screenshot_count(cursor, prefix, count + 1)
            log_all(ids, operation='include', count=[count, count + 1])
            return {}, f"Screenshot {count + 1} is shown now.", []

        if action == 'replace':
            name = screenshot_name(prefix, number)
            size, sha256 = install_file('screenshots', name, lambda path: _write_new(path, replacement),
                                        field, undo, after, replace=True)
            db.touch_content(cursor, sharers)
            log_all(sharers, operation='replace', number=number, size=size, sha256=sha256)
            return {}, f"Screenshot {number} replaced.", []

        if action == 'move':
            other = number - 1 if form.get('direction') == 'up' else number + 1
            if not 1 <= other <= count:
                raise FileError("That screenshot can't move further.", field)
            mapping = {position: position for position in range(1, count + 1)}
            mapping[number], mapping[other] = other, number
            renumber_screenshots(prefix, count, mapping, undo, after)
            db.touch_content(cursor, sharers)
            log_all(sharers, operation='move', number=[number, other])
            return {}, f"Screenshot {number} moved {'up' if other < number else 'down'}.", []

        # remove
        mapping = {position: position if position < number else position + 1 for position in range(1, count)}
        renumber_screenshots(prefix, count, mapping, undo, after)
        ids = db.set_screenshot_count(cursor, prefix, count - 1)
        log_all(ids, operation='remove', number=number, count=[count, count - 1])
        return {}, f"Screenshot {number} removed.", []

    def _prefix(cursor, rows, row, prefix, count, undo, after):
        new = typed
        field = 'screenshot_prefix'
        if new == prefix:
            return {}, "Nothing changed.", []
        new_users = users_of(rows, 'screenshots', new, content_id)
        if os.path.isfile(screenshot_path(new, 1)):
            if new_users and not form.get('screenshots_share'):
                titles = ', '.join(user['title'] for user in new_users)
                raise FileError(f"The prefix {new} is used by {titles}. Tick \"Share it\" to use it here too.", field,
                                screenshots_share=titles)
            new_count = count
            if count:
                absent = [n for n in range(1, count + 1) if not os.path.isfile(screenshot_path(new, n))]
                if absent:
                    raise FileError(f"screenshots/{screenshot_name(new, absent[0])} is missing, and this item shows "
                                    f"{count} screenshots.", field)
            else:
                new_count = len(screenshot_extras({'screenshot_prefix': new, 'screenshot_count': 0}))
            db.set_content_names(cursor, content_id, {'screenshot_prefix': new, 'screenshot_count': new_count})
            db.log(cursor, admin_id, 'repoint', content_id=content_id, changes={
                'slot': 'screenshots', 'old_name': prefix, 'new_name': new, 'count': [count, new_count]})
            return {}, f"Screenshots now come from the prefix {new} ({new_count}).", []
        if new_users:
            raise FileError(f"The prefix {new} is used by {new_users[0]['title']}, but {screenshot_name(new, 1)} "
                            "is missing.", field)
        if any(os.path.lexists(screenshot_path(new, n)) for n in range(1, count + 2)):
            raise FileError(f"Files with the prefix {new} are in the way.", field)
        absent = [n for n in range(1, count + 1) if not os.path.isfile(screenshot_path(prefix, n))]
        if absent:
            raise FileError(f"Screenshot {absent[0]} is missing, so the files can't be renamed: remove it first, "
                            "or point at a prefix whose files exist.", field)
        for n in range(1, count + 1):
            destination = screenshot_path(new, n)
            link_file(screenshot_path(prefix, n), destination, field, undo)
        if prefix:
            ids = db.rename_in_rows(cursor, 'screenshots', prefix, new)
        else:
            db.set_content_names(cursor, content_id, {'screenshot_prefix': new})
            ids = [content_id]
        for target in ids:
            db.log(cursor, admin_id, 'rename', content_id=target, changes={
                'slot': 'screenshots', 'old_name': prefix, 'new_name': new})

        remove_unused_screenshots(prefix, count, after)
        return {}, f"Screenshots renamed to the prefix {new}" + (
            f" for {len(ids)} items." if len(ids) > 1 else "."), []

    result = _transaction(content_id, 'screenshots', [seen[0], typed], work)
    return result if result is None or isinstance(result, tuple) else (result, None, [])


# Takedowns: an item taken down is hidden and can't be shown, and the files only it uses move to
# TAKEDOWN_DIR/<id>/<directory>/<name>, out of the content endpoint's reach, until it is restored.

TAKEDOWN_DIRECTORIES = ('files', 'icons', 'screenshots')


def takedown_path(content_id, directory, name):
    return os.path.join(TAKEDOWN_DIR, str(content_id), directory, name)


def item_files(row):
    """(directory, name, name in the row) of every file an item names, the default icon left out.

    The name in the row is what other items share: the file name, or for screenshots the prefix.
    """
    found = []
    for directory, name in (('files', row['file']), ('files', row['addon_file']),
                            ('icons', current_name('icon', row))):
        if name and (directory, name, name) not in found:
            found.append((directory, name, name))
    prefix = row['screenshot_prefix']
    if prefix:
        found += [('screenshots', screenshot_name(prefix, number), prefix)
                  for number in range(1, (row['screenshot_count'] or 0) + 1)]
    return found


def sharing_names(row):
    return {'files': [row['file'], row['addon_file']], 'icons': [current_name('icon', row)],
            'screenshots': [row['screenshot_prefix']]}


def _seen_names(row):
    return tuple(row[column] for column in db.CONTENT_NAME_COLUMNS)


def _copy_new(source, destination):
    """Put a copy of source at destination, which must not exist yet: a hard link where the two are on one
    filesystem, else a copy written beside destination first, so it never holds part of a file."""
    os.makedirs(os.path.dirname(destination), exist_ok=True)
    if os.path.lexists(destination):
        raise FileExistsError(destination)
    try:
        os.link(source, destination)
        return
    except OSError as error:
        if error.errno not in (errno.EXDEV, errno.EPERM, errno.EMLINK, errno.ENOTSUP):
            raise
    temp = os.path.join(os.path.dirname(destination), f".{os.path.basename(destination)}.{secrets.token_hex(8)}.tmp")
    try:
        shutil.copyfile(source, temp)
        if os.path.lexists(destination):
            raise FileExistsError(destination)
        os.replace(temp, destination)
    finally:
        _remove(temp)


def takedown_plan(row):
    """What taking an item down would do: (move, keep, missing) as lists of labels such as 'files/a.sis'.

    keep holds the files other items (not taken down) still use, with their titles: they stay.
    """
    move, keep, missing = [], [], []
    for directory, name, shared in item_files(row):
        label = f"{directory}/{name}"
        users = [user for user in db.rows_using(directory, shared, exclude_id=row['id'])
                 if not user['taken_down_at']]
        if users:
            keep.append(f"{label} (used by {', '.join(user['title'] for user in users)})")
        elif os.path.isfile(content_path(directory, name)):
            move.append(label)
        else:
            missing.append(label)
    return move, keep, missing


def taken_down_files(content_id):
    """The labels ('files/a.sis'...) of the files an item taken down has in TAKEDOWN_DIR."""
    found = []
    for directory in TAKEDOWN_DIRECTORIES:
        try:
            names = sorted(os.listdir(os.path.join(TAKEDOWN_DIR, str(content_id), directory)))
        except FileNotFoundError:
            continue
        found += [f"{directory}/{name}" for name in names if not name.startswith('.')]
    return found


def take_down(content_id, reason, admin_id):
    """Take an item down: hide it, record reason, and move the files no other item uses to TAKEDOWN_DIR.

    Files that items not taken down still use stay where they are, and the message names them, so the
    admin can take those down too. The originals are deleted after the commit. Returns (errors, message,
    warnings), or None when the item is gone.
    """
    field = 'takedown_reason'
    reason = (reason or '').strip()
    if not reason:
        return {field: "Give the reason; it's kept in the history and sent to the uploader."}, None, []
    item = db.get_item(content_id, include_hidden=True)
    if not item:
        return None
    seen = _seen_names(item)
    warnings = []

    def work(cursor, rows, undo, after):
        row = rows[content_id]
        if _seen_names(row) != seen:
            raise FileError("The item changed meanwhile; check it and try again.", field)
        if row['taken_down_at']:
            raise FileError("It's already taken down.", 'takedown')
        moved, kept, missing = [], [], []
        for directory, name, shared in item_files(row):
            label = f"{directory}/{name}"
            users = [user for user in users_of(rows, directory, shared, content_id) if not user['taken_down_at']]
            if users:
                kept.append(label)
                warnings.append(f"{label} stays: {', '.join(user['title'] for user in users)} still use it. "
                                "Take those down too if it infringes.")
                continue
            source = content_path(directory, name)
            if not os.path.isfile(source):
                missing.append(label)
                continue
            destination = takedown_path(content_id, directory, name)
            try:
                _copy_new(source, destination)
            except FileExistsError:
                raise FileError(f"{destination} is in the way: an earlier takedown left it there. Move it "
                                "away and try again.", field) from None
            undo.append(lambda destination=destination: _remove(destination))
            after.append(lambda source=source: _remove(source))
            moved.append(label)
        db.set_taken_down(cursor, content_id, reason)
        db.log(cursor, admin_id, 'takedown', content_id=content_id,
               changes={'reason': reason, 'moved': moved, 'kept': kept, 'missing': missing})
        return moved

    def lock(cursor):
        return db.lock_rows_sharing(cursor, content_id, sharing_names(item))

    result = _locked(content_id, lock, work, taken_down_ok=True)
    if result is None or isinstance(result, dict):
        return result if result is None else (result, None, [])
    still_there = [label for label in result if os.path.lexists(content_path(*label.split('/', 1)))]
    if still_there:
        warnings.append(f"Couldn't delete {', '.join(still_there)} from the content directory (see the log): "
                        "they can still be downloaded until you delete them.")
    return {}, f"Taken down; {len(result)} file{'' if len(result) == 1 else 's'} moved out of the store.", warnings


def restore(content_id, admin_id):
    """Undo a takedown: move the item's files back from TAKEDOWN_DIR. The item stays hidden until shown.

    Refused, with nothing changed, when a file of the same name is in the content directory.
    Returns (errors, message), or None when the item is gone.
    """
    field = 'takedown'
    item = db.get_item(content_id, include_hidden=True)
    if not item:
        return None

    def work(cursor, rows, undo, after):
        if not rows[content_id]['taken_down_at']:
            raise FileError("It isn't taken down.", field)
        restored = []
        for label in taken_down_files(content_id):
            directory, name = label.split('/', 1)
            destination = content_path(directory, name)
            try:
                _copy_new(takedown_path(content_id, directory, name), destination)
            except FileExistsError:
                raise FileError(f"{label} is already in the content directory; move it away first.", field) from None
            undo.append(lambda destination=destination: _remove(destination))
            restored.append(label)
        db.set_taken_down(cursor, content_id, None)
        db.log(cursor, admin_id, 'restore', content_id=content_id, changes={'restored': restored})
        after.append(lambda: shutil.rmtree(os.path.join(TAKEDOWN_DIR, str(content_id)), ignore_errors=True))
        return restored

    def lock(cursor):
        return db.lock_rows_sharing(cursor, content_id, sharing_names(item))

    result = _locked(content_id, lock, work, taken_down_ok=True)
    if result is None or isinstance(result, dict):
        return result if result is None else (result, None)
    return {}, (f"Restored, with {len(result)} file{'' if len(result) == 1 else 's'}. "
                "It's still hidden: show it when it's ready.")
