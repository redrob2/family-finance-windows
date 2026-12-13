"""Sign-in. Every account needs a password and an authenticator-app code.
At the app's https address a passkey can be used in place of the code, after
the password (see app.passkeys).

Steps after a correct password (kept in session['pending'] until finished):
  must_change_password -> /login/new-password
  no authenticator yet  -> /login/enroll  (shows recovery codes once)
  otherwise             -> /login/code
Only after the last step is the person actually signed in.
"""
import re
import time

from flask import (Blueprint, abort, current_app, flash, jsonify, redirect, render_template,
                   request, session, url_for)
from flask_login import current_user, login_required, login_user, logout_user

from .. import passkeys, totp
from ..crypto import (burn_password_check, check_password, get_setting,
                      hash_password, needs_rehash, password_problem, set_setting)
from ..extensions import db
from ..models import User, utcnow
from ..security import (audit, ip_is_throttled, is_locked, record_ip_failure,
                        register_failure)

bp = Blueprint('auth', __name__)

PENDING_MINUTES = 10
REMEMBER_DAYS = 30
DEVICE_COOKIE = 'ff_device'
USERNAME_RE = re.compile(r'^[a-zA-Z0-9_.-]{2,64}$')


def _set_pending(user, next_url=None):
    session['pending'] = {'uid': user.id, 'ver': user.session_version, 'at': time.time(),
                          'next': _clean_next(next_url)}


def _pending_user():
    p = session.get('pending')
    if not p or time.time() - p.get('at', 0) > PENDING_MINUTES * 60:
        session.pop('pending', None)
        return None
    user = db.session.get(User, p['uid'])
    if user is None or user.session_version != p['ver'] or not user.active:
        session.pop('pending', None)
        return None
    return user


def _next_step(user):
    if user.must_change_password:
        return redirect(url_for('auth.new_password'))
    if not user.totp_enabled:
        return redirect(url_for('auth.enroll'))
    return redirect(url_for('auth.code'))


def _finish_login(user, how):
    session.clear()  # fresh session id contents, nothing carried over from before sign-in
    login_user(user, remember=False)
    session.permanent = True
    session['signed_in_at'] = session['last_seen'] = time.time()
    user.failed_logins = 0
    user.locked_until = None
    user.last_login_at = utcnow()
    audit('sign_in', how, user=user)
    db.session.commit()


# --- remembered devices ----------------------------------------------------------

def _device_label():
    ua = request.user_agent.string or ''
    browser = next((b for b in ('Edg', 'Firefox', 'Chrome', 'Safari') if b in ua), 'Browser')
    system = next((s for s in ('iPhone', 'iPad', 'Android', 'Windows', 'Mac OS', 'Linux') if s in ua), '')
    return f'{"Edge" if browser == "Edg" else browser}{" on " + system.replace("Mac OS", "Mac") if system else ""}'


def _remember_device(user, resp):
    """Save this browser as trusted for REMEMBER_DAYS and set its cookie."""
    import hashlib
    import secrets
    from datetime import timedelta
    from ..models import TrustedDevice
    token = secrets.token_urlsafe(32)
    device = TrustedDevice(user_id=user.id, token_hash=hashlib.sha256(token.encode()).hexdigest(),
                           session_version=user.session_version, label=_device_label(),
                           expires_at=utcnow() + timedelta(days=REMEMBER_DAYS))
    db.session.add(device)
    db.session.flush()
    audit('device_remembered', device.label, user=user)
    db.session.commit()
    resp.set_cookie(DEVICE_COOKIE, f'{device.id}.{token}', max_age=REMEMBER_DAYS * 86400, httponly=True,
                    samesite='Strict', secure=request.is_secure, path='/')
    return resp


def _remembered(user):
    """True when this browser's cookie is a live remembered device for `user`."""
    import hashlib
    import hmac
    from ..models import TrustedDevice
    raw = request.cookies.get(DEVICE_COOKIE, '')
    device_id, _, token = raw.partition('.')
    if not device_id.isdigit() or not token:
        return False
    device = db.session.get(TrustedDevice, int(device_id))
    if device is None or device.user_id != user.id:
        return False
    if device.expires_at < utcnow() or device.session_version != user.session_version:
        db.session.delete(device)  # expired or ended by a password change / sign-out everywhere
        return False
    if not hmac.compare_digest(device.token_hash, hashlib.sha256(token.encode()).hexdigest()):
        return False
    device.last_used_at = utcnow()
    return True


