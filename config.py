import os
from datetime import timedelta

# Everything the app keeps (database file, keys, Actual's budget cache) lives here.
# In the container this is the appdata folder mapped to /app/data.
DATA_PATH = os.environ.get('DATA_PATH') or '/app/data'


def _bool(name, default='false'):
    return (os.environ.get(name) or default).strip().lower() in ('1', 'true', 'yes', 'on')


def _int(name, default):
    try:
        return int(os.environ.get(name) or default)
    except ValueError:
        return default


# Private address ranges: home network, Docker, Tailscale (100.64/10) and IPv6 local.
# Anyone outside these is refused before they ever see the sign-in page.
DEFAULT_ALLOWED_NETWORKS = ','.join([
    '127.0.0.0/8', '10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16',
    '100.64.0.0/10', '::1/128', 'fc00::/7', 'fe80::/10',
])

PUBLIC_URL = (os.environ.get('PUBLIC_URL') or 'http://localhost:8124').strip().rstrip('/')


class Config:
    APP_NAME = os.environ.get('APP_NAME') or 'Family Finance'
    DATA_PATH = DATA_PATH
    PUBLIC_URL = PUBLIC_URL

    # No built-in secret: SECRET_KEY from the environment, otherwise one is
    # generated on first start and kept in DATA_PATH/keys (see app.crypto)
    SECRET_KEY = os.environ.get('SECRET_KEY') or None
    # Key that encrypts saved passwords and tokens. Set MASTER_KEY in the container
    # template to keep it out of the appdata folder (so a copy of appdata alone
    # can't unlock them); otherwise it's generated into DATA_PATH/keys/master.key.
    MASTER_KEY = (os.environ.get('MASTER_KEY') or '').strip() or None

    # Set by windows/launch.py: running as a Windows program that only this PC
    # can reach, rather than in the Unraid container
    DESKTOP_APP = _bool('DESKTOP_APP')

    # Who may connect at all (comma-separated networks). Requests from anywhere
    # else get "403 not on the home network".
    ALLOWED_NETWORKS = os.environ.get('ALLOWED_NETWORKS') or DEFAULT_ALLOWED_NETWORKS
    # Behind a reverse proxy on the home network? Then trust its X-Forwarded-For
    # for the visitor's real address. Leave off for direct connections.
    TRUST_PROXY = _bool('TRUST_PROXY')

    SQLALCHEMY_DATABASE_URI = f'sqlite:///{DATA_PATH}/finance.db'
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    SQLITE_JOURNAL_MODE = (os.environ.get('SQLITE_JOURNAL_MODE') or 'delete').lower()

    # Actual Budget server (the password, sync ID and budget encryption
    # password are entered in Settings and stored encrypted)
    ACTUAL_SERVER_URL = (os.environ.get('ACTUAL_SERVER_URL') or '').strip().rstrip('/')
    ACTUAL_HELPER = os.environ.get('ACTUAL_HELPER') or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), 'actual', 'export.mjs')
    NODE_BINARY = os.environ.get('NODE_BINARY') or 'node'
    SYNC_INTERVAL_HOURS = _int('SYNC_INTERVAL_HOURS', 4)
    SYNC_TIMEOUT_SECONDS = _int('SYNC_TIMEOUT_SECONDS', 300)

    # Sessions: signed out after this many idle minutes, and after
    # SESSION_MAX_HOURS no matter what
    SESSION_IDLE_MINUTES = _int('SESSION_IDLE_MINUTES', 30)
    SESSION_MAX_HOURS = _int('SESSION_MAX_HOURS', 12)
    PERMANENT_SESSION_LIFETIME = timedelta(hours=SESSION_MAX_HOURS)
    SESSION_COOKIE_NAME = 'ff_session'
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = 'Strict'
    # Browsers only send Secure cookies over https; on plain http (home network
    # by IP) the cookie must be allowed without it. Pages opened over https get a
    # Secure cookie anyway (see security.RequestSecureSessions); set this to
    # force it everywhere.
    SESSION_COOKIE_SECURE = _bool('SESSION_COOKIE_SECURE')

    # Sign-in limits: lock an account for LOCKOUT_MINUTES after this many wrong
    # passwords or codes, and slow down any address that keeps failing
    MAX_FAILED_LOGINS = _int('MAX_FAILED_LOGINS', 5)
    LOCKOUT_MINUTES = _int('LOCKOUT_MINUTES', 15)
    MAX_FAILURES_PER_IP_PER_HOUR = _int('MAX_FAILURES_PER_IP_PER_HOUR', 20)

    MAX_CONTENT_LENGTH = 21 * 1024 * 1024  # up to 4 receipt photos of 5 MB
    WTF_CSRF_TIME_LIMIT = None  # tied to the session instead, which already expires


class DevelopmentConfig(Config):
    DEBUG = True


class ProductionConfig(Config):
    DEBUG = False


class TestingConfig(Config):
    TESTING = True
    WTF_CSRF_ENABLED = False
    SQLALCHEMY_DATABASE_URI = 'sqlite://'


config = {
    'development': DevelopmentConfig,
    'production': ProductionConfig,
    'testing': TestingConfig,
    'default': ProductionConfig,
}
