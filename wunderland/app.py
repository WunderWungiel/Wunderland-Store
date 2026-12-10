import atexit
import logging
import mimetypes
from datetime import datetime

from flask import Flask, Response, g, render_template, request, session, send_from_directory
from flask.sessions import SecureCookieSessionInterface
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix
import humanize
import psycopg

from . import access, cli, csrf, db, helpers
from .blueprints import admin, api, auth, client, legacy, qtstore, store, submit
from .blueprints.api import API_PREFIX, BAD_METHOD_OVERRIDE, error_response as api_error_response, is_api_request
from .config import CONTENT_DIR, GOOGLE_SITE_VERIFICATION, LEGAL, MAX_UPLOAD_SIZE, config

# Symbian's browser picks the installer by Content-Type. Python knows these types only from the
# host's /etc/mime.types, which the Alpine image lacks, so without this they go out as
# application/octet-stream and the phone may save the file instead of installing it.
for extension, mime_type in {
    '.sis': 'application/vnd.symbian.install',
    '.sisx': 'x-epoc/x-sisx-app',
    '.jar': 'application/java-archive',
    '.jad': 'text/vnd.sun.j2me.app-descriptor',
}.items():
    mimetypes.add_type(mime_type, extension)

app = Flask(__name__)
app.url_map.strict_slashes = False
app.config['SECRET_KEY'] = config['secret_key']
app.config['SEND_FILE_MAX_AGE_DEFAULT'] = 86400

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

app.register_blueprint(admin, url_prefix='/admin')
app.register_blueprint(api, url_prefix='/api/v1')
app.register_blueprint(auth)
app.register_blueprint(client)
app.register_blueprint(legacy)
app.register_blueprint(store)
app.register_blueprint(submit)
app.register_blueprint(qtstore)


class MethodOverride:
    """Handle POST /api/... with X-HTTP-Method-Override: PUT or DELETE as that method.

    Some device HTTP stacks and operator proxies drop PUT and DELETE. This has to happen
    before Flask matches the URL rule by method, so it rewrites the WSGI environ. Any other
    value is marked for api.check_method_override, which answers 400.
    """
    METHODS = ('PUT', 'DELETE')

    def __init__(self, wsgi_app):
        self.wsgi_app = wsgi_app

    def __call__(self, environ, start_response):
        override = environ.get('HTTP_X_HTTP_METHOD_OVERRIDE')
        if (override is not None and environ.get('REQUEST_METHOD') == 'POST'
                and environ.get('PATH_INFO', '').startswith(API_PREFIX)):
            if override.strip() in self.METHODS:
                environ['REQUEST_METHOD'] = override.strip()
            else:
                environ[BAD_METHOD_OVERRIDE] = override
        return self.wsgi_app(environ, start_response)


app.wsgi_app = ProxyFix(
    MethodOverride(app.wsgi_app), x_for=1, x_proto=1, x_host=1, x_prefix=1
)

atexit.register(db.pool.close)

app.cli.add_command(cli.clean)
app.cli.add_command(cli.search_index_group)


# Uploaded files live outside the package but keep their old /static/content/ URLs,
# which device clients and old links rely on. This rule outranks the built-in /static/ one.
@app.route("/static/content/<path:filename>")
def content(filename):
    return send_from_directory(CONTENT_DIR, filename)


# Probed by the Docker healthchecks, whose timeout is 5s. The pool timeout bounds the
# wait for a connection and the statement timeout bounds the query, so a DB that is
# down or overloaded fails the probe instead of holding a worker thread. The statement
# timeout is enforced by the server, so it can't help if the server stops responding
# altogether. SET LOCAL lasts only until the pool commits on leaving the block.
@app.route("/healthz")
def healthz():
    headers = {"Content-Type": "text/plain", "Cache-Control": "no-store"}
    try:
        with db.pool.connection(timeout=2) as connection:
            connection.execute("SET LOCAL statement_timeout = '2s'")
            connection.execute("SELECT 1")
    except psycopg.Error as error:
        logger.warning("Health check failed: %s", error)
        return "db unavailable", 503, headers
    return "ok", 200, headers


@app.template_filter('naturalsize')
def naturalsize_filter(size):
    return humanize.naturalsize(size)


@app.template_filter('nl2br')
def nl2br_filter(text):
    return helpers.nl2br(text)


@app.context_processor
def utility_processor():
    return dict(
        now=datetime.now(),
        csrf_token=csrf.generate_token,
        get_content_types=db.get_content_types,
        canonical_url=helpers.canonical_for_request,
        og_image_for=helpers.og_image_for,
        google_site_verification=GOOGLE_SITE_VERIFICATION,
        is_admin=access.is_admin,
        legal=LEGAL,
        # Called by the header for admins only, so other pages don't pay for the query.
        pending_submissions=lambda: db.count_submissions(['pending']),
    )