def remembered_devices(user):
    from ..models import TrustedDevice
    return (TrustedDevice.query.filter(TrustedDevice.user_id == user.id,
                                       TrustedDevice.session_version == user.session_version,
                                       TrustedDevice.expires_at > utcnow())
            .order_by(TrustedDevice.created_at.desc()).all())


def _forget_devices(user):
    from ..models import TrustedDevice
    TrustedDevice.query.filter_by(user_id=user.id).delete()


# --- first run --------------------------------------------------------------

@bp.route('/setup', methods=['GET', 'POST'])
def setup():
    if db.session.query(User.id).first() is not None:
        return redirect(url_for('auth.login'))
    error = None
    if request.method == 'POST':
        if ip_is_throttled():
            error = 'Too many attempts. Wait an hour and try again.'
        else:
            code = request.form.get('setup_code', '').strip().upper()
            username = request.form.get('username', '').strip()
            name = request.form.get('display_name', '').strip() or username
            password = request.form.get('password', '')
            stored = get_setting('setup_code_hash')
            # The code keeps strangers on the network from claiming a new install. As a
            # Windows program it answers this PC only, so there's nobody to keep out.
            if not current_app.config['DESKTOP_APP'] and (not stored or not check_password(stored, code)):
                record_ip_failure()
                error = "That setup code isn't right. It's in the container's log."
            elif not USERNAME_RE.match(username):
                error = 'Usernames are 2-64 letters, numbers, dots, dashes or underscores.'
            elif password != request.form.get('confirm', ''):
                error = "The two passwords don't match."
            else:
                error = password_problem(password, username)
            if error is None:
                user = User(username=username, display_name=name,
                            password_hash=hash_password(password), is_admin=True)
                db.session.add(user)
                set_setting('setup_code_hash', None)
                set_setting('setup_code_plain', None)
                db.session.flush()
                audit('setup', 'first account created', user=user)
                db.session.commit()
                current_app.extensions['has_users'] = True
                _set_pending(user)
                return redirect(url_for('auth.enroll'))
        db.session.commit()
    return render_template('auth/setup.html', error=error)


# --- sign in ----------------------------------------------------------------

@bp.route('/login', methods=['GET', 'POST'])
def login():
    if current_user.is_authenticated:
        return redirect(url_for('main.dashboard'))
    if session.pop('flash_expired', False):
        flash('You were signed out after a period of inactivity.', 'info')
    error = None
    if request.method == 'POST':
        username = request.form.get('username', '').strip()
        password = request.form.get('password', '')
        user = User.query.filter(db.func.lower(User.username) == username.lower()).first()
        if ip_is_throttled():
            error = 'Too many failed attempts from this device. Try again later.'
        elif user is None or not user.active:
            burn_password_check(password)
            record_ip_failure()
            audit('sign_in_failed', f'unknown user {username[:64]!r}')
            error = 'Wrong username or password.'
        elif is_locked(user):
            audit('sign_in_blocked', 'account locked', user=user)
            error = 'This account is locked for a few minutes after too many wrong attempts.'
        elif not check_password(user.password_hash, password):
            record_ip_failure()
            register_failure(user)
            audit('sign_in_failed', 'wrong password', user=user)
            error = 'Wrong username or password.'
        else:
            if needs_rehash(user.password_hash):
                user.password_hash = hash_password(password)
            if user.totp_enabled and not user.must_change_password and _remembered(user):
                target = _clean_next(request.args.get('next')) or url_for('main.dashboard')
                _finish_login(user, 'password on a remembered device')
                return redirect(target)
            db.session.commit()
            _set_pending(user, request.args.get('next'))
            return _next_step(user)
        db.session.commit()
    return render_template('auth/login.html', error=error)


# --- passkeys ------------------------------------------------------------------

def _json_error(message, status=400):
    return jsonify({'error': message}), status


@bp.route('/login/passkey/options', methods=['POST'])
def passkey_options():
    """Challenge for the code step: only the passkeys of the person who just
    entered their password."""
    if not passkeys.available():
        abort(404)
    if ip_is_throttled():
        return _json_error('Too many failed attempts from this device. Try again later.', 429)
    user = _pending_user()
    if user is None or not user.totp_enabled or user.must_change_password:
        return _json_error('Your sign-in expired. Start over.')
    try:
        return current_app.response_class(passkeys.authentication_options(user), mimetype='application/json')
    except passkeys.PasskeyError as e:
        return _json_error(str(e))


