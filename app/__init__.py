import logging
import os
import secrets

from flask import Flask, redirect, request, url_for
from sqlalchemy import event
from sqlalchemy.engine import Engine

from config import config

from .extensions import csrf, db, login_manager


def create_app(config_name=None):
    config_name = config_name or os.environ.get('FLASK_CONFIG') or 'default'
    app = Flask(__name__, template_folder='../templates', static_folder='../static')
    app.config.from_object(config[config_name])
    logging.basicConfig(level=logging.INFO, format='[%(levelname)s] %(name)s: %(message)s')

    if not app.testing:
        os.makedirs(app.config['DATA_PATH'], exist_ok=True)

    from .crypto import init_keys
    if app.testing and not app.config.get('SECRET_KEY'):
        from cryptography.fernet import Fernet
        app.config['SECRET_KEY'] = 'test'
        app.extensions['fernet'] = Fernet(Fernet.generate_key())
    else:
        init_keys(app)

    if app.config.get('TRUST_PROXY'):
        # Behind nginx: believe its X-Forwarded-Proto / -Host, so a page opened at
        # https://name is known to be https at that name (secure cookie, passkeys)
        from werkzeug.middleware.proxy_fix import ProxyFix
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=0, x_proto=1, x_host=1)
    from .security import RequestSecureSessions
    app.session_interface = RequestSecureSessions()

    db.init_app(app)
    csrf.init_app(app)
    login_manager.init_app(app)
    login_manager.login_view = 'auth.login'
    login_manager.login_message = None
    login_manager.session_protection = 'strong'

    from .security import init_security
    init_security(app)

    from .routes import register_blueprints
    register_blueprints(app)

    from .filters import register_filters
    register_filters(app)

    from .cli import register_cli
    register_cli(app)

    @login_manager.user_loader
    def load_user(user_id):
        from .models import User
        try:
            uid, version = user_id.split(':')
            user = db.session.get(User, int(uid))
        except (ValueError, TypeError):
            return None
        if user is None or str(user.session_version) != version or not user.active:
            return None
        return user

    @app.teardown_request
    def _forget_user(_exc):
        # g outlives the request when an app context is already pushed (tests,
        # CLI); never let one request's signed-in user leak into the next
        from flask import g
        g.pop('_login_user', None)

    @app.before_request
    def _first_run():
        """Until the first account exists, every page leads to setup."""
        if request.endpoint in ('auth.setup', 'static', 'main.healthz', 'main.manifest', 'main.sw'):
            return None
        if app.extensions.get('has_users'):
            return None
        from .models import User
        if db.session.query(User.id).first() is None:
            return redirect(url_for('auth.setup'))
        app.extensions['has_users'] = True
        return None

    from flask import render_template
    from flask_wtf.csrf import CSRFError

    errors = {
        403: ('Not allowed', "You don't have access to that page."),
        404: ('Not found', "That page doesn't exist."),
        500: ('Something went wrong', 'The error was logged. Try again in a moment.'),
    }

    def _error(e):
        code = getattr(e, 'code', 500) or 500
        title, message = errors.get(code, ('Error', str(e)))
        if code == 403 and getattr(e, 'description', '').startswith('This app only'):
            message = e.description
        return render_template('error.html', code=code, title=title, message=message), code

    for code in errors:
        app.register_error_handler(code, _error)

    @app.errorhandler(CSRFError)
    def _csrf_error(e):
        return render_template('error.html', code=400, title='Page expired',
                               message='That form was open too long. Go back, reload the page and try again.'), 400

    with app.app_context():
        prepare_database(app)

    return app


@event.listens_for(Engine, 'connect')
def _sqlite_pragmas(dbapi_connection, _record):
    if type(dbapi_connection).__module__.startswith('sqlite3'):
        from flask import current_app
        mode = 'delete'
        try:
            mode = current_app.config['SQLITE_JOURNAL_MODE']
        except RuntimeError:
            pass
        cur = dbapi_connection.cursor()
        cur.execute('PRAGMA foreign_keys=ON')
        cur.execute(f"PRAGMA journal_mode={'wal' if mode == 'wal' else 'delete'}")
        cur.execute('PRAGMA busy_timeout=10000')
        cur.close()


def prepare_database(app):
    from .crypto import get_setting, hash_password, set_setting
    from .models import User
    db.create_all()
    if not app.testing:
        from .migrate import upgrade
        upgrade()
    from .funds import seed_builtin
    seed_builtin()
    db.session.commit()
    if not app.testing:
        db_file = os.path.join(app.config['DATA_PATH'], 'finance.db')
        if os.path.exists(db_file):
            os.chmod(db_file, 0o600)
    # First start: make a one-time setup code and print it to the container log
    if db.session.query(User.id).first() is None:
        code = get_setting('setup_code_plain')
        if not code:
            code = '-'.join(secrets.token_hex(3).upper() for _ in range(3))
            set_setting('setup_code_plain', code, secret=True)
            set_setting('setup_code_hash', hash_password(code))
            db.session.commit()
        if not app.testing:
            print('=' * 60, flush=True)
            print(f'  Setup code for the first account:  {code}', flush=True)
            print('=' * 60, flush=True)
