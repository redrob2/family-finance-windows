"""Authenticator-app codes (TOTP) and one-time recovery codes."""
import secrets
import time

import pyotp
import segno
from markupsafe import Markup

from .crypto import check_password, decrypt, encrypt, hash_password
from .models import RecoveryCode, utcnow


def new_secret():
    return pyotp.random_base32()


def provisioning_uri(secret, username, app_name):
    return pyotp.TOTP(secret).provisioning_uri(name=username, issuer_name=app_name)


def qr_svg(uri):
    """The enrollment QR code as inline SVG (nothing leaves the server). Marked
    safe so the page draws it instead of showing the markup as text."""
    return Markup(segno.make(uri, error='m').svg_inline(scale=5, dark='#111', light='#fff', border=2))


def verify(user, code):
    """Check a 6-digit code against the user's saved secret. Accepts the
    neighbouring 30s steps for clock drift, and never the same step twice."""
    secret = decrypt(user.totp_secret) if user.totp_secret else None
    if not secret:
        return False
    return verify_with_secret(user, secret, code)


def verify_with_secret(user, secret, code):
    code = (code or '').replace(' ', '').strip()
    if not code.isdigit() or len(code) != 6:
        return False
    totp = pyotp.TOTP(secret)
    now_step = int(time.time()) // 30
    for step in (now_step - 1, now_step, now_step + 1):
        if step <= (user.totp_last_step or 0):
            continue
        if secrets.compare_digest(totp.at(step * 30), code):
            user.totp_last_step = step
            return True
    return False


def store_secret(user, secret):
    user.totp_secret = encrypt(secret)


def make_recovery_codes(user, count=10):
    """Replace the user's recovery codes; returns the plain codes to show once."""
    user.recovery_codes.clear()
    codes = []
    for _ in range(count):
        code = f'{secrets.token_hex(3)}-{secrets.token_hex(3)}'
        codes.append(code)
        user.recovery_codes.append(RecoveryCode(code_hash=hash_password(code)))
    return codes


def use_recovery_code(user, code):
    code = (code or '').strip().lower()
    for rc in user.recovery_codes:
        if rc.used_at is None and check_password(rc.code_hash, code):
            rc.used_at = utcnow()
            return True
    return False


def recovery_codes_left(user):
    return sum(1 for rc in user.recovery_codes if rc.used_at is None)