@bp.route('/login/passkey', methods=['POST'])
def passkey_login():
    if not passkeys.available():
        abort(404)
    if ip_is_throttled():
        return _json_error('Too many failed attempts from this device. Try again later.', 429)
    body = request.get_json(silent=True) or {}
    pending = _pending_user()
    if pending is None:
        return _json_error('Your sign-in expired. Start over.')
    try:
        user = passkeys.authenticate(body.get('credential') or {})
    except passkeys.PasskeyError as e:
        record_ip_failure()
        if e.user is not None:
            register_failure(e.user)
        audit('sign_in_failed', f'passkey: {e}', user=e.user)
        db.session.commit()
        return _json_error(str(e))
    if not user.active:
        db.session.commit()
        return _json_error('This account is switched off.')
    if is_locked(user):
        audit('sign_in_blocked', 'account locked', user=user)
        db.session.commit()
        return _json_error('This account is locked for a few minutes after too many wrong attempts.')
    if user.id != pending.id:  # authenticate() already checks; never sign in someone else
        db.session.commit()
        return _json_error("That passkey belongs to someone else's account.")
    target = (session.get('pending') or {}).get('next') or url_for('main.dashboard')
    _finish_login(user, 'password + passkey')
    return jsonify({'redirect': target})


def _recent_password(user):
    """Account changes ask for the current password (JSON requests send it too)."""
    body = request.get_json(silent=True) or request.form
    if check_password(user.password_hash, body.get('current_password', '')):
        return True
    register_failure(user)
    db.session.commit()
    return False


@bp.route('/account/passkeys/options', methods=['POST'])
@login_required
def passkey_add_options():
    if not passkeys.available():
        return _json_error(f'Open the app at {passkeys.address()} to add a passkey.')
    user = current_user._get_current_object()
    if not _recent_password(user):
        return _json_error('Your current password was wrong.')
    try:
        return current_app.response_class(passkeys.registration_options(user), mimetype='application/json')
    except passkeys.PasskeyError as e:
        return _json_error(str(e))


@bp.route('/account/passkeys', methods=['POST'])
@login_required
def passkey_add():
    if not passkeys.available():
        abort(404)
    user = current_user._get_current_object()
    body = request.get_json(silent=True) or {}
    try:
        pk = passkeys.register(user, body.get('credential') or {}, body.get('name'))
    except passkeys.PasskeyError as e:
        return _json_error(str(e))
    audit('passkey_added', pk.name)
    db.session.commit()
    flash(f'Passkey "{pk.name}" added. You can sign in with it at {passkeys.address()}.', 'success')
    return jsonify({'redirect': url_for('auth.account')})


@bp.route('/account/passkeys/<int:passkey_id>/delete', methods=['POST'])
@login_required
def passkey_remove(passkey_id):
    from ..models import Passkey
    user = current_user._get_current_object()
    pk = Passkey.query.filter_by(id=passkey_id, user_id=user.id).first_or_404()
    if not _recent_password(user):
        flash('Your current password was wrong.', 'error')
        return redirect(url_for('auth.account'))
    audit('passkey_removed', pk.name)
    db.session.delete(pk)
    db.session.commit()
    flash(f'Passkey "{pk.name}" removed. Also delete it from the device\'s password manager.', 'success')
    return redirect(url_for('auth.account'))


@bp.route('/login/new-password', methods=['GET', 'POST'])
def new_password():
    user = _pending_user()
    if user is None:
        return redirect(url_for('auth.login'))
    if not user.must_change_password:
        return _next_step(user)
    error = None
    if request.method == 'POST':
        password = request.form.get('password', '')
        if password != request.form.get('confirm', ''):
            error = "The two passwords don't match."
        elif check_password(user.password_hash, password):
            error = 'Choose a new password, not the temporary one.'
        else:
            error = password_problem(password, user.username)
        if error is None:
            user.password_hash = hash_password(password)
            user.must_change_password = False
            audit('password_changed', 'first sign-in', user=user)
            db.session.commit()
            return _next_step(user)
    return render_template('auth/new_password.html', error=error, user=user)


@bp.route('/login/enroll', methods=['GET', 'POST'])
def enroll():
    user = _pending_user()
    if user is None:
        return redirect(url_for('auth.login'))
    if user.must_change_password:
        return _next_step(user)
    if user.totp_enabled:
        return redirect(url_for('auth.code'))
    if not user.totp_secret:
        totp.store_secret(user, totp.new_secret())
        db.session.commit()
    secret = totp.decrypt(user.totp_secret)
    error = None
    if request.method == 'POST':
        if totp.verify_with_secret(user, secret, request.form.get('code')):
            user.totp_enabled = True
            codes = totp.make_recovery_codes(user)
            audit('2fa_enabled', user=user)
            _finish_login(user, 'enrolled authenticator')
            return render_template('auth/recovery_codes.html', codes=codes, first=True)
        register_failure(user)
        db.session.commit()
        error = "That code didn't match. Check the phone's clock and try the newest code."
    uri = totp.provisioning_uri(secret, user.username, current_app.config['APP_NAME'])
    return render_template('auth/enroll.html', qr=totp.qr_svg(uri),
                           secret=' '.join(secret[i:i + 4] for i in range(0, len(secret), 4)),
                           error=error, user=user)


