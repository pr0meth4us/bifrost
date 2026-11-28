from flask import Flask, jsonify, render_template, current_app, request, make_response, send_from_directory
from flask_pymongo import PyMongo
from flask.json.provider import JSONProvider
import json
import datetime
import time
import os
import logging
from bson import ObjectId
import markdown
from urllib.parse import urlparse

log = logging.getLogger(__name__)

try:
    from bifrost.utils.changelog import get_latest_version_info
except ImportError:
    def get_latest_version_info():
        return "v0.0.0", datetime.datetime.now().strftime("%Y-%m-%d")

mongo = PyMongo()
redis_client = None

class CustomJSONEncoder(json.JSONEncoder):
    def default(self, o):
        if isinstance(o, datetime.datetime):
            return o.isoformat()
        if isinstance(o, ObjectId):
            return str(o)
        return super().default(o)

class CustomJSONProvider(JSONProvider):
    def dumps(self, obj, **kwargs):
        return json.dumps(obj, **kwargs, cls=CustomJSONEncoder)

    def loads(self, s, **kwargs):
        return json.loads(s, **kwargs)

class DynamicCorsMiddleware:
    def __init__(self, app):
        self.app = app
        self.cache = set()
        self.last_update = 0
        self.cache_ttl = 60

    def get_allowed_origins(self):
        now = time.time()
        if self.cache and (now - self.last_update < self.cache_ttl):
            return self.cache

        try:
            with self.app.app_context():
                db_name = self.app.config.get('DB_NAME', 'bifrost_db')
                db = mongo.cx[db_name]
                new_origins = set()

                env_origins = os.getenv("BIFROST_CORS_ORIGINS", "http://localhost:8000,http://localhost:5000")
                for origin in env_origins.split(","):
                    if origin.strip():
                        new_origins.add(origin.strip())

                if self.app.config.get('BIFROST_PUBLIC_URL'):
                    new_origins.add(self.app.config['BIFROST_PUBLIC_URL'])

                apps = list(db.applications.find({}, {"app_web_url": 1, "app_callback_url": 1}))

                for application in apps:
                    for field in ['app_web_url', 'app_callback_url']:
                        url = application.get(field)
                        if url:
                            try:
                                parsed = urlparse(url)
                                if parsed.scheme and parsed.netloc:
                                    origin = f"{parsed.scheme}://{parsed.netloc}"
                                    new_origins.add(origin)
                            except:
                                pass

                self.cache = new_origins
                self.last_update = now
                return self.cache
        except Exception as e:
            logging.error(f"CORS DB Error: {e}")
            return self.cache

    def attach(self):
        @self.app.before_request
        def handle_preflight():
            if request.method == "OPTIONS":
                origin = request.headers.get('Origin')
                allowed = self.get_allowed_origins()

                if origin in allowed or self.app.debug:
                    response = make_response()
                    response.headers.add("Access-Control-Allow-Origin", origin)
                    response.headers.add("Access-Control-Allow-Headers", "Content-Type,Authorization,X-Requested-With")
                    response.headers.add("Access-Control-Allow-Methods", "GET,POST,PUT,DELETE,OPTIONS")
                    response.headers.add("Access-Control-Allow-Credentials", "true")
                    return response

        @self.app.after_request
        def add_cors_headers(response):
            origin = request.headers.get('Origin')
            if not origin:
                return response

            allowed = self.get_allowed_origins()

            if origin in allowed or self.app.debug:
                response.headers.add("Access-Control-Allow-Origin", origin)
                response.headers.add("Access-Control-Allow-Credentials", "true")

            return response

