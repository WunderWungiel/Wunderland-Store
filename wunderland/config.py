import os
import re
from urllib.parse import urlsplit

import yaml

from .search import SearchConfigError, read_settings

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# WUNDERLAND_CONFIG overrides the default of config.yaml at the repo root.
path = os.environ.get("WUNDERLAND_CONFIG") or os.path.join(ROOT_DIR, "config.yaml")

with open(path, "r") as f:
    config = yaml.safe_load(f.read())

class ConfigError(ValueError):
    pass


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _is_list_of(check):
    return lambda value: isinstance(value, list) and all(check(item) for item in value)


def _is_str(value):
    return isinstance(value, str)


def _is_text(value):
    return isinstance(value, str) and value.strip() != ''


def _is_port(value):
    # The DB and SMTP libraries also accept a quoted port.
    return _is_int(value) or (isinstance(value, str) and value.strip().isdigit())


# Every key the app reads, with a check for the value and what the check expects.
REQUIRED_KEYS = {
    'secret_key': (_is_str, "a string"),
    'base_url': (_is_str, "a string"),
    'email.address': (_is_str, "a string"),
    'email.password': (_is_str, "a string"),
    'email.smtp.port': (_is_port, "a port number"),
    'email.smtp.address': (_is_str, "a string"),
    'allow_indexing': (lambda value: isinstance(value, bool), "true or false"),
    'per_page': (lambda value: _is_int(value) and value > 0, "a positive integer"),
    'platforms.qtstore': (_is_list_of(_is_str), "a list of platform names"),
    'platforms.client': (_is_list_of(_is_str), "a list of platform names"),
    'clients': (lambda value: value is None or _is_list_of(_is_int)(value), "a list of content IDs"),
    'legal.operator': (_is_text, "a non-empty string"),
    'legal.email': (_is_text, "a non-empty string"),
    'legal.country': (_is_text, "a non-empty string"),
}

_SIZE_UNITS = {'': 1, 'K': 1024, 'M': 1024 ** 2, 'G': 1024 ** 3}


def parse_size(value):
    """A size in bytes from an integer or a string such as "500M" or "1G" (binary units)."""
    if _is_int(value):
        return value
    match = re.fullmatch(r"\s*(\d+)\s*([KMG]?)B?\s*", value, re.IGNORECASE) if _is_str(value) else None
    if not match:
        raise ValueError(f"not a size: {value!r}")
    return int(match.group(1)) * _SIZE_UNITS[match.group(2).upper()]


def _is_size(value):
    try:
        return parse_size(value) > 0
    except ValueError:
        return False


def _is_positive_int(value):
    return _is_int(value) and value > 0


def _is_extension(value):
    return _is_str(value) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*", value) is not None


# Keys with a default, read through setting(): check, what the check expects, default.
OPTIONAL_KEYS = {
    'max_upload_size': (_is_size, "a size in bytes, or a string such as \"500M\" or \"1G\"", "1G"),
    'max_screenshots': (_is_positive_int, "a positive integer", 10),
    'max_pending_submissions': (_is_positive_int, "a positive integer", 5),
    'allowed_file_extensions': (
        lambda value: isinstance(value, list) and value != [] and all(_is_extension(item) for item in value),
        "a non-empty list of file extensions without the dot",
        ['7z', 'jar', 'n-gage', 'nth', 'sis', 'sisx', 'zip'],
    ),
    'draft_retention_days': (_is_positive_int, "a positive integer", 30),
    'submission_retention_days': (_is_positive_int, "a positive integer", 30),
    'notify_submitters': (lambda value: isinstance(value, bool), "true or false", False),
}

SECRET_KEYS = {'secret_key', 'email.password'}

# The database connection comes only from these, which Docker compose sets from .env, the
# same values the db container is created with. Unset host, port and password fall back to
# the libpq defaults; set but empty, host means the Unix socket and password means none.
DATABASE_ENV = {
    'host': 'POSTGRES_HOST',
    'port': 'POSTGRES_PORT',
    'dbname': 'POSTGRES_DB',
    'user': 'POSTGRES_USER',
    'password': 'POSTGRES_PASSWORD',
}
REQUIRED_DATABASE_ENV = ('dbname', 'user')

DATABASE = {key: os.environ[var] for key, var in DATABASE_ENV.items() if var in os.environ}


# Meilisearch, from MEILISEARCH_URL and a key per role (search, index, rebuild; see
# search.ROLE_KEYS). No URL turns ranked search off; each process gets only the key its role
# needs, which search.client_for() checks when the role starts.
try:
    SEARCH = read_settings(os.environ)
except SearchConfigError as error:
    SEARCH = None
    _search_problem = str(error)
else:
    _search_problem = None


def _database_problems():
    problems = []
    for key in REQUIRED_DATABASE_ENV:
        if not DATABASE.get(key):
            problems.append(f"set the {DATABASE_ENV[key]} environment variable")
    port = DATABASE.get('port')
    if port and not port.strip().isdigit():
        problems.append(f"POSTGRES_PORT must be a port number, got {port!r}")
    return problems


_MISSING = object()


def _lookup(data, key):
    for part in key.split('.'):
        if not isinstance(data, dict) or part not in data:
            return _MISSING
        data = data[part]
    return data


