"""Editing published content from the admin area (docs/management-phase2.md).

No Flask views here, like uploads.py: the admin blueprint calls it now, and the JSON
API's PATCH /content/{id} will later. Every change runs in one transaction that locks
the item's row and writes its admin_log row.
"""
import os

from . import db, uploads
from .config import CONTENT_DIR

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


def missing_files(row):
    """What a content row names that isn't on disk, as labels ("file", "icon", "screenshot 2"...)."""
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