# Plain file endpoints: no session lookup, and a bare 404 for missing files.
FILE_ENDPOINTS = ('static', 'content')
# Health probes and crawler files skip the session lookup too, so they don't hit the sessions table.
SESSIONLESS_ENDPOINTS = FILE_ENDPOINTS + ('healthz', 'robots', 'store.sitemap')


def is_sessionless():
    # The JSON API neither reads nor sets the cookie session; it loads users from Bearer tokens.
    return request.endpoint in SESSIONLESS_ENDPOINTS or is_api_request()


class SessionInterface(SecureCookieSessionInterface):
    """Don't refresh the permanent session cookie on sessionless requests.

    Otherwise every icon and stylesheet carries Set-Cookie and Vary: Cookie,
    which wastes bytes and keeps shared caches from storing them.
    """

    def should_set_cookie(self, app, session):
        if is_sessionless():
            return session.modified
        return super().should_set_cookie(app, session)


app.session_interface = SessionInterface()


@app.before_request
def load_global_data():
    if is_sessionless():
        return

    session.permanent = True

    platform_id = session.get('platform_id')
    if platform_id:
        g.platform = db.get_platform(platform_id)
        if not g.platform:
            session['platform_id'] = None
    else:
        g.platform = None

    token = session.get('token')
    if not token:
        g.user = None
        return

    user = db.get_session(token)
    if not user:
        session.pop('token', None)
        g.user = None
        return

    g.user = user


@app.before_request
def limit_upload_size():
    # Before check_csrf, which parses the body. Only views marked with
    # helpers.accepts_uploads take uploads up to max_upload_size.
    view = app.view_functions.get(request.endpoint)
    if getattr(view, 'accepts_uploads', False):
        request.max_content_length = MAX_UPLOAD_SIZE


@app.before_request
def check_csrf():
    # API clients won't authenticate with the cookie, so there is nothing to forge.
    if is_sessionless():
        return None
    return csrf.protect()


# Device clients parse these responses, so leave their errors untouched.
XML_BLUEPRINTS = ('client', 'qtstore')


@app.errorhandler(HTTPException)
def http_error(e):
    # Every other HTTP error keeps Werkzeug's default page, except under the JSON API.
    if is_api_request():
        return api_error_response(e)
    return e


@app.errorhandler(404)
def not_found(e):
    if is_api_request():
        return api_error_response(e)
    # Missing static files (icons, screenshots) don't need a full page.
    if request.blueprint in XML_BLUEPRINTS or request.endpoint in FILE_ENDPOINTS:
        return e
    return render_template(
        'error.html',
        title="Page not found",
        message="The page you are looking for does not exist or has been removed.",
        show_navigation=True
    ), 404


@app.errorhandler(413)
def too_large(e):
    if is_api_request():
        return api_error_response(e)
    return render_template(
        'error.html',
        title="Upload too large",
        message=f"Uploads can be at most {humanize.naturalsize(MAX_UPLOAD_SIZE, binary=True)} in one go. "
                "Upload large files one at a time from the edit page.",
        show_navigation=True
    ), 413


@app.errorhandler(500)
def internal_error(e):
    if is_api_request():
        return api_error_response(e)
    if request.blueprint in XML_BLUEPRINTS:
        return e
    # No navigation: it queries the DB, which may be what failed.
    return render_template(
        'error.html',
        title="Server error",
        message="Something went wrong on our side. Please try again later.",
        show_navigation=False
    ), 500


# Only paths that aren't web pages, or that no crawler can open. The noindex pages
# (search, platforms, rate) stay crawlable, because Google can only see a noindex tag
# on a page it is allowed to fetch.
ROBOTS_DISALLOW = (
    '/api/',
    '/StoreData/',
    '/content/upload',
    '/submissions',
    '/admin/',
)


@app.route("/robots.txt")
def robots():
    if not config['allow_indexing']:
        return send_from_directory(app.static_folder, "robots.txt")
    # The paths carry canonical_url's path prefix, like the Sitemap line.
    prefix = helpers.CANONICAL_URL.path.rstrip('/')
    lines = ["User-agent: *"]
    lines += [f"Disallow: {prefix}{path}" for path in ROBOTS_DISALLOW]
    lines.append(f"Sitemap: {helpers.canonical_url_for('store.sitemap')}")
    return Response("\n".join(lines) + "\n", mimetype='text/plain')