def _validate(data):
    if not isinstance(data, dict):
        raise ConfigError(f"{path} must contain a YAML mapping; see config.yaml.example")

    problems = []
    # Ignoring an old section could connect to a different database than the one it names.
    if 'database' in data:
        problems.append("the database section is no longer read; remove it and set the POSTGRES_HOST, "
                        "POSTGRES_PORT, POSTGRES_DB, POSTGRES_USER and POSTGRES_PASSWORD environment "
                        "variables (in Docker, in .env) to the same values")
    for key, (check, expected) in REQUIRED_KEYS.items():
        value = _lookup(data, key)
        if value is _MISSING:
            problems.append(f"{key} is missing")
        elif not check(value):
            # Never echo secrets into the startup log.
            shown = type(value).__name__ if key in SECRET_KEYS else repr(value)
            problems.append(f"{key} must be {expected}, got {shown}")

    content_dir = data.get('content_dir')
    if content_dir is not None and not (_is_str(content_dir) and content_dir.strip()):
        problems.append(f"content_dir must be a non-empty string, got {content_dir!r}")

    submissions_dir = data.get('submissions_dir')
    if submissions_dir is not None and not (_is_str(submissions_dir) and submissions_dir.strip()):
        problems.append(f"submissions_dir must be a non-empty string, got {submissions_dir!r}")

    takedown_dir = data.get('takedown_dir')
    if takedown_dir is not None and not (_is_str(takedown_dir) and takedown_dir.strip()):
        problems.append(f"takedown_dir must be a non-empty string, got {takedown_dir!r}")

    for key, (check, expected, _) in OPTIONAL_KEYS.items():
        value = data.get(key)
        if value is not None and not check(value):
            problems.append(f"{key} must be {expected}, got {value!r}")

    address = _lookup(data, 'legal.address')
    if address not in (_MISSING, None) and not _is_text(address):
        problems.append(f"legal.address must be a non-empty string, got {address!r}")

    verification = data.get('google_site_verification')
    if verification is not None and not (_is_str(verification) and verification.strip()):
        problems.append(f"google_site_verification must be a non-empty string, got {verification!r}")

    problems += _database_problems()
    if _search_problem:
        problems.append(_search_problem)

    if problems:
        raise ConfigError(
            f"Invalid configuration in {path} or the environment (see config.yaml.example and .env.example):\n"
            + "\n".join(f"  - {problem}" for problem in problems)
        )


_validate(config)

secret_key = config.get('secret_key')
if not isinstance(secret_key, str) or not secret_key.strip():
    raise ValueError(f"Set secret_key in {path} to a non-empty random string before starting the store")


def _check_public_url(key, value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Set {key} in {path} to the public HTTP(S) URL of the store")
    url = urlsplit(value)
    if (url.scheme not in ('http', 'https') or not url.hostname
            or url.username is not None or url.password is not None
            or url.query or url.fragment):
        raise ValueError(f"{key} must be an absolute HTTP(S) URL without credentials, query or fragment")
    return url


base_url = config.get('base_url')
public_url = _check_public_url('base_url', base_url)

# Where search engines should index the store: canonical links, og:url, the sitemap and
# structured data. Optional; it defaults to base_url over HTTPS, since devices keep using
# HTTP but search results shouldn't. base_url's port is an HTTP port, so the default drops it.
canonical_url = config.get('canonical_url')
if canonical_url is None:
    host = f"[{public_url.hostname}]" if ':' in public_url.hostname else public_url.hostname
    CANONICAL_URL = public_url._replace(scheme='https', netloc=host)
else:
    CANONICAL_URL = _check_public_url('canonical_url', canonical_url)

# Optional Search Console HTML tag verification token, printed as a meta tag on every page.
GOOGLE_SITE_VERIFICATION = (config.get('google_site_verification') or '').strip() or None

# Who runs the store and how to reach them, for the Terms, Privacy and Copyright pages.
LEGAL = {key: value.strip() for key, value in config['legal'].items()
         if key in ('operator', 'email', 'country', 'address') and isinstance(value, str)}

# Uploaded files, icons, screenshots and news. Optional; a relative path is resolved against the repo root.
CONTENT_DIR = os.path.normpath(os.path.join(ROOT_DIR, config.get('content_dir') or 'content'))


def setting(key):
    """An OPTIONAL_KEYS value from the config, or its default when the key is left out."""
    value = config.get(key)
    return OPTIONAL_KEYS[key][2] if value is None else value


# Staged uploads waiting for review. Never under CONTENT_DIR, which is served as it is.
SUBMISSIONS_DIR = os.path.normpath(os.path.join(ROOT_DIR, config.get('submissions_dir') or 'submissions'))
MAX_UPLOAD_SIZE = parse_size(setting('max_upload_size'))
ALLOWED_FILE_EXTENSIONS = frozenset(extension.lower() for extension in setting('allowed_file_extensions'))
if os.path.commonpath([SUBMISSIONS_DIR, CONTENT_DIR]) == CONTENT_DIR:
    raise ValueError(f"submissions_dir in {path} must not be inside content_dir, which is served to everyone")

# Files of items taken down, out of reach of the content endpoint until they're restored. Not
# under CONTENT_DIR, which is served, nor SUBMISSIONS_DIR, which flask clean sweeps.
TAKEDOWN_DIR = os.path.normpath(os.path.join(ROOT_DIR, config.get('takedown_dir') or 'takedowns'))
for _other, _key in ((CONTENT_DIR, 'content_dir'), (SUBMISSIONS_DIR, 'submissions_dir')):
    if os.path.commonpath([TAKEDOWN_DIR, _other]) in (TAKEDOWN_DIR, _other):
        raise ValueError(f"takedown_dir in {path} must not be inside {_key}, nor contain it")
