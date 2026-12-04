"""Registering accounts, shared by the web form (auth.register) and the JSON API.

No Flask here, like uploads.py: callers turn the errors into flash messages or JSON.
"""
import logging
import re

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
