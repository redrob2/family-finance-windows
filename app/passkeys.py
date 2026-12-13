"""Passkeys (WebAuthn): after the password, Face ID, a fingerprint or a device
PIN in place of the authenticator-app code.

Browsers only allow passkeys on an https address with a name, so they're
offered only when the page was opened at PUBLIC_URL (e.g.
https://finance.home.example.com, through a reverse proxy). Opened any other
way, by IP or over plain http, sign-in is password + authenticator code as
before. A passkey is tied to that name: changing PUBLIC_URL means adding
passkeys again.

The password is always asked first; the passkey (this device, plus your face,
finger or PIN on it: user verification is required) replaces the code.
Only the public key is stored here; the private key never leaves the device.
"""
import ipaddress
import json
import time
from urllib.parse import urlsplit

from flask import current_app, request, session
from webauthn import (base64url_to_bytes, generate_authentication_options,
                      generate_registration_options, options_to_json,
                      verify_authentication_response, verify_registration_response)
from webauthn.helpers import bytes_to_base64url
from webauthn.helpers.structs import (AuthenticatorSelectionCriteria, PublicKeyCredentialDescriptor,
                                      ResidentKeyRequirement, UserVerificationRequirement)

from .extensions import db
from .models import Passkey, utcnow

CHALLENGE_SECONDS = 300
MAX_PER_USER = 10


class PasskeyError(Exception):
    """A message fit to show; `user` is set when a known passkey failed its check."""

    def __init__(self, message, user=None):
        super().__init__(message)
        self.user = user


def _public():
    return urlsplit(current_app.config['PUBLIC_URL'])


def configured():
    """PUBLIC_URL is an https address with a name (not an IP)."""
    url = _public()
    if url.scheme != 'https' or not url.hostname:
        return False
    try:
        ipaddress.ip_address(url.hostname)
        return False
    except ValueError:
        return True


def available():
    """Passkeys can be used on this request: https, at the PUBLIC_URL name."""
    return configured() and request.is_secure and request.host.lower() == _public().netloc.lower()


def address():
    return f'{_public().scheme}://{_public().netloc}'


def _rp_id():
    return _public().hostname


def _descriptors(user):
    return [PublicKeyCredentialDescriptor(id=base64url_to_bytes(p.credential_id)) for p in user.passkeys]


def _take(key, user_id=None):
    """The challenge saved for this step, once, if it's fresh."""
    saved = session.pop(key, None)
    if not saved or time.time() - saved.get('at', 0) > CHALLENGE_SECONDS:
        raise PasskeyError('That took too long. Try again.')
    if user_id is not None and saved.get('uid') != user_id:
        raise PasskeyError('Try again.')
    return saved


# --- adding a passkey ---------------------------------------------------------------

def registration_options(user):
    if len(user.passkeys) >= MAX_PER_USER:
        raise PasskeyError(f'You have {MAX_PER_USER} passkeys already. Remove one first.')
    if not user.webauthn_id:
        import secrets
        user.webauthn_id = bytes_to_base64url(secrets.token_bytes(32))
        db.session.commit()
    opts = generate_registration_options(
        rp_id=_rp_id(), rp_name=current_app.config['APP_NAME'],
        user_id=base64url_to_bytes(user.webauthn_id), user_name=user.username,
        user_display_name=user.display_name, exclude_credentials=_descriptors(user),
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.REQUIRED,
            user_verification=UserVerificationRequirement.REQUIRED),
        timeout=CHALLENGE_SECONDS * 1000)
    session['pk_reg'] = {'c': bytes_to_base64url(opts.challenge), 'at': time.time(), 'uid': user.id}
    return options_to_json(opts)


def register(user, credential, name):
    saved = _take('pk_reg', user.id)
    try:
        v = verify_registration_response(
            credential=credential, expected_challenge=base64url_to_bytes(saved['c']),
            expected_rp_id=_rp_id(), expected_origin=address(), require_user_verification=True)
    except Exception as e:  # noqa: BLE001 - any failure means the passkey isn't added
        current_app.logger.info('Passkey registration refused: %s', e)
        raise PasskeyError("The passkey couldn't be checked. Try again.")
    cred_id = bytes_to_base64url(v.credential_id)
    if Passkey.query.filter_by(credential_id=cred_id).first():
        raise PasskeyError('That passkey is already added.')
    transports = []
    try:
        transports = (json.loads(credential) if isinstance(credential, str) else credential) \
            .get('response', {}).get('transports') or []
    except (ValueError, AttributeError):
        pass
    pk = Passkey(user_id=user.id, credential_id=cred_id, public_key=v.credential_public_key,
                 sign_count=v.sign_count, name=(name or '').strip()[:60] or 'Passkey',
                 transports=','.join(str(t) for t in transports)[:100] or None,
                 synced=bool(getattr(v, 'credential_backed_up', False)))
    db.session.add(pk)
    return pk


# --- signing in -------------------------------------------------------------------

def authentication_options(user):
    """A challenge for this person's passkeys (after their password)."""
    if not user.passkeys:
        raise PasskeyError("You haven't added a passkey yet. Use your authenticator code.")
    opts = generate_authentication_options(
        rp_id=_rp_id(), allow_credentials=_descriptors(user),
        user_verification=UserVerificationRequirement.REQUIRED, timeout=CHALLENGE_SECONDS * 1000)
    session['pk_auth'] = {'c': bytes_to_base64url(opts.challenge), 'at': time.time(), 'uid': user.id}
    return options_to_json(opts)


def authenticate(credential):
    """The User the passkey belongs to, or PasskeyError. Updates the passkey's
    counter and last-used time (caller commits)."""
    saved = _take('pk_auth')
    try:
        data = json.loads(credential) if isinstance(credential, str) else dict(credential)
        cred_id = str(data.get('id') or data.get('rawId') or '')
    except (ValueError, TypeError):
        raise PasskeyError("The passkey couldn't be checked. Try again.")
    pk = Passkey.query.filter_by(credential_id=cred_id).first() if cred_id else None
    if pk is None:
        raise PasskeyError("That passkey isn't set up for this app (it may have been removed).")
    if pk.user_id != saved.get('uid'):
        raise PasskeyError("That passkey belongs to someone else's account.")
    handle = (data.get('response') or {}).get('userHandle')
    if handle and pk.user.webauthn_id and handle != pk.user.webauthn_id:
        raise PasskeyError("The passkey couldn't be checked. Try again.")
    try:
        v = verify_authentication_response(
            credential=data, expected_challenge=base64url_to_bytes(saved['c']), expected_rp_id=_rp_id(),
            expected_origin=address(), credential_public_key=pk.public_key,
            credential_current_sign_count=pk.sign_count, require_user_verification=True)
    except Exception as e:  # noqa: BLE001
        current_app.logger.info('Passkey sign-in refused: %s', e)
        raise PasskeyError("The passkey couldn't be checked. Try again.", pk.user)
    pk.sign_count = v.new_sign_count
    pk.last_used_at = utcnow()
    return pk.user


def remove_all(user):
    """Lost device / account reset: every passkey goes with the authenticator."""
    for pk in list(user.passkeys):
        db.session.delete(pk)