def create_app(config_class):
    app = Flask(__name__)
    app.config.from_object(config_class)

    # The OIDC signing key is loaded lazily and persisted (bifrost/auth/oidc.py:
    # signing_key). Generating it here gave every gunicorn worker a different key,
    # so worker A signed id_tokens that worker B's JWKS could not verify.

    logging.basicConfig(
        level=logging.INFO,
        format='[%(asctime)s] %(levelname)s in %(module)s: %(message)s',
        force=True
    )

    if not app.config.get('BIFROST_PUBLIC_URL'):
        # BIFROST_API_URL is the bot's variable. Setting it and expecting Bifrost
        # to pick it up is the mistake that put localhost in a live deployment's
        # discovery document, so name it rather than warning in the abstract.
        near_miss = " (BIFROST_API_URL is set — did you mean BIFROST_PUBLIC_URL?)" if os.environ.get('BIFROST_API_URL') else ""
        logging.warning(
            "BIFROST_PUBLIC_URL is unset; falling back to forwarded request "
            "headers for the OIDC issuer and email links.%s", near_miss
        )

    app.json_provider_class = CustomJSONProvider
    app.json = app.json_provider_class(app)

    mongo.init_app(app)

    cors = DynamicCorsMiddleware(app)
    cors.attach()

    # --- REDIS INITIALIZATION ---
    import redis
    global redis_client
    redis_url = os.getenv("REDIS_URL", "redis://localhost:6379/0")
    try:
        redis_client = redis.from_url(redis_url, decode_responses=True)
        redis_client.ping()
        logging.info("Connected to Redis successfully.")
    except Exception as e:
        logging.error(f"Failed to connect to Redis: {e}")

    from .utils import rate_limit
    rate_limit.register(app)

    # --- BLUEPRINTS ---
    from .auth.ui import auth_ui_bp
    from .auth.api import auth_api_bp
    from .auth.oidc import oidc_bp
    from .internal import internal_bp
    from .internal.bot_webhook_routes import bot_webhook_bp
    from .backoffice import backoffice_bp
    from .config_api import config_api_bp

    app.register_blueprint(auth_ui_bp)
    app.register_blueprint(auth_api_bp)
    app.register_blueprint(oidc_bp)
    app.register_blueprint(internal_bp)
    app.register_blueprint(bot_webhook_bp)
    app.register_blueprint(backoffice_bp)
    app.register_blueprint(config_api_bp)

    # --- CSRF PROTECTION ---
    from flask_wtf.csrf import CSRFProtect
    csrf = CSRFProtect(app)
    csrf.exempt(auth_api_bp)
    csrf.exempt(oidc_bp)
    csrf.exempt(internal_bp)
    csrf.exempt(bot_webhook_bp)
    csrf.exempt(config_api_bp)
    # Machine-to-machine receipt notification: authenticated by X-Webhook-Secret,
    # has no browser session to protect, and cannot supply a CSRF token.
    from .backoffice.tenant_routes import api_notify_new_payment
    csrf.exempt(api_notify_new_payment)

    # 'external' means Cloud Scheduler drives internal/cron/* instead. Running
    # both would double every downgrade and every notification.
    if app.config.get('BIFROST_SCHEDULER', 'thread') == 'thread':
        from .scheduler import start_scheduler
        if not app.debug or os.environ.get('WERKZEUG_RUN_MAIN') == 'true':
            start_scheduler(app)
    elif not app.config.get('CRON_SERVICE_ACCOUNT'):
        logging.warning(
            "BIFROST_SCHEDULER=external but CRON_SERVICE_ACCOUNT is unset: the "
            "cron routes will refuse every call, so expired subscriptions will "
            "never be downgraded."
        )

    # Local-only login bypass. Raises at boot unless MONGO_URI is loopback,
    # so this can never come up attached to a real database.
    from . import dev_mode
    if dev_mode.enabled():
        dev_mode.attach(app)

    @app.before_request
    def resolve_custom_domain():
        host = request.headers.get("Host")
        if not host:
            return
        
        host_clean = host.split(':')[0]
        main_domain = os.getenv("BIFROST_MAIN_DOMAIN", "localhost")
        if host_clean in ("localhost", "127.0.0.1", main_domain):
            return
            
        try:
            db_name = current_app.config.get('DB_NAME', 'bifrost_db')
            db = mongo.cx[db_name]
            tenant_app = db.applications.find_one({"custom_domain": host_clean})
            if tenant_app:
                from flask import g
                g.tenant_app_id = str(tenant_app["_id"])
                g.tenant_app = tenant_app
        except Exception as e:
            logging.error(f"Error resolving custom domain: {e}")

    @app.route('/')
    def index():
        # A tenant on its own domain, and anyone already signed in, goes straight
        # to work — the landing page is for people who have not seen Bifrost yet,
        # and putting it in front of an operator every morning is a toll booth.
        from flask import g, redirect, url_for, session
        if hasattr(g, 'tenant_app_id'):
            return redirect(url_for('backoffice.view_app', app_id=g.tenant_app_id))
        if session.get('backoffice_user'):
            return redirect(url_for('backoffice.dashboard'))

        version, date = get_latest_version_info()
        return render_template('home.html', version=version, date=date)

    @app.route('/favicon.ico')
    def favicon():
        return send_from_directory(os.path.join(app.root_path, 'static'),
                                   'favicon.ico', mimetype='image/vnd.microsoft.icon')

    @app.route('/docs')
    def documentation():
        version, date = get_latest_version_info()
        return render_template('docs.html', version=version, date=date)

    # Legal pages and public guides are rendered from their markdown in docs/ so
    # the published text and the reviewed text are the same file. Each allowlist
    # is the routing table: a slug that is not in it is a 404, which is also what
    # stops the path being used to read arbitrary files.
    LEGAL_DOCUMENTS = [
        ('terms-of-service', 'Terms of Service'),
        ('privacy-policy', 'Privacy Policy'),
        ('data-processing-agreement', 'Data Processing Agreement'),
        ('acceptable-use-policy', 'Acceptable Use Policy'),
        ('subprocessors', 'Subprocessors'),
    ]

    # Only guides written for tenants belong here. dev_guide and
    # testing_pipeline are for people working on Bifrost, not using it.
    GUIDE_DOCUMENTS = [
        ('tenant-smtp', 'Sending email from your own domain'),
    ]

    def render_markdown_page(folder, slug, documents, endpoint):
        from flask import abort
        titles = dict(documents)
        if slug not in titles:
            abort(404)

        path = os.path.join(app.root_path, '..', 'docs', folder, f'{slug}.md')
        try:
            with open(path, 'r', encoding='utf-8') as f:
                text = f.read()
        except OSError as e:
            logging.error(f"Could not read {folder} document {slug}: {e}")
            abort(404)

        version, date = get_latest_version_info()
        body = markdown.markdown(text, extensions=['fenced_code', 'tables', 'toc'])
        # Give wide tables their own scroll container rather than letting them
        # push the page sideways on a phone.
        body = body.replace('<table>', '<div class="table-wrap"><table>')
        body = body.replace('</table>', '</table></div>')

        return render_template('legal.html', body=body, title=titles[slug],
                               current=slug, documents=documents,
                               index_endpoint=endpoint,
                               version=version, date=date)

    @app.route('/legal')
    def legal_index():
        from flask import redirect, url_for
        return redirect(url_for('legal_page', slug='terms-of-service'))

    @app.route('/legal/<slug>')
    def legal_page(slug):
        return render_markdown_page('legal', slug, LEGAL_DOCUMENTS, 'legal_page')

    @app.route('/docs/guides/<slug>')
    def guide_page(slug):
        return render_markdown_page('guides', slug, GUIDE_DOCUMENTS, 'guide_page')

    @app.route('/docs/changelog')
    def changelog_page():
        changelog_html = ""
        try:
            changelog_path = os.path.join(app.root_path, '..', 'CHANGELOG.md')
            with open(changelog_path, 'r', encoding='utf-8') as f:
                text = f.read()
                changelog_html = markdown.markdown(text, extensions=['fenced_code', 'tables', 'nl2br'])
        except Exception as e:
            logging.error(f"Error reading changelog: {e}")
            changelog_html = "<div class='alert alert-error'><span>Could not load changelog file.</span></div>"

        return render_template('changelog.html', changelog=changelog_html)

    @app.route('/health')
    def health():
        try:
            mongo.cx.admin.command('ping')
            return jsonify(status="ok", message="Bifrost IdP operational.")
        except Exception as e:
            log.exception("create_app failed")
            return jsonify(status="error", message=f"Database error: {e}"), 500

    return app