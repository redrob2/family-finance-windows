"""Request-level protection: home-network only, security headers, idle
sign-out, sign-in throttling and the activity log."""
import ipaddress
import time
from datetime import timedelta
from functools import wraps

from flask import abort, current_app, request, session
from flask.sessions import SecureCookieSessionInterface
from flask_login import current_user, logout_user

from .extensions import db
from .models import AuditLog, LoginFailure, utcnow


class RequestSecureSessions(SecureCookieSessionInterface):
    """The session cookie is Secure when the page came over https, so the same
    app works at its https name (through the proxy) and by IP over http."""

    def get_cookie_secure(self, app):
        return bool(app.config['SESSION_COOKIE_SECURE'] or request.is_secure)


def client_ip():
    if current_app.config['TRUST_PROXY']:
        forwarded = request.headers.get('X-Forwarded-For', '')
        if forwarded:
            # The proxy appends the address it saw last
            return forwarded.split(',')[-1].strip()
    return request.remote_addr or ''


def _networks(app):
    nets = app.extensions.get('allowed_networks')
    if nets is None:
        nets = []
        for part in app.config['ALLOWED_NETWORKS'].split(','):
            part = part.strip()
            if part:
                try:
                    nets.append(ipaddress.ip_network(part, strict=False))
                except ValueError:
                    app.logger.error('ALLOWED_NETWORKS: ignoring %r (not a network)', part)
        app.extensions['allowed_networks'] = nets
    return nets


def ip_allowed(ip):
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    if getattr(addr, 'ipv4_mapped', None):
        addr = addr.ipv4_mapped
    return any(addr in net for net in _networks(current_app))


CSP = ("default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
       "object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")


def init_security(app):
    @app.before_request
    def _home_network_only():
        if request.endpoint == 'main.healthz':
            return None
        if not ip_allowed(client_ip()):
            app.logger.warning('Refused request from %s (not in ALLOWED_NETWORKS)', client_ip())
            abort(403, description='This app only answers on the home network or VPN.')
        return None

    @app.before_request
    def _idle_timeout():
        if not current_user.is_authenticated:
            return None
        now = time.time()
        last = session.get('last_seen', now)
        started = session.get('signed_in_at', now)
        idle = app.config['SESSION_IDLE_MINUTES'] * 60
        maximum = app.config['SESSION_MAX_HOURS'] * 3600
        if now - last > idle or now - started > maximum:
            audit('session_expired', user=current_user)
            db.session.commit()
            logout_user()
            session.clear()
            session['flash_expired'] = True
            return None
        session['last_seen'] = now
        return None

    @app.after_request
    def _headers(resp):
        resp.headers['Content-Security-Policy'] = CSP
        resp.headers['X-Content-Type-Options'] = 'nosniff'
        resp.headers['X-Frame-Options'] = 'DENY'
        # Same-site only: never leaves the app, but lets the https form check see it
        resp.headers['Referrer-Policy'] = 'same-origin'
        resp.headers['Permissions-Policy'] = 'camera=(), microphone=(), geolocation=(), payment=()'
        resp.headers['Cross-Origin-Opener-Policy'] = 'same-origin'
        if request.is_secure:
            resp.headers['Strict-Transport-Security'] = 'max-age=31536000'
        # Financial pages must never be cached by the browser or a proxy
        if request.endpoint and not request.endpoint.startswith('static'):
            resp.headers['Cache-Control'] = 'no-store'
        return resp


def audit(action, detail=None, user=None):
    """Record something in the activity log (caller commits)."""
    if user is None and current_user and current_user.is_authenticated:
        user = current_user
    db.session.add(AuditLog(action=action, detail=detail,
                            user_id=user.id if user is not None else None,
                            ip=client_ip() if request else None))


def ip_is_throttled():
    since = utcnow() - timedelta(hours=1)
    count = LoginFailure.query.filter(LoginFailure.ip == client_ip(),
                                      LoginFailure.at >= since).count()
    return count >= current_app.config['MAX_FAILURES_PER_IP_PER_HOUR']


def record_ip_failure():
    db.session.add(LoginFailure(ip=client_ip()))
    # Keep the table small
    LoginFailure.query.filter(LoginFailure.at < utcnow() - timedelta(days=1)).delete()


def register_failure(user):
    """A wrong password or code for this account; locks it after too many."""
    user.failed_logins += 1
    if user.failed_logins >= current_app.config['MAX_FAILED_LOGINS']:
        user.locked_until = utcnow() + timedelta(minutes=current_app.config['LOCKOUT_MINUTES'])
        user.failed_logins = 0
        audit('account_locked', user=user)


def is_locked(user):
    return bool(user.locked_until and user.locked_until > utcnow())


def admin_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        if not current_user.is_authenticated or not current_user.is_admin:
            abort(403)
        return view(*args, **kwargs)
    return wrapper

