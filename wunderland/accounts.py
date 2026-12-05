"""Registering accounts and resetting passwords, shared by the web forms (auth) and the JSON API.

No Flask here, like uploads.py: callers turn the errors into flash messages or JSON.
"""
import logging
import re
from html import escape

from psycopg.errors import UniqueViolation

from . import db, mail

logger = logging.getLogger(__name__)

PASSWORD_MAX_BYTES = 72  # bcrypt ignores the rest
USERNAME = re.compile(r"[A-Za-z0-9]{7,}")
EMAIL = re.compile(r'^(?:[a-z0-9!#$%&\'*+/=?^_{|}-]+(?:\.[a-z0-9!#$%&\'*+/=?^_{|}~-]+)*|"(?:[\x01-\x08\x0b\x0c\x0e-\x1f\x21\x23-\x5b\x5d-\x7f]|\\[\x01-\x09\x0b\x0c\x0e-\x7f])*")@(?:(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z0-9](?:[a-z0-9-]*[a-z0-9])?|\[(?:(?:(2(5[0-5]|[0-4][0-9])|1[0-9][0-9]|[1-9]?[0-9]))\.){3}(?:(2(5[0-5]|[0-4][0-9])|1[0-9][0-9]|[1-9]?[0-9])|[a-z0-9-]*[a-z0-9]:(?:[\x01-\x08\x0b\x0c\x0e-\x1f\x21-\x5a\x53-\x7f]|\\[\x01-\x09\x0b\x0c\x0e-\x7f])+)\])$')  # noqa: E501

MISSING = "Fill in the form!"
PASSWORD_TOO_LONG = f"Password must be at most {PASSWORD_MAX_BYTES} bytes in UTF-8."
BAD_USERNAME = "Wrong username. It should contain only letters and numbers and be 7-letters long or longer."
BAD_EMAIL = "Wrong e-mail address."


class AccountExists(Exception):
    """The email or the username is taken; field says which."""

    def __init__(self, field):
        super().__init__(field)
        self.field = field


class MailFailed(Exception):
    """The confirmation email couldn't be sent; the new user was deleted again."""


def normalize_email(email):
    """Emails are stored trimmed and lowercased."""
    return (email or '').strip().lower()


def password_too_long(password):
    return len(password.encode('utf-8')) > PASSWORD_MAX_BYTES


def validate_registration(email, username, password):
    """Return a list of (field, message) for the registration form, empty if it is fine.

    Empty fields are reported alone, since the other checks need them filled in.
    """
    email = normalize_email(email)
    missing = [(field, MISSING) for field, value in (('email', email), ('username', username),
                                                     ('password', password)) if not value]
    if missing:
        return missing

    errors = []
    if password_too_long(password):
        errors.append(('password', PASSWORD_TOO_LONG))
    if not USERNAME.fullmatch(username):
        errors.append(('username', BAD_USERNAME))
    if not EMAIL.match(email):
        errors.append(('email', BAD_EMAIL))
    return errors


def register(email, username, password):
    """Create an unconfirmed user from checked fields; returns the user, or raises AccountExists."""
    email = normalize_email(email)
    if db.get_user_by_email(email):
        raise AccountExists('email')
    if db.get_user_by_username(username):
        raise AccountExists('username')

    try:
        return db.register(email, password, username)
    except UniqueViolation as error:
        # Someone took it between the lookups and the insert.
        field = 'username' if error.diag.constraint_name == 'users_username_key' else 'email'
        raise AccountExists(field) from None


def send_confirmation(user, confirm_url):
    """Mail the confirmation link; if that fails, delete the user again and raise MailFailed."""
    try:
        mail.send_email(
            "Confirm your account",
            f"Please confirm your email by clicking the link below:\n{confirm_url}\nThank you.",
            f"Please confirm your email by clicking the link below:<br><a href=\"{confirm_url}\">{confirm_url}</a>"
            "<br>Thank you.",
            user['email']
        )
    except Exception as error:
        logger.exception("Failed to send the confirmation email")
        db.delete_user(user['id'])
        raise MailFailed() from error


def request_password_reset(email, reset_url_for):
    """Mail a reset link to email if it belongs to a confirmed account; reset_url_for(token) builds the link.

    The caller answers the same whatever happens here (unknown email, unconfirmed account, a link
    already sent in the last few minutes, a failed mail), so the form doesn't tell strangers which
    emails are registered. A failed mail is only logged, and its link taken back.
    """
    user = db.get_user_by_email(normalize_email(email))
    if not user or not user['confirmed']:
        return
    token = db.create_password_reset(user['id'])
    if token is None:
        return

    url = reset_url_for(token)
    minutes = int(db.PASSWORD_RESET_LIFETIME.total_seconds() // 60)
    try:
        mail.send_email(
            "Reset your password",
            f"Someone asked to reset the password of your Wunderland Store account {user['username']}.\n"
            f"To choose a new password, open this link within {minutes} minutes:\n{url}\n"
            "If it wasn't you, ignore this email: your password stays as it is.",
            f"Someone asked to reset the password of your Wunderland Store account {escape(user['username'])}.<br>"
            f"To choose a new password, open this link within {minutes} minutes:<br>"
            f"<a href=\"{escape(url)}\">{escape(url)}</a><br>"
            "If it wasn't you, ignore this email: your password stays as it is.",
            user['email']
        )
    except Exception:
        logger.exception("Failed to send the password reset email")
        db.delete_password_reset(token)