@bp.route('/login/code', methods=['GET', 'POST'])
def code():
    user = _pending_user()
    if user is None:
        return redirect(url_for('auth.login'))
    if not user.totp_enabled or user.must_change_password:
        return _next_step(user)
    error = None
    if request.method == 'POST':
        entered = request.form.get('code', '')
        if ip_is_throttled() or is_locked(user):
            error = 'Too many wrong attempts. Wait a few minutes and sign in again.'
            session.pop('pending', None)
        elif totp.verify(user, entered):
            target = (session.get('pending') or {}).get('next') or url_for('main.dashboard')
            remember = request.form.get('remember') == 'on'
            _finish_login(user, 'authenticator code')
            resp = redirect(target)
            return _remember_device(user, resp) if remember else resp
        elif totp.use_recovery_code(user, entered):
            left = totp.recovery_codes_left(user)
            audit('recovery_code_used', f'{left} left', user=user)
            _finish_login(user, 'recovery code')
            flash(f'You used a recovery code ({left} left). Set up your authenticator again '
                  'from Account if you lost your phone.', 'warning')
            return redirect(url_for('auth.account'))
        else:
            record_ip_failure()
            register_failure(user)
            audit('sign_in_failed', 'wrong code', user=user)
            error = "That code didn't work."
        db.session.commit()
    return render_template('auth/code.html', error=error, days=REMEMBER_DAYS,
                           passkeys_on=passkeys.available() and bool(user.passkeys))


def _clean_next(nxt):
    """Only a path on this site (never another site) is allowed after sign-in."""
    nxt = nxt or ''
    if nxt.startswith('/') and not nxt.startswith('//') and '\\' not in nxt:
        return nxt
    return None


@bp.route('/logout', methods=['POST'])
def logout():
    if current_user.is_authenticated:
        audit('sign_out')
        db.session.commit()
    logout_user()
    session.clear()
    flash('Signed out.', 'info')
    return redirect(url_for('auth.login'))


# --- your own account -------------------------------------------------------

@bp.route('/account', methods=['GET', 'POST'])
@login_required
def account():
    user = current_user._get_current_object()
    error = None
    if request.method == 'POST':
        action = request.form.get('action')
        if not check_password(user.password_hash, request.form.get('current_password', '')):
            register_failure(user)
            error = 'Your current password was wrong.'
        elif action == 'password':
            password = request.form.get('password', '')
            if password != request.form.get('confirm', ''):
                error = "The two passwords don't match."
            else:
                error = password_problem(password, user.username)
            if error is None:
                user.password_hash = hash_password(password)
                user.session_version += 1  # signs out every other device
                audit('password_changed')
                db.session.commit()
                _finish_login(user, 'password change')
                flash('Password changed. Other devices were signed out.', 'success')
                return redirect(url_for('auth.account'))
        elif action == 'recovery':
            codes = totp.make_recovery_codes(user)
            audit('recovery_codes_regenerated')
            db.session.commit()
            return render_template('auth/recovery_codes.html', codes=codes, first=False)
        elif action == 'reset_2fa':
            # Next sign-in walks through enrolling a new phone
            user.totp_enabled = False
            user.totp_secret = None
            user.totp_last_step = 0
            user.session_version += 1
            _forget_devices(user)
            audit('2fa_reset', 'by the user')
            db.session.commit()
            logout_user()
            session.clear()
            flash('Authenticator removed. Sign in again to set up the new one.', 'info')
            return redirect(url_for('auth.login'))
        elif action == 'signout_all':
            user.session_version += 1
            _forget_devices(user)
            audit('signed_out_everywhere')
            db.session.commit()
            _finish_login(user, 'signed out other devices')
            flash('All other devices were signed out.', 'success')
            return redirect(url_for('auth.account'))
        db.session.commit()
    return render_template('auth/account.html', error=error,
                           codes_left=totp.recovery_codes_left(user), devices=remembered_devices(user),
                           this_device=request.cookies.get(DEVICE_COOKIE, '').partition('.')[0],
                           passkeys_on=passkeys.available(), passkeys_configured=passkeys.configured(),
                           passkey_address=passkeys.address())
