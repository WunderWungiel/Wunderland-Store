from functools import wraps

from flask import abort, g, redirect, request, url_for


def _login_redirect():
    return redirect(url_for('auth.login', next=request.script_root + request.full_path.rstrip('?')))


def safe_next(value):
    """value if it's a path on this site, for redirecting after login, else None.

    Only a path starting with one slash: //host and /\\host are other sites to browsers.
    """
    if not value or not value.startswith('/') or value[1:2] in ('/', '\\'):
        return None
    if any(ord(char) < 0x20 for char in value):
        return None
    return value


def login_required(view):
    """Send anonymous visitors to the login page, coming back here afterwards."""
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not g.user:
            return _login_redirect()
        return view(*args, **kwargs)
    return wrapped


def is_admin(user=None):
    user = g.user if user is None else user
    return bool(user) and user['role'] == 'admin'


def admin_required(view):
    """Like login_required, but a logged-in user who isn't an admin gets a 404, so the
    admin area isn't advertised."""
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not g.user:
            return _login_redirect()
        if not is_admin():
            abort(404)
        return view(*args, **kwargs)
    return wrapped
