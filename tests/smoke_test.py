#!/usr/bin/env python3
"""Request every route once and check the responses.

Run it against a throwaway database created from db/schema.sql, with the
POSTGRES_* environment variables pointing at that database. The script
fills the empty tables with a small set of fixtures, requests each web page
and both client XML APIs through the Flask test client, then empties the
tables again and removes the fixture files it wrote under the content
directory.

It refuses to run if any of the tables it uses already hold rows, so it
can't touch a real store's data.

    python -m tests.smoke_test

Run it from the repo root. WUNDERLAND_CONFIG can name a config file other
than the repo root's config.yaml.

Exit status is 0 when every check passes and 1 otherwise.
"""
import errno
import hashlib
import importlib
import io
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from html import unescape
from unittest import mock
from urllib.parse import parse_qs, urlsplit
from xml.etree import ElementTree as ET

from flask import g
from markupsafe import escape
from psycopg import OperationalError
from psycopg.errors import LockNotAvailable
from werkzeug.exceptions import HTTPException

from wunderland import cli, db, editing, helpers, search, search_index
from wunderland.app import app
from wunderland.config import CONTENT_DIR, config

# Every table the fixtures or the requests write to.
TABLES = [
    'admin_log', 'ratings', 'content_stats', 'content_platforms', 'content_legacy', 'categories_legacy',
    'submission_files', 'submission_platforms', 'submissions',
    'content', 'categories', 'content_types', 'platforms', 'news', 'sessions', 'api_tokens', 'password_resets',
    'users', 'search_queue',
]

TITLE = "Smoke Test App"
HIDDEN_TITLE = "Smoke Hidden App"
PREFIX = "smoke-test"
LEGACY_PREFIX = "applications"
LEGACY_ID = 4242
LEGACY_HIDDEN_ID = 4243
CLIENT_CATEGORY_ID = 7
NEWS_TITLE = "Smoke test news"
ADMIN_EMAIL = "smoke-admin@example.com"
ADMIN_PASSWORD = "smoke-password"
USER_EMAIL = "smoke-user@example.com"
OTHER_EMAIL = "smoke-other@example.com"
USER_PASSWORD = "smoke-user-password"
TOKEN_EMAIL = "smoke-token@example.com"

FIXTURE_FILES = {
    os.path.join(CONTENT_DIR, "files", f"{PREFIX}.sis"): b"not a real sis file",
    os.path.join(CONTENT_DIR, "files", f"{PREFIX}.sisx"): b"not a real sisx file",
    os.path.join(CONTENT_DIR, "files", f"{PREFIX}.jar"): b"not a real jar file",
    os.path.join(CONTENT_DIR, "files", f"{PREFIX}.jad"): b"not a real jad file",
    os.path.join(CONTENT_DIR, "icons", f"{PREFIX}.png"): b"\x89PNG\r\n\x1a\n",
    os.path.join(CONTENT_DIR, "screenshots", f"{PREFIX}1.jpg"): b"\xff\xd8\xff",
    os.path.join(CONTENT_DIR, "news", f"{PREFIX}.md"): b"Smoke test news body.\n",
}


def execute(cursor, query, params=()):
    cursor.execute(query, params)
    return cursor.fetchone() if cursor.description else None


def check_empty():
    with db.pool.connection() as connection, connection.cursor() as cursor:
        busy = [table for table in TABLES if execute(cursor, f"SELECT EXISTS (SELECT 1 FROM {table}) AS e")['e']]
    if busy:
        sys.exit(f"Refusing to run: these tables already hold rows: {', '.join(busy)}. "
                 "Point the POSTGRES_* variables at a fresh database created from db/schema.sql.")
    existing = [path for path in FIXTURE_FILES if os.path.exists(path)]
    if existing:
        sys.exit(f"Refusing to run: fixture files already exist: {', '.join(existing)}")


def seed():
    written = []
    for path, data in FIXTURE_FILES.items():
        with open(path, 'xb') as destination:
            written.append(path)
            destination.write(data)

    platforms = sorted(set(config['platforms']['qtstore']) | set(config['platforms']['client']))

    with db.pool.connection() as connection, connection.cursor() as cursor:
        for platform_id in platforms:
            execute(cursor, "INSERT INTO platforms (id, name) VALUES (%s, %s)", (platform_id, f"Platform {platform_id}"))
        for type_id, name, prefix, icons in (('apps', 'Applications', LEGACY_PREFIX, True),
                                             ('games', 'Games', 'games', True), ('themes', 'Themes', 'themes', False)):
            execute(cursor, "INSERT INTO content_types (id, name, prefix, show_icons) VALUES (%s, %s, %s, %s)",
                    (type_id, name, prefix, icons))
        theme_category_id = execute(
            cursor, "INSERT INTO categories (name, type_id) VALUES ('Dark', 'themes') RETURNING id")['id']
        category_id = execute(
            cursor, "INSERT INTO categories (name, type_id, client_id) VALUES ('Utilities', 'apps', %s) RETURNING id",
            (CLIENT_CATEGORY_ID,))['id']
        content_id = execute(cursor, """
            INSERT INTO content (title, file, category_id, description, publisher, version, icon,
                                 screenshot_prefix, screenshot_count, addon_text, uid)
            VALUES (%s, %s, %s, %s, 'Smoke Publisher', '1.02(3)', %s, %s, 1, 'Extra notes', '0xE0000001')
            RETURNING id""", (TITLE, f"{PREFIX}.sis", category_id, "Line one\nLine two", f"{PREFIX}.png", PREFIX))['id']
        for platform_id in platforms:
            execute(cursor, "INSERT INTO content_platforms (content_id, platform_id) VALUES (%s, %s)",
                    (content_id, platform_id))
        # Hidden items must not show up anywhere, nor reveal that they exist.
        hidden_id = execute(cursor, """
            INSERT INTO content (title, file, category_id, publisher, version, icon, screenshot_prefix,
                                 screenshot_count, uid, visible)
            VALUES (%s, %s, %s, 'Smoke Publisher', '1.0', %s, %s, 0, '0xE0000002', FALSE)
            RETURNING id""", (HIDDEN_TITLE, f"{PREFIX}.sis", category_id, f"{PREFIX}.png", PREFIX))['id']
        execute(cursor, "INSERT INTO content_legacy (type_id, old_id, new_id) VALUES ('apps', %s, %s)",
                (LEGACY_ID, content_id))
        execute(cursor, "INSERT INTO content_legacy (type_id, old_id, new_id) VALUES ('apps', %s, %s)",
                (LEGACY_HIDDEN_ID, hidden_id))
        news_id = execute(cursor, "INSERT INTO news (title, file) VALUES (%s, %s) RETURNING id",
                          (NEWS_TITLE, f"{PREFIX}.md"))['id']
        admin_id = execute(cursor, """
            INSERT INTO users (email, password, confirmed, username, role)
            VALUES (%s, %s, true, 'smokeadmin', 'admin') RETURNING id""",
                           (ADMIN_EMAIL, db.generate_password(ADMIN_PASSWORD)))['id']
        user_ids = [execute(cursor, """
            INSERT INTO users (email, password, confirmed, username)
            VALUES (%s, %s, true, %s) RETURNING id""", (email, db.generate_password(USER_PASSWORD), username))['id']
            for email, username in ((USER_EMAIL, 'smokeuser1'), (OTHER_EMAIL, 'smokeuser2'))]

    return {'content_id': content_id, 'hidden_id': hidden_id, 'category_id': category_id, 'news_id': news_id,
            'admin_id': admin_id, 'theme_category_id': theme_category_id, 'user_id': user_ids[0]}


def set_version(content_id, version):
    with db.pool.connection() as connection, connection.cursor() as cursor:
        execute(cursor, "UPDATE content SET version = %s WHERE id = %s", (version, content_id))


def add_ratings(content_id, ratings):
    """Rate content_id once per rating, each from a new confirmed user."""
    with db.pool.connection() as connection, connection.cursor() as cursor:
        for number, rating in enumerate(ratings, 1):
            user_id = execute(cursor, """
                INSERT INTO users (email, password, confirmed, username)
                VALUES (%s, 'x', true, %s) RETURNING id""",
                              (f"smoke-rater{number}@example.com", f"smokerater{number}"))['id']
            execute(cursor, "INSERT INTO ratings (content_id, rating, user_id) VALUES (%s, %s, %s)",
                    (content_id, rating, user_id))


def cleanup():
    with db.pool.connection() as connection, connection.cursor() as cursor:
        # No CASCADE: a table outside TABLES that references these makes this fail
        # instead of being emptied without ever being checked.
        cursor.execute(f"TRUNCATE {', '.join(TABLES)} RESTART IDENTITY")
    for path in FIXTURE_FILES:
        try:
            os.remove(path)
        except FileNotFoundError:
            pass


class Runner:
    def __init__(self):
        self.failures = 0
        self.count = 0

    def check(self, client, method, path, status, contains=None, xml=False, location=None, data=None, lacks=None,
              api=False, headers=None, json_body=None, request_headers=None):
        """Request path and compare the response; returns the response, or None if the request raised.

        headers are the response headers expected; request_headers are sent with the request.
        """
        self.count += 1
        label = f"{method} {path}"
        response = None
        try:
            response = client.open(path, method=method, data=data, json=json_body, headers=request_headers)
            body = response.get_data()
            problems = []
            if response.status_code != status:
                problems.append(f"status {response.status_code}, expected {status}")
            for text in ([contains] if isinstance(contains, str) else contains or []):
                if text.encode() not in body:
                    problems.append(f"body lacks {text!r}")
            for text in ([lacks] if isinstance(lacks, str) else lacks or []):
                if text.encode() in body:
                    problems.append(f"body has {text!r}")
            if xml:
                try:
                    ET.fromstring(body)
                except ET.ParseError as error:
                    problems.append(f"invalid XML: {error}")
            if api:
                # The JSON API: an envelope in every response, and never a cookie.
                try:
                    envelope = json.loads(body)
                    key = 'data' if response.status_code < 400 else 'error'
                    if not isinstance(envelope, dict) or key not in envelope:
                        problems.append(f"no {key!r} envelope")
                except ValueError as error:
                    problems.append(f"invalid JSON: {error}")
                if response.mimetype != 'application/json':
                    problems.append(f"Content-Type {response.content_type!r}")
                if 'Set-Cookie' in response.headers:
                    problems.append("sets a cookie")
            for name, value in (headers or {}).items():
                if response.headers.get(name) != value:
                    problems.append(f"{name} {response.headers.get(name)!r}, expected {value!r}")
            if location and location not in response.headers.get('Location', ''):
                problems.append(f"Location {response.headers.get('Location')!r} lacks {location!r}")
        except Exception:
            problems = ["raised:\n" + traceback.format_exc()]

        if problems:
            self.failures += 1
            print(f"FAIL {label}: {'; '.join(problems)}")
        else:
            print(f"ok   {label}")
        return response

    def verify(self, label, check):
        """Run a check that returns True, or a string naming the problem."""
        self.count += 1
        try:
            result = check()
        except Exception:
            result = "raised:\n" + traceback.format_exc()
        if result is True:
            print(f"ok   {label}")
        else:
            self.failures += 1
            print(f"FAIL {label}: {result}")


