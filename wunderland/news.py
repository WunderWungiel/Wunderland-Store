"""Writing news posts from the admin area (docs/management-phase4.md).

No Flask views here, like editing.py: the admin blueprint calls it now, and the JSON API
will later. A post is a `news` row plus a Markdown file under content/news/; each action
changes both in one transaction (editing.file_transaction), so a failed commit puts the
old file back, and writes its admin_log row in it.
"""
import os

from . import db, editing

TITLE_MAX = 200
TEXT_MAX = 100_000
DIRECTORY = 'news'
# How many "-2", "-3", ... suffixes a new post tries when files written by hand hold its name.
MAX_SUFFIX = 100


class NewsError(Exception):
    """A refused action; nothing was changed. fields maps 'title', 'text', 'stale', 'file' or 'confirm' to a
    message."""

    def __init__(self, fields):
        super().__init__('; '.join(fields.values()))
        self.fields = fields


def _normalise(text):
    return text.replace('\r\n', '\n').replace('\r', '\n')


def clean(form):
    """({'title', 'text'}, errors) from a submitted form: the title stripped, the text with \\n line endings."""
    title = (form.get('title') or '').strip()
    text = _normalise(form.get('text') or '')
    errors = {}
    if not title:
        errors['title'] = "Give the post a title."
    elif len(title) > TITLE_MAX:
        errors['title'] = f"The title is {len(title)} characters long; at most {TITLE_MAX} fit."
    if not text.strip():
        errors['text'] = "Write the post."
    elif len(text) > TEXT_MAX:
        errors['text'] = f"The text is {len(text):,} characters long; at most {TEXT_MAX:,} fit."
    return {'title': title, 'text': text}, errors


def source(row):
    """The post's Markdown with \\n line endings, or '' when its file is missing."""
    try:
        with open(editing.content_path(DIRECTORY, row['file']), encoding='utf-8', errors='replace',
                  newline='') as file:
            return _normalise(file.read())
    except (FileNotFoundError, IsADirectoryError):
        return ''


def stamp(row):
    """The row's version, as the edit form carries it to detect a save over someone else's."""
    return row['updated_at'].isoformat()


def _writer(data):
    """A write(path) for editing.install_file: a new file at path holding data."""
    def write(path):
        with open(path, 'xb') as file:
            try:
                file.write(data)
            except BaseException:
                file.close()
                editing._remove(path)
                raise
    return write


def create(title, text, admin_id):
    """Save a new post as <id>.md (or <id>-2.md, ... if that name is taken); returns its ID.

    Raises NewsError({'file': ...}) when the file can't be put in place (nothing is changed then).
    """
    try:
        with editing.file_transaction("a new news post") as (cursor, undo, after):
            news_id = db.next_news_id(cursor)
            # Written beside the final name first, so a crash during the write leaves only a .tmp for flask clean.
            temp, _ = editing.prepare_file(DIRECTORY, f"{news_id}.md", _writer(text.encode('utf-8')), undo, after)
            for number in range(1, MAX_SUFFIX + 1):
                name = f"{news_id}.md" if number == 1 else f"{news_id}-{number}.md"
                # A row written by hand may name a file that isn't there; don't let the new post share it.
                if db.news_file_in_use(cursor, name):
                    continue
                path = editing.content_path(DIRECTORY, name)
                try:
                    editing.link_file(temp, path, 'file', undo)
                    break
                except editing.FileError:
                    if not os.path.lexists(path):
                        raise  # the link itself failed, not the name
            else:
                raise RuntimeError(f"no free file name for news post {news_id}")
            db.insert_news(cursor, news_id, title, name)
            db.log(cursor, admin_id, 'news_create', news_id=news_id, changes={'title': title, 'file': name})
    except editing.FileError as error:
        raise NewsError({'file': str(error)}) from None
    return news_id


def edit(news_id, title, text, updated_at, admin_id):
    """Save a post's title and text. updated_at is stamp() of the row the form was filled from.

    Returns False when the post is gone; raises NewsError({'stale': ...}) when it changed since, and
    NewsError({'file': ...}) when the file can't be written (nothing is changed then).
    """
    try:
        with editing.file_transaction(f"news {news_id}") as (cursor, undo, after):
            row = db.get_news_row(news_id, cursor, lock=True)
            if row is None:
                return False
            if stamp(row) != updated_at:
                raise NewsError({'stale': "Someone changed this post since you opened it. Your text is below; "
                                          "compare it with the current post and save again."})
            changes = {}
            if title != row['title']:
                changes['title'] = [row['title'], title]
            # A missing file reads as '', which no saved text is, so saving writes it again.
            if text != source(row):
                editing.install_file(DIRECTORY, row['file'], _writer(text.encode('utf-8')), 'file', undo, after,
                                     replace=True)
                changes['text'] = True
            if not changes:
                return True
            if 'title' in changes:
                db.update_news_title(cursor, news_id, title)
            else:
                db.touch_news(cursor, news_id)
            db.log(cursor, admin_id, 'news_edit', news_id=news_id, changes=changes)
    except editing.FileError as error:
        raise NewsError({'file': str(error)}) from None
    return True


def delete(news_id, admin_id):
    """Delete a post, and its file unless another post names it. Returns False when it was gone already."""
    with editing.file_transaction(f"news {news_id}") as (cursor, undo, after):
        row = db.get_news_row(news_id, cursor, lock=True)
        if row is None:
            return False
        # news_id goes NULL with the row; changes keep which post it was.
        db.log(cursor, admin_id, 'news_delete', news_id=news_id,
               changes={'id': news_id, 'title': row['title'], 'file': row['file']})
        db.delete_news(cursor, news_id)
        after.append(lambda: _remove_if_unused(row['file']))
    return True


def _remove_if_unused(name):
    with db.pool.connection() as connection, connection.cursor() as cursor:
        if not db.news_file_in_use(cursor, name):
            editing._remove(editing.content_path(DIRECTORY, name))