def check_verification_token_trimmed():
    """A padded google_site_verification is printed without its padding."""
    import yaml
    with tempfile.TemporaryDirectory() as directory:
        padded = os.path.join(directory, 'config.yaml')
        with open(padded, 'w') as f:
            yaml.safe_dump({**config, 'google_site_verification': ' smoke-token '}, f)
        result = subprocess.run(
            [sys.executable, '-c', 'from wunderland.config import GOOGLE_SITE_VERIFICATION as v; print(repr(v))'],
            env={**os.environ, 'WUNDERLAND_CONFIG': padded, 'FLASK_SKIP_DOTENV': '1'},
            capture_output=True, text=True, cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    return result.stdout.strip() == "'smoke-token'" or f"printed {result.stdout.strip()!r} {result.stderr[-300:]}"


def png(width=64, height=64):
    """The start of a PNG: enough for the signature and IHDR checks."""
    return b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + width.to_bytes(4, 'big') + height.to_bytes(4, 'big') + b"\x08\x06"


def jpeg(tag=b""):
    return b"\xff\xd8\xff\xe0" + tag


def upload(name, data):
    return (io.BytesIO(data), name)


def login(run, client, email, password):
    client.get('/login')
    run.check(client, 'POST', '/login', 302, data={'email': email, 'password': password, 'csrf_token': csrf_token(client)})
    client.get('/home')  # logging in starts a new session; this gives it a CSRF token


def submission_id_from(response):
    location = response.headers.get('Location', '') if response is not None else ''
    tail = location.rstrip('/').split('/submissions/')[-1].split('/')[0]
    return int(tail) if tail.isdigit() else None


def latest_submission_id():
    with db.pool.connection() as connection, connection.cursor() as cursor:
        return execute(cursor, "SELECT MAX(id) AS id FROM submissions")['id']


def submission_form(client, ids, **overrides):
    """A complete submission form, with overrides; a value of None leaves the field out."""
    form = {
        'csrf_token': csrf_token(client), 'title': 'Smoke Upload 2.0', 'category_id': str(ids['category_id']),
        'platforms': config['platforms']['client'][0], 'publisher': 'Smoke Uploader', 'version': '2.00(1)',
        'description': 'Uploaded by the smoke test', 'uid': '0Xe0000009', 'submitter_note': 'Tested on N95',
        'file': upload('SmokeUpload.SIS', b'staged sis bytes'), 'icon': upload('icon.png', png()),
        'screenshots': [upload('one.jpg', jpeg(b'one')), upload('two.jpg', jpeg(b'two'))],
    }
    form.update(overrides)
    return {key: value for key, value in form.items() if value is not None}


def run_submission_checks(run, ids):
    """The upload form and the user's submission pages, with staging in a temp directory."""
    from wunderland import app as app_module, uploads
    with tempfile.TemporaryDirectory() as staging, tempfile.TemporaryDirectory() as content, \
            tempfile.TemporaryDirectory() as takedowns, \
            mock.patch.object(editing, 'TAKEDOWN_DIR', takedowns), \
            mock.patch.object(uploads, 'SUBMISSIONS_DIR', staging), \
            mock.patch.object(uploads, 'CONTENT_DIR', content), \
            mock.patch.object(app_module, 'CONTENT_DIR', content), \
            mock.patch.object(helpers, 'CONTENT_DIR', content), \
            mock.patch.object(editing, 'CONTENT_DIR', content):
        for directory in ('files', 'icons', 'screenshots'):
            os.mkdir(os.path.join(content, directory))
        # The limit is checked on its own below; the other checks need more open submissions.
        with mock.patch.dict(config, {'max_pending_submissions': 50}):
            client = _run_submission_checks(run, ids, staging, content)
            if client:
                admin, published_id = _run_admin_checks(run, ids, staging, content, client)
                _run_update_checks(run, ids, admin, client, content)
                _run_editing_checks(run, ids, admin, client, published_id, content)
                _run_update_approval_checks(run, ids, admin, client, staging, content)


def _run_update_checks(run, ids, admin, client, content):
    content_id = ids['content_id']
    path = f'/content/{content_id}/update'
    item = db.get_item(content_id)
    run.check(app.test_client(), 'GET', path, 302, location='/login?next=')
    run.check(client, 'GET', f"/content/{ids['hidden_id']}/update", 404)
    run.check(client, 'GET', f'/item/{content_id}', 200, contains='Submit an update')
    run.check(client, 'GET', path, 200, contains=['Update to', 'Extra file name', 'Line one'],
              lacks='Publish now')
    with mock.patch.dict(config, {'max_pending_submissions': 0}):
        run.check(client, 'GET', path, 302, location='/submissions')

    fields = {name: item[name] or '' for name in db.CONTENT_EDIT_COLUMNS if name != 'category_id'}
    fields.update(csrf_token=csrf_token(client), category_id=str(item['category']['id']),
                  platforms=[platform['id'] for platform in item['platforms']])
    run.check(client, 'POST', path, 400, data=fields, contains='Change something before sending this update')
    submission_id = latest_submission_id()
    submission = db.get_submission(submission_id)
    run.verify('update draft snapshots the live item and references its files', lambda: (
        submission['status'] == 'draft' and submission['content_id'] == content_id
        and submission['base']['title'] == item['title'] and submission['files']['file']['token'] is None
        and submission['files']['file']['live_name'] == item['file']
        and submission['files']['screenshots'][0]['live_name'] == item['screenshots'][0]) or submission)
    edit = f'/submissions/{submission_id}/edit'
    run.check(client, 'GET', path, 302, location=edit)
    run.check(client, 'GET', f'/item/{content_id}', 200, contains=edit)
    other = app.test_client()
    login(run, other, OTHER_EMAIL, USER_PASSWORD)
    file_url = f"/submissions/{submission_id}/files/{submission['files']['file']['id']}"
    live_file = os.path.join(content, 'files', item['file'])
    with open(live_file, 'xb') as destination:
        destination.write(b'live bytes')
    try:
        run.check(client, 'GET', file_url, 200, contains='live bytes')
        run.check(other, 'GET', file_url, 404)
    finally:
        os.unlink(live_file)
    run.check(client, 'POST', edit, 302, location=f'/submissions/{submission_id}',
              data={**fields, 'version': '2.0', 'description': 'Line one\nNew line', 'send': 'Send for review'})
    run.check(client, 'GET', '/submissions', 200, contains=f"Update to {item['title']}")
    run.check(admin, 'GET', '/admin/submissions', 200, contains=f'Update to #{content_id}')
    run.check(admin, 'GET', '/admin/', 200, contains=f'Update to #{content_id}')
    review = f'/admin/submissions/{submission_id}'
    run.check(admin, 'GET', review, 200,
              contains=['Changes', 'Line two', 'New line', 'Update to', 'Edit item'],
              lacks=['Prefix (icon and screenshot names)', 'Final path'])
    run.check(admin, 'GET', f'{review}/preview', 200, contains=['Preview of an update', 'New line'],
              lacks='Submit an update')
    try:
        db.update_content(content_id, {'version': '1.03(0)'})
        run.check(admin, 'GET', review, 200, contains='Changed on the live item since submitted')
    finally:
        db.update_content(content_id, {'version': item['version']})
    run.check(client, 'POST', f'/submissions/{submission_id}/withdraw', 302, location='/submissions',
              data={'csrf_token': csrf_token(client)})
    run.verify('withdrawing an update keeps its live rows', lambda: (
        db.get_submission(submission_id)['files']['file']['live_name'] == item['file']))
    page = run.check(client, 'GET', path, 200, contains='update_snapshot')
    signed_base = re.search(rb'name="update_snapshot" value="([^"]+)"', page.get_data())[1].decode()
    try:
        db.update_content(content_id, {'description': 'Changed after the form opened'})
        run.check(client, 'POST', path, 302, location='/submissions/',
                  data={**fields, 'version': '2.1', 'update_snapshot': signed_base})
    finally:
        db.update_content(content_id, {'description': item['description']})
    rejected = latest_submission_id()
    run.check(admin, 'POST', f'/admin/submissions/{rejected}/reject', 302, location='/admin/submissions',
              data={'csrf_token': csrf_token(admin), 'reason': 'Please test the new version.'})
    run.check(client, 'POST', f'/submissions/{rejected}/again', 302, location='/edit',
              data={'csrf_token': csrf_token(client)})
    copied = db.get_submission(latest_submission_id())
    run.verify('submitting again copies live rows and keeps the original snapshot', lambda: (
        copied['status'] == 'draft' and copied['base'] == submission['base']
        and copied['files']['file']['live_name'] == item['file']) or copied)


def _run_update_approval_checks(run, ids, admin, client, staging, content):
    item = db.upload('Update smoke item', ids['category_id'], 'Publisher', '1.0', 'UpdateShared.png',
                     'UpdateShots', 3, file='Update.sis', addon_file='UpdateShared.zip',
                     description='Original description')
    neighbor = db.upload('Update smoke neighbor', ids['category_id'], 'Publisher', '1.0', 'UpdateShared.png',
                         'NeighborShots', 0, file='UpdateShared.zip')
    content_id = item['id']
    start = f'/content/{content_id}/update'

    def file(directory, name):
        return os.path.join(content, directory, name)

    images = [jpeg(tag) for tag in (b'first', b'second', b'third', b'new')]
    fixtures = {file('files', 'Update.sis'): b'old main',
                file('files', 'UpdateShared.zip'): b'shared extra',
                file('icons', 'UpdateShared.png'): png()}
    fixtures.update({file('screenshots', f'UpdateShots{number}.jpg'): data
                     for number, data in enumerate(images[:3], 1)})
    for path, data in fixtures.items():
        with open(path, 'xb') as destination:
            destination.write(data)

    fields = {'csrf_token': csrf_token(client), 'title': item['title'], 'category_id': str(ids['category_id']),
              'publisher': item['publisher'], 'version': item['version'], 'description': item['description']}

    def propose(**changes):
        run.check(client, 'POST', start, 302, location='/submissions/', data={**fields, **changes})
        return latest_submission_id()

    def approve(submission_id, status=302, contains=None, **fields):
        return run.check(admin, 'POST', f'/admin/submissions/{submission_id}/approve', status, contains=contains,
                         data={'csrf_token': csrf_token(admin), **fields})

    def live():
        return db.get_item(content_id, include_hidden=True)

    metadata = propose(version='2.0', description='Updated description')
    review = run.check(admin, 'GET', f'/admin/submissions/{metadata}', 200, contains='reviewed_revision')
    revision = re.search(rb'name="reviewed_revision" value="([^"]+)"', review.get_data())[1].decode()
    db.update_content(content_id, {})
    approve(metadata, 400, 'changed after you opened the review', reviewed_revision=revision)
    set_visible(content_id, False)
    with mock.patch.dict(config, {'notify_submitters': True}), mock.patch('wunderland.mail.send_email') as send:
        approve(metadata)
        run.verify('an update approval mails the submitter even when the item is hidden', lambda: (
            send.call_count == 1 and 'Your update to' in send.call_args.args[1]))
    run.verify('metadata approval updates the same item, preserves visibility and logs once', lambda: (
        live()['id'] == content_id and live()['version'] == '2.0' and live()['description'] == 'Updated description'
        and not live()['visible'] and live()['platforms'] == [] and live()['updated_at'] > item['updated_at']
        and db.get_submission(metadata)['status'] == 'approved'
        and [(action, target, changes) for action, _, target, changes in log_rows(metadata)] == [
            ('update', content_id, {'version': ['1.0', '2.0'],
                                    'description': ['Original description', 'Updated description']})]))
    run.check(admin, 'GET', f'/admin/submissions/{metadata}', 200, contains='Update applied')
    run.check(admin, 'GET', f'/admin/content/{content_id}', 200, contains='Update applied')
    set_visible(content_id, True)
    fields.update(version='2.0', description='Updated description')

    version_only = propose(version='2.0.1')
    db.update_content(content_id, {'description': 'Fixed by an admin'})
    run.check(admin, 'GET', f'/admin/submissions/{version_only}', 200, contains='2.0.1',
              lacks=['Fixed by an admin', 'Changed on the live item since submitted'])
    run.check(admin, 'GET', f'/admin/submissions/{version_only}/preview', 200, contains=['2.0.1', 'Fixed by an admin'],
              lacks='Updated description')
    approve(version_only)
    run.verify('an update leaves fields it does not change as they are on the live item now', lambda: (
        live()['version'] == '2.0.1' and live()['description'] == 'Fixed by an admin'
        and [changes for _, _, _, changes in log_rows(version_only)] == [{'version': ['2.0', '2.0.1']}]))
    db.update_content(content_id, {'description': 'Updated description'})
    fields.update(version='2.0.1')

    combined = propose(file=upload('new.sis', b'new main'), addon_file_name='Renamed.zip',
                       icon=upload('better.png', png(32, 32)), remove_screenshot='2',
                       screenshots=upload('new.jpg', images[3]))
    run.check(admin, 'GET', f'/admin/submissions/{combined}', 200,
              contains=['Also used by', 'Renamed.zip', 'Keeps 1, 3', 'Removes 2', 'Adds 1 new'])
    replace_file = os.replace
    lock_during_undo = []

    def check_undo_lock(source, destination):
        if destination == file('files', 'Update.sis') and log_failure.called:
            try:
                with db.pool.connection() as connection, connection.cursor() as cursor:
                    cursor.execute('SELECT id FROM content WHERE id = %s FOR UPDATE NOWAIT', (content_id,))
            except LockNotAvailable:
                lock_during_undo.append(True)
        return replace_file(source, destination)

    with mock.patch.object(db, 'log', side_effect=RuntimeError('smoke update rollback')) as log_failure, \
            mock.patch.object(editing.os, 'replace', side_effect=check_undo_lock), \
            mock.patch.dict(app.config, {'PROPAGATE_EXCEPTIONS': False}):
        approve(combined, 500)
    run.verify('a failed approval restores all original files and leaves the proposal pending', lambda: (
        all(read(path) == data for path, data in fixtures.items()) and not os.path.exists(file('files', 'Renamed.zip'))
        and live()['addon_file'] == 'UpdateShared.zip' and db.get_submission(combined)['status'] == 'pending'
        and not no_temp_files(content) and lock_during_undo == [True]))
    link_file = editing.link_file
    collision = file('files', 'Renamed.zip')

    def occupy_extra_name(source, destination, field, undo):
        if destination == collision:
            with open(collision, 'xb') as elsewhere:
                elsewhere.write(b'other writer')
        return link_file(source, destination, field, undo)

    with mock.patch.object(editing, 'link_file', side_effect=occupy_extra_name):
        approve(combined, 400, 'created in the meantime')
    run.verify('a late destination collision rolls back earlier file changes without overwriting the new file',
               lambda: (all(read(path) == data for path, data in fixtures.items())
                        and read(collision) == b'other writer' and live()['addon_file'] == 'UpdateShared.zip'
                        and db.get_submission(combined)['status'] == 'pending' and not no_temp_files(content)))
    os.unlink(collision)
    approve(combined)
    run.verify('combined approval installs files, renumbers screenshots and preserves shared files', lambda: (
        read(file('files', 'Update.sis')) == b'new main' and live()['file'] == 'Update.sis'
        and live()['addon_file'] == 'Renamed.zip' and read(file('files', 'Renamed.zip')) == b'shared extra'
        and read(file('files', db.get_item(neighbor['id'])['file'])) == b'shared extra'
        and read(file('icons', 'UpdateShared.png')) == png() and live()['icon'] != 'UpdateShared.png'
        and read(file('icons', live()['icon'])) == png(32, 32)
        and [read(file('screenshots', name)) for name in live()['screenshots']] == [images[0], images[2], images[3]]
        and not os.path.exists(os.path.join(staging, str(combined))) and not no_temp_files(content)))

    invalid = propose(file=upload('next.sisx', b'sisx bytes'), addon_file=upload('next.zip', b'new addon'),
                      addon_file_name='Collision.sis')
    approve(invalid, 400, 'same extension')
    run.check(admin, 'POST', f'/admin/submissions/{invalid}/naming', 302, location='#naming',
              data={'csrf_token': csrf_token(admin), 'addon_file_name': 'UpdateShared.zip'})
    approve(invalid, 400, 'already')
    run.check(admin, 'POST', f'/admin/submissions/{invalid}/naming', 302, location='#naming',
              data={'csrf_token': csrf_token(admin), 'addon_file_name': 'Custom.zip'})
    approve(invalid)
    run.verify('a different extension renames the main file and a custom extra file name is applied', lambda: (
        live()['file'] == 'Update.sisx' and read(file('files', 'Update.sisx')) == b'sisx bytes'
        and not os.path.exists(file('files', 'Update.sis')) and live()['addon_file'] == 'Custom.zip'
        and read(file('files', 'Custom.zip')) == b'new addon' and not os.path.exists(file('files', 'Renamed.zip'))))

    removed = propose(remove_addon='1', addon_file_name='Ignored.zip')
    run.verify('removing the extra file clears the requested name', lambda: (
        db.get_submission(removed)['addon_file_name'] is None))
    approve(removed)
    run.verify('approving extra file removal clears its published reference and file', lambda: (
        live()['addon_file'] is None and not os.path.exists(file('files', 'Custom.zip'))))

    automatic = propose(addon_file=upload('automatic.zip', b'automatic addon'), addon_file_name='')
    approve(automatic)
    run.verify('an empty extra file name uses automatic naming', lambda: (
        live()['addon_file'] == 'UpdateShots_addon.zip'
        and read(file('files', live()['addon_file'])) == b'automatic addon'))

    rename_live = propose(addon_file_name='Kept.zip')
    historical = file('files', live()['addon_file'])
    os.rename(historical, file('files', 'Moved.zip'))
    with db.pool.connection() as connection, connection.cursor() as cursor:
        db.set_content_names(cursor, content_id, {'addon_file': 'Moved.zip'})
    with open(historical, 'xb') as unrelated:
        unrelated.write(b'unrelated bytes at the historical name')
    addon_id = db.get_submission(rename_live)['files']['addon']['id']
    run.check(client, 'GET', f'/submissions/{rename_live}/files/{addon_id}', 200, contains='automatic addon',
              lacks='unrelated bytes')
    approve(rename_live)
    run.verify('a kept add-on rename uses the current item file', lambda: (
        live()['addon_file'] == 'Kept.zip' and read(file('files', 'Kept.zip')) == b'automatic addon'
        and read(historical) == b'unrelated bytes at the historical name'))

    with db.pool.connection() as connection, connection.cursor() as cursor:
        db.set_content_names(cursor, neighbor['id'], {'screenshot_prefix': 'UpdateShots', 'screenshot_count': 3})
    split = propose(remove_screenshot='2')
    approve(split)
    run.verify('changing shared screenshots splits the prefix and preserves the other item', lambda: (
        live()['screenshot_prefix'] != 'UpdateShots'
        and [read(file('screenshots', name)) for name in live()['screenshots']] == [images[0], images[3]]
        and [read(file('screenshots', name)) for name in db.get_item(neighbor['id'])['screenshots']]
        == [images[0], images[2], images[3]] and not no_temp_files(content)))

    missing_shot = file('screenshots', live()['screenshots'][0])
    os.unlink(missing_shot)
    broken = propose(version='2.1')
    approve(broken, 400, 'Screenshot 1 of the live item is missing')
    with open(missing_shot, 'xb') as destination:
        destination.write(images[0])
    approve(broken)
    fields['version'] = '2.1'

    to_url = propose(remove_file='1', latest_url='https://example.com/latest')
    approve(to_url)
    run.verify('an update can switch from a main file to a latest release URL', lambda: (
        live()['file'] is None and live()['latest_url'] == 'https://example.com/latest'
        and not os.path.exists(file('files', 'Update.sisx'))))
    to_file = propose(file=upload('restored.sis', b'back to a file'), latest_url='')
    approve(to_file)
    run.verify('an update can switch from a latest release URL back to a main file', lambda: (
        live()['latest_url'] is None and read(file('files', live()['file'])) == b'back to a file'))

    orphan = propose(version='3.0', remove_addon='1')
    run.check(admin, 'POST', f'/admin/submissions/{orphan}/naming', 302, location='#naming',
              data={'csrf_token': csrf_token(admin), 'addon_file_name': 'Unused.zip'})
    run.check(admin, 'GET', f'/admin/submissions/{orphan}', 200, contains='This update has no extra file to name')
    run.verify('an update without an extra file keeps no extra file name', lambda: (
        db.get_submission(orphan)['addon_file_name'] is None))
    with db.pool.connection() as connection, connection.cursor() as cursor:
        cursor.execute('DELETE FROM content WHERE id = %s', (content_id,))
    approve(orphan, 400, 'The item no longer exists')
    run.verify('a deleted target leaves a pending update with its snapshot', lambda: (
        db.get_submission(orphan)['status'] == 'pending' and db.get_submission(orphan)['content_id'] is None
        and db.get_submission(orphan)['base'] is not None))
    run.check(admin, 'POST', f'/admin/submissions/{orphan}/reject', 302, location='/admin/submissions',
              data={'csrf_token': csrf_token(admin), 'reason': 'The item is gone.'})
    run.check(client, 'POST', f'/submissions/{orphan}/again', 302, location=f'/submissions/{orphan}',
              data={'csrf_token': csrf_token(client)})
    run.check(client, 'GET', f'/submissions/{orphan}', 200, contains='no longer exists, so it can')
    run.verify('an update whose item was deleted is not submitted again', lambda: latest_submission_id() == orphan)


def _run_submission_checks(run, ids, staging, content):
    with app.test_client() as client:
        for path in ('/content/upload', '/submissions', '/submissions/1', '/submissions/1/edit'):
            run.check(client, 'GET', path, 302, location='/login?next=')

    # Two users at once: plain clients, since two "with" clients would interleave request contexts.
    client, other = app.test_client(), app.test_client()
    if True:
        login(run, client, USER_EMAIL, USER_PASSWORD)
        login(run, other, OTHER_EMAIL, USER_PASSWORD)
        run.check(client, 'GET', '/content/upload', 200, contains=['Upload content', 'Notes for the reviewers',
                                                                  'Not used for Themes'])

        # A missing title: saved as a draft with everything else, shown again with the error.
        response = run.check(client, 'POST', '/content/upload', 400, data=submission_form(client, ids, title=''),
                             contains=['Title is required.', 'value="Smoke Uploader"', 'SmokeUpload.SIS',
                                       'saved as a draft'])
        draft_id = latest_submission_id()
        run.verify('a form with errors is kept as a draft with its files', lambda: (
            lambda s: (s['status'], s['publisher'], bool(s['files']['file']), len(s['files']['screenshots']))
            == ('draft', 'Smoke Uploader', True, 2) or repr(s))(db.get_submission(draft_id)))
        run.check(client, 'GET', f'/submissions/{draft_id}/edit', 200,
                  contains=['Still missing', 'Title is required.', 'Send for review'])
        edit_form = {'csrf_token': csrf_token(client), 'category_id': str(ids['category_id']),
                     'platforms': config['platforms']['client'][0], 'publisher': 'Smoke Uploader', 'version': '1.0',
                     'no_icon': ''}
        run.check(client, 'POST', f'/submissions/{draft_id}/edit', 400, data={**edit_form, 'send': '1'},
                  contains='can&#39;t be sent for review')
        run.verify('sending an incomplete draft keeps it a draft',
                   lambda: db.get_submission(draft_id)['status'] == 'draft' or db.get_submission(draft_id)['status'])
        run.check(client, 'POST', f'/submissions/{draft_id}/edit', 302, location=f'/submissions/{draft_id}',
                  data={**edit_form, 'title': 'Smoke Draft', 'send': '1'})
        run.verify('a completed draft goes to review',
                   lambda: db.get_submission(draft_id)['status'] == 'pending' or db.get_submission(draft_id)['status'])

        # A complete upload goes straight to review.
        response = run.check(client, 'POST', '/content/upload', 302, data=submission_form(client, ids),
                             location='/submissions/')
        submission_id = submission_id_from(response)
        submission = db.get_submission(submission_id) if submission_id else None
        run.verify('a complete upload is pending', lambda: bool(submission) and (
            submission['status'], submission['uid'], submission['submitter_note']) == (
            'pending', '0xe0000009', 'Tested on N95') or repr(submission))
        if not submission:
            return
        run.check(client, 'GET', f'/submissions/{submission_id}', 200,
                  contains=['Smoke Upload 2.0', 'Waiting for review', 'SmokeUpload.SIS', 'Withdraw'])
        run.check(client, 'GET', '/submissions', 200, contains=['Smoke Upload 2.0', 'Smoke Draft'])
        icon_id = submission['files']['icon']['id']
        file_id = submission['files']['file']['id']
        run.check(client, 'GET', f'/submissions/{submission_id}/files/{icon_id}', 200, contains='PNG',
                  headers={'Content-Type': 'image/png', 'X-Content-Type-Options': 'nosniff'})
        response = run.check(client, 'GET', f'/submissions/{submission_id}/files/{file_id}', 200,
                             contains='staged sis bytes', headers={'Content-Type': 'application/octet-stream'})
        run.verify('installers are served as attachments', lambda: response is not None and response.headers.get(
            'Content-Disposition', '').startswith('attachment') or repr(response and response.headers))
        token = submission['files']['file']['token']
        run.verify('staged files are outside the content directory',
                   lambda: os.path.isfile(os.path.join(staging, str(submission_id), token))
                   and not os.path.commonpath([staging, content]) == content or 'misplaced')
        run.check(client, 'GET', f'/static/content/{submission_id}/{token}', 404)
        run.check(client, 'GET', f'/static/content/../submissions/{submission_id}/{token}', 404)
        for path in (f'/submissions/{submission_id}', f'/submissions/{submission_id}/edit',
                     f'/submissions/{submission_id}/files/{icon_id}'):
            run.check(other, 'GET', path, 404)
        run.check(other, 'POST', f'/submissions/{submission_id}/withdraw', 404,
                  data={'csrf_token': csrf_token(other)})
        run.check(other, 'GET', '/submissions', 200, lacks='Smoke Upload 2.0')

        # Files are checked by content, not by name.
        run.check(client, 'POST', '/content/upload', 400, data=submission_form(
            client, ids, title='Smoke Fake Icon', icon=upload('fake.png', b'not a png')),
            contains='The icon must be a PNG image.')
        run.check(client, 'POST', '/content/upload', 400, data=submission_form(
            client, ids, title='Smoke Bad Type', file=upload('virus.exe', b'MZ')),
            contains='isn&#39;t an accepted file type')
        # Icons: required for apps unless ticked off; not accepted for themes.
        run.check(client, 'POST', '/content/upload', 400, data=submission_form(
            client, ids, title='Smoke No Icon', icon=None), contains='Upload an icon, or tick')
        run.check(client, 'POST', '/content/upload', 400, data=submission_form(
            client, ids, title='Smoke Theme', category_id=str(ids['theme_category_id'])),
            contains='Icons aren&#39;t used for Themes')

        # Moving a pending app to a theme category removes its icon.
        theme_form = {'csrf_token': csrf_token(client), 'title': 'Smoke Upload 2.0',
                      'category_id': str(ids['theme_category_id']), 'platforms': config['platforms']['client'][0],
                      'publisher': 'Smoke Uploader', 'version': '2.00(1)', 'uid': '0xe0000009',
                      'submitter_note': 'Tested on N95'}
        run.check(client, 'POST', f'/submissions/{submission_id}/edit', 302, data=theme_form,
                  location=f'/submissions/{submission_id}')
        run.verify('a theme category removes the staged icon', lambda: (
            lambda s: s['files']['icon'] is None and s['category']['id'] == ids['theme_category_id']
            and not os.path.exists(os.path.join(staging, str(submission_id), submission['files']['icon']['token']))
            or repr(s['files']['icon']))(db.get_submission(submission_id)))
        # Back to an app category: the icon is required again, and a pending submission keeps its category.
        run.check(client, 'POST', f'/submissions/{submission_id}/edit', 400,
                  data={**theme_form, 'category_id': str(ids['category_id'])}, contains='The change wasn&#39;t saved.')
        run.verify('a pending submission never loses what it needs',
                   lambda: db.get_submission(submission_id)['category']['id'] == ids['theme_category_id']
                   or 'category changed')
        run.check(client, 'POST', f'/submissions/{submission_id}/edit', 302, data={
            **theme_form, 'category_id': str(ids['category_id']), 'icon': upload('new.png', png(48, 48))})

        # max_upload_size is applied before the CSRF check parses the body.
        from wunderland import app as app_module
        with mock.patch.object(app_module, 'MAX_UPLOAD_SIZE', 4096):
            run.check(client, 'POST', '/content/upload', 413, contains='Upload too large', data=submission_form(
                client, ids, title='Smoke Too Large', file=upload('big.sis', b'x' * 8192)))
        run.verify('an upload over the size limit stores nothing', lambda: all(
            row['title'] != 'Smoke Too Large' for row in db.get_submissions()[0]) or 'stored')

        # The limit on open submissions counts drafts too.
        open_count = db.count_submissions(db.OPEN_STATUSES, user_id=ids['user_id'])
        with mock.patch.dict(config, {'max_pending_submissions': open_count}):
            run.check(client, 'GET', '/content/upload', 302, location='/submissions')
            run.check(client, 'POST', '/content/upload', 302, location='/submissions',
                      data=submission_form(client, ids, title='Smoke Over Limit'))
        run.verify('nothing is created over the limit', lambda: not db.get_submissions(user_id=ids['user_id'])[0][0][
            'title'] == 'Smoke Over Limit' or 'created')

        # Withdrawing: a draft is deleted with its files, a pending submission is kept as withdrawn.
        fake_icon_id = next(row['id'] for row in db.get_submissions(user_id=ids['user_id'])[0]
                            if row['title'] == 'Smoke Fake Icon')
        run.check(client, 'POST', f'/submissions/{fake_icon_id}/withdraw', 302, location='/submissions',
                  data={'csrf_token': csrf_token(client)})
        run.verify('a withdrawn draft is deleted with its files', lambda: db.get_submission(fake_icon_id) is None
                   and not os.path.exists(os.path.join(staging, str(fake_icon_id))) or 'still there')
        run.check(client, 'POST', f'/submissions/{draft_id}/withdraw', 302, data={'csrf_token': csrf_token(client)})
        run.check(client, 'GET', f'/submissions/{draft_id}', 200, contains='Withdrawn', lacks='Edit')
        run.check(client, 'GET', f'/submissions/{draft_id}/edit', 302, location=f'/submissions/{draft_id}')

    ids['submission_id'] = submission_id
    return client


def read(path):
    with open(path, 'rb') as source:
        return source.read()


def _run_admin_checks(run, ids, staging, content, user):
    from wunderland import uploads
    submission_id = ids['submission_id']
    with app.test_client() as client:
        run.check(client, 'GET', '/admin/', 302, location='/login?next=')
    run.check(user, 'GET', '/admin/', 404)
    run.check(user, 'GET', '/admin/submissions', 404)
    run.check(user, 'GET', f'/admin/submissions/{submission_id}', 404)
    run.check(user, 'POST', f'/admin/submissions/{submission_id}/approve', 404, data={'csrf_token': csrf_token(user)})

    admin = app.test_client()
    login(run, admin, ADMIN_EMAIL, ADMIN_PASSWORD)
    pending = db.count_submissions(['pending'])
    run.check(admin, 'GET', '/home', 200, contains=f'Admin ({pending})')
    run.check(admin, 'GET', '/admin/', 200, contains='Submissions waiting for review')
    run.check(admin, 'GET', '/admin/submissions', 200, contains='Smoke Upload 2.0', lacks='Smoke No Icon')
    run.check(admin, 'GET', '/admin/submissions?status=draft', 200, contains='Smoke No Icon')
    run.check(admin, 'GET', '/admin/submissions?status=bogus', 404)
    review = f'/admin/submissions/{submission_id}'
    run.check(admin, 'GET', review, 200, contains=['Smoke Upload 2.0', 'Tested on N95', 'SmokeUpload',
                                                   'content/files/SmokeUpload.sis', 'Approve'])
    # An admin can read the staged files through the submitter's file URL.
    submission = db.get_submission(submission_id)
    run.check(admin, 'GET', f"/submissions/{submission_id}/files/{submission['files']['file']['id']}", 200,
              contains='staged sis bytes')

    # Naming, replacing the icon and reordering the screenshots.
    run.check(admin, 'POST', f'{review}/naming', 400, data={
        'csrf_token': csrf_token(admin), 'prefix': 'bad.prefix', 'file_name': '', 'addon_file_name': ''},
        contains='Prefix: up to 64')
    run.check(admin, 'POST', f'{review}/naming', 302, data={
        'csrf_token': csrf_token(admin), 'prefix': 'SmokeRenamed', 'file_name': 'Smoke-Renamed.sisx',
        'addon_file_name': ''})
    run.check(admin, 'GET', review, 200, contains=['content/files/Smoke-Renamed.sisx',
                                                   'content/screenshots/SmokeRenamed2.jpg'])
    run.check(admin, 'POST', f'{review}/files', 302, data={
        'csrf_token': csrf_token(admin), 'icon': upload('admin.png', png(32, 32))})
    shots = submission['files']['screenshots']
    run.check(admin, 'POST', f"{review}/screenshots/{shots[1]['id']}/move", 302, data={
        'csrf_token': csrf_token(admin), 'direction': 'up'})
    run.check(admin, 'POST', f'{review}/metadata', 302, data={
        'csrf_token': csrf_token(admin), 'title': 'Smoke Upload 2.0', 'category_id': str(ids['category_id']),
        'platforms': config['platforms']['client'][0], 'publisher': 'Smoke Uploader', 'version': '2.00(1)',
        'description': 'Fixed by an admin', 'uid': '0xe0000009'})
    submission = db.get_submission(submission_id)
    run.verify('admin edits are saved', lambda: (
        submission['description'], submission['files']['icon']['uploaded_by'],
        [row['original_name'] for row in submission['files']['screenshots']]) == (
        'Fixed by an admin', ids['admin_id'], ['two.jpg', 'one.jpg']) or repr(submission))

    # Approve: files at their final names, staged copies gone; a second approval is refused.
    response = run.check(admin, 'POST', f'{review}/approve', 302, data={'csrf_token': csrf_token(admin)},
                         location='/item/')
    submission = db.get_submission(submission_id)
    content_id = submission['content_id']
    run.verify('approval publishes the files under their final names', lambda: (
        read(os.path.join(content, 'files', 'Smoke-Renamed.sisx')) == b'staged sis bytes'
        and read(os.path.join(content, 'icons', 'SmokeRenamed.png')) == png(32, 32)
        and read(os.path.join(content, 'screenshots', 'SmokeRenamed1.jpg')) == jpeg(b'two')
        and read(os.path.join(content, 'screenshots', 'SmokeRenamed2.jpg')) == jpeg(b'one')
        and not os.path.exists(os.path.join(staging, str(submission_id)))
        and submission['status'] == 'approved' and submission['reviewed_by'] == ids['admin_id']) or (
        sorted(os.listdir(os.path.join(content, 'files'))), submission['status']))
    run.check(admin, 'GET', f'/item/{content_id}', 200, contains=['Smoke Upload 2.0', 'Smoke-Renamed.sisx'])
    run.check(admin, 'POST', f'{review}/approve', 400, data={'csrf_token': csrf_token(admin)},
              contains='already approved')
    run.check(user, 'GET', f'/submissions/{submission_id}', 200, contains=['Published', f'/item/{content_id}'])

    def new_submission(title, **overrides):
        response = run.check(user, 'POST', '/content/upload', 302, location='/submissions/',
                             data=submission_form(user, ids, title=title, **overrides))
        return submission_id_from(response)

    # A taken prefix blocks approval and leaves nothing behind.
    conflict_id = new_submission('Smoke Conflict', file=upload('conflict.sis', b'conflict'))
    run.check(admin, 'POST', f'/admin/submissions/{conflict_id}/naming', 302, data={
        'csrf_token': csrf_token(admin), 'prefix': 'SmokeRenamed', 'file_name': '', 'addon_file_name': ''})
    before = {directory: sorted(os.listdir(os.path.join(content, directory)))
              for directory in ('files', 'icons', 'screenshots')}
    run.check(admin, 'POST', f'/admin/submissions/{conflict_id}/approve', 400, data={'csrf_token': csrf_token(admin)},
              contains=['already used by another item', 'Blocking approval'])
    run.verify('a refused approval writes no files', lambda: before == {
        directory: sorted(os.listdir(os.path.join(content, directory)))
        for directory in ('files', 'icons', 'screenshots')} and db.get_submission(conflict_id)['status'] == 'pending'
        or 'files changed')

    # Reject needs a reason, which the submitter sees; reopening makes it pending again.
    run.check(admin, 'POST', f'/admin/submissions/{conflict_id}/reject', 400, data={
        'csrf_token': csrf_token(admin), 'reason': ' '}, contains='A reason is required.')
    run.check(admin, 'POST', f'/admin/submissions/{conflict_id}/reject', 302, data={
        'csrf_token': csrf_token(admin), 'reason': 'Smoke reason: prefix clash'})
    run.check(user, 'GET', f'/submissions/{conflict_id}', 200, contains=['Rejected', 'Smoke reason: prefix clash',
                                                                         'Submit again'])
    run.check(user, 'GET', '/submissions', 200, contains='Smoke reason: prefix clash')
    response = run.check(user, 'POST', f'/submissions/{conflict_id}/again', 302, data={'csrf_token': csrf_token(user)},
                         location='/edit')
    copy_id = submission_id_from(response)
    run.verify('"Submit again" copies the metadata and staged files', lambda: (
        lambda s: s['status'] == 'draft' and s['title'] == 'Smoke Conflict' and s['files']['file'] is not None
        and s['files']['file']['token'] != db.get_submission(conflict_id)['files']['file']['token']
        or repr(s))(db.get_submission(copy_id)))
    run.check(admin, 'POST', f'/admin/submissions/{conflict_id}/reopen', 302, data={'csrf_token': csrf_token(admin)})
    run.verify('reopening makes it pending', lambda: db.get_submission(conflict_id)['status'] == 'pending'
               or db.get_submission(conflict_id)['status'])

    # Approve hidden: only admins see the item until it's shown.
    hidden_id = new_submission('Smoke Hidden Approval', file=upload('hiddenapp.sis', b'hidden'))
    response = run.check(admin, 'POST', f'/admin/submissions/{hidden_id}/approve', 302,
                         data={'csrf_token': csrf_token(admin), 'hide': '1'}, location='/item/')
    item_path = urlsplit(response.headers['Location']).path if response is not None else '/item/0'
    run.check(admin, 'GET', item_path, 200, contains=['Hidden: only admins', 'noindex'])
    run.check(admin, 'GET', item_path.replace('/item/', '/content/') + '/images', 200, contains='SmokeHidden')
    with app.test_client() as anonymous:
        run.check(anonymous, 'GET', item_path, 404)
        run.check(anonymous, 'GET', item_path.replace('/item/', '/content/') + '/images', 404)
        run.check(admin, 'POST', f'/admin/submissions/{hidden_id}/show', 302, data={'csrf_token': csrf_token(admin)})
        run.check(anonymous, 'GET', item_path, 200, contains='Smoke Hidden Approval', lacks='Hidden: only admins')

    # Every decision writes one admin_log row in its transaction; a refused approval writes none.
    hidden_content_id = db.get_submission(hidden_id)['content_id']
    run.verify('approve, reject, reopen and show are logged', lambda: (
        log_rows(submission_id) == [('approve', ids['admin_id'], content_id, {'visible': True})]
        and log_rows(conflict_id) == [
            ('reject', ids['admin_id'], None, {'reason': 'Smoke reason: prefix clash'}),
            ('reopen', ids['admin_id'], None, None)]
        and log_rows(hidden_id) == [
            ('approve', ids['admin_id'], hidden_content_id, {'visible': False}),
            ('show', ids['admin_id'], hidden_content_id, None)])
        or (log_rows(submission_id), log_rows(conflict_id), log_rows(hidden_id)))
    run.check(admin, 'GET', f'/admin/submissions/{conflict_id}', 200, contains=[
        'id="history"', 'Rejected</b> by', 'Reason: Smoke reason: prefix clash', 'Reopened</b> by'])
    run.check(admin, 'GET', f'/admin/submissions/{hidden_id}', 200, contains=['Shown in the store', 'hidden at first'])

    # "Publish now" is for admins only: a user's tick is ignored, an admin's approves in the same request.
    run.check(user, 'GET', '/content/upload', 200, lacks='Publish now')
    run.check(admin, 'GET', '/content/upload', 200, contains='Publish now')
    ignored_id = new_submission('Smoke Ignored Publish', file=upload('ignored.sis', b'ignored'), publish_now='1')
    run.verify('a user\'s "Publish now" only sends it for review', lambda: (
        db.get_submission(ignored_id)['status'] == 'pending' or db.get_submission(ignored_id)['status']))
    response = run.check(admin, 'POST', '/content/upload', 302, location='/item/', data=submission_form(
        admin, ids, title='Smoke Published Now', file=upload('nowapp.sis', b'published now'), publish_now='1'))
    item_path = urlsplit(response.headers['Location']).path if response is not None else '/item/0'
    published = db.get_submission(latest_submission_id())
    run.verify('"Publish now" creates an approved submission and its item', lambda: (
        published['status'] == 'approved' and published['user_id'] == ids['admin_id']
        and published['reviewed_by'] == ids['admin_id'] and item_path == f"/item/{published['content_id']}"
        and read(os.path.join(content, 'files', 'SmokePublishedNow.sis')) == b'published now') or (
        published['status'], item_path, sorted(os.listdir(os.path.join(content, 'files')))))
    run.check(admin, 'GET', item_path, 200, contains='Smoke Published Now')
    # When approval fails, the upload stays pending and the admin lands on its review page.
    with mock.patch.object(uploads, 'approval_problems', return_value={'prefix': 'Smoke naming problem.'}):
        run.check(admin, 'POST', '/content/upload', 302, location='/admin/submissions/', data=submission_form(
            admin, ids, title='Smoke Publish Refused', file=upload('refused.sis', b'refused'), publish_now='1'))
    refused = db.get_submission(latest_submission_id())
    run.verify('a refused "Publish now" leaves the submission pending', lambda: (
        refused['title'] == 'Smoke Publish Refused' and refused['status'] == 'pending') or refused['status'])

    # The preview renders the item page from the staged files, for admins only.
    preview = f"/admin/submissions/{refused['id']}/preview"
    run.check(user, 'GET', preview, 404)
    run.check(admin, 'GET', f"/admin/submissions/{refused['id']}", 200, contains=preview)
    run.check(admin, 'GET', preview, 200, contains=[
        'Smoke Publish Refused', 'Preview of a submission', 'noindex', 'Smoke Uploader',
        f"/submissions/{refused['id']}/files/{refused['files']['icon']['id']}",
        f"/submissions/{refused['id']}/files/{refused['files']['file']['id']}",
        f'{preview}/images', 'Screenshots (2)'], lacks=['/rate', 'og:url', 'reviewSection'])
    run.check(admin, 'GET', f'{preview}/images', 200, contains=[
        f"/submissions/{refused['id']}/files/{refused['files']['screenshots'][0]['id']}", f'href="{preview}"'])
    run.check(admin, 'GET', f'/admin/submissions/{submission_id}/preview', 302, location=f'/item/{content_id}')
    run.check(user, 'POST', '/content/upload', 400, data=submission_form(user, ids, title='Smoke No Category',
                                                                          category_id=''))
    no_category_id = latest_submission_id()
    run.check(admin, 'GET', f'/admin/submissions/{no_category_id}/preview', 302,
              location=f'/admin/submissions/{no_category_id}')

    # Review emails go to the submitter when notify_submitters is on: approved (a hidden item
    # once it's shown), rejected with the reason; none for an admin's own upload, none when off.
    from wunderland import mail
    with mock.patch.object(mail, 'send_email') as send:
        quiet_id = new_submission('Smoke Notify Off', file=upload('quiet.sis', b'quiet'))
        run.check(admin, 'POST', f'/admin/submissions/{quiet_id}/approve', 302, data={'csrf_token': csrf_token(admin)})
        with mock.patch.dict(config, {'notify_submitters': True}):
            approved_id = new_submission('Smoke Notify Approved', file=upload('notified.sis', b'notified'))
            response = run.check(admin, 'POST', f'/admin/submissions/{approved_id}/approve', 302,
                                 data={'csrf_token': csrf_token(admin)}, location='/item/')
            approved_path = urlsplit(response.headers['Location']).path if response is not None else '/item/0'
            rejected_id = new_submission('Smoke Notify Rejected', file=upload('notreject.sis', b'rejected'))
            run.check(admin, 'POST', f'/admin/submissions/{rejected_id}/reject', 302, data={
                'csrf_token': csrf_token(admin), 'reason': 'Smoke notify <reason>'})
            hidden_notify_id = new_submission('Smoke Notify Hidden', file=upload('nothidden.sis', b'hidden'))
            run.check(admin, 'POST', f'/admin/submissions/{hidden_notify_id}/approve', 302,
                      data={'csrf_token': csrf_token(admin), 'hide': '1'})
            sent_before_show = send.call_count
            for _ in range(2):  # showing twice sends once
                run.check(admin, 'POST', f'/admin/submissions/{hidden_notify_id}/show', 302,
                          data={'csrf_token': csrf_token(admin)})
            run.check(admin, 'POST', '/content/upload', 302, location='/item/', data=submission_form(
                admin, ids, title='Smoke Notify Own', file=upload('own.sis', b'own'), publish_now='1'))
            # A mail server failure is logged; the decision stands.
            send.side_effect = OSError("smoke: no mail server")
            failing_id = new_submission('Smoke Notify Failing', file=upload('failing.sis', b'failing'))
            with mock.patch.object(app.logger, 'exception') as log_exception:
                run.check(admin, 'POST', f'/admin/submissions/{failing_id}/approve', 302,
                          data={'csrf_token': csrf_token(admin)}, location='/item/')
    calls = [call.args for call in send.call_args_list]
    run.verify('review emails go to the submitter, once per decision', lambda: (
        len(calls) == 4 and sent_before_show == 2
        and calls[0][0] == 'Smoke Notify Approved is in Wunderland Store' and calls[0][3] == USER_EMAIL
        and approved_path in calls[0][1] and 'href="http' in calls[0][2]
        and 'Smoke notify <reason>' in calls[1][1] and 'Smoke notify &lt;reason&gt;' in calls[1][2]
        and f'/submissions/{rejected_id}' in calls[1][1]
        and calls[2][0] == 'Smoke Notify Hidden is in Wunderland Store'
        and db.get_submission(failing_id)['status'] == 'approved' and log_exception.called)
        or [call[0] for call in calls])

    # flask clean: stale drafts, the files of old rejections and staging directories without a row go;
    # recent submissions and directory names that submission_dir() wouldn't make stay.
    run.check(admin, 'POST', f'/admin/submissions/{ignored_id}/reject', 302, data={
        'csrf_token': csrf_token(admin), 'reason': 'Smoke sweep'})
    backdate_submissions([copy_id, ignored_id], 40)
    for name in ('999998', '999999', '0999999', 'notes'):
        os.mkdir(os.path.join(staging, name))
        with open(os.path.join(staging, name, 'leftover'), 'wb') as leftover:
            leftover.write(b'leftover')
    # Temp files a crash left in the content directory: only old ones in editing.py's format go.
    temp_names = {'old': '.Old.sis.0123456789abcdef.tmp', 'fresh': '.Fresh.sis.0123456789abcdef.tmp',
                  'other': '.notes.tmp'}
    now = time.time()
    for key, name in temp_names.items():
        with open(os.path.join(content, 'files', name), 'xb') as temp:
            temp.write(b'temp')
        timestamp = now + 2 * cli.TEMP_FILE_AGE if key == 'fresh' else now - 2 * cli.TEMP_FILE_AGE
        os.utime(os.path.join(content, 'files', name), (timestamp, timestamp))
    run.verify('temp cleanup keeps a fresh backup with old file bytes', lambda: (
        cli.sweep_content_temp_files() == 0 and os.path.exists(os.path.join(content, 'files', temp_names['old']))))
    with db.pool.connection() as connection, connection.cursor() as cursor:
        db.lock_staging_directory(cursor, 999998)
        with mock.patch.object(cli.time, 'time', return_value=now + 2 * cli.TEMP_FILE_AGE):
            result = app.test_cli_runner().invoke(args=['clean'])
        run.verify('clean preserves staging reserved by an uncommitted submission', lambda: (
            os.path.isdir(os.path.join(staging, '999998'))))
    left = set(os.listdir(os.path.join(content, 'files')))
    run.verify('flask clean deletes old temp files in the content directory', lambda: (
        temp_names['old'] not in left and {temp_names['fresh'], temp_names['other']} <= left) or sorted(left))
    for name in (temp_names['fresh'], temp_names['other']):
        os.remove(os.path.join(content, 'files', name))
    rejected = db.get_submission(ignored_id)
    run.verify('flask clean sweeps stale drafts, expired files and orphaned staging', lambda: (
        result.exit_code == 0 and db.get_submission(copy_id) is None
        and rejected['status'] == 'rejected' and rejected['files']['file'] is None
        and not rejected['files']['screenshots'] and db.get_submission(refused['id'])['files']['file'] is not None
        and {'0999999', 'notes', str(refused['id'])} <= set(os.listdir(staging))
        and not {'999999', str(copy_id), str(ignored_id)} & set(os.listdir(staging))) or (
        result.exit_code, result.output, sorted(os.listdir(staging))))
    return admin, content_id


def content_log_rows(content_id):
    """(action, changes) of an item's admin_log rows, oldest first."""
    with db.pool.connection() as connection, connection.cursor() as cursor:
        cursor.execute("SELECT action, changes FROM admin_log WHERE content_id = %s ORDER BY id", (content_id,))
        return [tuple(row.values()) for row in cursor.fetchall()]


def _run_editing_checks(run, ids, admin, user, content_id, content):
    """/admin/content: the list, the edit page, metadata and visibility."""
    edit = f'/admin/content/{content_id}'
    with app.test_client() as anonymous:
        run.check(anonymous, 'GET', '/admin/content', 302, location='/login?next=')
        run.check(anonymous, 'GET', edit, 302, location='/login?next=')
    run.check(user, 'GET', '/admin/content', 404)
    run.check(user, 'GET', edit, 404)
    for action in ('metadata', 'visibility', 'files'):
        run.check(user, 'POST', f'{edit}/{action}', 404, data={'csrf_token': csrf_token(user), 'visible': '0'})

    # The list: hidden items too, search, the visibility filter and the missing-files filter.
    # The seeded items name files that aren't in this temp content directory; the approved one's are.
    run.check(admin, 'GET', '/admin/', 200, contains='/admin/content?missing=1')
    run.check(admin, 'GET', '/admin/content', 200, contains=['Smoke Upload 2.0', HIDDEN_TITLE, '<b>hidden</b>'])
    run.check(admin, 'GET', '/admin/content?q=upload+2.0', 200, contains='Smoke Upload 2.0', lacks=HIDDEN_TITLE)
    run.check(admin, 'GET', '/admin/content?visibility=hidden', 200, contains=HIDDEN_TITLE, lacks='Smoke Upload 2.0')
    run.check(admin, 'GET', '/admin/content?missing=1', 200,
              contains=[TITLE, 'Missing: file, icon, screenshot 1'], lacks='Smoke Upload 2.0')
    run.check(admin, 'GET', f"/admin/content?type=themes&category={ids['category_id']}", 200, contains='Nothing here')

    run.check(admin, 'GET', edit, 200, contains=[
        'Edit: Smoke Upload 2.0', 'files/Smoke-Renamed.sisx · on disk', 'Approved</b> by smokeadmin',
        f"/admin/submissions/{ids['submission_id']}"])
    run.check(admin, 'GET', f"/admin/content/{ids['content_id']}", 200, contains=[
        'added before submissions existed', 'class="taken">missing', f'{PREFIX}1.jpg · <span class="taken">missing'])
    run.check(admin, 'GET', '/admin/content/999999', 404)
    run.check(admin, 'GET', f'/item/{content_id}', 200, contains=f'/admin/content/{content_id}"')
    with app.test_client() as anonymous:
        run.check(anonymous, 'GET', f'/item/{content_id}', 200, lacks='/admin/content/')

    platforms = sorted(set(config['platforms']['qtstore']) | set(config['platforms']['client']))
    before = db.get_item(content_id, include_hidden=True)
    old_platforms = sorted(platform['id'] for platform in before['platforms'])
    new_platforms = platforms if old_platforms != platforms else platforms[:1]
    form = {'csrf_token': csrf_token(admin), 'title': 'Smoke Edited', 'category_id': str(ids['category_id']),
            'platforms': new_platforms, 'publisher': 'Smoke Uploader', 'version': '2.10(0)',
            'description': 'Fixed by an admin', 'latest_url': '', 'uid': '0xe0000009', 'addon_text': ''}
    run.check(admin, 'POST', f'{edit}/metadata', 302, data=form, location=f'{edit}#metadata')
    with app.test_client() as anonymous:
        run.check(anonymous, 'GET', f'/item/{content_id}', 200, contains=['Smoke Edited', '2.10(0)'])
    run.verify('a metadata edit is logged with old and new values', lambda: (
        content_log_rows(content_id)[-1] == ('edit', {
            'title': ['Smoke Upload 2.0', 'Smoke Edited'], 'version': ['2.00(1)', '2.10(0)'],
            'platforms': [old_platforms, new_platforms]})
        or content_log_rows(content_id)[-1]))
    run.check(admin, 'GET', edit, 200, contains=['Edited</b> by smokeadmin', 'Title: Smoke Upload 2.0 → Smoke Edited'])

    # Saving the same values changes nothing: no log row, updated_at stays.
    updated_at = db.get_item(content_id)['updated_at']
    rows = len(content_log_rows(content_id))
    run.check(admin, 'POST', f'{edit}/metadata', 302, data=form)
    run.verify('an unchanged save writes nothing', lambda: (
        len(content_log_rows(content_id)) == rows and db.get_item(content_id)['updated_at'] == updated_at)
        or content_log_rows(content_id))

    # Errors: 400, values kept, nothing saved.
    run.check(admin, 'POST', f'{edit}/metadata', 400, data={**form, 'title': 'Smoke Not Saved', 'uid': '0x123'},
              contains=['UID must be 0x', 'value="Smoke Not Saved"', 'Nothing was saved'])
    run.check(admin, 'POST', f'{edit}/metadata', 400, data={**form, 'title': ' '}, contains='Title is required.')
    run.check(admin, 'POST', f'{edit}/metadata', 400, data={**form, 'platforms': []},
              contains='Pick at least one platform.')
    run.verify('a refused edit saves nothing', lambda: (
        db.get_item(content_id)['title'] == 'Smoke Edited' and len(content_log_rows(content_id)) == rows)
        or db.get_item(content_id)['title'])
    with db.pool.connection() as connection, connection.cursor() as cursor:
        link_only = execute(cursor, """
            INSERT INTO content (title, latest_url, category_id, publisher, version)
            VALUES ('Smoke Link Only', 'https://example.com/latest', %s, 'Smoke Publisher', '1.0') RETURNING id""",
                            (ids['category_id'],))['id']
    run.check(admin, 'POST', f'/admin/content/{link_only}/metadata', 400,
              data={**form, 'title': 'Smoke Link Only', 'latest_url': ''}, contains='needs a latest release URL')
    run.check(admin, 'POST', '/admin/content/999999/metadata', 404, data=form)

    # Hide and show: a hidden item is a 404 for everyone else, still there for admins.
    run.check(admin, 'POST', f'{edit}/visibility', 302, data={'csrf_token': csrf_token(admin), 'visible': '0'})
    with app.test_client() as anonymous:
        run.check(anonymous, 'GET', f'/item/{content_id}', 404)
        run.check(admin, 'GET', f'/item/{content_id}', 200, contains='Hidden: only admins')
        run.check(admin, 'POST', f'{edit}/visibility', 302, data={'csrf_token': csrf_token(admin), 'visible': '1'})
        run.check(anonymous, 'GET', f'/item/{content_id}', 200, contains='Smoke Edited')
    run.verify('hide and show are logged', lambda: [row[0] for row in content_log_rows(content_id)][-2:]
               == ['hide', 'show'] or content_log_rows(content_id))
    _run_file_checks(run, ids, admin, content_id, content, link_only)


def no_temp_files(content):
    return [name for directory in ('files', 'icons', 'screenshots')
            for name in os.listdir(os.path.join(content, directory)) if name.endswith('.tmp')]


def _run_file_checks(run, ids, admin, content_id, content, link_only):
    """The Files section: replace, rename, re-point, share, remove."""
    edit = f'/admin/content/{content_id}'

    def post(target, status, slot, contains=None, **fields):
        data = {'csrf_token': csrf_token(admin), 'slot': slot, **fields}
        return run.check(admin, 'POST', f'/admin/content/{target}/files', status, data=data, contains=contains)

    def path(directory, name):
        return os.path.join(content, directory, name)

    def item(target):
        return db.get_item(target, include_hidden=True)

    # Replace the main file under its own name: new bytes, nothing left behind, logged with the hash.
    post(content_id, 302, 'file', file_name='Smoke-Renamed.sisx', file_upload=upload('any.sisx', b'new sisx bytes'))
    run.verify('replacing a file keeps its name and leaves no temp file', lambda: (
        read(path('files', 'Smoke-Renamed.sisx')) == b'new sisx bytes' and not no_temp_files(content)
        and content_log_rows(content_id)[-1][1]['sha256'] == hashlib.sha256(b'new sisx bytes').hexdigest())
        or (no_temp_files(content), content_log_rows(content_id)[-1]))
    # Another extension: replaced and renamed to <stem>.<new extension>.
    post(content_id, 302, 'file', file_name='Smoke-Renamed.sisx', file_upload=upload('any.SIS', b'new sis bytes'))
    run.verify('an upload with another extension renames the file', lambda: (
        read(path('files', 'Smoke-Renamed.sis')) == b'new sis bytes'
        and not os.path.exists(path('files', 'Smoke-Renamed.sisx')) and item(content_id)['file'] == 'Smoke-Renamed.sis')
        or sorted(os.listdir(os.path.join(content, 'files'))))
    # Rename: the bytes move, the old name is gone, the download link follows.
    post(content_id, 302, 'file', file_name='Smoke-Final.sis')
    run.verify('renaming moves the file', lambda: (
        read(path('files', 'Smoke-Final.sis')) == b'new sis bytes'
        and not os.path.exists(path('files', 'Smoke-Renamed.sis'))
        and content_log_rows(content_id)[-1] == ('rename', {
            'slot': 'file', 'old_name': 'Smoke-Renamed.sis', 'new_name': 'Smoke-Final.sis'}))
        or (sorted(os.listdir(os.path.join(content, 'files'))), content_log_rows(content_id)[-1]))
    run.check(admin, 'GET', f'/item/{content_id}', 200, contains='/static/content/files/Smoke-Final.sis')
    run.check(admin, 'GET', '/static/content/files/Smoke-Final.sis', 200, contains='new sis bytes')
    post(content_id, 400, 'file', file_name='bad name.sis', contains='up to 128 letters')
    post(content_id, 400, 'file', file_name='Smoke-Final.exe', contains='must end in one of')
    post(content_id, 302, 'file', file_name='Smoke-Final.sis')
    run.check(admin, 'GET', edit, 200, contains=['files/Smoke-Final.sis · on disk', 'Rename', 'File renamed'])

    # Icons are checked like uploads; a refused one leaves the old icon alone.
    icon_before = read(path('icons', 'SmokeRenamed.png'))
    post(content_id, 400, 'icon', icon_name='SmokeRenamed.png', icon_upload=upload('icon.png', b'not a png'),
         contains='must be a PNG')
    run.verify('a refused icon leaves the old one', lambda: read(path('icons', 'SmokeRenamed.png')) == icon_before
               or 'icon changed')

    # Re-point a broken file name at a file that's there (an orphan): only the row changes.
    fixture = ids['content_id']
    with open(path('files', 'Orphan.sis'), 'xb') as orphan:
        orphan.write(b'orphan bytes')
    post(fixture, 400, 'file', file_name='Nowhere.sis', contains='is missing: pick a file that exists')
    post(fixture, 302, 'file', file_name='Orphan.sis')
    run.verify('re-pointing fixes a broken download and moves nothing', lambda: (
        item(fixture)['file'] == 'Orphan.sis' and read(path('files', 'Orphan.sis')) == b'orphan bytes'
        and content_log_rows(fixture)[-1][0] == 'repoint') or item(fixture)['file'])
    with app.test_client() as anonymous:
        run.check(anonymous, 'GET', '/static/content/files/Orphan.sis', 200, contains='orphan bytes')

    # A shared icon: the two seeded items use smoke-test.png. Renaming it renames it for both;
    # pointing a third item at it needs "Share it".
    with open(path('icons', f'{PREFIX}.png'), 'xb') as icon:
        icon.write(png())
    run.check(admin, 'GET', f'/admin/content/{fixture}', 200, contains=['Also used by:', HIDDEN_TITLE])
    post(fixture, 302, 'icon', icon_name='SmokeShared.png')
    run.verify('renaming a shared icon renames it for every item', lambda: (
        item(fixture)['icon'] == item(ids['hidden_id'])['icon'] == 'SmokeShared.png'
        and read(path('icons', 'SmokeShared.png')) == png() and not os.path.exists(path('icons', f'{PREFIX}.png'))
        and content_log_rows(ids['hidden_id'])[-1][0] == 'rename')
        or (item(fixture)['icon'], item(ids['hidden_id'])['icon']))
    post(content_id, 400, 'icon', icon_name='SmokeShared.png', contains=['is used by', 'Share it with'])
    post(content_id, 302, 'icon', icon_name='SmokeShared.png', icon_share='1')
    run.verify('a ticked "Share it" points the item at the shared icon', lambda: (
        item(content_id)['icon'] == 'SmokeShared.png' and os.path.exists(path('icons', 'SmokeRenamed.png')))
        or item(content_id)['icon'])
    # Removing a shared icon keeps the file for the others.
    post(content_id, 302, 'icon', action='remove')
    run.verify('removing a shared icon keeps the file', lambda: (
        item(content_id)['icon'] == 'Store.png' and os.path.exists(path('icons', 'SmokeShared.png')))
        or item(content_id)['icon'])

    # The default icon is never renamed or replaced; an item on it gets a new icon under a default name.
    post(link_only, 400, 'icon', icon_name='Store.png', contains='default icon')
    post(link_only, 400, 'icon', icon_name='Store.png', icon_upload=upload('icon.png', png()), contains='default icon')
    post(link_only, 302, 'icon', icon_name='', icon_upload=upload('icon.png', png(40, 40)))
    run.verify('an icon added to an item on the default gets a name from the title', lambda: (
        item(link_only)['icon'] == 'SmokeLinkOnly.png' and read(path('icons', 'SmokeLinkOnly.png')) == png(40, 40))
        or item(link_only)['icon'])
    post(link_only, 302, 'icon', action='remove')
    run.verify('removing an unshared icon deletes it', lambda: (
        item(link_only)['icon'] == 'Store.png' and not os.path.exists(path('icons', 'SmokeLinkOnly.png'))
        and content_log_rows(link_only)[-1] == ('remove', {
            'slot': 'icon', 'old_name': 'SmokeLinkOnly.png', 'new_name': None}))
        or (item(link_only)['icon'], content_log_rows(link_only)[-1]))

    # An extra file: added under a default name, then removed. The main file needs a latest URL to go.
    post(content_id, 302, 'addon', addon_name='', addon_upload=upload('extra.zip', b'extra bytes'))
    added = item(content_id)['addon_file']
    run.verify('an extra file is added under a default name', lambda: (
        added == 'SmokeRenamed_addon.zip' and read(path('files', added)) == b'extra bytes') or added)
    post(content_id, 302, 'addon', action='remove')
    run.verify('removing the extra file clears it and deletes the file', lambda: (
        item(content_id)['addon_file'] is None and not os.path.exists(path('files', added)))
        or item(content_id)['addon_file'])
    post(content_id, 400, 'file', action='remove', contains='latest release URL')
    run.check(admin, 'POST', f'{edit}/files', 400, data={'csrf_token': csrf_token(admin), 'slot': 'bogus'})

    # A failure after the disk work but before the commit puts the files back as they were.
    with mock.patch.object(db, 'log', side_effect=RuntimeError('smoke failure')), \
            mock.patch.dict(app.config, {'PROPAGATE_EXCEPTIONS': False}), mock.patch.object(app.logger, 'error'):
        post(content_id, 500, 'file', file_name='Smoke-Failed.sis')
        post(content_id, 500, 'file', file_name='Smoke-Final.sis', file_upload=upload('any.sis', b'failed bytes'))
    run.verify('a failed rename or replace is undone on disk', lambda: (
        read(path('files', 'Smoke-Final.sis')) == b'new sis bytes'
        and not os.path.exists(path('files', 'Smoke-Failed.sis')) and item(content_id)['file'] == 'Smoke-Final.sis'
        and not no_temp_files(content)) or (
        sorted(os.listdir(os.path.join(content, 'files'))), item(content_id)['file']))
    _run_screenshot_checks(run, ids, admin, content_id, content, link_only)


def _run_screenshot_checks(run, ids, admin, content_id, content, link_only):
    """The Screenshots section: add, move, remove, replace, include, rename and re-point the prefix."""
    def post(target, status, path='', contains=None, **fields):
        data = {'csrf_token': csrf_token(admin), **fields}
        return run.check(admin, 'POST', f'/admin/content/{target}/screenshots{path}', status, data=data,
                         contains=contains)

    def shots(prefix, count):
        return [read(os.path.join(content, 'screenshots', f'{prefix}{n}.jpg')) for n in range(1, count + 1)]

    def item(target):
        return db.get_item(target, include_hidden=True)

    prefix = item(content_id)['screenshot_prefix']
    run.verify('the published item starts with two screenshots', lambda: (
        prefix == 'SmokeRenamed' and shots(prefix, 2) == [jpeg(b'two'), jpeg(b'one')]) or prefix)
    post(content_id, 302, action='add', screenshots=[upload('a.jpg', jpeg(b'three')), upload('b.jpg', jpeg(b'four'))])
    post(content_id, 400, action='add', screenshots=[upload('a.jpg', png())], contains='must be JPEG')
    post(content_id, 302, '/1/move', direction='down')
    run.verify('adding and moving screenshots: the bytes follow', lambda: (
        item(content_id)['screenshot_count'] == 4
        and shots(prefix, 4) == [jpeg(b'one'), jpeg(b'two'), jpeg(b'three'), jpeg(b'four')])
        or (item(content_id)['screenshot_count'], shots(prefix, 4)))
    post(content_id, 400, '/1/move', direction='up', contains='can&#39;t move further')
    post(content_id, 302, '/2/remove')
    run.verify('removing the middle screenshot renumbers the rest', lambda: (
        item(content_id)['screenshot_count'] == 3 and shots(prefix, 3) == [jpeg(b'one'), jpeg(b'three'), jpeg(b'four')]
        and not os.path.exists(os.path.join(content, 'screenshots', f'{prefix}4.jpg')) and not no_temp_files(content))
        or (item(content_id)['screenshot_count'], no_temp_files(content)))
    post(content_id, 302, '/1/replace', screenshot=upload('new.jpg', jpeg(b'new one')))
    post(content_id, 400, '/9/remove', contains='no screenshot 9')

    # A screenshot missing on disk can be removed; a file past the count can be included.
    os.remove(os.path.join(content, 'screenshots', f'{prefix}3.jpg'))
    run.check(admin, 'GET', f'/admin/content/{content_id}', 200,
              contains=f'{prefix}3.jpg · <span class="taken">missing')
    post(content_id, 302, '/3/remove')
    with open(os.path.join(content, 'screenshots', f'{prefix}3.jpg'), 'xb') as extra:
        extra.write(jpeg(b'extra'))
    run.check(admin, 'GET', f'/admin/content/{content_id}', 200, contains=f'{prefix}3.jpg · on disk, not shown')
    post(content_id, 400, action='add', screenshots=[upload('a.jpg', jpeg(b'five'))], contains='include it first')
    post(content_id, 302, action='include')
    run.verify('a missing screenshot is removed and an extra one included', lambda: (
        item(content_id)['screenshot_count'] == 3
        and shots(prefix, 3) == [jpeg(b'new one'), jpeg(b'three'), jpeg(b'extra')])
        or item(content_id)['screenshot_count'])

    # Renaming the prefix moves every file; another item can then share it.
    post(content_id, 400, action='prefix', screenshot_prefix='bad.prefix', contains='Prefix: up to 64')
    post(content_id, 302, action='prefix', screenshot_prefix='SmokeShots')
    run.verify('renaming the prefix moves the files', lambda: (
        item(content_id)['screenshot_prefix'] == 'SmokeShots'
        and shots('SmokeShots', 3) == [jpeg(b'new one'), jpeg(b'three'), jpeg(b'extra')]
        and not os.path.exists(os.path.join(content, 'screenshots', f'{prefix}1.jpg'))) or item(content_id))
    run.check(admin, 'GET', f'/content/{content_id}/images', 200,
              contains='/static/content/screenshots/SmokeShots3.jpg')
    post(link_only, 400, action='prefix', screenshot_prefix='SmokeShots', contains=['is used by', 'Share it with'])
    post(link_only, 302, action='prefix', screenshot_prefix='SmokeShots', screenshots_share='1')
    post(link_only, 302, '/3/remove')
    run.verify('a shared prefix: re-pointing takes the files, a change applies to both items', lambda: (
        item(link_only)['screenshot_prefix'] == 'SmokeShots'
        and item(link_only)['screenshot_count'] == item(content_id)['screenshot_count'] == 2
        and [row[0] for row in content_log_rows(link_only)][-2:] == ['repoint', 'screenshots']
        and content_log_rows(content_id)[-1][0] == 'screenshots' and not no_temp_files(content))
        or (item(link_only)['screenshot_count'], item(content_id)['screenshot_count'], content_log_rows(link_only)))
    run.verify('no temp files are left in the content directory', lambda: not no_temp_files(content)
               or no_temp_files(content))
    _run_takedown_checks(run, admin, content_id, content, link_only)


def _run_takedown_checks(run, admin, content_id, content, link_only):
    """Take an item down and restore it: its own files leave the content directory, shared ones stay."""
    from wunderland import mail
    edit = f'/admin/content/{content_id}'
    item = db.get_item(content_id, include_hidden=True)
    main = item['file']
    shots = [f"screenshots/{name}" for name in item['screenshots']]
    in_content = os.path.join(content, 'files', main)
    quarantined = os.path.join(editing.TAKEDOWN_DIR, str(content_id), 'files', main)

    def post(status, contains=None, target=content_id, **fields):
        return run.check(admin, 'POST', f'/admin/content/{target}/takedown', status, contains=contains,
                         data={'csrf_token': csrf_token(admin), **fields})

    run.check(admin, 'GET', edit, 200, contains=[
        '4. Takedown', f'files/{main}', 'Smoke Link Only', 'E-mail the reason to the uploader (1)'])
    post(400, contains='Give the reason', takedown_reason='  ')
    with mock.patch.object(mail, 'send_email') as send:
        post(302, takedown_reason='Claimed by Smoke Rights Ltd', notify='1')
    run.verify('a takedown moves its own files out, keeps shared ones, hides it and mails the uploader', lambda: (
        not os.path.exists(in_content) and read(quarantined) and db.get_item(content_id) is None
        and db.get_item(content_id, include_hidden=True)['takedown_reason'] == 'Claimed by Smoke Rights Ltd'
        and all(os.path.exists(os.path.join(content, shot)) for shot in shots)
        and send.call_count == 1 and send.call_args.args[3] == USER_EMAIL
        and 'Claimed by Smoke Rights Ltd' in send.call_args.args[1]
        and content_log_rows(content_id)[-1][0] == 'takedown')
        or (os.path.exists(in_content), send.call_args_list, content_log_rows(content_id)[-1]))
    with app.test_client() as anonymous:
        run.check(anonymous, 'GET', f'/item/{content_id}', 404)
        run.check(anonymous, 'GET', f'/static/content/files/{main}', 404)
    run.check(admin, 'GET', f'/item/{content_id}', 200, contains='Taken down: only admins')
    run.check(admin, 'GET', edit, 200, contains=['Taken down on', 'Claimed by Smoke Rights Ltd', f'files/{main}',
                                                 'value="Restore"', 'Moved out: files/'], lacks='Show in the store')
    run.check(admin, 'GET', '/admin/content', 200, contains='<b>taken down</b>')
    post(400, contains='already taken down', takedown_reason='Again')

    # Nothing shows it or changes its files until it's restored.
    run.check(admin, 'POST', f'{edit}/visibility', 302, data={'csrf_token': csrf_token(admin), 'visible': '1'})
    run.check(admin, 'POST', f'{edit}/files', 400, contains='restore it before changing its files',
              data={'csrf_token': csrf_token(admin), 'slot': 'file', 'file_name': 'Smoke-Other.sisx'})
    run.verify('a taken-down item stays hidden and keeps its files', lambda: (
        db.get_item(content_id) is None and db.get_item(content_id, include_hidden=True)['file'] == main)
        or db.get_item(content_id, include_hidden=True))

    # A file in the way stops the restore, with nothing changed; then it goes through.
    with open(in_content, 'xb') as blocker:
        blocker.write(b'in the way')
    post(400, contains='already in the content directory', action='restore')
    os.remove(in_content)
    run.verify('a refused restore leaves it taken down', lambda: (
        db.get_item(content_id, include_hidden=True)['taken_down_at'] is not None and os.path.exists(quarantined))
        or 'restored')
    post(302, action='restore')
    run.verify('a restore brings the files back and leaves the item hidden', lambda: (
        read(in_content) and not os.path.exists(os.path.join(editing.TAKEDOWN_DIR, str(content_id)))
        and db.get_item(content_id) is None
        and db.get_item(content_id, include_hidden=True)['taken_down_at'] is None
        and content_log_rows(content_id)[-1][0] == 'restore' and not no_temp_files(content))
        or (os.path.exists(in_content), content_log_rows(content_id)[-1]))
    run.check(admin, 'POST', f'{edit}/visibility', 302, data={'csrf_token': csrf_token(admin), 'visible': '1'})
    with app.test_client() as anonymous:
        run.check(anonymous, 'GET', f'/static/content/files/{main}', 200)


def log_rows(submission_id):
    """(action, user_id, content_id, changes) of a submission's admin_log rows, oldest first."""
    with db.pool.connection() as connection, connection.cursor() as cursor:
        cursor.execute("SELECT action, user_id, content_id, changes FROM admin_log WHERE submission_id = %s "
                       "ORDER BY id", (submission_id,))
        return [tuple(row.values()) for row in cursor.fetchall()]


def backdate_submissions(submission_ids, days):
    """Move updated_at back, past the trigger that would otherwise reset it."""
    with db.pool.connection() as connection, connection.cursor() as cursor:
        cursor.execute("ALTER TABLE submissions DISABLE TRIGGER update_submissions_updated_at")
        cursor.execute("UPDATE submissions SET updated_at = NOW() - make_interval(days => %s) WHERE id = ANY(%s)",
                       (days, list(submission_ids)))
        cursor.execute("ALTER TABLE submissions ENABLE TRIGGER update_submissions_updated_at")


def hash_matches_postgres():
    """db.hash_token gives the bytes of Postgres sha256(), which migration 003 used on the old tokens."""
    token = "Zażółć-gęślą_jaźń~42"
    with db.pool.connection() as connection, connection.cursor() as cursor:
        expected = bytes(execute(cursor, "SELECT sha256(convert_to(%s, 'UTF8')) AS h", (token,))['h'])
    return db.hash_token(token) == expected or f"{db.hash_token(token).hex()} != {expected.hex()}"


def stored_session_hashed(client):
    with client.session_transaction() as session:
        token = session.get('token')
    with db.pool.connection() as connection, connection.cursor() as cursor:
        columns = {row['column_name'] for row in cursor.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'sessions'").fetchall()}
        row = execute(cursor, "SELECT 1 AS found FROM sessions WHERE token_hash = %s", (db.hash_token(token),))
    if 'token' in columns:
        return "sessions still has a plain token column"
    return bool(row) or "no session row with the hash of the cookie's token"


def session_row_exists(token):
    with db.pool.connection() as connection, connection.cursor() as cursor:
        return execute(cursor, "SELECT EXISTS (SELECT 1 FROM sessions WHERE token_hash = %s) AS e",
                       (db.hash_token(token),))['e']


def api_token_row(token_id):
    with db.pool.connection() as connection, connection.cursor() as cursor:
        return execute(cursor, "SELECT *, expires_at - now() AS left FROM api_tokens WHERE id = %s", (token_id,))


def run_api_token_db_checks(run, ids):
    """API tokens in the database: stored hashed, sliding expiry, revoking, and password changes."""
    with db.pool.connection() as connection, connection.cursor() as cursor:
        user_id = execute(cursor, """
            INSERT INTO users (email, password, confirmed, username) VALUES (%s, %s, true, 'smoketoken1')
            RETURNING id""", (TOKEN_EMAIL, db.generate_password(USER_PASSWORD)))['id']

    token, row = db.create_api_token(user_id, "Nokia N8")
    stored = api_token_row(row['id'])
    run.verify("an API token is stored as its hash, with a 90-day expiry", lambda: (
        isinstance(token, str) and len(token) >= 40 and row['device_name'] == "Nokia N8"
        and bytes(stored['token_hash']) == db.hash_token(token) and token.encode() not in bytes(stored['token_hash'])
        and timedelta(days=89, hours=23) < stored['left'] <= timedelta(days=90)) or (row, stored))

    user = db.get_api_token_user(token)
    run.verify("get_api_token_user finds the user and the token", lambda: bool(
        user and user['id'] == user_id and user['username'] == 'smoketoken1' and user['email'] == TOKEN_EMAIL
        and user['role'] == 'user' and user['created_at'] and user['token_id'] == row['id']
        and 'password' not in user and user['last_used_at'] and user['expires_at']) or user)
    run.verify("get_api_token_user refuses an unknown token", lambda: db.get_api_token_user("garbage") is None)

    with db.pool.connection() as connection, connection.cursor() as cursor:
        execute(cursor, "UPDATE api_tokens SET last_used_at = now() - interval '2 hours', "
                        "expires_at = now() + interval '1 day' WHERE id = %s", (row['id'],))
    db.touch_api_token(row['id'])
    touched = api_token_row(row['id'])
    run.verify("touch_api_token pushes the expiry to 90 days from now", lambda: (
        timedelta(days=89, hours=23) < touched['left'] and touched['last_used_at'] > stored['last_used_at']
        - timedelta(seconds=1)) or touched)

    expired_token, expired = db.create_api_token(user_id, None)
    with db.pool.connection() as connection, connection.cursor() as cursor:
        execute(cursor, "UPDATE api_tokens SET expires_at = now() - interval '1 second' WHERE id = %s",
                (expired['id'],))
    run.verify("an expired API token finds nobody and isn't listed", lambda: (
        db.get_api_token_user(expired_token) is None
        and [t['id'] for t in db.get_api_tokens(user_id)] == [row['id']]) or db.get_api_tokens(user_id))

    live_session, expired_session = db.create_session(user_id), db.create_session(user_id)
    with db.pool.connection() as connection, connection.cursor() as cursor:
        execute(cursor, "UPDATE sessions SET expires_at = now() - interval '1 second' WHERE token_hash = %s",
                (db.hash_token(expired_session),))

    def session_rows():
        with db.pool.connection() as connection, connection.cursor() as cursor:
            cursor.execute("SELECT token_hash FROM sessions WHERE user_id = %s", (user_id,))
            return {bytes(r['token_hash']) for r in cursor.fetchall()}
    session = db.get_session(live_session)
    run.verify("a new web session lasts 30 days, and an expired one finds nobody", lambda: bool(
        session and session['id'] == user_id
        and timedelta(days=29, hours=23) < session['expires_at'] - datetime.now(timezone.utc) <= timedelta(days=30)
        and db.get_session(expired_session) is None) or session)

    result = app.test_cli_runner().invoke(args=['clean'])
    run.verify("flask clean deletes expired API tokens only", lambda: bool(
        result.exit_code == 0 and api_token_row(expired['id']) is None and api_token_row(row['id'])) or (
        result.exit_code, result.output))
    run.verify("flask clean deletes expired web sessions only", lambda: (
        session_rows() == {db.hash_token(live_session)}) or session_rows())
    db.delete_session(live_session)
    run.verify("delete_session logs a web session out", lambda: db.get_session(live_session) is None or "kept")

    run.verify("revoke_api_token refuses another user's token", lambda: (
        db.revoke_api_token(row['id'], ids['admin_id']) is False and db.get_api_token_user(token) is not None
    ) or "revoked")
    run.verify("revoke_api_token revokes the user's own token", lambda: (
        db.revoke_api_token(row['id'], user_id) is True and db.get_api_token_user(token) is None) or "kept")

    # revoke_user_sessions keeps only the API token or the web session making the request.
    kept_token, kept = db.create_api_token(user_id, "Kept")
    other_token, _ = db.create_api_token(user_id, "Other")
    web_session = db.create_session(user_id)
    revoked = db.revoke_user_sessions(user_id, keep_api_token_id=kept['id'])
    run.verify("revoke_user_sessions revokes all but the kept API token", lambda: (
        revoked == 2 and db.get_api_token_user(kept_token) is not None and db.get_api_token_user(other_token) is None
        and db.get_session(web_session) is None) or revoked)

    # Changing the password on the web logs out the other web sessions and every API token, not this session.
    # Plain clients: two "with" clients would interleave request contexts.
    this, other = app.test_client(), app.test_client()
    login(run, this, TOKEN_EMAIL, USER_PASSWORD)
    login(run, other, TOKEN_EMAIL, USER_PASSWORD)
    run.check(this, 'GET', '/profile', 200, contains='name="new_password_confirm"')
    run.check(this, 'POST', '/change_password', 200, contains="Passwords don&#39;t match!", data={
        'current_password': USER_PASSWORD, 'new_password': USER_PASSWORD + '2',
        'new_password_confirm': USER_PASSWORD + '3', 'csrf_token': csrf_token(this)})
    run.verify("a mismatched confirmation keeps the old password", lambda: (
        db.check_credentials(TOKEN_EMAIL, USER_PASSWORD) is not None) or "changed")
    run.check(this, 'POST', '/change_password', 200, contains='Password changed', data={
        'current_password': USER_PASSWORD, 'new_password': USER_PASSWORD + '2',
        'new_password_confirm': USER_PASSWORD + '2', 'csrf_token': csrf_token(this)})
    run.check(this, 'GET', '/profile', 200, contains='smoketoken1')
    run.check(other, 'GET', '/profile', 302, location='/login')
    run.verify("a web password change revokes every API token", lambda: (
        db.get_api_token_user(kept_token) is None and not db.get_api_tokens(user_id)) or db.get_api_tokens(user_id))


def rating_row(content_id, user_id):
    with db.pool.connection() as connection, connection.cursor() as cursor:
        return execute(cursor, "SELECT rating, created_at, updated_at FROM ratings "
                               "WHERE content_id = %s AND user_id = %s", (content_id, user_id))


def run_rating_timestamp_checks(run, ids):
    """Ratings keep when they were made and last changed; changing one moves only updated_at."""
    content_id, user_id = ids['content_id'], ids['user_id']
    db.rate(3, content_id, user_id)
    first = rating_row(content_id, user_id)
    with db.pool.connection() as connection, connection.cursor() as cursor:
        execute(cursor, "UPDATE ratings SET created_at = created_at - interval '1 day', "
                        "updated_at = updated_at - interval '1 day' WHERE content_id = %s AND user_id = %s",
                (content_id, user_id))
    db.rate(5, content_id, user_id)
    second = rating_row(content_id, user_id)
    run.verify("a new rating gets created_at and updated_at", lambda: bool(
        first and first['created_at'] and first['created_at'] == first['updated_at']) or first)
    run.verify("changing a rating moves updated_at, not created_at", lambda: bool(
        second['rating'] == 5 and second['created_at'] == first['created_at'] - timedelta(days=1)
        and second['updated_at'] > first['updated_at']) or (first, second))
    with db.pool.connection() as connection, connection.cursor() as cursor:
        execute(cursor, "DELETE FROM ratings WHERE content_id = %s AND user_id = %s", (content_id, user_id))


def review_row(content_id, user_id):
    with db.pool.connection() as connection, connection.cursor() as cursor:
        return execute(cursor, "SELECT id, rating, review_text, review_updated_at, review_hidden, created_at, "
                               "updated_at FROM ratings WHERE content_id = %s AND user_id = %s",
                       (content_id, user_id))


def new_rater(username):
    with db.pool.connection() as connection, connection.cursor() as cursor:
        return execute(cursor, """
            INSERT INTO users (email, password, confirmed, username)
            VALUES (%s, 'x', true, %s) RETURNING id""", (f'smoke-{username}@example.com', username))['id']


def run_review_storage_checks(run, ids):
    """Written reviews: normalization, the upsert's text rules and the public collection."""
    import importlib
    content_id, user_id = ids['content_id'], ids['user_id']

    def normalize(value):
        try:
            return importlib.import_module('wunderland.reviews').normalize_text(value)
        except ValueError:
            return 'invalid'
        except (ImportError, AttributeError):
            return 'missing'

    run.verify('normalize_text turns CRLF and CR into LF and trims', lambda: (
        normalize('  One\r\nTwo\rThree  ') == 'One\nTwo\nThree') or normalize('  One\r\nTwo\rThree  '))
    run.verify('normalize_text clears blank and whitespace-only text', lambda: (
        normalize(' \r\n\t ') is None and normalize(None) is None) or normalize(' \r\n\t '))
    run.verify('normalize_text takes 2,000 code points', lambda: (
        normalize('🎉' * 2000) == '🎉' * 2000) or 'refused 2,000 code points')
    run.verify('normalize_text refuses 2,001 code points', lambda: (
        normalize('x' * 2001) == 'invalid') or 'accepted 2,001 code points')
    run.verify('normalize_text refuses a NUL', lambda: (
        normalize('a\x00b') == 'invalid') or 'accepted a NUL')
    run.verify('normalize_text refuses an unpaired surrogate', lambda: (
        normalize('a\ud800b') == 'invalid') or 'accepted an unpaired surrogate')

    db.unrate(content_id, user_id)
    state = {}

    def star_only():
        db.rate(3, content_id, user_id)
        state['star'] = db.get_rating_entry(content_id, user_id)
        state['row'] = review_row(content_id, user_id)
        return (state['star'] == {'rating': 3, 'review_text': None, 'review_updated_at': None,
                                  'review_hidden': False}
                and state['row']['review_text'] is None and state['row']['review_updated_at'] is None
                and state['row']['review_hidden'] is False) or (state['star'], state['row'])
    run.verify('a star-only rating starts without review fields', star_only)

    def public_hides_star_only():
        rows, total = db.get_public_reviews(content_id, 0, 10)
        return (rows == [] and total == 0) or (rows, total)
    run.verify('the public collection leaves star-only ratings out', public_hides_star_only)

    def create_text():
        db.rate(4, content_id, user_id, review_text='  First\r\nline  ')
        state['entry'] = db.get_rating_entry(content_id, user_id)
        state['row_after_create'] = review_row(content_id, user_id)
        return (state['entry']['rating'] == 4 and state['entry']['review_text'] == 'First\nline'
                and state['entry']['review_updated_at'] is not None and not state['entry']['review_hidden']
                and state['row_after_create']['created_at'] == state['row']['created_at']) or (
                state['entry'], state['row'])
    run.verify('posting text stores the normalized review and keeps created_at', create_text)

    def public_lists_text():
        rows, total = db.get_public_reviews(content_id, 0, 10)
        return (total == 1 and len(rows) == 1 and rows[0]['id'] == state['row_after_create']['id']
                and rows[0]['username'] == 'smokeuser1' and rows[0]['rating'] == 4
                and rows[0]['text'] == 'First\nline'
                and rows[0]['updated_at'] == state['entry']['review_updated_at']) or (rows, total)
    run.verify('the public collection lists the written review', public_lists_text)

    def my_ratings_fields():
        rows, total = db.get_user_ratings(user_id, 0, 10)
        return (total == 1 and rows[0]['rating'] == 4 and rows[0]['review_text'] == 'First\nline'
                and rows[0]['review_updated_at'] == state['entry']['review_updated_at']
                and rows[0]['review_hidden'] is False) or (rows, total)
    run.verify('my ratings carry the review fields', my_ratings_fields)

    def stars_only_update():
        with db.pool.connection() as connection, connection.cursor() as cursor:
            execute(cursor, "UPDATE ratings SET review_updated_at = review_updated_at - interval '1 day' "
                            "WHERE content_id = %s AND user_id = %s", (content_id, user_id))
        before = review_row(content_id, user_id)
        db.rate(5, content_id, user_id)
        after = review_row(content_id, user_id)
        return (after['rating'] == 5 and after['review_text'] == before['review_text']
                and after['review_updated_at'] == before['review_updated_at']
                and after['review_hidden'] == before['review_hidden']
                and after['created_at'] == before['created_at']) or (before, after)
    run.verify('a stars-only update leaves the text, its date and the hold alone', stars_only_update)

    def text_update():
        before = review_row(content_id, user_id)
        db.rate(4, content_id, user_id, review_text='Second')
        after = review_row(content_id, user_id)
        return (after['rating'] == 4 and after['review_text'] == 'Second'
                and after['review_updated_at'] > before['review_updated_at']) or (before, after)
    run.verify('changing the text replaces it and moves its date', text_update)

    def repeat_text():
        with db.pool.connection() as connection, connection.cursor() as cursor:
            execute(cursor, "UPDATE ratings SET review_updated_at = review_updated_at - interval '1 day' "
                            "WHERE content_id = %s AND user_id = %s", (content_id, user_id))
        before = review_row(content_id, user_id)
        state['others'] = []
        for username in ('smokeuserreview2', 'smokeuserreview3'):
            state['others'].append(new_rater(username))
        db.rate(5, content_id, state['others'][0], review_text='Other two')
        db.rate(1, content_id, state['others'][1], review_text='Other three')
        db.rate(4, content_id, user_id, review_text='Second')
        after = review_row(content_id, user_id)
        rows, total = db.get_public_reviews(content_id, 0, 10)
        expected = [review_row(content_id, state['others'][1])['id'],
                    review_row(content_id, state['others'][0])['id'], before['id']]
        return (after['review_updated_at'] == before['review_updated_at'] and total == 3
                and [row['id'] for row in rows] == expected) or (before, after, rows, total)
    run.verify('submitting the same text keeps its date and its place', repeat_text)

    def page_past_the_end():
        with app.test_request_context(f'/item/{content_id}?page=3'):
            rows, pages, redirect = helpers.paginate(
                lambda offset, limit: db.get_public_reviews(content_id, offset, limit), per_page=2)
        return (rows is None and pages is None and redirect is not None and redirect.status_code == 302
                and 'page=2' in redirect.headers.get('Location', '')) or (rows, pages, redirect)
    run.verify('a page past the end reports the total through paginate', page_past_the_end)

    def clear_text():
        with db.pool.connection() as connection, connection.cursor() as cursor:
            execute(cursor, "UPDATE ratings SET review_hidden = true WHERE content_id = %s AND user_id = %s",
                    (content_id, user_id))
        db.rate(4, content_id, user_id, review_text='Back again')
        db.rate(4, content_id, user_id, review_text=None)
        entry = db.get_rating_entry(content_id, user_id)
        _, total = db.get_public_reviews(content_id, 0, 10)
        return (entry['rating'] == 4 and entry['review_text'] is None and entry['review_updated_at'] is None
                and entry['review_hidden'] is True and total == 2) or (entry, total)
    run.verify('clearing removes the text and its date but keeps a hold', clear_text)

    def blank_clears():
        db.rate(4, content_id, user_id, review_text='Back again')
        db.rate(4, content_id, user_id, review_text=' \r\n ')
        entry = db.get_rating_entry(content_id, user_id)
        return (entry['review_text'] is None and entry['review_updated_at'] is None
                and entry['review_hidden'] is True) or entry
    run.verify('whitespace-only text clears the review', blank_clears)

    def delete_and_rate_again():
        old_id = review_row(content_id, user_id)['id']
        db.unrate(content_id, user_id)
        gone = db.get_rating_entry(content_id, user_id) is None
        _, total = db.get_public_reviews(content_id, 0, 10)
        db.rate(1, content_id, user_id, review_text='Fresh')
        fresh = db.get_rating_entry(content_id, user_id)
        row = review_row(content_id, user_id)
        return (gone and total == 2 and fresh['review_text'] == 'Fresh' and fresh['review_hidden'] is False
                and fresh['review_updated_at'] is not None and row['id'] != old_id) or (gone, total, fresh)
    run.verify('deleting removes the review and a later rating starts fresh', delete_and_rate_again)

    db.unrate(content_id, user_id)
    for other_id in state.get('others', []):
        db.unrate(content_id, other_id)
        with db.pool.connection() as connection, connection.cursor() as cursor:
            execute(cursor, "DELETE FROM users WHERE id = %s", (other_id,))


def run_web_review_checks(run, ids):
    """The web review editor, /unrate, My ratings and the public review pages."""
    content_id, hidden_id = ids['content_id'], ids['hidden_id']
    user, other, admin = app.test_client(), app.test_client(), app.test_client()
    anonymous = app.test_client()
    rate_path = f'/content/{content_id}/rate'
    unrate_path = f'/content/{content_id}/unrate'

    def content_rating_count():
        with db.pool.connection() as connection, connection.cursor() as cursor:
            return execute(cursor, "SELECT COUNT(*) AS n FROM ratings WHERE content_id = %s",
                           (content_id,))['n']

    before_anonymous = content_rating_count()
    run.check(anonymous, 'GET', rate_path, 302, location='/login')
    run.check(anonymous, 'GET', '/profile/ratings', 302, location='/login')
    anonymous.get('/login')
    run.check(anonymous, 'POST', rate_path, 302, location='/login',
              data={'rating': '4', 'review_text': 'Anonymous', 'csrf_token': csrf_token(anonymous)})
    run.check(anonymous, 'POST', unrate_path, 302, location='/login',
              data={'csrf_token': csrf_token(anonymous)})
    run.verify('anonymous visitors cannot write a review',
               lambda: content_rating_count() == before_anonymous or (before_anonymous, content_rating_count()))

    login(run, user, USER_EMAIL, USER_PASSWORD)
    login(run, other, OTHER_EMAIL, USER_PASSWORD)
    login(run, admin, ADMIN_EMAIL, ADMIN_PASSWORD)
    with db.pool.connection() as connection, connection.cursor() as cursor:
        other_id = execute(cursor, "SELECT id FROM users WHERE email = %s", (OTHER_EMAIL,))['id']

    # A rating made before reviews existed still shows up, without public text.
    db.rate(3, content_id, ids['user_id'])
    run.check(user, 'GET', '/profile/ratings', 200,
              contains=[TITLE, '3 star', 'Stars only', rate_path], lacks='Hidden by a moderator')
    run.check(user, 'GET', '/profile', 200, contains='/profile/ratings')

    # The editor prefills the stars and the text, and offers removal with a confirmation.
    db.rate(4, content_id, ids['user_id'], review_text='Original\nSecond')
    run.check(user, 'GET', rate_path, 200, contains=[
        'value="4" checked="checked"', 'Original\nSecond', 'become public', 'name="confirm"'])

    # A form without the text field leaves the written review alone.
    before = db.get_rating_entry(content_id, ids['user_id'])
    run.check(user, 'POST', rate_path, 302, location=f'/item/{content_id}',
              data={'rating': '5', 'csrf_token': csrf_token(user)})
    after = db.get_rating_entry(content_id, ids['user_id'])
    run.verify('a form without a review field preserves the text', lambda: (
        after['rating'] == 5 and after['review_text'] == 'Original\nSecond'
        and after['review_updated_at'] == before['review_updated_at']
        and after['review_hidden'] == before['review_hidden']) or (before, after))

    run.check(user, 'POST', rate_path, 302, location=f'/item/{content_id}',
              data={'rating': '2', 'review_text': 'Edited\ntext', 'csrf_token': csrf_token(user)})
    run.verify('the editor replaces the text', lambda: (
        db.get_rating_entry(content_id, ids['user_id'])['rating'] == 2
        and db.get_rating_entry(content_id, ids['user_id'])['review_text'] == 'Edited\ntext')
        or db.get_rating_entry(content_id, ids['user_id']))

    # Invalid input comes back as 400 with the submitted text still in the form.
    run.check(user, 'POST', rate_path, 400, contains=['Pick a rating', 'Edited\ntext'],
              data={'rating': '9', 'csrf_token': csrf_token(user)})
    run.check(user, 'POST', rate_path, 400, contains='longer than 2000',
              data={'rating': '3', 'review_text': 'x' * 2001, 'csrf_token': csrf_token(user)})
    run.verify('a refused form changes nothing', lambda: (
        db.get_rating_entry(content_id, ids['user_id'])['rating'] == 2
        and db.get_rating_entry(content_id, ids['user_id'])['review_text'] == 'Edited\ntext')
        or db.get_rating_entry(content_id, ids['user_id']))

    # No CSRF token: neither the save nor the removal touches the row.
    before = review_row(content_id, ids['user_id'])
    run.check(user, 'POST', rate_path, 302, data={'rating': '1', 'review_text': 'No token'})
    run.check(user, 'POST', unrate_path, 302, data={'confirm': '1'})
    run.verify('a write without a CSRF token changes nothing', lambda: review_row(
        content_id, ids['user_id']) == before or review_row(content_id, ids['user_id']))

    run.check(user, 'POST', unrate_path, 302, location=rate_path,
              data={'csrf_token': csrf_token(user)})
    run.verify('removal without confirmation keeps the rating and review', lambda: review_row(
        content_id, ids['user_id']) == before or review_row(content_id, ids['user_id']))
    run.check(user, 'POST', unrate_path, 302, location=f'/item/{content_id}',
              data={'confirm': '1', 'csrf_token': csrf_token(user)})
    run.verify('removing a rating deletes its stars and review', lambda: (
        db.get_rating_entry(content_id, ids['user_id']) is None
        and review_row(content_id, ids['user_id']) is None) or review_row(content_id, ids['user_id']))

    # Another account edits only its own rating, never the first account's review.
    db.rate(5, content_id, ids['user_id'], review_text='The first account keeps this')
    run.check(other, 'GET', rate_path, 200, lacks='The first account keeps this')
    run.check(other, 'POST', rate_path, 302, location=f'/item/{content_id}',
              data={'rating': '1', 'review_text': 'The second account wrote this', 'csrf_token': csrf_token(other)})
    run.verify("another account cannot edit the first account's review", lambda: (
        db.get_rating_entry(content_id, ids['user_id'])['review_text'] == 'The first account keeps this'
        and db.get_rating_entry(content_id, other_id)['review_text'] == 'The second account wrote this')
        or (db.get_rating_entry(content_id, ids['user_id']), db.get_rating_entry(content_id, other_id)))
    run.check(other, 'POST', unrate_path, 302, location=f'/item/{content_id}',
              data={'confirm': '1', 'csrf_token': csrf_token(other)})
    run.verify("another account cannot delete the first account's review", lambda: (
        db.get_rating_entry(content_id, other_id) is None
        and db.get_rating_entry(content_id, ids['user_id'])['review_text'] == 'The first account keeps this')
        or (db.get_rating_entry(content_id, other_id), db.get_rating_entry(content_id, ids['user_id'])))

    # A hidden item cannot be rated or listed; its admin page has no public review section.
    run.check(user, 'GET', f'/content/{hidden_id}/rate', 404)
    run.check(user, 'POST', f'/content/{hidden_id}/rate', 404,
              data={'rating': '4', 'csrf_token': csrf_token(user)})
    run.check(user, 'POST', f'/content/{hidden_id}/unrate', 404, data={'csrf_token': csrf_token(user)})
    run.check(user, 'GET', f'/content/{hidden_id}/reviews', 404)
    run.check(admin, 'GET', f'/item/{hidden_id}', 200, lacks='reviewSection')
    run.verify('a hidden item cannot be rated', lambda: (
        db.get_rating_entry(hidden_id, ids['user_id']) is None) or db.get_rating_entry(hidden_id, ids['user_id']))

    # Public reviews: newest first, three on the item page, escaped, and without star-only authors.
    older = ids['user_id']
    newer = new_rater('smokereviewer-newer')
    markup = new_rater('smokereviewer-markup')
    newest = new_rater('smokereviewer-newest')
    star_only = new_rater('smokestaronly')
    db.rate(5, content_id, older, review_text='Oldest review text')
    db.rate(4, content_id, newer, review_text='Newer review text')
    db.rate(3, content_id, markup, review_text='<b>Bold</b>\nLine two')
    db.rate(2, content_id, newest, review_text='Newest review text')
    db.rate(1, content_id, star_only)

    item_page = run.check(anonymous, 'GET', f'/item/{content_id}', 200, contains=[
        'reviewSection', 'Newest review text', 'Newer review text', '&lt;b&gt;Bold&lt;/b&gt;<br/>Line two',
        f'href="/content/{content_id}/reviews"', 'mailto:legal@example.com'],
        lacks=['Oldest review text', 'smokestaronly'])
    newest_id = review_row(content_id, newest)['id']
    run.verify('a review report link names the item and the review', lambda: (
        f'review%20{newest_id}%20of%20item%20{content_id}'.encode() in item_page.get_data())
        or item_page.get_data()[-500:])

    run.check(anonymous, 'GET', f'/content/{content_id}/reviews', 200, contains=[
        TITLE, 'Oldest review text', 'Newest review text', '&lt;b&gt;Bold&lt;/b&gt;<br/>Line two',
        f'href="/item/{content_id}"', 'mailto:legal@example.com'], lacks='smokestaronly')
    run.check(anonymous, 'GET', f'/content/{content_id}/reviews?page=99', 302)

    older_id = review_row(content_id, older)['id']
    with mock.patch.dict(config, per_page=3):
        page_two = run.check(anonymous, 'GET', f'/content/{content_id}/reviews?page=2', 200,
                             contains='Oldest review text', lacks='Newest review text')

        def report_target():
            document = page_two.get_data(as_text=True)
            mailto = unescape(re.search(r'href="(mailto:[^"]+)"', document)[1])
            body = parse_qs(urlsplit(mailto).query)['body'][0]
            link = urlsplit(body.splitlines()[0].removeprefix('Review: '))
            response = anonymous.get(link.path + ('?' + link.query if link.query else ''))
            return (response.status_code == 200 and f'id="{link.fragment}"' in response.get_data(as_text=True)
                    and 'Oldest review text' in response.get_data(as_text=True)) or link.geturl()
        run.verify('a report for a review on page two links directly to the review', report_target)

    # My ratings shows the text, the editor link and the moderation state.
    with db.pool.connection() as connection, connection.cursor() as cursor:
        execute(cursor, "UPDATE ratings SET review_hidden = true WHERE content_id = %s AND user_id = %s",
                (content_id, older))
    run.check(user, 'GET', '/profile/ratings', 200,
              contains=['Oldest review text', 'Hidden by a moderator', rate_path])
    run.check(user, 'GET', rate_path, 200,
              contains=['Oldest review text', 'Hidden by a moderator', 'Edits stay hidden'], lacks='become public')
    run.check(anonymous, 'GET', f'/content/{content_id}/reviews/{older_id}', 404, lacks='Oldest review text')
    with db.pool.connection() as connection, connection.cursor() as cursor:
        execute(cursor, "UPDATE ratings SET review_hidden = false WHERE content_id = %s AND user_id = %s",
                (content_id, older))

    db.unrate(content_id, ids['user_id'])
    run.check(anonymous, 'GET', f'/content/{content_id}/reviews/{older_id}', 404)
    db.unrate(content_id, other_id)
    with db.pool.connection() as connection, connection.cursor() as cursor:
        cursor.execute("DELETE FROM ratings WHERE content_id = %s AND user_id = ANY(%s)",
                       (content_id, [newer, markup, newest, star_only]))
        cursor.execute("DELETE FROM users WHERE id = ANY(%s)", ([newer, markup, newest, star_only],))

    run.check(user, 'GET', '/profile/ratings', 200, contains=['No ratings yet', 'noindex'])


def bearer(token):
    return {'Authorization': f'Bearer {token}'}


def run_api_plumbing_checks(run, ids):
    """Bearer tokens, token_required, the method override and the cache headers of the JSON API."""
    # wunderland.blueprints re-exports the blueprint under the module's name.
    api_module = importlib.import_module('wunderland.blueprints.api')

    token, row = db.create_api_token(ids['user_id'], "Plumbing")
    platforms = '/api/v1/platforms'
    with app.test_client() as client:
        # No header: anonymous, and the response says it varies by Authorization.
        response = run.check(client, 'GET', platforms, 200, api=True,
                             headers={'Cache-Control': 'public, max-age=3600'})
        run.verify("every API response varies by Authorization", lambda: (
            'Authorization' in response.vary) or response.headers.get('Vary'))
        # A valid token: private, and never cached by a shared cache.
        response = run.check(client, 'GET', platforms, 200, api=True, request_headers=bearer(token),
                             headers={'Cache-Control': 'private, no-cache'})
        run.verify("a response to a token varies by Authorization", lambda: (
            'Authorization' in response.vary) or response.headers.get('Vary'))
        # A bad token or another scheme is refused, never served as anonymous.
        for header in ('Bearer garbage', 'Basic c21va2U6c21va2U=', 'Bearer', token, f'Bearer {token}x'):
            run.check(client, 'GET', platforms, 401, api=True, request_headers={'Authorization': header},
                      contains='"code":"invalid_token"', headers={
                          'WWW-Authenticate': 'Bearer error="invalid_token"', 'Cache-Control': 'no-store'})
        run.check(client, 'GET', '/api/v1/content/999999', 401, api=True, request_headers=bearer('garbage'),
                  contains='"invalid_token"')

        # The expiry slides on use, but the row is written at most once an hour.
        with db.pool.connection() as connection, connection.cursor() as cursor:
            execute(cursor, "UPDATE api_tokens SET last_used_at = now() - interval '10 minutes', "
                            "expires_at = now() + interval '1 day' WHERE id = %s", (row['id'],))
        run.check(client, 'GET', platforms, 200, api=True, request_headers=bearer(token))
        run.verify("a token used in the last hour isn't written again", lambda: (
            api_token_row(row['id'])['left'] < timedelta(days=2)) or api_token_row(row['id']))
        with db.pool.connection() as connection, connection.cursor() as cursor:
            execute(cursor, "UPDATE api_tokens SET last_used_at = now() - interval '61 minutes' WHERE id = %s",
                    (row['id'],))
        run.check(client, 'GET', platforms, 200, api=True, request_headers=bearer(token))
        run.verify("a token last used over an hour ago gets 90 days again", lambda: (
            api_token_row(row['id'])['left'] > timedelta(days=89)) or api_token_row(row['id']))

        # The method override: POST + X-HTTP-Method-Override: PUT or DELETE is handled as that method.
        updates = '/api/v1/updates'
        run.check(client, 'POST', updates, 405, api=True, json_body={'installed': []},
                  request_headers={'X-HTTP-Method-Override': 'DELETE'}, contains='"method_not_allowed"')
        run.check(client, 'POST', updates, 405, api=True, json_body={'installed': []},
                  request_headers={'X-HTTP-Method-Override': 'PUT'}, contains='"method_not_allowed"')
        for value in ('PATCH', 'GET', 'delete', ''):
            run.check(client, 'POST', updates, 400, api=True, json_body={'installed': []},
                      request_headers={'X-HTTP-Method-Override': value}, contains='"code":"bad_request"')
        # Only on POST, and only under /api/.
        run.check(client, 'GET', platforms, 200, api=True, request_headers={'X-HTTP-Method-Override': 'DELETE'})
        run.check(client, 'GET', '/api/v1/', 200, api=True, request_headers={'X-HTTP-Method-Override': 'PATCH'})

    def token_required_refuses():
        view = api_module.token_required(lambda: 'reached')
        with app.test_request_context('/api/v1/'):
            g.user = None
            try:
                view()
            except api_module.ApiError as error:
                response = error.get_response()
                body = json.loads(response.get_data())
                return (response.status_code == 401 and body['error']['code'] == 'unauthorized'
                        and response.headers.get('WWW-Authenticate') == 'Bearer') or (response.status_code, body)
            return "the view ran without a token"
    run.verify("token_required answers 401 unauthorized without a token", token_required_refuses)

    def token_required_passes():
        view = api_module.token_required(lambda: 'reached')
        with app.test_request_context('/api/v1/'):
            g.user = {'id': ids['user_id']}
            return view() == 'reached' or "the view didn't run"
    run.verify("token_required lets a token through", token_required_passes)

    def json_body(data, max_size=None):
        with app.test_request_context('/api/v1/', method='POST', data=data):
            try:
                return api_module.parse_json_body(**({'max_size': max_size} if max_size else {}))
            except HTTPException as error:
                return error.code, json.loads(api_module.error_response(error).get_data())['error']['code']
    run.verify("parse_json_body takes a JSON object with any Content-Type", lambda: (
        json_body('{"a": 1}') == {'a': 1}) or json_body('{"a": 1}'))
    run.verify("parse_json_body refuses what isn't a JSON object", lambda: (
        json_body('[1]') == (400, 'bad_request') and json_body('nope') == (400, 'bad_request')
        and json_body('') == (400, 'bad_request')) or (json_body('[1]'), json_body('nope'), json_body('')))
    run.verify("parse_json_body refuses a body over 16 KiB", lambda: (
        json_body('{"a": "' + 'x' * 17000 + '"}') == (413, 'payload_too_large')) or "accepted")

    db.revoke_api_token(row['id'], ids['user_id'])


def run_registration_checks(run):
    """Registering on the web, and the accounts module behind it; mail is stubbed."""

    def form(client, **fields):
        return {'email': 'smoke-new@example.com', 'username': 'smokenew1', 'password': 'smoke-new-password',
                'csrf_token': csrf_token(client), **fields}

    with app.test_client() as client, mock.patch('wunderland.mail.send_email') as send:
        client.get('/register')
        for fields, message in (({'email': ' '}, 'Fill in the form!'), ({'username': ''}, 'Fill in the form!'),
                                ({'password': 'x' * 73}, 'Password must be at most 72 bytes in UTF-8.'),
                                ({'username': 'short'}, 'Wrong username.'),
                                ({'email': 'not-an-email'}, 'Wrong e-mail address.'),
                                ({'email': USER_EMAIL.upper()}, 'Account already exists.'),
                                ({'username': 'smokeuser1'}, 'Username already taken.')):
            run.check(client, 'POST', '/register', 302, location='/register', data=form(client, **fields))
            run.check(client, 'GET', '/register', 200, contains=message)
        run.verify("a refused registration sends no mail", lambda: not send.called or send.call_args_list)

        # The email is trimmed and lowercased; the confirmation link goes to that address.
        run.check(client, 'POST', '/register', 200, contains='Account created! Please confirm your email.',
                  data=form(client, email='  Smoke-New@Example.com '))
        user = db.get_user_by_email('smoke-new@example.com')
        run.verify("registering creates an unconfirmed user and mails the confirmation link", lambda: bool(
            user and not user['confirmed'] and send.call_count == 1
            and send.call_args.args[3] == 'smoke-new@example.com'
            and f"/confirm/{user['confirmation_token']}" in send.call_args.args[1]) or (user, send.call_args))

    # A mail that can't be sent takes the new user back.
    with app.test_client() as client, mock.patch('wunderland.mail.send_email', side_effect=OSError("no smtp")):
        client.get('/register')
        run.check(client, 'POST', '/register', 302, location='/register',
                  data=form(client, email='smoke-nomail@example.com', username='smokenomail'))
        run.check(client, 'GET', '/register', 200, contains='Could not send the confirmation email.')
    run.verify("a failed confirmation mail deletes the new user", lambda: (
        db.get_user_by_email('smoke-nomail@example.com') is None) or "kept")

    # The accounts module itself, which the API shares.
    accounts = importlib.import_module('wunderland.accounts')
    run.verify("validate_registration reports every bad field", lambda: (
        accounts.validate_registration(' A@B.example ', 'smokeuser9', 'pw') == []
        and accounts.validate_registration('', 'smokeuser9', None) == [
            ('email', 'Fill in the form!'), ('password', 'Fill in the form!')]
        and [field for field, _ in accounts.validate_registration('nope', 'bad name', 'x' * 73)] == [
            'password', 'username', 'email']) or accounts.validate_registration('nope', 'bad name', 'x' * 73))

    def account_exists(*args):
        try:
            accounts.register(*args)
        except accounts.AccountExists as error:
            return error.field
        return None
    run.verify("accounts.register refuses a taken email or username", lambda: (
        account_exists(' ' + USER_EMAIL.upper(), 'smokeuser9', 'pw') == 'email'
        and account_exists('smoke-9@example.com', 'smokeuser1', 'pw') == 'username') or "registered")
    with mock.patch.object(db, 'get_user_by_username', return_value=None):
        run.verify("accounts.register maps a unique violation to the field", lambda: (
            account_exists('smoke-9@example.com', 'smokeuser1', 'pw') == 'username') or "registered")

    user = accounts.register(' Smoke-Acc@Example.com', 'smokeacc1', 'smoke-password')
    run.verify("accounts.register lowercases and trims the email", lambda: bool(
        user and user['email'] == 'smoke-acc@example.com' and 'password' not in user) or user)
    with mock.patch('wunderland.mail.send_email', side_effect=OSError("no smtp")):
        def mail_failed():
            try:
                accounts.send_confirmation(user, 'http://localhost/confirm/x')
            except accounts.MailFailed:
                return db.get_user_by_email('smoke-acc@example.com') is None or "user kept"
            return "no MailFailed"
        run.verify("accounts.send_confirmation deletes the user when the mail fails", mail_failed)


RESET_EMAIL = "smoke-reset@example.com"
RESET_LINK = re.compile(r"/reset_password/([A-Za-z0-9_-]+)")


def reset_rows(user_id):
    with db.pool.connection() as connection, connection.cursor() as cursor:
        cursor.execute("SELECT token_hash, expires_at - now() AS left FROM password_resets WHERE user_id = %s",
                       (user_id,))
        return cursor.fetchall()


def backdate_resets(user_id, created=None, expires=None):
    """Move user_id's reset links back in time: created_at by created, expires_at by expires."""
    with db.pool.connection() as connection, connection.cursor() as cursor:
        execute(cursor, "UPDATE password_resets SET created_at = created_at - %s, expires_at = expires_at - %s "
                "WHERE user_id = %s", (created or timedelta(0), expires or timedelta(0), user_id))


def mailed_token(send):
    """The token of the reset link in the last stubbed mail, or None."""
    match = RESET_LINK.search(send.call_args.args[1]) if send.called else None
    return match.group(1) if match else None


def run_password_reset_checks(run):
    """Forgot password on the web and through the API; mail is stubbed."""
    with db.pool.connection() as connection, connection.cursor() as cursor:
        user_id = execute(cursor, """
            INSERT INTO users (email, password, confirmed, username) VALUES (%s, %s, true, 'smokereset1')
            RETURNING id""", (RESET_EMAIL, db.generate_password(USER_PASSWORD)))['id']
    unconfirmed = db.register('smoke-reset-new@example.com', USER_PASSWORD, 'smokeresetnew')
    forgot = '/forgot_password'
    requested = "If an account with that e-mail address exists"

    def ask(client, email, status=302, location='/login'):
        if csrf_token(client) is None:
            client.get(forgot)  # a fresh client has no CSRF token yet
        run.check(client, 'POST', forgot, status, location=location,
                  data={'email': email, 'csrf_token': csrf_token(client)})

    with app.test_client() as client, mock.patch('wunderland.mail.send_email') as send:
        run.check(client, 'GET', '/login', 200, contains=['href="/forgot_password"', 'Forgot password?'])
        run.check(client, 'GET', forgot, 200, contains='name="email"')
        ask(client, '  ', location=forgot)
        run.check(client, 'GET', forgot, 200, contains='Fill in the form!')
        # Unknown and unconfirmed emails get the same answer, and no mail.
        for email in ('nobody@example.com', 'smoke-reset-new@example.com'):
            ask(client, email)
            run.check(client, 'GET', '/login', 200, contains=requested)
        run.verify("no reset mail for an unknown or unconfirmed email", lambda: (
            not send.called and not reset_rows(unconfirmed['id'])) or send.call_args_list)

        # The email is trimmed and lowercased; the link goes to the account's address.
        ask(client, '  SMOKE-Reset@example.com ')
        run.check(client, 'GET', '/login', 200, contains=requested)
        token = mailed_token(send)
        rows = reset_rows(user_id)
        run.verify("a confirmed account gets a one-hour link, stored as its hash", lambda: bool(
            send.call_count == 1 and send.call_args.args[3] == RESET_EMAIL and token
            and 'smokereset1' in send.call_args.args[1] and len(rows) == 1
            and bytes(rows[0]['token_hash']) == db.hash_token(token)
            and timedelta(minutes=59) < rows[0]['left'] <= timedelta(hours=1)) or (send.call_args, rows))

        # Asking again within five minutes sends nothing and keeps the link.
        ask(client, RESET_EMAIL)
        run.verify("a second request within five minutes sends no mail", lambda: (
            send.call_count == 1 and db.password_reset_valid(token)) or send.call_args_list)
        # After that, a new link replaces the old one.
        backdate_resets(user_id, created=timedelta(minutes=6))
        ask(client, RESET_EMAIL)
        old_token, token = token, mailed_token(send)
        run.verify("a later request replaces the link", lambda: (
            send.call_count == 2 and token != old_token and not db.password_reset_valid(old_token)
            and db.password_reset_valid(token) and len(reset_rows(user_id)) == 1) or send.call_args_list)

    # A failed mail takes its link back, and the answer stays the same.
    backdate_resets(user_id, created=timedelta(minutes=6))
    with app.test_client() as client, mock.patch('wunderland.mail.send_email', side_effect=OSError("no smtp")):
        ask(client, RESET_EMAIL)
        run.check(client, 'GET', '/login', 200, contains=requested)
    run.verify("a failed reset mail leaves no link", lambda: not reset_rows(user_id) or reset_rows(user_id))

    with mock.patch('wunderland.mail.send_email') as send:
        with app.test_client() as client:
            ask(client, RESET_EMAIL)
        token = mailed_token(send)
    page = f'/reset_password/{token}'
    session_token = db.create_session(user_id)
    api_token, _ = db.create_api_token(user_id, "Nokia N8")

    def choose(client, password, confirm=None, status=302, location='/login'):
        run.check(client, 'POST', page, status, location=location, data={
            'new_password': password, 'new_password_confirm': password if confirm is None else confirm,
            'csrf_token': csrf_token(client)})

    with app.test_client() as client:
        run.check(client, 'GET', '/reset_password/nope', 302, location=forgot)
        run.check(client, 'GET', forgot, 200, contains='invalid or has expired')
        run.check(client, 'GET', page, 200, contains='name="new_password_confirm"',
                  headers={'Referrer-Policy': 'no-referrer'})
        for password, confirm, message in (('', None, 'Fill in the form!'),
                                           ('x' * 73, None, 'Password must be at most 72 bytes in UTF-8.'),
                                           ('smoke-new-pass', 'smoke-other', "Passwords don&#39;t match!")):
            choose(client, password, confirm, location=page)
            run.check(client, 'GET', page, 200, contains=message)
        run.verify("a refused new password keeps the old one and the logins", lambda: bool(
            db.check_credentials(RESET_EMAIL, USER_PASSWORD) is not None and db.get_session(session_token)
            and db.get_api_token_user(api_token)) or "changed")

        choose(client, 'smoke-new-pass')
        run.check(client, 'GET', '/login', 200, contains='Password changed! Log in with your new password.')
        run.verify("resetting sets the password, uses up the link and logs out everywhere", lambda: (
            db.check_credentials(RESET_EMAIL, 'smoke-new-pass') is not None
            and db.check_credentials(RESET_EMAIL, USER_PASSWORD) is None and not reset_rows(user_id)
            and db.get_session(session_token) is None and db.get_api_token_user(api_token) is None) or "not reset")
        run.check(client, 'GET', page, 302, location=forgot)
        choose(client, 'smoke-third-pass', location=forgot)
        run.check(client, 'POST', '/login', 302, location='/home', data={
            'email': RESET_EMAIL, 'password': 'smoke-new-pass', 'csrf_token': csrf_token(client)})
        # Logged in, the form isn't needed.
        run.check(client, 'GET', forgot, 302, location='/profile')

    # An expired link doesn't work, and flask clean deletes it.
    token = db.create_password_reset(user_id)
    backdate_resets(user_id, expires=timedelta(hours=2))
    run.verify("an expired link is refused and deleted by clean", lambda: (
        not db.password_reset_valid(token) and db.reset_password(token, 'smoke-x') is None
        and db.delete_expired_password_resets() == 1 and not reset_rows(user_id)) or reset_rows(user_id))
    # Changing the password from the profile drops a pending link.
    token = db.create_password_reset(user_id)
    db.change_password(user_id, 'smoke-new-pass')
    run.verify("changing the password drops a pending reset link", lambda: (
        not db.password_reset_valid(token) and not reset_rows(user_id)) or reset_rows(user_id))

    # The API asks for the same web link.
    url = '/api/v1/auth/password-reset'
    with app.test_client() as client, mock.patch('wunderland.mail.send_email') as send:
        for body in ({}, {'email': '  '}, {'email': 5}):
            run.check(client, 'POST', url, 400, api=True, json_body=body,
                      contains=['"code":"invalid_parameter"', '"parameter":"email"'])
        for email in ('nobody@example.com', ' Smoke-Reset@Example.com'):
            run.check(client, 'POST', url, 200, api=True, json_body={'email': email},
                      contains='"requested":true', headers={'Cache-Control': 'no-store'})
        token = mailed_token(send)
        run.verify("the API mails the web reset link to a confirmed account", lambda: bool(
            send.call_count == 1 and token and db.password_reset_valid(token)) or send.call_args_list)
        run.check(client, 'GET', '/api/v1/', 200, api=True, contains='/api/v1/auth/password-reset')


API_EMAIL = "smoke-api@example.com"
API_PASSWORD = "smoke-api-password"


def confirm_by_email(email):
    with db.pool.connection() as connection, connection.cursor() as cursor:
        execute(cursor, "UPDATE users SET confirmed = TRUE WHERE email = %s", (email,))


def api_login(run, client, email=API_EMAIL, password=API_PASSWORD, **fields):
    """Log in through the API; returns the token, or None."""
    response = run.check(client, 'POST', '/api/v1/auth/token', 200, api=True, headers={'Cache-Control': 'no-store'},
                         json_body={'email': email, 'password': password, **fields})
    return response.get_json()['data']['token'] if response is not None and response.status_code == 200 else None


def run_api_auth_checks(run):
    """Registering, logging in and out through the JSON API; mail is stubbed."""
    register = '/api/v1/auth/register'
    token_url = '/api/v1/auth/token'
    fields = {'email': ' Smoke-API@Example.com ', 'username': 'smokeapi1', 'password': API_PASSWORD}

    with app.test_client() as client, mock.patch('wunderland.mail.send_email') as send:
        for body, parameter, message in (
                ({**fields, 'email': 5}, 'email', 'email must be a non-empty string'),
                ({**fields, 'username': ''}, 'username', 'username must be a non-empty string'),
                ({k: v for k, v in fields.items() if k != 'password'}, 'password', 'password must be'),
                ({**fields, 'password': 'x' * 73}, 'password', 'at most 72 bytes'),
                ({**fields, 'username': 'short'}, 'username', 'Wrong username.'),
                ({**fields, 'email': 'not-an-email'}, 'email', 'Wrong e-mail address.')):
            run.check(client, 'POST', register, 400, api=True, json_body=body, contains=[
                '"code":"invalid_parameter"', f'"parameter":"{parameter}"', message])
        for body, field in (({**fields, 'email': USER_EMAIL.upper()}, 'email'),
                            ({**fields, 'username': 'smokeuser1'}, 'username')):
            run.check(client, 'POST', register, 409, api=True, json_body=body,
                      contains=['"code":"conflict"', f'"field":"{field}"'])
        run.check(client, 'POST', register, 400, api=True, data='nope', contains='"bad_request"')
        run.verify("a refused API registration sends no mail", lambda: not send.called or send.call_args_list)

        response = run.check(client, 'POST', register, 200, api=True, json_body=fields,
                             headers={'Cache-Control': 'no-store'},
                             contains=['"confirmation_required":true', '"username":"smokeapi1"',
                                       f'"email":"{API_EMAIL}"', '"role":"user"'],
                             lacks=['confirmation_token', 'password'])
        user = db.get_user_by_email(API_EMAIL)
        run.verify("registering through the API mails the web confirmation link", lambda: bool(
            response is not None and user and not user['confirmed'] and send.call_count == 1
            and f"/confirm/{user['confirmation_token']}" in send.call_args.args[1]
            and response.get_json()['data']['user']['id'] == user['id']) or (user, send.call_args))

    with app.test_client() as client, mock.patch('wunderland.mail.send_email', side_effect=OSError("no smtp")):
        run.check(client, 'POST', register, 503, api=True, contains='"code":"mail_unavailable"', json_body={
            'email': 'smoke-api-nomail@example.com', 'username': 'smokeapinomail', 'password': API_PASSWORD})
    run.verify("a failed API confirmation mail deletes the new user", lambda: (
        db.get_user_by_email('smoke-api-nomail@example.com') is None) or "kept")

    with app.test_client() as client:
        # Not confirmed yet: refused, but only for the right password.
        run.check(client, 'POST', token_url, 403, api=True, contains='"code":"email_not_confirmed"',
                  json_body={'email': API_EMAIL, 'password': API_PASSWORD})
        for body in ({'email': API_EMAIL, 'password': 'wrong'}, {'email': 'nobody@example.com', 'password': 'x'},
                     {'email': API_EMAIL, 'password': 'x' * 100}):
            run.check(client, 'POST', token_url, 401, api=True, json_body=body,
                      contains='"code":"invalid_credentials"', headers={'WWW-Authenticate': 'Bearer'})
        for body, parameter in (({'password': API_PASSWORD}, 'email'), ({'email': API_EMAIL}, 'password'),
                                ({'email': API_EMAIL, 'password': API_PASSWORD, 'device_name': 'x' * 65},
                                 'device_name'),
                                ({'email': API_EMAIL, 'password': API_PASSWORD, 'device_name': 8}, 'device_name')):
            run.check(client, 'POST', token_url, 400, api=True, json_body=body,
                      contains=['"invalid_parameter"', f'"parameter":"{parameter}"'])
        confirm_by_email(API_EMAIL)

        # The email is trimmed and lowercased; the device name is trimmed.
        response = run.check(client, 'POST', token_url, 200, api=True, headers={'Cache-Control': 'no-store'},
                             json_body={'email': ' SMOKE-API@example.com', 'password': API_PASSWORD,
                                        'device_name': '  Nokia N8 '},
                             contains=['"token_type":"Bearer"', '"expires_at":"20', '"username":"smokeapi1"'])
        data = response.get_json()['data'] if response is not None else {}
        token = data.get('token')
        user_id = data.get('user', {}).get('id')
        run.verify("the login token works and stores the device name", lambda: bool(
            token and [t['device_name'] for t in db.get_api_tokens(user_id)] == ['Nokia N8']
            and db.get_api_token_user(token)['id'] == user_id) or db.get_api_tokens(user_id))
        # Without a device name, the User-Agent stands in for it, cut to 64 characters.
        other = api_login(run, client, device_name='  ')
        names = lambda: sorted((t['device_name'] or '') for t in db.get_api_tokens(user_id))  # noqa: E731
        run.verify("a blank device name falls back to the User-Agent", lambda: (
            len(names()) == 2 and names()[1].startswith('Werkzeug')) or names())
        run.check(client, 'POST', token_url, 200, api=True, request_headers={'User-Agent': 'U' * 100},
                  json_body={'email': API_EMAIL, 'password': API_PASSWORD})
        run.verify("the User-Agent is cut to 64 characters", lambda: ('U' * 64) in names() or names())

        # Logging out revokes only this token.
        run.check(client, 'DELETE', token_url, 401, api=True, contains='"code":"unauthorized"',
                  headers={'WWW-Authenticate': 'Bearer'})
        run.check(client, 'DELETE', token_url, 200, api=True, request_headers=bearer(other),
                  contains='"revoked":true', headers={'Cache-Control': 'private, no-cache'})
        run.check(client, 'DELETE', token_url, 401, api=True, request_headers=bearer(other),
                  contains='"invalid_token"')
        run.verify("logging out leaves the other tokens", lambda: (
            db.get_api_token_user(other) is None and db.get_api_token_user(token) is not None) or "revoked")
    return token


def run_api_me_checks(run, token):
    """The account of a token: /me, changing the password and the list of tokens."""
    user = db.get_api_token_user(token)
    user_id, token_id = user['id'], user['token_id']
    private = {'Cache-Control': 'private, no-cache'}

    with app.test_client() as client:
        run.check(client, 'GET', '/api/v1/me', 401, api=True, contains='"code":"unauthorized"',
                  headers={'WWW-Authenticate': 'Bearer'})
        run.check(client, 'GET', '/api/v1/me', 401, api=True, request_headers=bearer('garbage'),
                  contains='"invalid_token"')
        run.check(client, 'GET', '/api/v1/me', 200, api=True, request_headers=bearer(token), headers=private,
                  contains=[f'"id":{user_id}', '"username":"smokeapi1"', f'"email":"{API_EMAIL}"', '"role":"user"',
                            '"created_at":"20'], lacks=['password', 'token'])
        # /me on launch keeps a token alive: one last used over an hour ago gets 90 days again.
        with db.pool.connection() as connection, connection.cursor() as cursor:
            execute(cursor, "UPDATE api_tokens SET last_used_at = now() - interval '2 hours', "
                            "expires_at = now() + interval '1 day' WHERE id = %s", (token_id,))
        run.check(client, 'GET', '/api/v1/me', 200, api=True, request_headers=bearer(token))
        run.verify("GET /me pushes the token's expiry", lambda: (
            api_token_row(token_id)['left'] > timedelta(days=89)) or api_token_row(token_id))

        # A second token and a web session, which a password change revokes with the User-Agent
        # token of run_api_auth_checks; this token stays.
        second = api_login(run, client, device_name='Second')
        web = app.test_client()
        login(run, web, API_EMAIL, API_PASSWORD)
        run.check(web, 'GET', '/profile', 200, contains='smokeapi1')

        response = run.check(client, 'GET', '/api/v1/me/tokens', 200, api=True, request_headers=bearer(token),
                             headers=private)
        listed = response.get_json()['data'] if response is not None else []
        run.verify("/me/tokens lists the user's tokens, newest use first, and marks the current one", lambda: (
            [t['device_name'] for t in listed] == ['Second', 'Nokia N8', 'U' * 64]
            and [t['current'] for t in listed] == [False, True, False]
            and all(t['created_at'] and t['last_used_at'] and t['expires_at'] for t in listed)) or listed)

        password = '/api/v1/me/password'
        run.check(client, 'POST', password, 401, api=True, json_body={'current_password': 'x', 'new_password': 'y'},
                  contains='"unauthorized"')
        run.check(client, 'POST', password, 401, api=True, request_headers=bearer(token),
                  json_body={'current_password': 'wrong', 'new_password': 'smoke-new'},
                  contains='"code":"invalid_credentials"')
        for body, parameter in (({'current_password': API_PASSWORD, 'new_password': 'x' * 73}, 'new_password'),
                                ({'current_password': API_PASSWORD, 'new_password': ''}, 'new_password'),
                                ({'new_password': 'smoke-new'}, 'current_password')):
            run.check(client, 'POST', password, 400, api=True, request_headers=bearer(token), json_body=body,
                      contains=['"invalid_parameter"', f'"parameter":"{parameter}"'])
        run.verify("a refused password change revokes nothing", lambda: (
            db.get_api_token_user(second) is not None) or "revoked")

        run.check(client, 'POST', password, 200, api=True, request_headers=bearer(token),
                  json_body={'current_password': API_PASSWORD, 'new_password': API_PASSWORD + '2'},
                  contains=['"changed":true', '"revoked_sessions":3'], headers={'Cache-Control': 'no-store'})
        run.check(client, 'GET', '/api/v1/me', 200, api=True, request_headers=bearer(token))
        run.check(client, 'GET', '/api/v1/me', 401, api=True, request_headers=bearer(second),
                  contains='"invalid_token"')
        run.check(web, 'GET', '/profile', 302, location='/login')
        run.check(client, 'POST', '/api/v1/auth/token', 401, api=True, contains='"invalid_credentials"',
                  json_body={'email': API_EMAIL, 'password': API_PASSWORD})
        third = api_login(run, client, password=API_PASSWORD + '2', device_name='Third')

        # Revoking: someone else's token or an unknown ID is a 404; the current one logs out.
        third_id = db.get_api_token_user(third)['token_id']
        other_user_id = db.get_user_by_email(USER_EMAIL)['id']
        other_token, other = db.create_api_token(other_user_id, 'Not yours')
        for missing in (other['id'], 999999):
            run.check(client, 'DELETE', f'/api/v1/me/tokens/{missing}', 404, api=True,
                      request_headers=bearer(token), contains='"not_found"')
        run.check(client, 'DELETE', f'/api/v1/me/tokens/{third_id}', 200, api=True, request_headers=bearer(token),
                  contains='"revoked":true')
        run.verify("DELETE /me/tokens/{id} revokes only that token", lambda: (
            db.get_api_token_user(third) is None and db.get_api_token_user(token) is not None
            and db.get_api_token_user(other_token) is not None) or "wrong token revoked")
        # Through the method override, as devices that drop DELETE send it.
        run.check(client, 'POST', f'/api/v1/me/tokens/{token_id}', 200, api=True, contains='"revoked":true',
                  request_headers={**bearer(token), 'X-HTTP-Method-Override': 'DELETE'})
        run.check(client, 'GET', '/api/v1/me', 401, api=True, request_headers=bearer(token),
                  contains='"invalid_token"')
        db.revoke_api_token(other['id'], other_user_id)


def visits(content_id):
    with db.pool.connection() as connection, connection.cursor() as cursor:
        row = execute(cursor, "SELECT visited FROM content_stats WHERE content_id = %s", (content_id,))
        return row['visited'] if row else 0


def set_visible(content_id, visible):
    with db.pool.connection() as connection, connection.cursor() as cursor:
        execute(cursor, "UPDATE content SET visible = %s WHERE id = %s", (visible, content_id))


def run_api_rating_checks(run, ids):
    """Rating through the API, the user's own ratings, admins' views and the links of GET /."""
    content_id, hidden_id = ids['content_id'], ids['hidden_id']
    rating = f'/api/v1/content/{content_id}/rating'

    with app.test_client() as client:
        token = api_login(run, client, password=API_PASSWORD + '2', device_name='Ratings')
        auth = bearer(token)
        user_id = db.get_api_token_user(token)['id']

        # Four ratings from the earlier checks: 4, 5, 4 and 4.
        run.check(client, 'GET', rating, 200, api=True, contains=['"count":4', '"mine":null'],
                  headers={'Cache-Control': 'no-cache'})
        run.check(client, 'GET', rating, 200, api=True, request_headers=auth, contains='"mine":null',
                  headers={'Cache-Control': 'private, no-cache'})
        run.check(client, 'PUT', rating, 401, api=True, json_body={'rating': 4}, contains='"unauthorized"')
        run.check(client, 'PUT', rating, 200, api=True, request_headers=auth, json_body={'rating': 4},
                  contains=['"count":5', '"average":4.2', '"4":4', '"mine":4'])
        run.check(client, 'GET', rating, 200, api=True, request_headers=auth, contains='"mine":4')
        run.check(client, 'GET', rating, 200, api=True, contains='"mine":null')

        # Rating again replaces the rating and moves updated_at.
        with db.pool.connection() as connection, connection.cursor() as cursor:
            execute(cursor, "UPDATE ratings SET updated_at = updated_at - interval '1 day' "
                            "WHERE content_id = %s AND user_id = %s", (content_id, user_id))
        before = rating_row(content_id, user_id)
        run.check(client, 'PUT', rating, 200, api=True, request_headers=auth, json_body={'rating': 2},
                  contains=['"count":5', '"average":3.8', '"2":1', '"mine":2'])
        run.verify("rating again moves updated_at", lambda: (
            rating_row(content_id, user_id)['updated_at'] > before['updated_at']) or rating_row(content_id, user_id))

        for value in ('4', 4.0, True, 0, 6, None, [4]):
            run.check(client, 'PUT', rating, 400, api=True, request_headers=auth, json_body={'rating': value},
                      contains=['"invalid_parameter"', '"parameter":"rating"'])
        run.check(client, 'PUT', rating, 400, api=True, request_headers=auth, data='nope', contains='"bad_request"')
        for method in ('PUT', 'DELETE', 'GET'):
            run.check(client, method, f'/api/v1/content/{hidden_id}/rating', 404, api=True, request_headers=auth,
                      json_body={'rating': 4}, contains='"not_found"')
        run.check(client, 'PUT', '/api/v1/content/999999/rating', 404, api=True, request_headers=auth,
                  json_body={'rating': 4})

        # /me/ratings: last changed first; ratings of hidden items are left out and not counted.
        set_visible(hidden_id, True)
        run.check(client, 'PUT', f'/api/v1/content/{hidden_id}/rating', 200, api=True, request_headers=auth,
                  json_body={'rating': 5}, contains='"mine":5')
        set_visible(hidden_id, False)
        my_ratings = '/api/v1/me/ratings'
        run.check(client, 'GET', my_ratings, 401, api=True, contains='"unauthorized"')
        run.check(client, 'GET', my_ratings, 200, api=True, request_headers=auth, contains=[
            '"total":1', '"rating":2', '"rated_at":"20', f'"title":"{TITLE}"'], lacks=HIDDEN_TITLE,
                  headers={'Cache-Control': 'private, no-cache'})
        set_visible(hidden_id, True)
        response = run.check(client, 'GET', my_ratings, 200, api=True, request_headers=auth, contains='"total":2')
        run.verify("/me/ratings lists the last changed rating first", lambda: (
            [(r['content']['id'], r['rating']) for r in response.get_json()['data']]
            == [(hidden_id, 5), (content_id, 2)]) or response.get_json())
        run.check(client, 'PUT', rating, 200, api=True, request_headers=auth, json_body={'rating': 3})
        run.check(client, 'GET', f'{my_ratings}?per_page=1', 200, api=True, request_headers=auth,
                  contains=['"total":2', '"total_pages":2', '"rating":3'])
        run.check(client, 'GET', f'{my_ratings}?per_page=1&page=2', 200, api=True, request_headers=auth,
                  contains=['"total":2', '"rating":5'])
        run.check(client, 'GET', f'{my_ratings}?page=3', 200, api=True, request_headers=auth,
                  contains=['"data":[]', '"total":2'])
        set_visible(hidden_id, False)

        # Taking a rating back, also one that doesn't exist.
        for _ in range(2):
            run.check(client, 'DELETE', rating, 200, api=True, request_headers=auth,
                      contains=['"count":4', '"average":4.3', '"mine":null'])
        run.check(client, 'DELETE', rating, 401, api=True, contains='"unauthorized"')

        # The same through POST and X-HTTP-Method-Override, for devices that drop PUT and DELETE.
        override = lambda method: {**auth, 'X-HTTP-Method-Override': method}  # noqa: E731
        run.check(client, 'POST', rating, 200, api=True, request_headers=override('PUT'), json_body={'rating': 1},
                  contains=['"count":5', '"mine":1'])
        run.check(client, 'POST', rating, 200, api=True, request_headers=override('DELETE'),
                  contains=['"count":4', '"mine":null'])
        run.check(client, 'POST', rating, 405, api=True, request_headers=auth, json_body={'rating': 1})
        run.check(client, 'GET', my_ratings, 200, api=True, request_headers=auth, contains=['"data":[]', '"total":0'])
        db.unrate(hidden_id, user_id)

        # Admins' views of an item don't count, as on the web; a user's do.
        admin_token, admin_row = db.create_api_token(ids['admin_id'], 'Admin')
        item = f'/api/v1/content/{content_id}'
        before = visits(content_id)
        run.check(client, 'GET', item, 200, api=True, request_headers=bearer(admin_token))
        run.verify("an admin's view through the API isn't counted", lambda: (
            visits(content_id) == before) or (before, visits(content_id)))
        run.check(client, 'GET', item, 200, api=True, request_headers=auth)
        run.verify("a user's view through the API is counted", lambda: (
            visits(content_id) == before + 1) or (before, visits(content_id)))
        # Hidden items stay hidden from admins over the API.
        run.check(client, 'GET', f'/api/v1/content/{hidden_id}', 404, api=True, request_headers=bearer(admin_token))
        db.revoke_api_token(admin_row['id'], ids['admin_id'])

        run.check(client, 'GET', '/api/v1/', 200, api=True, contains=[
            '/api/v1/auth/token"', '/api/v1/auth/register"', '/api/v1/me"', '/api/v1/me/ratings"'])
        run.check(client, 'DELETE', '/api/v1/auth/token', 200, api=True, request_headers=auth)


def run_api_review_checks(run, ids):
    """Written reviews through the JSON API, with the web editor as the other client."""
    content_id, hidden_id = ids['content_id'], ids['hidden_id']
    rating = f'/api/v1/content/{content_id}/rating'
    collection = f'/api/v1/content/{content_id}/reviews'
    my_ratings = '/api/v1/me/ratings'
    no_cache = {'Cache-Control': 'no-cache'}
    private = {'Cache-Control': 'private, no-cache'}
    extra = []

    def entry():
        return db.get_rating_entry(content_id, user_id)

    def set_review_time(review_id, timestamp):
        with db.pool.connection() as connection, connection.cursor() as cursor:
            execute(cursor, "UPDATE ratings SET review_updated_at = %s WHERE id = %s", (timestamp, review_id))

    with app.test_client() as client:
        token = api_login(run, client, password=API_PASSWORD + '2', device_name='Reviews')
        auth = bearer(token)
        user_id = db.get_api_token_user(token)['id']

        # A new item has no published reviews; its author is not public without text.
        run.check(client, 'GET', collection, 200, api=True, headers=no_cache,
                  contains=['"data":[]', '"total":0', '"total_pages":1'])
        run.check(client, 'GET', collection, 200, api=True, request_headers=auth, headers=private)
        run.check(client, 'GET', rating, 200, api=True, contains=['"mine":null', '"my_review":null'])
        run.check(client, 'PUT', rating, 401, api=True, json_body={'rating': 4, 'review_text': 'No token'},
                  contains='"unauthorized"')

        # Stars only: the rating is mine, but there is no review to publish.
        run.check(client, 'PUT', rating, 200, api=True, request_headers=auth, json_body={'rating': 3},
                  contains=['"mine":3', '"my_review":null'])
        run.check(client, 'GET', collection, 200, api=True, headers=no_cache,
                  contains='"total":0', lacks='smokeapi1')

        # A written review comes back cleaned, dated and with its hold flag.
        response = run.check(client, 'PUT', rating, 200, api=True, request_headers=auth,
                             json_body={'rating': 4, 'review_text': ' Zażółć gęślą jaźń 🎉\r\nSecond line '})
        data = response.get_json().get('data', {}) if response else {}
        run.verify('PUT review_text stores UTF-8 text and its edit date', lambda: (
            data.get('mine') == 4
            and data.get('my_review', {}).get('text') == 'Zażółć gęślą jaźń 🎉\nSecond line'
            and data.get('my_review', {}).get('hidden') is False
            and str(data.get('my_review', {}).get('updated_at', '')).endswith('Z')) or data)

        # The public list: the author, stars, text, UTC timestamp and a report link.
        response = run.check(client, 'GET', collection, 200, api=True, headers=no_cache,
                             contains=['"total":1', '"username":"smokeapi1"', '"rating":4'])
        rows = response.get_json().get('data', []) if response else []
        run.verify('the public review list carries the author, stars, text and report link', lambda: (
            len(rows) == 1 and rows[0]['text'] == 'Zażółć gęślą jaźń 🎉\nSecond line'
            and rows[0]['rating'] == 4 and rows[0]['username'] == 'smokeapi1'
            and rows[0]['updated_at'].endswith('Z')
            and rows[0]['report_url'].startswith('mailto:legal@example.com?')
            and f'review%20{rows[0]["id"]}%20of%20item%20{content_id}' in rows[0]['report_url'])
            or rows)
        run.check(client, 'GET', collection, 200, api=True, request_headers=auth, lacks=API_EMAIL)

        # My ratings carries the same object under "review".
        response = run.check(client, 'GET', my_ratings, 200, api=True, request_headers=auth, headers=private,
                             contains=['"total":1', '"review":{'])
        rows = response.get_json().get('data', []) if response else []
        run.verify("/me/ratings adds the owner's review", lambda: (
            rows and rows[0]['rating'] == 4 and rows[0]['review']['hidden'] is False
            and rows[0]['review']['text'] == 'Zażółć gęślą jaźń 🎉\nSecond line'
            and rows[0]['review']['updated_at'].endswith('Z')) or rows)

        # A hidden review stays private to its owner, for anonymous visitors, other
        # signed-in users and the author's own copy of the public list.
        other_id = db.get_user_by_email(OTHER_EMAIL)['id']
        other_token, other_row = db.create_api_token(other_id, 'Review reader')
        with db.pool.connection() as connection, connection.cursor() as cursor:
            execute(cursor, "UPDATE ratings SET review_hidden = true WHERE content_id = %s AND user_id = %s",
                    (content_id, user_id))
        try:
            for headers in ({}, {'headers': no_cache}, {'request_headers': bearer(other_token)}):
                run.check(client, 'GET', collection, 200, api=True,
                          contains='"total":0', lacks='smokeapi1', **headers)
            run.check(client, 'GET', rating, 200, api=True, request_headers=auth, contains='"hidden":true')
            run.check(client, 'GET', rating, 200, api=True, contains='"my_review":null')
            response = run.check(client, 'GET', my_ratings, 200, api=True, request_headers=auth,
                                 contains='"total":1')
            rows = response.get_json().get('data', []) if response else []
            run.verify('the owner still reads a hidden review privately', lambda: (
                rows and rows[0]['review']['hidden'] is True and rows[0]['review']['text'].startswith('Zażółć'))
                or rows)
        finally:
            with db.pool.connection() as connection, connection.cursor() as cursor:
                execute(cursor, "UPDATE ratings SET review_hidden = false WHERE content_id = %s AND user_id = %s",
                        (content_id, user_id))
            db.revoke_api_token(other_row['id'], other_id)

        # Omitted review_text preserves the text and its edit date; null or blank clears it.
        before = entry()
        run.check(client, 'PUT', rating, 200, api=True, request_headers=auth, json_body={'rating': 5})
        after = entry()
        run.verify('PUT without review_text preserves the written review', lambda: (
            after['rating'] == 5 and after['review_text'] == before['review_text']
            and after['review_updated_at'] == before['review_updated_at']
            and after['review_hidden'] == before['review_hidden']) or (before, after))
        for cleared in (None, '   \r\n '):
            run.check(client, 'PUT', rating, 200, api=True, request_headers=auth,
                      json_body={'rating': 4, 'review_text': cleared},
                      contains='"my_review":null')
            run.verify('null or blank review_text clears the review', lambda: (
                entry()['review_text'] is None and entry()['review_updated_at'] is None)
                or entry())

        # Limits: 2,000 code points pass, 2,001 and invalid Unicode or types are refused.
        # Sent as raw UTF-8, as a device does: JSON escaping a 2,000-emoji review would
        # exceed the 16 KiB body limit even though the text itself is allowed.
        response = run.check(client, 'PUT', rating, 200, api=True, request_headers=auth,
                             data=json.dumps({'rating': 4, 'review_text': '🎉' * 2000},
                                             ensure_ascii=False).encode('utf-8'))
        data = response.get_json().get('data', {}) if response else {}
        run.verify('PUT takes a 2,000-code-point review', lambda: (
            data.get('my_review', {}).get('text') == '🎉' * 2000) or data)
        before = entry()
        for bad in ('x' * 2001, 'a\x00b', 'a\ud800b', 5, True, [], {}):
            run.check(client, 'PUT', rating, 400, api=True, request_headers=auth,
                      json_body={'rating': 4, 'review_text': bad},
                      contains=['"invalid_parameter"', '"parameter":"review_text"'])
        run.verify('a refused review changes nothing', lambda: entry() == before or (before, entry()))

        # The method override carries text too, and deleting removes stars and text.
        override = lambda method: {**auth, 'X-HTTP-Method-Override': method}  # noqa: E731
        run.check(client, 'POST', rating, 200, api=True, request_headers=override('PUT'),
                  json_body={'rating': 2, 'review_text': 'Override text'}, contains='"text":"Override text"')
        run.check(client, 'POST', rating, 200, api=True, request_headers=override('DELETE'),
                  contains=['"mine":null', '"my_review":null'])
        run.verify('deleting a rating deletes its review', lambda: (
            entry() is None and db.get_public_reviews(content_id, 0, 50)[1] == 0) or entry())

        # A web-written review is preserved by an old client that only sends stars.
        web = app.test_client()
        login(run, web, API_EMAIL, API_PASSWORD + '2')
        run.check(web, 'POST', f'/content/{content_id}/rate', 302, location=f'/item/{content_id}',
                  data={'rating': '5', 'review_text': 'Written on the web', 'csrf_token': csrf_token(web)})
        run.check(client, 'PUT', rating, 200, api=True, request_headers=auth, json_body={'rating': 4})
        run.verify('an old client keeps a web-written review', lambda: (
            entry()['rating'] == 4 and entry()['review_text'] == 'Written on the web') or entry())

        # An API-written review is editable on the web, and the web sees it pre-filled.
        run.check(client, 'PUT', rating, 200, api=True, request_headers=auth,
                  json_body={'rating': 3, 'review_text': 'Written through the API'})
        run.check(web, 'GET', f'/content/{content_id}/rate', 200, contains='Written through the API')
        run.check(web, 'POST', f'/content/{content_id}/rate', 302, location=f'/item/{content_id}',
                  data={'rating': '3', 'review_text': 'Edited on the web', 'csrf_token': csrf_token(web)})
        run.check(client, 'GET', rating, 200, api=True, request_headers=auth,
                  contains='"text":"Edited on the web"')

        # Pagination: newest text edit first, rating ID descending for ties, real total past the end.
        run.check(client, 'PUT', rating, 200, api=True, request_headers=auth,
                  json_body={'rating': 4, 'review_text': 'Owner review'})
        for number in range(3):
            extra.append(new_rater(f'smokereviewapi{number}'))
            db.rate(3, content_id, extra[-1], review_text=f'Rater review {number}')
        owner_review = review_row(content_id, user_id)
        rater_reviews = [review_row(content_id, rater) for rater in extra]
        set_review_time(owner_review['id'], '2026-01-01T00:05:00Z')
        set_review_time(rater_reviews[2]['id'], '2026-01-01T00:03:00Z')
        for rater in rater_reviews[:2]:
            set_review_time(rater['id'], '2026-01-01T00:02:00Z')
        expected = [owner_review['id'], rater_reviews[2]['id'], rater_reviews[1]['id'], rater_reviews[0]['id']]

        def review_ids(page, per_page):
            response = client.get(f'{collection}?page={page}&per_page={per_page}')
            return [row['id'] for row in response.get_json().get('data', [])]

        run.verify('the review list pages newest edit first, ties by ID descending', lambda: (
            review_ids(1, 2) == expected[:2] and review_ids(2, 2) == expected[2:]) or (
            review_ids(1, 2), review_ids(2, 2)))
        run.check(client, 'GET', f'{collection}?page=3&per_page=2', 200, api=True,
                  contains=['"data":[]', '"total":4', '"total_pages":2'])
        run.check(client, 'GET', f'{collection}?per_page=51', 400, api=True, contains='"per_page"')

        # Visibility: a hidden item has no public collection at all.
        for path in (f'/api/v1/content/{hidden_id}/reviews', f'/api/v1/content/999999/reviews'):
            run.check(client, 'GET', path, 404, api=True, contains='"not_found"')
        run.check(client, 'GET', f'/api/v1/content/{hidden_id}/rating', 404, api=True)

        # Clean up: the four reviews above and the API user's own rating.
        db.unrate(content_id, user_id)
        for rater in extra:
            db.unrate(content_id, rater)
        with db.pool.connection() as connection, connection.cursor() as cursor:
            cursor.execute("DELETE FROM users WHERE id = ANY(%s)", (extra,))
        run.check(client, 'GET', collection, 200, api=True, contains='"total":0')
        run.check(client, 'DELETE', '/api/v1/auth/token', 200, api=True, request_headers=auth)


def run_admin_review_checks(run, ids):
    """Moderating written reviews: the admin list, hide and restore, stale forms and the audit trail."""
    content_id, hidden_id, user_id = ids['content_id'], ids['hidden_id'], ids['user_id']
    reviews_path = f'/admin/content/{content_id}/reviews'
    moderate_prefix = f'{reviews_path}/'
    admin, user, other, anonymous = (app.test_client() for _ in range(4))
    login(run, admin, ADMIN_EMAIL, ADMIN_PASSWORD)
    login(run, user, USER_EMAIL, USER_PASSWORD)
    login(run, other, OTHER_EMAIL, USER_PASSWORD)
    anonymous.get('/login')

    def content_log_count():
        with db.pool.connection() as connection, connection.cursor() as cursor:
            return execute(cursor, "SELECT COUNT(*) AS n FROM admin_log WHERE content_id = %s",
                           (content_id,))['n']

    def set_review_time(review_id, timestamp):
        with db.pool.connection() as connection, connection.cursor() as cursor:
            execute(cursor, "UPDATE ratings SET review_updated_at = %s WHERE id = %s", (timestamp, review_id))

    extra = []
    run.check(admin, 'GET', f'/admin/content/{hidden_id}/reviews', 200, contains='No written reviews')
    run.check(admin, 'GET', '/admin/content/999999/reviews', 404)

    db.rate(4, content_id, user_id, review_text='Review to moderate\nsecond line')
    review = review_row(content_id, user_id)
    review_id = review['id']
    aggregate = db.get_rating_distribution(content_id)

    # Only admins may open the list or moderate, and a moderation needs its CSRF token.
    run.check(anonymous, 'GET', reviews_path, 302, location='/login')
    run.check(other, 'GET', reviews_path, 404)
    run.check(other, 'POST', f'{moderate_prefix}{review_id}/moderate', 404,
              data={'action': 'hide', 'csrf_token': csrf_token(other)})
    run.check(admin, 'POST', f'{moderate_prefix}{review_id}/moderate', 302, data={'action': 'hide'})
    run.verify('a moderation without a CSRF token changes nothing',
               lambda: review_row(content_id, user_id) == review or review_row(content_id, user_id))

    # The item editor links here; the list shows the author, stars, text and the form's timestamp.
    run.check(admin, 'GET', f'/admin/content/{content_id}', 200, contains=reviews_path)
    page = run.check(admin, 'GET', reviews_path, 200, contains=[
        'Review to moderate<br/>second line', 'smokeuser1', '4 stars', 'name="review"', 'Hide',
        f'name="review_updated_at" value="{review["review_updated_at"].isoformat()}"'])
    match = re.search(rb'name="review_updated_at" value="([^"]+)"', page.get_data()) if page is not None else None
    timestamp = match[1].decode() if match else review['review_updated_at'].isoformat()

    run.check(admin, 'POST', f'{moderate_prefix}{review_id}/moderate', 302,
              data={'action': 'hide', 'review_updated_at': timestamp, 'csrf_token': csrf_token(admin)})
    hidden = review_row(content_id, user_id)
    run.verify('hiding keeps the stars, the text and its dates', lambda: (
        hidden['review_hidden'] is True and hidden['rating'] == 4
        and hidden['review_text'] == 'Review to moderate\nsecond line'
        and hidden['review_updated_at'] == review['review_updated_at']
        and hidden['updated_at'] == review['updated_at']) or hidden)
    run.verify('moderation leaves the aggregate alone', lambda: (
        db.get_rating_distribution(content_id) == aggregate) or db.get_rating_distribution(content_id))

    # Hidden text is gone from the public pages and the API, but the owner still reads it.
    run.check(admin, 'GET', reviews_path, 200, contains=['Review to moderate', 'Hidden', 'Restore'])
    run.check(anonymous, 'GET', f'/content/{content_id}/reviews', 200, lacks='Review to moderate')
    run.check(anonymous, 'GET', f'/item/{content_id}', 200, lacks='Review to moderate')
    with app.test_client() as api:
        run.check(api, 'GET', f'/api/v1/content/{content_id}/reviews', 200, api=True,
                  contains='"total":0', lacks='Review to moderate')
    run.check(user, 'GET', f'/content/{content_id}/rate', 200, contains='Review to moderate')
    run.check(user, 'GET', '/profile/ratings', 200, contains=['Review to moderate', 'Hidden by a moderator'])

    # The audit row names the review and the action, never a copy of its text.
    log_rows = db.get_log(content_id=content_id, limit=1)
    hide_log = log_rows[0] if log_rows else None
    run.verify('the audit row names the review and the action without its text', lambda: (
        hide_log is not None and hide_log['action'] == 'hide'
        and hide_log['changes'] == {'review': review_id}
        and 'Review to moderate' not in json.dumps(hide_log['changes'])) or hide_log)
    run.check(admin, 'GET', f'/admin/content/{content_id}', 200,
              contains=['Review hidden', f'Review: {review_id}'], lacks='Review to moderate')

    # Hiding an already hidden review succeeds without a second audit row.
    log_count = content_log_count()
    run.check(admin, 'POST', f'{moderate_prefix}{review_id}/moderate', 302,
              data={'action': 'hide', 'review_updated_at': timestamp, 'csrf_token': csrf_token(admin)})
    run.verify('hiding an already hidden review adds no audit row',
               lambda: content_log_count() == log_count or content_log_count())

    run.check(admin, 'POST', f'{moderate_prefix}{review_id}/moderate', 302,
              data={'action': 'restore', 'review_updated_at': timestamp, 'csrf_token': csrf_token(admin)})
    restored = review_row(content_id, user_id)
    run.verify('restoring shows the text again and keeps its dates', lambda: (
        restored['review_hidden'] is False and restored['updated_at'] == review['updated_at']
        and restored['review_updated_at'] == review['review_updated_at']) or restored)
    run.check(anonymous, 'GET', f'/content/{content_id}/reviews', 200, contains='Review to moderate')
    run.verify('restoring writes its own audit row', lambda: (
        bool(db.get_log(content_id=content_id, limit=1))
        and db.get_log(content_id=content_id, limit=1)[0]['action'] == 'restore')
        or db.get_log(content_id=content_id, limit=1))

    # A form opened before the author edited the text is refused, and the page shows the current text.
    stale_timestamp = restored['review_updated_at'].isoformat()
    db.rate(4, content_id, user_id, review_text='Edited after the form')
    run.check(admin, 'POST', f'{moderate_prefix}{review_id}/moderate', 409,
              data={'action': 'hide', 'review_updated_at': stale_timestamp, 'csrf_token': csrf_token(admin)},
              contains=['changed while you had the form open', 'Edited after the form'])
    run.verify('a stale form changes nothing', lambda: (
        review_row(content_id, user_id)['review_hidden'] is False
        and review_row(content_id, user_id)['review_text'] == 'Edited after the form')
        or review_row(content_id, user_id))

    # An unknown action is a bad form, and an unknown or mismatched review is not found.
    run.check(admin, 'POST', f'{moderate_prefix}{review_id}/moderate', 400,
              data={'action': 'publish', 'review_updated_at': stale_timestamp,
                    'csrf_token': csrf_token(admin)})
    run.check(admin, 'POST', f'{moderate_prefix}999999999/moderate', 404,
              data={'action': 'hide', 'review_updated_at': timestamp, 'csrf_token': csrf_token(admin)})
    run.check(admin, 'POST', f'/admin/content/{hidden_id}/reviews/{review_id}/moderate', 404,
              data={'action': 'hide', 'review_updated_at': timestamp, 'csrf_token': csrf_token(admin)})

    # Editing, clearing and re-adding text while hidden leaves the hold in place.
    current = review_row(content_id, user_id)
    run.check(admin, 'POST', f'{moderate_prefix}{review_id}/moderate', 302,
              data={'action': 'hide', 'review_updated_at': current['review_updated_at'].isoformat(),
                    'csrf_token': csrf_token(admin)})
    db.rate(4, content_id, user_id, review_text='Edited while hidden')
    db.rate(4, content_id, user_id, review_text=None)
    db.rate(4, content_id, user_id, review_text='Back after clearing')
    entry = db.get_rating_entry(content_id, user_id)
    run.verify('editing, clearing and re-adding text leaves the hold in place', lambda: (
        entry['review_hidden'] is True and entry['review_text'] == 'Back after clearing') or entry)
    run.verify('the aggregate is the same while a review is hidden', lambda: (
        db.get_rating_distribution(content_id) == aggregate) or db.get_rating_distribution(content_id))
    run.check(anonymous, 'GET', f'/content/{content_id}/reviews', 200, lacks='Back after clearing')
    run.check(user, 'GET', f'/content/{content_id}/rate', 200, contains='Back after clearing')
    run.check(user, 'GET', '/profile/ratings', 200, contains=['Back after clearing', 'Hidden by a moderator'])

    run.check(admin, 'POST', f'{moderate_prefix}{review_id}/moderate', 302,
              data={'action': 'restore', 'review_updated_at': entry['review_updated_at'].isoformat(),
                    'csrf_token': csrf_token(admin)})

    # The review ID in a report finds the same review in the admin view.
    item_page = run.check(anonymous, 'GET', f'/item/{content_id}', 200, contains='Back after clearing')
    run.verify('the review ID in a report finds the same review in the admin view', lambda: (
        f'review%20{review_id}%20of%20item%20{content_id}'.encode() in item_page.get_data())
        or item_page.get_data()[-500:])
    run.check(admin, 'GET', f'{reviews_path}?review={review_id}', 200,
              contains=[f'Review #{review_id}', 'Back after clearing', 'smokeuser1'])
    run.check(admin, 'GET', f'{reviews_path}?review=999999999', 200, contains='No review #999999999')

    # Pagination: the newest text edit first, and the oldest review on the second page.
    for number in range(10):
        rater = new_rater(f'smokeadminreview{number}')
        extra.append(rater)
        db.rate(3, content_id, rater, review_text=f'Paged review {number}')
        set_review_time(review_row(content_id, rater)['id'], f'2026-01-01T00:00:{number:02d}Z')
    run.check(admin, 'GET', f'{reviews_path}?page=1', 200, contains='Paged review 9', lacks='Paged review 0')
    run.check(admin, 'GET', f'{reviews_path}?page=2', 200, contains='Paged review 0', lacks='Paged review 9')
    run.check(admin, 'GET', f'{reviews_path}?page=99', 302)

    db.unrate(content_id, user_id)
    for rater in extra:
        db.unrate(content_id, rater)
        with db.pool.connection() as connection, connection.cursor() as cursor:
            execute(cursor, "DELETE FROM users WHERE id = %s", (rater,))


def news_row(news_id):
    with db.pool.connection() as connection, connection.cursor() as cursor:
        return execute(cursor, "SELECT * FROM news WHERE id = %s", (news_id,))


def news_log_rows(news_id=None, deleted_id=None):
    """(action, changes) of a post's admin_log rows, oldest first; deleted_id finds a deleted post's by changes."""
    with db.pool.connection() as connection, connection.cursor() as cursor:
        if deleted_id is not None:
            cursor.execute("SELECT action, changes, news_id FROM admin_log WHERE action = 'news_delete' "
                           "AND changes->>'id' = %s ORDER BY id", (str(deleted_id),))
        else:
            cursor.execute("SELECT action, changes, news_id FROM admin_log WHERE news_id = %s ORDER BY id",
                           (news_id,))
        return [tuple(row.values()) for row in cursor.fetchall()]


def next_news_id():
    with db.pool.connection() as connection, connection.cursor() as cursor:
        row = execute(cursor, "SELECT last_value, is_called FROM news_id_seq")
        return row['last_value'] + 1 if row['is_called'] else row['last_value']


def run_news_checks(run, ids):
    """Writing news (wunderland/news.py and /admin/news), with content/news/ in a temp directory."""
    from wunderland import news
    with tempfile.TemporaryDirectory() as content, \
            mock.patch.object(editing, 'CONTENT_DIR', content), mock.patch.object(db, 'CONTENT_DIR', content):
        os.mkdir(os.path.join(content, 'news'))
        news_id = _run_news_module_checks(run, ids, news, content)
        _run_news_admin_checks(run, ids, news, content, news_id)


def _run_news_module_checks(run, ids, news, content):
    admin_id = ids['admin_id']

    def path(name):
        return os.path.join(content, 'news', name)

    def read_bytes(name):
        with open(path(name), 'rb') as file:
            return file.read()

    def tmp_files():
        return [name for name in os.listdir(os.path.join(content, 'news')) if name.endswith('.tmp')]

    values, errors = news.clean({'title': '  Zażółć \r\n', 'text': 'Zażółć gęślą jaźń 🎉\r\n\r\n**bold**\r\nend\r'})
    run.verify('news.clean strips the title and turns CRLF and CR into LF', lambda: (
        not errors and values == {'title': 'Zażółć', 'text': 'Zażółć gęślą jaźń 🎉\n\n**bold**\nend\n'}) or (
        values, errors))
    _, errors = news.clean({'title': ' ', 'text': ' \r\n '})
    run.verify('news.clean wants a title and a text', lambda: set(errors) == {'title', 'text'} or errors)
    _, errors = news.clean({'title': 'x' * 201, 'text': 'x' * 100_001})
    run.verify('news.clean limits the title and the text', lambda: set(errors) == {'title', 'text'} or errors)
    _, errors = news.clean({'title': 'x' * 200, 'text': 'x' * 100_000})
    run.verify('news.clean takes a title and a text at their limits', lambda: not errors or errors)

    # Create: <id>.md holding the exact UTF-8 bytes.
    news_id = news.create(values['title'], values['text'], admin_id)
    row = news_row(news_id)
    run.verify('news.create writes <id>.md and the row', lambda: (
        row['file'] == f'{news_id}.md' and row['title'] == 'Zażółć' and row['updated_at'] == row['created_at']
        and read_bytes(row['file']) == values['text'].encode('utf-8')) or (row, os.listdir(path(''))))
    run.verify('news.create logs news_create with the post', lambda: (
        news_log_rows(news_id) == [('news_create', {'title': 'Zażółć', 'file': f'{news_id}.md'}, news_id)]) or (
        news_log_rows(news_id)))

    # A file written by hand under the next ID's name stays; the post takes <id>-2.md.
    hand_id = next_news_id()
    with open(path(f'{hand_id}.md'), 'xb') as file:
        file.write(b'written by hand')
    second_id = news.create('Second', 'Second post', admin_id)
    run.verify('news.create skips a name a file holds already', lambda: (
        second_id == hand_id and news_row(second_id)['file'] == f'{hand_id}-2.md'
        and read_bytes(f'{hand_id}.md') == b'written by hand'
        and read_bytes(f'{hand_id}-2.md') == b'Second post') or (second_id, hand_id, news_row(second_id)))

    # Create writes beside the final name and links it in, so a crash mid-write leaves only a .tmp.
    linked = []
    real_link_file = editing.link_file

    def record_link(source, destination, field, undo):
        with open(source, 'rb') as file:
            linked.append((os.path.basename(source), os.path.basename(destination), file.read()))
        return real_link_file(source, destination, field, undo)

    with mock.patch.object(editing, 'link_file', side_effect=record_link):
        linked_id = news.create('Linked', 'Linked text', admin_id)
    run.verify('news.create links a complete temp file into place', lambda: (
        len(linked) == 1 and linked[0][0].startswith(f'.{linked_id}.md.') and linked[0][0].endswith('.tmp')
        and linked[0][1:] == (f'{linked_id}.md', b'Linked text') and not tmp_files()
        and read_bytes(f'{linked_id}.md') == b'Linked text') or (linked, tmp_files()))
    news.delete(linked_id, admin_id)
    files_before = sorted(os.listdir(path('')))
    refused_id = next_news_id()
    with mock.patch.object(editing.os, 'link', side_effect=PermissionError(errno.EPERM, 'Operation not permitted')):
        try:
            news.create('Refused', 'Refused text', admin_id)
            refused = None
        except news.NewsError as error:
            refused = error.fields
    run.verify('news.create refuses cleanly when the link fails', lambda: (
        refused is not None and "Can't hard-link" in refused.get('file', '') and news_row(refused_id) is None
        and sorted(os.listdir(path(''))) == files_before) or (refused, sorted(os.listdir(path('')))))

    # Edit: text and title.
    before = news_row(news_id)
    result = news.edit(news_id, 'Zażółć 2', 'New *text*\n', news.stamp(before), admin_id)
    after = news_row(news_id)
    run.verify('news.edit rewrites the file and moves updated_at, not created_at', lambda: (
        result is True and read_bytes(f'{news_id}.md') == b'New *text*\n' and after['title'] == 'Zażółć 2'
        and after['updated_at'] > before['updated_at'] and after['created_at'] == before['created_at']) or (
        result, after))
    run.verify('news.edit logs the title and that the text changed', lambda: (
        news_log_rows(news_id)[-1] == ('news_edit', {'title': ['Zażółć', 'Zażółć 2'], 'text': True}, news_id)) or (
        news_log_rows(news_id)))
    # Only the text: the trigger still moves updated_at.
    result = news.edit(news_id, 'Zażółć 2', 'Newer text\n', news.stamp(after), admin_id)
    text_only = news_row(news_id)
    run.verify('news.edit of only the text moves updated_at and logs text', lambda: (
        result is True and text_only['updated_at'] > after['updated_at']
        and news_log_rows(news_id)[-1] == ('news_edit', {'text': True}, news_id)) or (result, text_only))
    count = len(news_log_rows(news_id))
    result = news.edit(news_id, 'Zażółć 2', 'Newer text\n', news.stamp(text_only), admin_id)
    run.verify('news.edit with nothing changed writes and logs nothing', lambda: (
        result is True and len(news_log_rows(news_id)) == count
        and news_row(news_id)['updated_at'] == text_only['updated_at']) or (result, news_log_rows(news_id)))

    # Stale: the form was filled before the last save.
    try:
        news.edit(news_id, 'Lost', 'Lost text', news.stamp(after), admin_id)
        stale = None
    except news.NewsError as error:
        stale = error.fields
    run.verify('news.edit refuses a save over a newer version', lambda: (
        stale is not None and 'stale' in stale and read_bytes(f'{news_id}.md') == b'Newer text\n'
        and news_row(news_id) == text_only) or (stale, news_row(news_id)))
    run.verify('news.edit and news.delete of a missing post return False', lambda: (
        news.edit(999999, 'x', 'x', 'x', admin_id) is False and news.delete(999999, admin_id) is False))

    # Commit fails after the file is swapped in: the old bytes come back, and no temp file stays.
    with mock.patch.object(db, 'log', side_effect=RuntimeError('smoke news rollback')):
        try:
            news.edit(news_id, 'Rolled back', 'Rolled back text', news.stamp(text_only), admin_id)
            raised = False
        except RuntimeError:
            raised = True
        try:
            news.create('Rolled back', 'Rolled back text', admin_id)
            raised_create = False
        except RuntimeError:
            raised_create = True
    run.verify('a failed news save puts the old file back', lambda: (
        raised and raised_create and read_bytes(f'{news_id}.md') == b'Newer text\n'
        and news_row(news_id) == text_only and not tmp_files()
        and sorted(os.listdir(path(''))) == sorted([f'{news_id}.md', f'{hand_id}.md', f'{hand_id}-2.md'])) or (
        raised, raised_create, sorted(os.listdir(path('')))))

    # The public pages show the new text right away, even after two saves within one mtime tick.
    with app.test_client() as client:
        for text in ('Tick one\n', 'Tick two\n'):
            news.edit(news_id, 'Zażółć 2', text, news.stamp(news_row(news_id)), admin_id)
        os.utime(path(f'{news_id}.md'), ns=(0, 0))
        run.check(client, 'GET', f'/news/{news_id}', 200, contains=['Tick two', 'Zażółć 2'], lacks='Tick one')
        news.edit(news_id, 'Zażółć 2', 'Tick three\n', news.stamp(news_row(news_id)), admin_id)
        os.utime(path(f'{news_id}.md'), ns=(0, 0))
        run.check(client, 'GET', f'/news/{news_id}', 200, contains='Tick three', lacks='Tick two')
        # Non-ASCII text renders as it was written.
        news.edit(news_id, 'Zażółć 2', values['text'], news.stamp(news_row(news_id)), admin_id)
        run.check(client, 'GET', f'/news/{news_id}', 200, contains=['Zażółć gęślą jaźń 🎉', '<strong>bold</strong>'])
        run.check(client, 'GET', '/news', 200, contains=['Zażółć 2', 'Second'])
        run.check(client, 'GET', '/feed.xml', 200, xml=True, contains=['Zażółć 2', f'/news/{news_id}'])
        run.check(client, 'GET', '/api/v1/news', 200, api=True, contains=[
            json.dumps('Zażółć 2'), json.dumps('Zażółć gęślą jaźń 🎉')[1:-1], f'/api/v1/news/{news_id}"'])
        # The sitemap's lastmod is the last edit, not the post's date.
        with db.pool.connection() as connection, connection.cursor() as cursor:
            execute(cursor, "UPDATE news SET created_at = '2001-02-03 04:05:06+00' WHERE id = %s", (news_id,))
        today = news_row(news_id)['updated_at'].astimezone(timezone.utc).strftime('%Y-%m-%d')
        response = client.get('/sitemap.xml')
        loc = re.search(rf'/news/{news_id}</loc>\s*<lastmod>([^<]*)<'.encode(), response.get_data())
        run.verify('the sitemap gives a news post its updated_at', lambda: (
            loc is not None and loc.group(1).decode().startswith(today)) or (loc and loc.group(1)))

        # A missing file: the post is off the site, and saving its text writes the file again.
        os.remove(path(f'{news_id}.md'))
        run.check(client, 'GET', f'/news/{news_id}', 404)
        missing = news_row(news_id)
        run.verify('news.source of a missing file is empty', lambda: news.source(missing) == '')
        news.edit(news_id, missing['title'], 'Back again\n', news.stamp(missing), admin_id)
        run.check(client, 'GET', f'/news/{news_id}', 200, contains='Back again')

    # Delete: a file another row names stays until that row goes too.
    with db.pool.connection() as connection, connection.cursor() as cursor:
        shared_id = execute(cursor, "INSERT INTO news (title, file) VALUES ('Shared', %s) RETURNING id",
                            (f'{hand_id}-2.md',))['id']
    run.verify('news.delete keeps a file another post names', lambda: (
        news.delete(second_id, admin_id) is True and news_row(second_id) is None
        and os.path.exists(path(f'{hand_id}-2.md'))) or os.listdir(path('')))
    run.verify('news.delete removes the last post naming a file', lambda: (
        news.delete(shared_id, admin_id) is True and not os.path.exists(path(f'{hand_id}-2.md'))
        and os.path.exists(path(f'{hand_id}.md'))) or os.listdir(path('')))
    run.verify('the news_delete log row keeps the ID once the post is gone', lambda: (
        news_log_rows(deleted_id=second_id) == [
            ('news_delete', {'id': second_id, 'title': 'Second', 'file': f'{hand_id}-2.md'}, None)]
        and [row[2] for row in news_log_rows(deleted_id=second_id)] == [None]) or news_log_rows(deleted_id=second_id))
    run.verify('a deleted post keeps no admin_log rows pointing at it', lambda: news_log_rows(second_id) == [])

    # flask clean sweeps old temp files in news/ too.
    temp = path('.x.md.0123456789abcdef.tmp')
    with open(temp, 'xb') as file:
        file.write(b'temp')
    with mock.patch.object(cli.time, 'time', return_value=time.time() + 2 * cli.TEMP_FILE_AGE):
        run.verify('flask clean deletes old temp files in news/', lambda: (
            cli.sweep_content_temp_files() == 1 and not os.path.exists(temp)))
    os.remove(path(f'{hand_id}.md'))
    return news_id


def _run_news_admin_checks(run, ids, news, content, existing_id):
    def path(name):
        return os.path.join(content, 'news', name)

    def read_bytes(name):
        with open(path(name), 'rb') as file:
            return file.read()

    def news_files():
        return sorted(os.listdir(path('')))

    def form(client, **fields):
        return {'csrf_token': csrf_token(client), **fields}

    routes = [('GET', '/admin/news'), ('GET', '/admin/news/new'), ('POST', '/admin/news/new'),
              ('GET', f'/admin/news/{existing_id}'), ('POST', f'/admin/news/{existing_id}'),
              ('POST', f'/admin/news/{existing_id}/delete')]
    with app.test_client() as anonymous:
        for method, route in routes:
            if method == 'GET':
                run.check(anonymous, method, route, 302, location=f'/login?next={route}')
    with app.test_client() as user:
        login(run, user, USER_EMAIL, USER_PASSWORD)
        for method, route in routes:
            run.check(user, method, route, 404, data=form(user, title='Hijack', text='Hijack', action='Save',
                                                          confirm='1', updated_at='x') if method == 'POST' else None)
    run.verify('a plain user changes no news', lambda: news_row(existing_id) is not None and not any(
        name.startswith('Hijack') for name in news_files()))

    with app.test_client() as admin:
        login(run, admin, ADMIN_EMAIL, ADMIN_PASSWORD)
        posts = db.count_news()
        run.check(admin, 'GET', '/admin/', 200, contains=['/admin/news"', f'{posts} posts'])
        run.check(admin, 'GET', '/admin/news', 200, contains=['Write a post', 'Zażółć 2', 'on the site'])
        run.check(admin, 'GET', '/admin/news?page=9', 302)
        run.check(admin, 'GET', '/admin/news/new', 200, contains=['name="title"', 'value="Preview"', 'value="Save"',
                                                                  'At most 200 characters'],
                  lacks=['name="updated_at"', 'maxlength'])
        run.check(admin, 'GET', '/admin/news/999999', 404)
        run.check(admin, 'POST', '/admin/news/999999/delete', 404, data=form(admin, confirm='1'))

        # Refused: nothing is written, and the admin's text stays in the form.
        before = news_files()
        for fields, message in (({'title': ' ', 'text': 'Kept text'}, 'Give the post a title.'),
                                ({'title': 'Kept title', 'text': ' \r\n'}, 'Write the post.'),
                                ({'title': 'x' * 201, 'text': 'Kept text'}, 'at most 200 fit')):
            run.check(admin, 'POST', '/admin/news/new', 400, data=form(admin, action='Save', **fields),
                      contains=[message, escape(fields['text'].strip() or fields['title'])])
        run.verify('a refused post writes nothing', lambda: news_files() == before and db.count_news() == posts)

        # Preview: rendered with the public page's Markdown, nothing saved.
        run.check(admin, 'POST', '/admin/news/new', 200, data=form(
            admin, action='Preview', title='Preview me', text='Some **bold** text'),
                  contains=['<strong>bold</strong>', 'Preview me', 'Not saved yet', 'Some **bold** text'])
        run.verify('a preview saves nothing', lambda: news_files() == before and db.count_news() == posts)
        # Enter in the title field sends no button: that previews too.
        run.check(admin, 'POST', '/admin/news/new', 200, data=form(admin, title='Preview me', text='x'),
                  contains='Not saved yet')
        run.verify('a post without a button saves nothing', lambda: db.count_news() == posts)

        # Save: the exact UTF-8 bytes with LF line endings, on every public page.
        new_id = next_news_id()
        text = 'Zażółć gęślą jaźń 🎉\r\n\r\nSecond *line*\r\n'
        run.check(admin, 'POST', '/admin/news/new', 302, location=f'/admin/news/{new_id}',
                  data=form(admin, action='Save', title=' Admin post 🎉 ', text=text))
        run.verify('saving writes <id>.md with UTF-8 and LF', lambda: (
            news_row(new_id)['title'] == 'Admin post 🎉' and news_row(new_id)['file'] == f'{new_id}.md'
            and read_bytes(f'{new_id}.md') == 'Zażółć gęślą jaźń 🎉\n\nSecond *line*\n'.encode()) or (
            news_row(new_id), news_files()))
        run.verify('saving logs news_create once', lambda: [row[0] for row in news_log_rows(new_id)] == [
            'news_create'] or news_log_rows(new_id))
        page = run.check(admin, 'GET', f'/admin/news/{new_id}', 200, contains=[
            'Saved', 'Admin post 🎉', '\nZażółć gęślą jaźń 🎉\n\nSecond *line*\n</textarea>', 'name="updated_at"',
            'History', 'Written', f'File: {new_id}.md'])
        with app.test_client() as anonymous:
            run.check(anonymous, 'GET', f'/news/{new_id}', 200, contains=['Admin post 🎉', '<em>line</em>'])
            run.check(anonymous, 'GET', '/news', 200, contains='Admin post 🎉')
            run.check(anonymous, 'GET', '/feed.xml', 200, xml=True, contains='Admin post 🎉')
            run.check(anonymous, 'GET', '/sitemap.xml', 200, xml=True, contains=f'/news/{new_id}</loc>')
            run.check(anonymous, 'GET', f'/api/v1/news/{new_id}', 200, api=True, contains=json.dumps('Admin post 🎉'))

        # Edit: title and text.
        stamp = news.stamp(news_row(new_id))
        page_stamp = re.search(rb'name="updated_at" value="([^"]+)"', page.get_data()) if page else None
        run.verify('the edit form carries updated_at', lambda: (
            page_stamp is not None and page_stamp.group(1).decode() == stamp) or page_stamp)
        old_row = news_row(new_id)
        run.check(admin, 'POST', f'/admin/news/{new_id}', 302, location=f'/admin/news/{new_id}', data=form(
            admin, action='Save', title='Admin post edited', text='Edited text\r\n', updated_at=stamp))
        edited = news_row(new_id)
        run.verify('an edit rewrites the file and keeps the date', lambda: (
            read_bytes(f'{new_id}.md') == b'Edited text\n' and edited['title'] == 'Admin post edited'
            and edited['created_at'] == old_row['created_at'] and edited['updated_at'] > old_row['updated_at']) or (
            edited))
        run.check(admin, 'GET', f'/admin/news/{new_id}', 200, contains=[
            'Saved.', 'Edited', 'Title: Admin post 🎉 → Admin post edited', 'Text changed'])
        with app.test_client() as anonymous:
            run.check(anonymous, 'GET', f'/news/{new_id}', 200, contains='Edited text', lacks='Second')
        # A preview of an edit keeps the version the form was filled from.
        run.check(admin, 'POST', f'/admin/news/{new_id}', 200, contains=['Not saved yet', 'value="old-version"'],
                  data=form(admin, action='Preview', title='t', text='t', updated_at='old-version'))
        count = len(news_log_rows(new_id))
        run.check(admin, 'POST', f'/admin/news/{new_id}', 302, data=form(
            admin, action='Save', title='Admin post edited', text='Edited text\r\n',
            updated_at=news.stamp(edited)))
        run.check(admin, 'GET', f'/admin/news/{new_id}', 200, contains='Nothing changed.')
        run.verify('saving an unchanged post logs nothing', lambda: (
            len(news_log_rows(new_id)) == count and news_row(new_id) == edited) or news_log_rows(new_id))

        # Stale: saved by someone else since the form was filled.
        run.check(admin, 'POST', f'/admin/news/{new_id}', 409, data=form(
            admin, action='Save', title='Lost title', text='My lost text', updated_at=stamp),
                  contains=['Someone changed this post', 'My lost text', 'The post as it is now', 'Edited text',
                            f'value="{news.stamp(edited)}"'])
        run.verify('a stale save changes nothing', lambda: (
            news_row(new_id) == edited and read_bytes(f'{new_id}.md') == b'Edited text\n') or news_row(new_id))

        # A failed commit: the old file is back, nothing left over.
        with mock.patch.object(db, 'log', side_effect=RuntimeError('smoke news form rollback')), \
                mock.patch.dict(app.config, {'PROPAGATE_EXCEPTIONS': False}), mock.patch.object(app.logger, 'error'):
            run.check(admin, 'POST', f'/admin/news/{new_id}', 500, data=form(
                admin, action='Save', title='Rolled back', text='Rolled back', updated_at=news.stamp(edited)))
        run.verify('a failed save from the form puts the old file back', lambda: (
            news_row(new_id) == edited and read_bytes(f'{new_id}.md') == b'Edited text\n'
            and not [name for name in news_files() if name.endswith('.tmp')]) or news_files())

        # The file can't be swapped in: a message on the form, the admin's text kept, nothing changed.
        with mock.patch.object(editing.os, 'link', side_effect=PermissionError(errno.EPERM, 'Operation not permitted')):
            run.check(admin, 'POST', f'/admin/news/{new_id}', 400, data=form(
                admin, action='Save', title='Link refused', text='Link refused text', updated_at=news.stamp(edited)),
                      contains=["Can&#39;t hard-link", 'Link refused text', f'value="{news.stamp(edited)}"'])
            run.check(admin, 'POST', '/admin/news/new', 400, data=form(
                admin, action='Save', title='Link refused', text='New refused text'),
                      contains=["Can&#39;t hard-link", 'New refused text'])
        run.verify('a refused link changes no post and leaves no file', lambda: (
            news_row(new_id) == edited and read_bytes(f'{new_id}.md') == b'Edited text\n'
            and db.count_news() == posts + 1
            and not [name for name in news_files() if name.endswith('.tmp')]) or news_files())

        # Deleted while being edited: the admin's text comes back in the form for a new post.
        gone_id = news.create('Gone soon', 'Gone soon', ids['admin_id'])
        gone_stamp = news.stamp(news_row(gone_id))
        news.delete(gone_id, ids['admin_id'])
        for stamp_sent in (gone_stamp, 'stale-version'):
            run.check(admin, 'POST', f'/admin/news/{gone_id}', 404, data=form(
                admin, action='Save', title='My title', text='My unsaved words', updated_at=stamp_sent),
                      lacks='name="updated_at"',
                      contains=['was deleted while you edited it', 'My unsaved words', 'value="My title"',
                                'action="/admin/news/new"'])
        run.verify('saving a deleted post creates nothing', lambda: (
            news_row(gone_id) is None and db.count_news() == posts + 1) or db.count_news())

        # A missing file: listed, off the site, and saving writes it again.
        os.remove(path(f'{new_id}.md'))
        run.check(admin, 'GET', '/admin/news', 200, contains=f'file missing: news/{new_id}.md')
        run.check(admin, 'GET', f'/admin/news/{new_id}', 200, contains=['file missing', '</textarea>'],
                  lacks='Edited text')
        with app.test_client() as anonymous:
            run.check(anonymous, 'GET', '/news', 200, lacks='Admin post edited')
        run.check(admin, 'POST', f'/admin/news/{new_id}', 302, data=form(
            admin, action='Save', title='Admin post edited', text='Written again', updated_at=news.stamp(edited)))
        with app.test_client() as anonymous:
            run.check(anonymous, 'GET', f'/news/{new_id}', 200, contains='Written again')

        # Delete: only with the box ticked.
        run.check(admin, 'POST', f'/admin/news/{new_id}/delete', 400, data=form(admin),
                  contains=['Tick the box to delete this post.', 'Written again'])
        run.verify('a delete without the box removes nothing', lambda: (
            news_row(new_id) is not None and os.path.exists(path(f'{new_id}.md'))))
        run.check(admin, 'POST', f'/admin/news/{new_id}/delete', 302, location='/admin/news',
                  data=form(admin, confirm='1'))
        run.check(admin, 'GET', '/admin/news', 200, contains='Deleted “Admin post edited”', lacks=f'#{new_id} ')
        run.verify('a delete removes the row and the file, and logs the ID', lambda: (
            news_row(new_id) is None and not os.path.exists(path(f'{new_id}.md'))
            and [row[1]['id'] for row in news_log_rows(deleted_id=new_id)] == [new_id]) or news_files())
        with app.test_client() as anonymous:
            run.check(anonymous, 'GET', f'/news/{new_id}', 404)
        run.check(admin, 'POST', f'/admin/news/{new_id}', 404, data=form(
            admin, action='Save', title='Gone', text='Gone', updated_at='x'))


def data_row_problems(body):
    """(data_rows, problems): every contentList data row must start with a thumbnail cell.

    Empty-state rows (emptyTitle) are skipped: the stylesheet insets their text cell itself.
    """
    rows, problems = 0, []
    for row in re.finditer(rb'<tr class="[^"]*contentItem[^"]*">(.*?)</tr>', body, re.DOTALL):
        cells = row.group(1)
        if b'emptyTitle' in cells:
            continue
        rows += 1
        if not cells.lstrip().startswith(b'<td class="thumbnail'):
            problems.append(cells.lstrip()[:80].decode('utf-8', 'replace'))
    return rows, problems


def run_list_row_checks(run, ids):
    """Every list page's data rows keep their thumbnail cell, the row's left inset."""
    # My ratings needs a row: an upsert, so it also works if a rating already exists.
    db.rate(4, ids['content_id'], ids['user_id'])
    with app.test_client() as anonymous:
        user, admin = app.test_client(), app.test_client()
        login(run, user, USER_EMAIL, USER_PASSWORD)
        login(run, admin, ADMIN_EMAIL, ADMIN_PASSWORD)
        pages = [('/home', anonymous), ('/news', anonymous), ('/content/apps', anonymous),
                 ('/search?query=Smoke', anonymous), ('/submissions', user), ('/profile/ratings', user),
                 ('/admin/submissions?status=all', admin), ('/admin/content', admin), ('/admin/news', admin)]
        for path, client in pages:

            def rows_start_with_thumbnail(path=path, client=client):
                response = client.get(path)
                if response.status_code != 200:
                    return f'status {response.status_code}'
                rows, problems = data_row_problems(response.get_data())
                if not rows:
                    return 'no data rows to check'
                return True if not problems else '; '.join(problems)

            run.verify(f'every data row on {path} starts with a thumbnail cell', rows_start_with_thumbnail)


def search_queue():
    """The search queue as {content_id: revision}."""
    with db.pool.connection() as connection, connection.cursor() as cursor:
        cursor.execute("SELECT content_id, revision FROM search_queue")
        return {row['content_id']: row['revision'] for row in cursor.fetchall()}


def search_row(content_id):
    rows = db.get_search_rows([content_id])
    return rows[0] if rows else None


def run_search_queue_checks(run, ids):
    """Committed catalog changes queue their content ID for the search index, once per ID."""
    platforms = sorted(platform['id'] for platform in db.get_platforms())
    rater = new_rater('searchrater')
    mover = new_rater('searchmover')

    def drain():
        db.acknowledge_search_queue(db.get_search_queue(1000))

    def write(query, params=()):
        with db.pool.connection() as connection, connection.cursor() as cursor:
            cursor.execute(query, params)

    def queued_after(label, change, expected):
        """Empty the queue, run change and check that exactly the expected IDs were queued."""
        drain()
        change()
        run.verify(label, lambda: set(search_queue()) == set(expected) or search_queue())

    run.verify("the search index starts not ready", lambda: db.search_index_ready() is False)
    db.set_search_index_ready(True)
    run.verify("readiness can be set", lambda: db.search_index_ready() is True)
    db.set_search_index_ready(False)
    run.verify("readiness can be cleared", lambda: db.search_index_ready() is False)

    drain()
    created = db.upload("Smoke Search App", ids['category_id'], 'Search Publisher', '1.0', 'Store.png', None, 0,
                        file=f"{PREFIX}.sis", description='Find **me**')['id']
    other = db.upload("Smoke Search Other", ids['category_id'], 'Search Publisher', '1.0', 'Store.png', None, 0,
                      file=f"{PREFIX}.sis")['id']
    run.verify("creating items queues them", lambda: set(search_queue()) == {created, other} or search_queue())
    entries = db.get_search_queue(10)
    run.verify("the queue is read in revision order with content IDs", lambda: (
        [entry['content_id'] for entry in entries] == [created, other]
        and entries[0]['revision'] < entries[1]['revision']) or entries)
    run.verify("the queue read is limited", lambda: len(db.get_search_queue(1)) == 1)

    first = search_queue()[created]
    write("UPDATE content SET title = 'Smoke Search App 2' WHERE id = %s", (created,))
    write("UPDATE content SET publisher = 'Search Publisher 2' WHERE id = %s", (created,))
    queue = search_queue()
    run.verify("changes to the same ID coalesce into one newer revision", lambda: (
        queue[created] > first and len(queue) == 2) or queue)
    db.acknowledge_search_queue([{'content_id': created, 'revision': first}])
    run.verify("acknowledging an old revision keeps the newer one", lambda: (
        search_queue().get(created) == queue[created]) or search_queue())
    db.acknowledge_search_queue([{'content_id': created, 'revision': queue[created]},
                                 {'content_id': other, 'revision': queue[other]}])
    run.verify("acknowledging the current revisions empties the queue", lambda: search_queue() == {} or search_queue())

    row = search_row(created)
    run.verify("the search row carries the public document fields", lambda: bool(
        row and row['title'] == 'Smoke Search App 2' and row['publisher'] == 'Search Publisher 2'
        and row['description'] == 'Find **me**' and row['platform_ids'] == [] and row['rating'] == 0
        and row['created_at'] and row['updated_at']) or row)

    with db.pool.connection() as connection, connection.cursor() as cursor:
        db.touch_content(cursor, [created])
    run.verify("a timestamp-only edit queues the item", lambda: set(search_queue()) == {created} or search_queue())
    run.verify("a timestamp-only edit moves the searchable updated_at", lambda: (
        search_row(created)['updated_at'] > row['updated_at']) or search_row(created))

    queued_after("inserting platforms queues the item", lambda: write(
        "INSERT INTO content_platforms (content_id, platform_id) SELECT %s, unnest(%s::text[])",
        (created, platforms[::-1])), [created])
    run.verify("search rows list platform IDs sorted", lambda: (
        search_row(created)['platform_ids'] == platforms) or search_row(created))
    queued_after("moving a platform row queues both items", lambda: write(
        "UPDATE content_platforms SET content_id = %s WHERE content_id = %s AND platform_id = %s",
        (other, created, platforms[0])), [created, other])
    queued_after("removing platforms queues the item", lambda: write(
        "DELETE FROM content_platforms WHERE content_id = %s", (created,)), [created])
    run.verify("an item without platforms has no platform IDs", lambda: (
        search_row(created)['platform_ids'] == []) or search_row(created))

    queued_after("a new rating queues the item", lambda: db.rate(4, created, rater), [created])
    queued_after("changing the stars queues the item", lambda: db.rate(5, created, rater), [created])
    queued_after("review text with the same stars leaves the queue alone",
                 lambda: db.rate(5, created, rater, review_text='Nice search'), [])
    queued_after("the same stars again leave the queue alone", lambda: db.rate(5, created, rater), [])
    db.rate(2, created, mover)
    run.verify("search rows carry the rounded rating", lambda: (
        search_row(created)['rating'] == 4) or search_row(created))
    queued_after("moving a rating queues both items", lambda: write(
        "UPDATE ratings SET content_id = %s WHERE content_id = %s AND user_id = %s",
        (other, created, mover)), [created, other])
    queued_after("removing a rating queues the item", lambda: db.unrate(created, rater), [created])
    run.verify("an unrated item has rating 0", lambda: search_row(created)['rating'] == 0 or search_row(created))

    queued_after("hiding an item queues it", lambda: db.set_content_visible(created, False), [created])
    run.verify("a hidden item has no search row", lambda: search_row(created) is None or search_row(created))
    queued_after("restoring an item queues it", lambda: db.set_content_visible(created, True), [created])
    run.verify("a restored item has a search row again", lambda: search_row(created) is not None)

    def rolled_back():
        try:
            with db.pool.connection() as connection, connection.cursor() as cursor:
                cursor.execute("UPDATE content SET title = 'Rolled back' WHERE id = %s", (created,))
                raise RuntimeError("roll back")
        except RuntimeError:
            pass
    queued_after("a rolled-back change queues nothing", rolled_back, [])

    batches, after = [], 0
    while batch := db.get_search_row_batch(after, 1):
        batches.append(batch[0]['id'])
        after = batch[0]['id']
    with db.pool.connection() as connection, connection.cursor() as cursor:
        cursor.execute("SELECT id FROM content WHERE visible ORDER BY id")
        public = [row['id'] for row in cursor.fetchall()]
    run.verify("batches page through every public item in ID order", lambda: (
        batches == public and ids['hidden_id'] not in batches and created in batches) or (batches, public))
    run.verify("search rows for several IDs skip hidden ones", lambda: (
        [row['id'] for row in db.get_search_rows([other, ids['hidden_id'], created])] == [created, other])
        or db.get_search_rows([other, ids['hidden_id'], created]))

    db.rate(3, other, rater)
    write("INSERT INTO content_platforms (content_id, platform_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
          (other, platforms[-1]))
    queued_after("deleting an item with platforms and ratings queues it", lambda: write(
        "DELETE FROM content WHERE id = %s", (other,)), [other])
    queued_after("deleting an item without relations queues it", lambda: write(
        "DELETE FROM content WHERE id = %s", (created,)), [created])
    run.verify("deleted items have no search rows", lambda: db.get_search_rows([created, other]) == [])

    write("DELETE FROM users WHERE id = ANY(%s)", ([rater, mover],))
    drain()


class FakeEngine:
    """A Meilisearch stand-in with MeiliClient's write, task and existence calls.

    A task runs when it is first polled after `delay` polls; `fail` maps an operation to the
    error code its tasks fail with, `hang` keeps every task processing, `on_poll` runs once
    at the next poll, `reachable=False` makes every call a connection error, and
    `refuse_key=True` makes it the engine's answer to a key it doesn't have.
    """

    def __init__(self, exists=True):
        self.exists = exists
        self.documents = {}
        self.settings = None
        self.tasks = {}
        self.calls = []
        self.delay = 0
        self.fail = {}
        self.hang = False
        self.on_poll = None
        self.reachable = True
        self.refuse_key = False
        self.missing_rejects_writes = True

    def _call(self, operation):
        if not self.reachable:
            raise search.SearchUnavailable('connection')
        if self.refuse_key:
            raise search.SearchUnavailable('invalid_api_key', 403)
        self.calls.append(operation)

    def _enqueue(self, operation, apply):
        task_id = len(self.tasks)
        self.tasks[task_id] = {'operation': operation, 'apply': apply, 'polls': 0, 'result': None}
        return task_id

    def _write(self, operation, apply):
        self._call(operation)
        if not self.exists and self.missing_rejects_writes:
            raise search.SearchUnavailable('index_not_found', 404)

        def checked():
            if not self.exists:
                raise LookupError
            apply()
        return self._enqueue(operation, checked)

    def replace_documents(self, documents):
        documents = list(documents)
        return self._write('replace', lambda: self.documents.update((d['id'], d) for d in documents))

    def delete_documents(self, content_ids):
        content_ids = list(content_ids)
        return self._write('delete', lambda: [self.documents.pop(i, None) for i in content_ids])

    def set_settings(self, settings):
        return self._write('settings', lambda: setattr(self, 'settings', settings))

    def create_index(self):
        self._call('create_index')

        def create():
            if self.exists:
                raise LookupError
            self.exists, self.documents, self.settings = True, {}, None
        return self._enqueue('create_index', create)

    def delete_index(self):
        self._call('delete_index')
        return self._enqueue('delete_index', lambda: setattr(self, 'exists', False))

    def index_exists(self):
        self._call('index_exists')
        return self.exists

    def get_task(self, task_id):
        self._call('get_task')
        task = self.tasks[task_id]
        task['polls'] += 1
        if self.on_poll:
            callback, self.on_poll = self.on_poll, None
            callback()
        if task['result'] is None:
            if self.hang or task['polls'] <= self.delay:
                return {'uid': task_id, 'status': 'processing'}
            code = self.fail.get(task['operation'])
            if code is None:
                try:
                    task['apply']()
                except LookupError:
                    code = 'index_not_found'
            task['result'] = {'status': 'failed', 'error': {'code': code, 'message': 'no'}} if code \
                else {'status': 'succeeded', 'error': None}
        return {'uid': task_id, **task['result']}


class FakeTime:
    def __init__(self):
        self.now = 1000.0
        self.sleeps = []

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def advisory_locks():
    with db.pool.connection() as connection, connection.cursor() as cursor:
        return execute(cursor, "SELECT count(*) AS n FROM pg_locks WHERE locktype = 'advisory'")['n']


def waiting_for_lock():
    with db.pool.connection() as connection, connection.cursor() as cursor:
        return execute(cursor, "SELECT count(*) AS n FROM pg_locks WHERE locktype = 'advisory' AND NOT granted")['n']


def raises(call, kind, code=None):
    """True if call raises kind (with that code, if given), else what happened."""
    try:
        result = call()
    except kind as error:
        return code is None or getattr(error, 'code', None) == code or f"code {getattr(error, 'code', None)!r}"
    except Exception as error:
        return f"raised {error!r}"
    return f"returned {result!r}"


def public_ids():
    with db.pool.connection() as connection, connection.cursor() as cursor:
        cursor.execute("SELECT id FROM content WHERE visible ORDER BY id")
        return {row['id'] for row in cursor.fetchall()}


def run_search_index_checks(run, ids):
    """The index writers: the worker's batches, rebuilds, the writer lock, status and the CLI."""
    clock = FakeTime()
    patches = [mock.patch.object(search_index, '_clock', clock.clock),
               mock.patch.object(search_index, '_sleep', clock.sleep)]
    for patch in patches:
        patch.start()
    created = []
    try:
        _run_search_index_checks(run, ids, clock, created)
    finally:
        for patch in patches:
            patch.stop()
        with db.pool.connection() as connection, connection.cursor() as cursor:
            cursor.execute("DELETE FROM content WHERE id = ANY(%s)", (created,))
        db.acknowledge_search_queue(db.get_search_queue(1000))
        db.set_search_index_ready(False)


def _run_search_index_checks(run, ids, clock, created):
    def write(query, params=()):
        with db.pool.connection() as connection, connection.cursor() as cursor:
            cursor.execute(query, params)

    def new_item(title):
        content_id = db.upload(title, ids['category_id'], 'Index Publisher', '1.0', 'Store.png', None, 0,
                               file=f"{PREFIX}.sis", description='Indexed *text*')['id']
        created.append(content_id)
        return content_id

    def retitle(content_id, title):
        write("UPDATE content SET title = %s WHERE id = %s", (title, content_id))

    def indexed_title(engine, content_id):
        document = engine.documents.get(content_id)
        return document and document['title']

    db.acknowledge_search_queue(db.get_search_queue(1000))
    engine = FakeEngine(exists=False)

    # The writer lock: one index writer at a time, released on every exit.
    run.verify("no advisory lock is held before the writers run", lambda: advisory_locks() == 0 or advisory_locks())
    with search_index.writer_lock():
        run.verify("the worker refuses to write while another writer holds the lock", lambda: raises(
            lambda: search_index.sync_once(engine), search_index.WriterBusy))
        # The rebuild's wait is PostgreSQL's lock_timeout, in real time.
        with mock.patch.object(search_index, 'LOCK_WAIT', 0.2):
            run.verify("a rebuild gives up while another writer holds the lock", lambda: raises(
                lambda: search_index.rebuild(engine), search_index.WriterBusy))
        run.verify("a writer that gave up touched neither the engine nor readiness", lambda: (
            engine.calls == [] and db.search_index_ready() is False) or engine.calls)
    run.verify("the writer lock is released on exit", lambda: advisory_locks() == 0 or advisory_locks())

    # A rebuild waiting for the lock is next: a busy worker's later tries fail until it has had it.
    waited = []
    with search_index.writer_lock():
        def rebuild_waits():
            with search_index.writer_lock(wait=30):
                waited.append(True)
        waiter = threading.Thread(target=rebuild_waits)
        waiter.start()
        deadline = time.monotonic() + 10
        while waiting_for_lock() == 0 and time.monotonic() < deadline:
            time.sleep(0.01)
        run.verify("a rebuild queues for the lock", lambda: waiting_for_lock() == 1 or waiting_for_lock())
        run.verify("the worker can't take the lock while a rebuild waits for it", lambda: raises(
            lambda: search_index.sync_once(engine), search_index.WriterBusy))
    waiter.join(10)
    run.verify("the waiting rebuild gets the lock once it is released", lambda: (
        waited == [True] and advisory_locks() == 0) or (waited, advisory_locks()))

    # A rebuild that fails after readiness goes false leaves it false, and a rerun finishes.
    before = new_item("Smoke Index Queued")
    db.set_search_index_ready(True)
    engine.fail = {'settings': 'invalid_settings'}
    run.verify("a failing rebuild raises", lambda: raises(lambda: search_index.rebuild(engine),
                                                          search.SearchUnavailable, 'invalid_settings'))
    run.verify("an interrupted rebuild leaves the index not ready", lambda: db.search_index_ready() is False)
    run.verify("a failed rebuild releases the writer lock", lambda: advisory_locks() == 0 or advisory_locks())
    run.verify("an interrupted rebuild leaves the queue alone", lambda: (
        before in search_queue()) or search_queue())
    run.verify("the worker writes nothing while the index is not ready", lambda: (
        search_index.sync_once(engine) == 0 and before in search_queue()) or search_queue())

    engine.fail = {}
    engine.calls.clear()
    holder = []

    def lock_held():
        holder.append(raises(lambda: search_index.writer_lock().__enter__(), search_index.WriterBusy))
    engine.on_poll = lock_held
    search_index.rebuild(engine)
    run.verify("a rebuild holds the writer lock while it waits on tasks", lambda: holder == [True] or holder)
    run.verify("a rerun rebuild deletes the old index first and recreates it", lambda: (
        engine.calls.index('delete_index') < engine.calls.index('create_index')) or engine.calls)
    run.verify("a rebuild applies the index settings", lambda: (
        engine.settings == search.INDEX_SETTINGS) or engine.settings)
    run.verify("a rebuild indexes every public item and nothing else", lambda: (
        set(engine.documents) == public_ids() and ids['hidden_id'] not in engine.documents)
        or (sorted(engine.documents), sorted(public_ids())))
    run.verify("rebuilt documents are made from the search rows", lambda: (
        engine.documents[before] == search.make_document(search_row(before))) or engine.documents.get(before))
    run.verify("a rebuild catches up the queue and marks the index ready", lambda: (
        db.search_index_ready() is True and search_queue() == {}) or search_queue())

    # Changes made during the scan are replayed by the catch-up pass.
    during = new_item("Smoke Index During")
    db.acknowledge_search_queue(db.get_search_queue(1000))
    original = db.get_search_row_batch

    def batch_then_change(after_id, limit):
        rows = original(after_id, limit)
        if after_id in (None, 0):
            retitle(during, "Smoke Index Changed Mid-Scan")
        return rows
    with mock.patch.object(db, 'get_search_row_batch', side_effect=batch_then_change):
        search_index.rebuild(engine)
    run.verify("a change during the scan is caught up before readiness", lambda: (
        indexed_title(engine, during) == "Smoke Index Changed Mid-Scan" and search_queue() == {}
        and db.search_index_ready() is True) or indexed_title(engine, during))

    # A catch-up that runs out of time still restores readiness and leaves the backlog.
    late = new_item("Smoke Index Late")
    with mock.patch.object(search_index, 'CATCH_UP_SECONDS', 0):
        search_index.rebuild(engine)
    status = search_index.get_status(engine)
    run.verify("a catch-up out of time marks the index ready", lambda: db.search_index_ready() is True)
    run.verify("a catch-up out of time leaves the backlog queued", lambda: late in search_queue() or search_queue())
    run.verify("status reports the backlog", lambda: (
        status['ready'] is True and status['engine_reachable'] is True and status['index_exists'] is True
        and status['queued'] == 1 and isinstance(status['oldest_queued_seconds'], (int, float))) or status)
    run.verify("the worker clears the backlog", lambda: (
        search_index.sync_once(engine) == 1 and search_queue() == {}
        and indexed_title(engine, late) == "Smoke Index Late") or search_queue())
    run.verify("an empty queue syncs nothing", lambda: search_index.sync_once(engine) == 0)

    # A task that finishes after several polls.
    item = new_item("Smoke Index Item")
    engine.delay = 3
    holder.clear()
    engine.on_poll = lock_held
    run.verify("a delayed task is waited for and the batch acknowledged", lambda: (
        search_index.sync_once(engine) == 1 and search_queue() == {}
        and indexed_title(engine, item) == "Smoke Index Item") or search_queue())
    run.verify("the worker holds the writer lock during a batch", lambda: holder == [True] or holder)
    run.verify("the lock is released between batches", lambda: advisory_locks() == 0 or advisory_locks())
    engine.delay = 0

    # A failed task acknowledges nothing; the next attempt replays the current state.
    retitle(item, "Smoke Index Failed")
    engine.fail = {'replace': 'internal'}
    run.verify("a failed task raises its error code", lambda: raises(
        lambda: search_index.sync_once(engine), search.SearchUnavailable, 'internal'))
    run.verify("a failed task acknowledges nothing", lambda: (
        item in search_queue() and indexed_title(engine, item) == "Smoke Index Item") or search_queue())
    run.verify("a failed task leaves the index ready", lambda: db.search_index_ready() is True)
    engine.fail = {}
    retitle(item, "Smoke Index Retried")
    run.verify("a retry writes the current state", lambda: (
        search_index.sync_once(engine) == 1 and indexed_title(engine, item) == "Smoke Index Retried"
        and search_queue() == {}) or indexed_title(engine, item))

    # A task that never finishes times out after a minute without acknowledging.
    retitle(item, "Smoke Index Timeout")
    engine.hang = True
    started = clock.now
    run.verify("a task that never finishes times out", lambda: raises(
        lambda: search_index.sync_once(engine), search.SearchUnavailable, 'task_timeout'))
    run.verify("the task wait lasts the polling deadline", lambda: (
        search_index.TASK_SECONDS <= clock.now - started < search_index.TASK_SECONDS + 5) or clock.now - started)
    run.verify("a timed-out batch stays queued", lambda: item in search_queue() or search_queue())
    engine.hang = False
    replaced = engine.calls.count('replace')
    run.verify("the next attempt (or a restarted worker) replays the batch", lambda: (
        search_index.sync_once(engine) == 1 and engine.calls.count('replace') == replaced + 1
        and indexed_title(engine, item) == "Smoke Index Timeout" and search_queue() == {}) or search_queue())

    # An acknowledgement lost after the engine applied the batch: the batch is sent again.
    retitle(item, "Smoke Index Lost Ack")
    with mock.patch.object(db, 'acknowledge_search_queue', side_effect=OperationalError("lost")):
        run.verify("a lost acknowledgement raises", lambda: raises(
            lambda: search_index.sync_once(engine), OperationalError))
    run.verify("a lost acknowledgement keeps the entries", lambda: item in search_queue() or search_queue())
    replaced = engine.calls.count('replace')
    run.verify("the entries are replayed after a lost acknowledgement", lambda: (
        search_index.sync_once(engine) == 1 and engine.calls.count('replace') == replaced + 1
        and search_queue() == {}) or search_queue())

    # An edit committed while a write is in flight stays queued and wins next time.
    retitle(item, "Smoke Index Before")
    engine.on_poll = lambda: retitle(item, "Smoke Index Concurrent")
    run.verify("a batch with a concurrent edit is written", lambda: (
        search_index.sync_once(engine) == 1 and indexed_title(engine, item) == "Smoke Index Before")
        or indexed_title(engine, item))
    run.verify("the concurrent edit stays queued", lambda: item in search_queue() or search_queue())
    run.verify("the concurrent edit wins on the next batch", lambda: (
        search_index.sync_once(engine) == 1 and indexed_title(engine, item) == "Smoke Index Concurrent"
        and search_queue() == {}) or indexed_title(engine, item))

    # Hidden and deleted items are deleted from the index.
    db.set_content_visible(item, False)
    gone = new_item("Smoke Index Gone")
    write("DELETE FROM content WHERE id = %s", (gone,))
    replaced = engine.calls.count('replace')
    run.verify("hidden and deleted items are deleted from the index", lambda: (
        search_index.sync_once(engine) == 2 and item not in engine.documents and gone not in engine.documents
        and engine.calls.count('replace') == replaced and search_queue() == {}) or sorted(engine.documents))
    db.set_content_visible(item, True)
    search_index.sync_once(engine)
    run.verify("batches are limited to batch_size", lambda: (
        retitle(item, "a") or retitle(late, "b") or search_index.sync_once(engine, batch_size=1) == 1)
        and len(search_queue()) == 1 or search_queue())
    search_index.sync_once(engine)

    # A missing index: the worker can't recreate it, so readiness goes false until a rebuild.
    retitle(item, "Smoke Index Missing")
    engine.exists = False
    run.verify("a write rejected with index_not_found raises", lambda: raises(
        lambda: search_index.sync_once(engine), search.SearchUnavailable, 'index_not_found'))
    run.verify("a missing index marks the index not ready", lambda: db.search_index_ready() is False)
    run.verify("a missing index acknowledges nothing", lambda: item in search_queue() or search_queue())
    search_index.rebuild(engine)
    retitle(item, "Smoke Index Missing Task")
    engine.exists, engine.missing_rejects_writes = False, False
    run.verify("a write task failing with index_not_found raises", lambda: raises(
        lambda: search_index.sync_once(engine), search.SearchUnavailable, 'index_not_found'))
    run.verify("a failed write task on a missing index marks it not ready", lambda: (
        db.search_index_ready() is False and item in search_queue()) or search_queue())
    engine.missing_rejects_writes = True
    search_index.rebuild(engine)
    db.set_search_index_ready(True)
    engine.exists = False
    run.verify("the worker's existence check marks a missing index not ready", lambda: (
        search_index.check_index(engine) is False and db.search_index_ready() is False) or db.search_index_ready())
    search_index.rebuild(engine)

    # Status.
    engine.reachable = False
    status = search_index.get_status(engine)
    run.verify("status reports an unreachable engine", lambda: (
        status['engine_reachable'] is False and status['index_exists'] is None and status['ready'] is True
        and status['queued'] == 0 and status['oldest_queued_seconds'] is None
        and status['key_refused'] is False) or status)
    engine.reachable = True
    engine.refuse_key = True
    status = search_index.get_status(engine)
    run.verify("status reports a refused key apart from an unreachable engine", lambda: (
        status['engine_reachable'] is True and status['key_refused'] is True
        and status['engine_error'] == 'invalid_api_key' and status['index_exists'] is None) or status)
    engine.refuse_key = False

    # The worker loop: idle polls and exponential retries.
    stops = iter([False] * 7 + [True])
    engine.fail = {'replace': 'internal'}
    retitle(item, "Smoke Index Loop")
    clock.sleeps.clear()
    connects = []

    def counted_connect():
        connects.append(original_connect())
        return connects[-1]
    original_connect = db.connect_search_writer
    with run_logs() as logs, mock.patch.object(db, 'connect_search_writer', side_effect=counted_connect):
        search_index.run(engine, stop=lambda: next(stops))
    run.verify("the worker keeps one lock connection across batches and closes it on exit", lambda: (
        len(connects) == 1 and connects[0].closed) or connects)
    run.verify("failures back off exponentially up to a minute", lambda: (
        clock.sleeps == [2, 4, 8, 16, 32, 60, 60]) or clock.sleeps)
    run.verify("a failure is logged with operation, task, code and delay", lambda: any(
        'replace' in line and 'task' in line and 'internal' in line and '2' in line for line in logs)
        or logs)
    engine.fail = {}
    stops = iter([False] * 3 + [True])
    clock.sleeps.clear()
    search_index.run(engine, stop=lambda: next(stops))
    run.verify("a success resets the delay and an empty queue polls every two seconds", lambda: (
        clock.sleeps == [2, 2] and search_queue() == {}) or clock.sleeps)

    # With the rebuild key, the worker rebuilds an index that isn't ready, unless a rebuild holds the lock.
    db.set_search_index_ready(False)
    engine.exists = False
    retitle(item, "Smoke Index Self Rebuild")
    with search_index.writer_lock():
        stops = iter([False, True])
        search_index.run(engine, rebuild_client=engine, stop=lambda: next(stops))
    run.verify("the worker leaves the index to a rebuild that holds the lock", lambda: (
        db.search_index_ready() is False and engine.exists is False) or db.search_index_ready())
    stops = iter([False, False, True])
    clock.sleeps.clear()
    with run_logs() as logs:
        search_index.run(engine, rebuild_client=engine, stop=lambda: next(stops))
    run.verify("the worker rebuilds an index that isn't ready, then syncs", lambda: (
        db.search_index_ready() is True and indexed_title(engine, item) == "Smoke Index Self Rebuild"
        and search_queue() == {} and clock.sleeps == [2] and any('rebuilding' in line for line in logs))
        or (clock.sleeps, logs))

    # A lost lock connection: the attempt fails as a database error and the next one reconnects.
    connects.clear()
    calls = iter(range(100))

    def stop_after_losing_connection():
        call = next(calls)
        if call == 1:
            retitle(item, "Smoke Index Reconnect")
            write("SELECT pg_terminate_backend(%s)", (connects[0].info.backend_pid,))
        return call >= 4
    with run_logs() as logs, mock.patch.object(db, 'connect_search_writer', side_effect=counted_connect):
        search_index.run(engine, stop=stop_after_losing_connection)
    run.verify("the worker reconnects after losing its lock connection", lambda: (
        len(connects) == 2 and all(connection.closed for connection in connects)
        and any('database error' in line for line in logs)
        and indexed_title(engine, item) == "Smoke Index Reconnect" and search_queue() == {}) or (connects, logs))

    # The CLI.
    runner = app.test_cli_runner()
    result = runner.invoke(args=['search-index', '--help'])
    run.verify("search-index lists its commands", lambda: (
        result.exit_code == 0 and all(name in result.output for name in ('run', 'rebuild', 'status')))
        or result.output)
    with mock.patch.object(cli.search, 'client_for', return_value=engine) as client_for:
        result = runner.invoke(args=['search-index', 'status'])
        run.verify("search-index status prints the state", lambda: (
            result.exit_code == 0 and 'queued' in result.output and client_for.call_args[0][0] == 'index')
            or result.output)
        engine.reachable = False
        result = runner.invoke(args=['search-index', 'status'])
        run.verify("search-index status fails when the engine is unreachable", lambda: (
            result.exit_code != 0 and 'engine: unreachable (connection)' in result.output) or result.output)
        engine.reachable = True
        engine.refuse_key = True
        result = runner.invoke(args=['search-index', 'status'])
        run.verify("search-index status names a refused key", lambda: (
            result.exit_code != 0 and 'engine: refused MEILISEARCH_INDEX_KEY (invalid_api_key)' in result.output
            and 'recreate the keys' in result.output) or result.output)
        engine.refuse_key = False
        engine.fail = {'create_index': 'internal'}
        result = runner.invoke(args=['search-index', 'rebuild'])
        run.verify("a failed search-index rebuild exits nonzero", lambda: (
            result.exit_code != 0 and client_for.call_args[0][0] == 'rebuild') or result.output)
        engine.fail = {}
        result = runner.invoke(args=['search-index', 'rebuild'])
        run.verify("search-index rebuild succeeds", lambda: (
            result.exit_code == 0 and db.search_index_ready() is True) or result.output)
    with mock.patch.dict(cli.SEARCH, url=None):
        result = runner.invoke(args=['search-index', 'status'])
        run.verify("search-index without MEILISEARCH_URL exits nonzero and says why", lambda: (
            result.exit_code != 0 and 'MEILISEARCH_URL' in result.output) or result.output)


class FakeSearch:
    """The web's search client: answers search_ids from `pages` ({page offset: ids}) and `total`,
    records each call, and raises SearchUnavailable(`down`) when `down` is set."""

    def __init__(self):
        self.pages = {}
        self.total = 0
        self.down = None
        self.calls = []

    def search_ids(self, query, *, offset, limit, platform_id, sort, order):
        self.calls.append({'query': query, 'offset': offset, 'limit': limit, 'platform_id': platform_id,
                           'sort': sort, 'order': order})
        if self.down:
            raise search.SearchUnavailable(self.down)
        ids = self.pages.get(offset, [])[:limit]
        return ids, self.total


NOTICE = "Ranked search is unavailable right now"


def body_order(response, *texts):
    """True if every text is in the response body, in this order, else what's wrong."""
    body = response.get_data(as_text=True)
    positions = [body.find(str(escape(text))) for text in texts]
    if -1 in positions:
        return f"missing {[text for text, at in zip(texts, positions) if at == -1]}"
    return positions == sorted(positions) or f"order {positions}"


def run_web_search_checks(run, ids):
    """The web search page: ranked results from the engine, hydrated from PostgreSQL, the UID
    lookup and the fallback to the title search."""
    created = []
    other_platform = 'smokeother'
    selected = config['platforms']['client'][0]

    def write(query, params=()):
        with db.pool.connection() as connection, connection.cursor() as cursor:
            cursor.execute(query, params)

    def new_item(title, platforms=None, uid=None):
        content_id = db.upload(title, ids['category_id'], 'Smoke Publisher', '1.0', 'Store.png', None, 0,
                               file=f"{PREFIX}.sis", uid=uid, platforms=platforms)['id']
        created.append(content_id)
        return content_id

    write("INSERT INTO platforms (id, name) VALUES (%s, 'Smoke other platform')", (other_platform,))
    try:
        neutral = new_item("Smoke Neutral")
        elsewhere = new_item("Smoke Elsewhere", platforms=[other_platform], uid='0xE0000003')
        deleted = new_item("Smoke Deleted")
        write("DELETE FROM content WHERE id = %s", (deleted,))
        # One page holds every match, except where a check sets its own page size.
        with mock.patch.dict(config, per_page=100):
            _run_web_search_checks(run, ids, neutral, elsewhere, deleted, selected)
    finally:
        with db.pool.connection() as connection, connection.cursor() as cursor:
            cursor.execute("DELETE FROM content WHERE id = ANY(%s)", (created,))
            cursor.execute("DELETE FROM platforms WHERE id = %s", (other_platform,))
        db.acknowledge_search_queue(db.get_search_queue(1000))
        db.set_search_index_ready(False)


def _run_web_search_checks(run, ids, neutral, elsewhere, deleted, selected):
    content_id, hidden_id = ids['content_id'], ids['hidden_id']
    engine = FakeSearch()
    # Other checks leave items titled "Smoke Hidden Approval" and so on: look for the link.
    hidden_link = f'/item/{hidden_id}"'
    relevance = '<option value="relevance" selected="selected">Relevance</option>'
    updated = '<option value="updated_at" selected="selected">Updated</option>'

    def configured():
        return mock.patch.object(search, 'web_client', return_value=engine)

    def answer(pages, total):
        engine.pages, engine.total, engine.down = pages, total, None
        engine.calls.clear()

    # Without an engine: the title search, its Updated default and no Relevance choice.
    with app.test_client() as client:
        run.check(client, 'GET', '/search?query=smoke+test', 200, contains=[TITLE, updated],
                  lacks=['value="relevance"', NOTICE, hidden_link])
        run.check(client, 'GET', '/search?query=Smoke&sort=title&order=1', 200,
                  contains='<option value="title" selected="selected">Title</option>', lacks=NOTICE)
        response = client.get('/search?query=Smoke&sort=title&order=1')
        run.verify("the title search sorts by title without an engine", lambda: body_order(
            response, "Smoke Elsewhere", "Smoke Neutral", TITLE))
        run.check(client, 'GET', '/search?query=%20%20', 200, contains='<h1>Search</h1>', lacks='Search results')
        run.check(client, 'GET', '/search?query=' + 'a' * 201, 400, contains='200 characters')
        run.check(client, 'GET', '/search?query=%20' + 'a' * 200 + '%20', 200, lacks='200 characters')
        run.check(client, 'GET', '/search?query=%20%3Cb%3ESmoke%3C/b%3E%20', 200,
                  contains='value="&lt;b&gt;Smoke&lt;/b&gt;"', lacks='<b>Smoke</b>')

    # Ranked search on, but its key not written yet: the title search with the notice, and the
    # missing key isn't kept.
    db.set_search_index_ready(True)
    with mock.patch.dict(cli.SEARCH, url="http://search.invalid:7700", search_key=None,
                         search_key_file="/nonexistent/search.key"), \
            mock.patch.object(search, '_web_client', None), app.test_client() as client:
        run.check(client, 'GET', '/search?query=smoke+test', 200, contains=[TITLE, NOTICE, updated])
        run.verify("a missing search key isn't kept", lambda: search._web_client is None)

    with configured(), app.test_client() as client:
        # Ranked: Relevance by default, rows in the engine's order, from the database.
        answer({0: [neutral, content_id]}, 2)
        response = run.check(client, 'GET', '/search?query=%20smoke%20', 200, contains=[relevance, TITLE],
                             lacks=NOTICE)
        run.verify("ranked results keep the engine's order", lambda: body_order(response, "Smoke Neutral", TITLE))
        run.verify("the engine gets the trimmed query, Relevance and no platform", lambda: (
            engine.calls[0]['query'] == 'smoke' and engine.calls[0]['sort'] in (None, 'relevance')
            and engine.calls[0]['platform_id'] is None) or engine.calls)
        answer({0: []}, 0)
        run.check(client, 'GET', '/search?query=zzzz', 200, contains='No results found', lacks=NOTICE)
        run.verify("an empty engine answer is a ranked result", lambda: len(engine.calls) == 1 or engine.calls)

        # Explicit sorts go to the engine and stay in the pagination links; Reset drops them.
        with mock.patch.dict(config, per_page=1):
            answer({0: [neutral], 1: [content_id]}, 2)
            run.check(client, 'GET', '/search?query=Smoke&sort=title&order=1', 200, contains=[
                '<option value="title" selected="selected">Title</option>',
                '<option value="1" selected="selected">Ascending</option>',
                '/search?query=Smoke&amp;page=2&amp;sort=title&amp;order=1',
                'href="/search?query=Smoke" class="linkButton">Reset</a>'], lacks=NOTICE)
            run.verify("an explicit sort reaches the engine", lambda: (
                engine.calls[0]['sort'] == 'title' and engine.calls[0]['order'] == 'ASC') or engine.calls)
            run.check(client, 'GET', '/search?query=Smoke&page=2', 200, contains=[TITLE, relevance],
                      lacks="Smoke Neutral")
            run.verify("page two asks the engine for offset one", lambda: (
                engine.calls[-1]['offset'] == 1 and engine.calls[-1]['limit'] == 1) or engine.calls)
            run.check(client, 'GET', '/search?query=Smoke&page=9', 302, location='page=2')
            run.check(client, 'GET', '/search?query=Smoke&page=0', 302, location='page=1')
            run.check(client, 'GET', '/search?query=Smoke&sort=bogus', 200, contains=relevance)
            run.verify("an unknown sort is not sent to the engine", lambda: (
                engine.calls[-1]['sort'] in (None, 'relevance')) or engine.calls)

        # Stale hits: a hidden, deleted or wrong-platform ID makes the whole page fall back.
        for label, stale in (('hidden', hidden_id), ('deleted', deleted)):
            answer({0: [content_id, stale]}, 2)
            run.check(client, 'GET', '/search?query=Smoke', 200, contains=[NOTICE, TITLE], lacks=hidden_link)
            run.verify(f"a {label} hit falls back to the title search", lambda: (
                len(engine.calls) == 1) or engine.calls)

        # The exact UID lookup: no engine, the public filters, nothing else on a miss.
        answer({0: [neutral]}, 1)
        run.check(client, 'GET', '/search?query=0xe0000001', 200, contains=TITLE, lacks=[NOTICE, "Smoke Neutral"])
        run.check(client, 'GET', '/search?query=0xE0000002', 200, contains='No results found',
                  lacks=[hidden_link, NOTICE])
        run.check(client, 'GET', '/search?query=0xE00000FF', 200, contains='No results found',
                  lacks=["Smoke Neutral", NOTICE])
        run.check(client, 'GET', '/search?query=0xE0000003', 200, contains="Smoke Elsewhere")
        run.verify("a UID query never asks the engine", lambda: engine.calls == [] or engine.calls)

        # A selected platform: filtered in the engine and again in the database.
        client.get('/platforms')  # a form page, which gives the session its CSRF token
        client.post('/platforms', data={'platform_id': selected, 'csrf_token': csrf_token(client)})
        answer({0: [neutral]}, 1)
        run.check(client, 'GET', '/search?query=Smoke', 200, contains="Smoke Neutral", lacks=NOTICE)
        run.verify("the engine filters on the selected platform", lambda: (
            engine.calls[0]['platform_id'] == selected) or engine.calls)
        answer({0: [content_id, elsewhere]}, 2)
        run.check(client, 'GET', '/search?query=Smoke', 200, contains=[NOTICE, TITLE], lacks="Smoke Elsewhere")
        run.check(client, 'GET', '/search?query=0xE0000003', 200, contains='No results found',
                  lacks="Smoke Elsewhere")
        engine.down = 'connection'
        run.check(client, 'GET', '/search?query=0xE0000003', 200, contains='No results found',
                  lacks=["Smoke Elsewhere", NOTICE])
        run.check(client, 'GET', '/search?query=0xE0000001', 200, contains=TITLE, lacks=NOTICE)
        client.post('/platforms', data={'platform_id': '', 'csrf_token': csrf_token(client)})

        # An outage: the title search with a notice, Updated for Relevance, explicit sorts kept.
        engine.down = 'timeout'
        response = run.check(client, 'GET', '/search?query=Smoke', 200, contains=[NOTICE, TITLE, updated],
                             lacks=[hidden_link, relevance])
        run.check(client, 'GET', '/search?query=Smoke&sort=relevance', 200, contains=[NOTICE, updated],
                  lacks=relevance)
        run.check(client, 'GET', '/search?query=Smoke&sort=title&order=1', 200, contains=NOTICE)
        response = client.get('/search?query=Smoke&sort=title&order=1')
        run.verify("the fallback keeps an explicit sort", lambda: body_order(
            response, "Smoke Elsewhere", "Smoke Neutral", TITLE))
        db.set_search_index_ready(False)
        answer({0: [neutral]}, 1)
        run.check(client, 'GET', '/search?query=Smoke', 200, contains=[NOTICE, TITLE])
        run.verify("an index that isn't ready is not searched", lambda: engine.calls == [] or engine.calls)
        db.set_search_index_ready(True)

        # The other searches keep matching titles in the database.
        answer({0: [neutral]}, 1)
        run.check(client, 'GET', '/api/v1/content?q=smoke%20test', 200, api=True, contains=TITLE)
        run.check(client, 'GET', '/applist.php?search=smoke%20test', 200, contains=TITLE, xml=True)
    with configured(), app.test_client() as admin:
        login(run, admin, ADMIN_EMAIL, ADMIN_PASSWORD)
        run.check(admin, 'GET', '/admin/content?q=smoke+test', 200, contains=TITLE)
    run.verify("the API, client XML and admin searches never ask the engine", lambda: (
        engine.calls == []) or engine.calls)


@contextmanager
def run_logs():
    """Capture search_index's log lines."""
    lines = []

    class Handler(logging.Handler):
        def emit(self, record):
            lines.append(record.getMessage())
    handler = Handler()
    logger = logging.getLogger('wunderland.search_index')
    logger.addHandler(handler)
    try:
        yield lines
    finally:
        logger.removeHandler(handler)


def csrf_token(client):
    with client.session_transaction() as session:
        return session.get('csrf_token')


def run_checks(ids):
    content_id = ids['content_id']
    news_id = ids['news_id']
    run = Runner()

    # Logged-out web pages.
    with app.test_client() as client:
        run.check(client, 'GET', '/', 301, location='/home')
        # The home page: the newest news post above the newest content of every type.
        run.check(client, 'GET', '/home', 200, contains=[NEWS_TITLE, TITLE, 'Applications • Utilities', '/news"'],
                  lacks=HIDDEN_TITLE)
        run.check(client, 'GET', '/home?page=0', 302)
        run.check(client, 'GET', '/home?page=99', 302)
        run.check(client, 'GET', '/news', 200, contains=[NEWS_TITLE, '<title>News • '], lacks=TITLE)
        run.check(client, 'GET', '/news?page=0', 302)
        run.check(client, 'GET', '/news?page=99', 302)
        run.check(client, 'GET', '/content/apps', 200, contains=TITLE)
        run.check(client, 'GET', f"/content/apps?category_id={ids['category_id']}", 200,
                  contains=[TITLE, 'Applications • Utilities • ', 'content="Utilities applications"'])
        run.check(client, 'GET', '/content/apps?sort=title&order=1', 200, contains=TITLE)
        run.check(client, 'GET', '/content/apps?sort=bogus', 200, contains=TITLE)
        run.check(client, 'GET', '/content/games', 200)
        run.check(client, 'GET', '/content/nonexistent', 404)
        run.check(client, 'GET', '/content/nonexistent/browse', 404)
        run.check(client, 'GET', '/content/apps/browse', 200, contains='Utilities')
        item_page_title = f'{TITLE} • Applications • Wunderland Store'
        run.check(client, 'GET', f'/item/{content_id}', 200, contains=[
            TITLE, 'Line one<br/>Line two', f'<title>{item_page_title}</title>',
            f'<meta property="og:title" content="{item_page_title}"/>', 'content="Line one Line two"'])
        # Listing args on a page that isn't a listing stay out of its canonical URL.
        run.check(client, 'GET', f'/item/{content_id}?page=3&category_id=9', 200,
                  contains=['rel="canonical" href="https://', f'/item/{content_id}"/>'])
        run.check(client, 'GET', '/home?page=1&sort=title', 200, contains='/home"/>')
        run.check(client, 'GET', '/item/999999', 404)
        run.check(client, 'GET', f'/content/{content_id}/images', 200, contains=f'{PREFIX}1.jpg')
        run.check(client, 'GET', f'/content/{content_id}/rate', 302, location='/login')
        run.check(client, 'GET', '/search', 200)
        run.check(client, 'GET', '/search?query=Smoke', 200, contains=[TITLE, 'noindex'])
        run.check(client, 'GET', '/search?query=nothing-matches-this', 200)
        run.check(client, 'GET', '/platforms', 200)
        run.check(client, 'POST', '/platforms', 302, data={
            'platform_id': config['platforms']['client'][0], 'csrf_token': csrf_token(client)})
        run.check(client, 'GET', '/content/apps', 200, contains=TITLE)
        run.check(client, 'POST', '/platforms', 302, data={'platform_id': ''})  # no CSRF token
        run.check(client, 'GET', '/download', 200)
        # The legal pages print the contact details from the config, and every footer links to them.
        legal = config['legal']
        for path, title in (('/terms', 'Terms of use'), ('/privacy', 'Privacy policy'),
                            ('/copyright', 'Copyright and takedowns')):
            run.check(client, 'GET', path, 200, contains=[
                f'<title>{title} • ', str(escape(legal['operator'])), f'mailto:{legal["email"]}', 'Last updated',
                '/terms">Terms</a>', '/privacy">Privacy</a>', '/copyright">Copyright</a>'])
        run.check(client, 'GET', '/terms', 200, contains=f"law of {escape(legal['country'])}")
        run.check(client, 'GET', '/privacy', 200, contains=['no tracking', 'Any signed-in user can write a review'])
        run.check(client, 'GET', f'/item/{content_id}', 200, contains=[
            f'href="mailto:{legal["email"]}?subject=Report%3A%20item%20{content_id}%2C%20Smoke%20Test%20App&amp;body=',
            f'%2Fitem%2F{content_id}%0A%0A'])
        run.check(client, 'GET', '/register', 200, contains='/terms">terms of use</a>')
        run.check(client, 'GET', '/feed.xml', 200, contains=NEWS_TITLE, xml=True)
        run.check(client, 'GET', f'/news/{news_id}', 200,
                  contains=['Smoke test news body.', f'<title>{NEWS_TITLE} • ', 'content="Smoke test news body.'])
        run.check(client, 'GET', '/news/999999', 404)
        run.check(client, 'GET', '/login', 200)
        run.check(client, 'GET', '/register', 200)
        run.check(client, 'GET', '/profile', 302, location='/login')
        run.check(client, 'GET', '/content/upload', 302)
        run.check(client, 'GET', '/confirm/not-a-real-token', 200)
        run.verify('padded google_site_verification is trimmed', check_verification_token_trimmed)
        run.check(client, 'GET', '/robots.txt', 200,
                  contains=['Disallow: /StoreData/', 'Disallow: /admin/', 'Disallow: /submissions', 'Sitemap: https://']
                  if config['allow_indexing'] else 'Disallow: /')
        if config['allow_indexing']:
            with mock.patch.object(helpers, 'CANONICAL_URL', urlsplit('https://shop.example/store/')):
                run.check(client, 'GET', '/robots.txt', 200, contains=[
                    'Disallow: /store/StoreData/', 'Disallow: /store/api/', 'Disallow: /store/content/upload',
                    'Disallow: /store/admin/', 'Disallow: /store/submissions',
                    'Sitemap: https://shop.example/store/sitemap.xml'], lacks='Disallow: /StoreData/')
        run.check(client, 'GET', '/sitemap.xml', 200, xml=True, contains=[
            '/home</loc>', '/content/apps</loc>', f"/content/apps?category_id={ids['category_id']}</loc>",
            f'/item/{content_id}</loc>', f'/content/{content_id}/images</loc>', f'/news/{news_id}</loc>',
            '/news</loc>', '/terms</loc>', '/privacy</loc>', '/copyright</loc>', '<lastmod>'],
                  lacks='/content/games</loc>')  # the seed data has no games
        run.check(client, 'GET', '/static/css/style.css', 200, contains=[
            '.contentList tr.contentItem > .contentType:first-child', 'margin: 5px 5px 5px 0'])
        run.check(client, 'GET', f'/static/content/icons/{PREFIX}.png', 200, contains='PNG')
        # Phones choose the installer by Content-Type, so these must not depend on the host's /etc/mime.types.
        for extension, mime_type in [('sis', 'application/vnd.symbian.install'), ('sisx', 'x-epoc/x-sisx-app'),
                                     ('jar', 'application/java-archive'),
                                     ('jad', 'text/vnd.sun.j2me.app-descriptor; charset=utf-8')]:
            run.check(client, 'GET', f'/static/content/files/{PREFIX}.{extension}', 200,
                      contains=f'not a real {extension} file', headers={'Content-Type': mime_type})
        run.check(client, 'GET', '/static/content/icons/missing.png', 404)
        run.check(client, 'GET', '/no/such/page', 404)
        run.check(client, 'GET', '/healthz', 200, contains='ok')
        run.check(client, 'HEAD', '/healthz', 200)

        # Old Ovi Store URLs.
        run.check(client, 'GET', f'/{LEGACY_PREFIX}/{LEGACY_ID}', 301, location=f'/item/{content_id}')
        run.check(client, 'GET', f'/{LEGACY_PREFIX}/{LEGACY_ID}/images', 301, location=f'/content/{content_id}/images')
        run.check(client, 'GET', f'/{LEGACY_PREFIX}/{LEGACY_ID}/rate', 307, location=f'/content/{content_id}/rate')
        run.check(client, 'GET', f'/{LEGACY_PREFIX}/1', 404)
        run.check(client, 'GET', f'/unknownprefix/{LEGACY_ID}', 404)

    # Java/Qt client XML API.
    with app.test_client() as client:
        run.check(client, 'GET', '/applist.php', 200, contains=TITLE, xml=True)
        run.check(client, 'GET', '/applist.php?category=0', 200, contains=TITLE, xml=True)
        run.check(client, 'GET', f'/applist.php?category={CLIENT_CATEGORY_ID}', 200, contains=TITLE, xml=True)
        run.check(client, 'GET', '/applist.php?category=12', 200, xml=True)
        run.check(client, 'GET', f'/applist.php?id={content_id},abc', 200, contains=[TITLE, '1.2.3'], xml=True)
        run.check(client, 'GET', '/applist.php?search=Smoke', 200, contains=TITLE, xml=True)
        run.check(client, 'GET', '/applist.php?widget=1', 200, contains='0xE0000001', xml=True)
        run.check(client, 'GET', '/applist.php?start=1&count=1', 200, contains=TITLE, xml=True)
        run.check(client, 'GET', '/applist-download.php', 200, contains='0')
        run.check(client, 'GET', '/version.xml', 200, xml=True)
        run.check(client, 'GET', '/changelog.xml', 200, xml=True)

    # Qt store index and item files.
    with app.test_client() as client:
        run.check(client, 'GET', '/StoreData/storeIndex.xml', 200, contains=[
            '/StoreData/Apps/Smoke%20Test%20App/', '[descr.txt]', '[file.sis]', '[preview.png]'])
        base = '/StoreData/Apps/Smoke%20Test%20App'
        run.check(client, 'GET', f'{base}/descr.txt', 200, contains=['Line one', f'{PREFIX}1.jpg', 'Extra notes'])
        run.check(client, 'GET', f'{base}/file.sis', 200, contains='not a real sis file',
                  headers={'Content-Type': 'application/vnd.symbian.install'})
        run.check(client, 'GET', f'{base}/preview.png', 200)
        run.check(client, 'GET', '/StoreData/Apps/No%20Such%20App/descr.txt', 404)
        run.check(client, 'GET', '/StoreData/Nope/Smoke%20Test%20App/descr.txt', 404)

    # JSON API.
    with app.test_client() as client:
        category_id = ids['category_id']
        platform_id = config['platforms']['client'][0]
        cached = {'Cache-Control': 'public, max-age=3600'}
        run.check(client, 'GET', '/api/v1/', 200, api=True, headers={'Cache-Control': 'no-cache'}, contains=[
            '"api_version"', '/api/v1/platforms', '/api/v1/news"', '/api/v1/clients"',
            '/api/v1/content?sort=created_at"'])
        run.check(client, 'HEAD', '/api/v1/', 200)
        run.check(client, 'GET', '/api/v1/content-types', 200, api=True, contains='"show_icons"', headers=cached)
        run.check(client, 'GET', '/api/v1/content-types/apps', 200, api=True, contains='"Applications"')
        run.check(client, 'GET', '/api/v1/content-types/Apps', 404, api=True, contains='"not_found"',
                  headers={'Cache-Control': 'no-store'})
        run.check(client, 'GET', '/api/v1/platforms', 200, api=True, contains=f'"{platform_id}"', headers=cached)
        run.check(client, 'GET', f'/api/v1/platforms/{platform_id}', 200, api=True,
                  contains=f'"id":"{platform_id}"', lacks='"parent_id"')
        run.check(client, 'GET', '/api/v1/platforms/nope', 404, api=True)
        run.check(client, 'GET', '/api/v1/categories', 200, api=True,
                  contains=['"Utilities"', '"content_count":1'], headers=cached)
        run.check(client, 'GET', f'/api/v1/categories?type=apps&platform={platform_id},{platform_id}', 200,
                  api=True, contains='"Utilities"')
        run.check(client, 'GET', '/api/v1/categories?type=games', 200, api=True, lacks='"Utilities"')
        run.check(client, 'GET', '/api/v1/categories?type=apps&non_empty=false', 200, api=True, contains='"Utilities"')
        run.check(client, 'GET', '/api/v1/categories?type=nope', 400, api=True, contains='"invalid_parameter"')
        run.check(client, 'GET', '/api/v1/categories?platform=nope', 400, api=True, contains='"invalid_parameter"')
        run.check(client, 'GET', '/api/v1/categories?non_empty=yes', 400, api=True, contains='"non_empty"')
        run.check(client, 'GET', f'/api/v1/categories/{category_id}', 200, api=True, contains='"content_count":1')
        run.check(client, 'GET', f'/api/v1/categories/{category_id}?platform={platform_id}', 200, api=True)
        run.check(client, 'GET', '/api/v1/categories/999999', 404, api=True)
        run.check(client, 'GET', '/api/v1/categories/99999999999', 404, api=True)
        run.check(client, 'GET', '/api/v1/categories/abc', 404, api=True)
        hidden_id = ids['hidden_id']
        item = f'/api/v1/content/{content_id}'
        run.check(client, 'GET', '/api/v1/content', 200, api=True, headers={'Cache-Control': 'no-cache'}, contains=[
            TITLE, f'{item}/download', '"external":false', '"size":19', '"total":1', '"total_pages":1'],
            lacks=HIDDEN_TITLE)
        run.check(client, 'GET', '/api/v1/content?page=5&per_page=1', 200, api=True,
                  contains=['"data":[]', '"page":5', '"total":1'])
        run.check(client, 'GET', f'/api/v1/content?type=apps&category={category_id}&platform={platform_id}'
                  '&q=%20smoke%20&uid=0xe0000001&sort=title&order=asc', 200, api=True, contains=TITLE)
        run.check(client, 'GET', '/api/v1/content?q=50%25', 200, api=True, lacks=TITLE)
        run.check(client, 'GET', '/api/v1/content?uid=0xE0000002', 200, api=True, contains='"total":0')
        run.check(client, 'GET', '/api/v1/content?updated_since=2000-01-01T00:00:00Z', 200, api=True, contains=TITLE)
        run.check(client, 'GET', '/api/v1/content?updated_since=2999-01-01T00:00:00%2B02:00', 200, api=True,
                  lacks=TITLE)
        bad_queries = [
            ('updated_since=2000-01-01', 'updated_since'), (f'type=games&category={category_id}', 'category'),
            ('category=999999', 'category'), ('q=%20', 'q'), ('uid=123', 'uid'), ('sort=bogus', 'sort'),
            ('order=1', 'order'), ('page=0', 'page'), ('per_page=51', 'per_page'), ('ids=abc', 'ids'),
            (f'ids={content_id}&type=apps', 'ids'), (f'platform={platform_id}&platform=nope', 'platform'),
            ('sort=title&sort=title', 'sort'), ('page=1' + '0' * 5000, 'page'),
        ]
        # Leading zeros don't count towards the length limit of integers.
        run.check(client, 'GET', '/api/v1/content?page=' + '0' * 5000 + '1', 200, api=True, contains=TITLE)
        for query, parameter in bad_queries:
            run.check(client, 'GET', f'/api/v1/content?{query}', 400, api=True,
                      contains=['"invalid_parameter"', f'"parameter":"{parameter}"'])
        run.check(client, 'GET', f'/api/v1/content?ids={content_id},{hidden_id},999999,{content_id}&sort=bogus', 200,
                  api=True, contains=['"total":2', '"per_page":2'], lacks=HIDDEN_TITLE)
        run.check(client, 'GET', item, 200, api=True, headers={'Cache-Control': 'no-cache'}, contains=[
            '"description":"Line one\\nLine two"', '"uid":"0xE0000001"', f'{PREFIX}1.jpg', '"text":"Extra notes"',
            '"url":null', f'{item}/related', f'{item}/rating', '"name":"Applications"'])
        run.check(client, 'GET', f'/api/v1/content/{hidden_id}', 404, api=True, contains='"not_found"')
        run.check(client, 'GET', '/api/v1/content/999999', 404, api=True)
        run.check(client, 'GET', f'{item}/related', 200, api=True, contains=['"data":[]', '"total":0'],
                  headers={'Cache-Control': 'no-store'})
        run.check(client, 'GET', f'{item}/related?limit=21', 400, api=True, contains='"limit"')
        run.check(client, 'GET', f'/api/v1/content/{hidden_id}/related', 404, api=True)
        run.check(client, 'GET', f'{item}/download', 302, location=f'/static/content/files/{PREFIX}.sis',
                  headers={'Cache-Control': 'no-store'})
        run.check(client, 'GET', f'/api/v1/content/{hidden_id}/download', 404, api=True)
        run.check(client, 'GET', f'{item}/rating', 200, api=True, contains=[
            '"average":null', '"count":0', '"rounded":0', '"5":0'])
        run.check(client, 'GET', '/api/v1/news', 200, api=True, headers={'Cache-Control': 'no-cache'}, contains=[
            f'"title":"{NEWS_TITLE}"', '<p>Smoke test news body.</p>', '"total":1', f'/api/v1/news/{news_id}"',
            f'/news/{news_id}"'])
        run.check(client, 'GET', '/api/v1/news?page=3&per_page=1', 200, api=True, contains=['"data":[]', '"total":1'])
        run.check(client, 'GET', '/api/v1/news?per_page=51', 400, api=True, contains='"per_page"')
        run.check(client, 'GET', f'/api/v1/news/{news_id}', 200, api=True, contains=[
            f'"id":{news_id}', '"created_at":"20'])
        run.check(client, 'GET', '/api/v1/news/999999', 404, api=True, contains='"not_found"')
        run.check(client, 'GET', '/api/v1/news/99999999999', 404, api=True)
        with mock.patch.dict(config, {'clients': [hidden_id, 999999, content_id]}):
            run.check(client, 'GET', '/api/v1/clients', 200, api=True, headers={'Cache-Control': 'no-cache'},
                      contains=[TITLE, f'/api/v1/content/{content_id}"'], lacks=[HIDDEN_TITLE, '"meta"'])
        for empty in (None, []):
            with mock.patch.dict(config, {'clients': empty}):
                run.check(client, 'GET', '/api/v1/clients', 200, api=True, contains='{"data":[]}')
        legacy = f'/api/v1/legacy/{LEGACY_PREFIX}'
        run.check(client, 'GET', f'{legacy}/{LEGACY_ID}', 200, api=True, headers={'Cache-Control': 'no-cache'},
                  contains=[f'"content_id":{content_id}', f'"id":{content_id}', TITLE])
        for path in (f'{legacy}/{LEGACY_HIDDEN_ID}', f'{legacy}/1', f'{legacy}/99999999999', f'{legacy}/abc',
                     f'/api/v1/legacy/unknownprefix/{LEGACY_ID}'):
            run.check(client, 'GET', path, 404, api=True, contains='"not_found"', lacks=HIDDEN_TITLE)
        # The legacy blueprint's /<prefix>/<id> also matches /api/<id>; it must still be a JSON 404.
        run.check(client, 'GET', '/api/42', 404, api=True)
        # The fixture's UID is 0xE0000001 at version 1.02(3); 0xE0000002 is the hidden item's.
        updates = '/api/v1/updates'

        def installed(*entries, **body):
            return {**body, 'installed': [{'uid': uid, 'version': version} for uid, version in entries]}

        run.check(client, 'POST', updates, 200, api=True, headers={'Cache-Control': 'no-store'},
                  json_body=installed(('0xE0000003', '1.0'), ('0xe0000001', '1.2.2'), ('0xE0000002', '1.0'),
                                      platform=platform_id),
                  contains=[
                      # In request order, with the client's own UID spelling.
                      '{"comparison":null,"content":null,"installed_version":"1.0","uid":"0xE0000003",'
                      '"update_available":false},{"comparison":"numeric","content":{',
                      '"installed_version":"1.2.2","uid":"0xe0000001","update_available":true}',
                      '"uid":"0xE0000002","update_available":false}', TITLE],
                  lacks=HIDDEN_TITLE)
        for version, available, comparison in (('1.02(3)', 'false', 'numeric'), ('1.2.3.0', 'false', 'numeric'),
                                               ('1.10(0)', 'false', 'numeric'), ('1.2', 'true', 'numeric'),
                                               ('beta', 'true', 'string')):
            run.check(client, 'POST', updates, 200, api=True, json_body=installed(('0xE0000001', version)),
                      contains=[f'"comparison":"{comparison}"', f'"update_available":{available}'])
        run.check(client, 'POST', updates, 200, api=True, json_body={'installed': []}, contains='{"data":[]}')
        # A blank stored version is not compared: no update, no comparison, content still set.
        set_version(content_id, '  ')
        try:
            run.check(client, 'POST', updates, 200, api=True, json_body=installed(('0xE0000001', '1.0')),
                      contains=['"comparison":null', '"update_available":false', '"version":null', TITLE])
        finally:
            set_version(content_id, '1.02(3)')
        bad_bodies = [
            ('nope', 'bad_request', None), ('[]', 'bad_request', None), ('{"installed": {}}', 'bad_request', None),
            ({'platform': 'nope', 'installed': []}, 'invalid_parameter', 'platform'),
            ({'installed': ['0xE0000001']}, 'invalid_parameter', 'installed[0]'),
            (installed(('0xE0000001', '1.0'), ('123', '1.0')), 'invalid_parameter', 'installed[1].uid'),
            ({'installed': [{'uid': '0xE0000001', 'version': 1}]}, 'invalid_parameter', 'installed[0].version'),
            (installed(('0xE0000001', ' ')), 'invalid_parameter', 'installed[0].version'),
            (installed(*[('0xE0000001', '1.0')] * 101), 'bad_request', None),
        ]
        for body, code, parameter in bad_bodies:
            run.check(client, 'POST', updates, 400, api=True, contains=[f'"code":"{code}"'] + (
                [f'"parameter":"{parameter}"'] if parameter else []), **(
                {'data': body} if isinstance(body, str) else {'json_body': body}))
        run.check(client, 'POST', updates, 413, api=True, data='{"installed": []}' + ' ' * 70000,
                  contains='"payload_too_large"')
        run.check(client, 'GET', updates, 405, api=True, contains='"method_not_allowed"')
        run.check(client, 'POST', '/api/v1/platforms', 405, api=True, contains='"method_not_allowed"')
        run.check(client, 'GET', '/api/v1/no/such/endpoint', 404, api=True)
        run.check(client, 'GET', '/api/v2/', 404, api=True)

    run.verify("db.hash_token matches Postgres sha256()", hash_matches_postgres)

    # Logging in through the form, then the logged-in pages.
    with app.test_client() as client:
        run.check(client, 'GET', '/login', 200)
        run.check(client, 'POST', '/login', 302, location='/home', data={
            'email': ADMIN_EMAIL, 'password': ADMIN_PASSWORD, 'csrf_token': csrf_token(client)})
        with client.session_transaction() as session:
            logged_in = bool(session.get('token'))
        run.count += 1
        if logged_in:
            print("ok   login set a session token")
        else:
            run.failures += 1
            print("FAIL login set no session token")
        run.verify("the session is stored as a hash of the cookie's token", lambda: stored_session_hashed(client))

        run.check(client, 'GET', '/profile', 200, contains='smokeadmin')
        run.check(client, 'GET', '/login', 302)
        run.check(client, 'GET', '/content/upload', 200)
        run.check(client, 'GET', f'/content/{content_id}/rate', 200)
        run.check(client, 'POST', f'/content/{content_id}/rate', 302, location=f'/item/{content_id}', data={
            'rating': '4', 'csrf_token': csrf_token(client)})
        run.check(client, 'GET', f'/item/{content_id}', 200, contains=TITLE)
        run.check(client, 'GET', f'/api/v1/content/{content_id}/rating', 200, api=True, contains=[
            '"average":4.0', '"count":1', '"rounded":4', '"4":1'])
        # Ratings 4, 5, 4, 4 average 4.25, which rounds half up to 4.3 like Postgres ROUND.
        add_ratings(content_id, (5, 4, 4))
        run.check(client, 'GET', f'/api/v1/content/{content_id}/rating', 200, api=True, contains=[
            '"average":4.3', '"count":4', '"rounded":4', '"4":3', '"5":1'])
        # Logging out needs the CSRF token; without it the session stays.
        run.check(client, 'GET', '/logout', 302, location='/profile')
        run.check(client, 'GET', '/profile', 200, contains='smokeadmin')
        with client.session_transaction() as session:
            old_token = session.get('token')
        run.check(client, 'GET', f'/logout?csrf_token={csrf_token(client)}', 302, location='/home')
        run.check(client, 'GET', '/profile', 302, location='/login')
        run.verify("logging out deletes the session row, not only the cookie", lambda: (
            bool(old_token) and session_row_exists(old_token) is False) or old_token)
        # next= brings the user back after logging in, but only to a path on this site.
        run.check(client, 'GET', '/login?next=/profile', 200, contains='name="next" value="/profile"')
        run.check(client, 'POST', '/login', 302, location='/home', data={
            'email': ADMIN_EMAIL, 'password': ADMIN_PASSWORD, 'next': '//evil.example/', 'csrf_token': csrf_token(client)})
        run.check(client, 'GET', '/profile', 200)  # logging in starts a new session and CSRF token
        run.check(client, 'GET', f'/logout?csrf_token={csrf_token(client)}', 302, location='/home')
        run.check(client, 'GET', '/login', 200)
        run.check(client, 'POST', '/login', 302, location='/profile', data={
            'email': ADMIN_EMAIL, 'password': ADMIN_PASSWORD, 'next': '/profile', 'csrf_token': csrf_token(client)})

    run_api_token_db_checks(run, ids)
    run_rating_timestamp_checks(run, ids)
    run_review_storage_checks(run, ids)
    run_web_review_checks(run, ids)
    run_api_plumbing_checks(run, ids)
    run_registration_checks(run)
    run_password_reset_checks(run)
    run_api_me_checks(run, run_api_auth_checks(run))
    run_api_rating_checks(run, ids)
    run_api_review_checks(run, ids)
    run_admin_review_checks(run, ids)
    run_submission_checks(run, ids)
    run_news_checks(run, ids)
    run_list_row_checks(run, ids)
    run_search_queue_checks(run, ids)
    run_search_index_checks(run, ids)
    run_web_search_checks(run, ids)

    print(f"\n{run.count - run.failures}/{run.count} checks passed")
    return run.failures == 0


def main():
    app.config['TESTING'] = True
    check_empty()
    try:
        ids = seed()
        passed = run_checks(ids)
    finally:
        cleanup()
        db.pool.close()
    sys.exit(0 if passed else 1)


if __name__ == "__main__":
    main()
