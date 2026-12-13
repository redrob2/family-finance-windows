"""Passkeys, with a software authenticator that signs real WebAuthn responses."""
import hashlib
import json
import os
import struct

import cbor2
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec

from app.extensions import db
from app.models import AuditLog, Passkey, User
from conftest import PASSWORD, setup_admin

HOST = 'finance.example.test'
ORIGIN = f'https://{HOST}'


def b64u(b):
    import base64
    return base64.urlsafe_b64encode(b).rstrip(b'=').decode()


def unb64u(s):
    import base64
    return base64.urlsafe_b64decode(s + '=' * (-len(s) % 4))


class SoftKey:
    """A passkey on a pretend device: makes registration and sign-in responses."""

    def __init__(self, origin=ORIGIN, rp_id=HOST):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.cred_id = os.urandom(32)
        self.origin, self.rp_id = origin, rp_id
        self.count = 0
        self.user_handle = None

    def _client_data(self, kind, challenge):
        return json.dumps({'type': kind, 'challenge': challenge, 'origin': self.origin,
                           'crossOrigin': False}).encode()

    def create(self, options):
        self.user_handle = options['user']['id']
        nums = self.key.public_key().public_numbers()
        cose = cbor2.dumps({1: 2, 3: -7, -1: 1, -2: nums.x.to_bytes(32, 'big'), -3: nums.y.to_bytes(32, 'big')})
        auth_data = (hashlib.sha256(self.rp_id.encode()).digest() + bytes([0x45])  # UP, UV, AT
                     + struct.pack('>I', self.count) + b'\0' * 16
                     + struct.pack('>H', len(self.cred_id)) + self.cred_id + cose)
        att = cbor2.dumps({'fmt': 'none', 'attStmt': {}, 'authData': auth_data})
        return {'id': b64u(self.cred_id), 'rawId': b64u(self.cred_id), 'type': 'public-key',
                'response': {'clientDataJSON': b64u(self._client_data('webauthn.create', options['challenge'])),
                             'attestationObject': b64u(att), 'transports': ['internal']},
                'clientExtensionResults': {}, 'authenticatorAttachment': 'platform'}

    def get(self, options, uv=True):
        self.count += 1
        auth_data = (hashlib.sha256(self.rp_id.encode()).digest() + bytes([0x05 if uv else 0x01])
                     + struct.pack('>I', self.count))
        cd = self._client_data('webauthn.get', options['challenge'])
        sig = self.key.sign(auth_data + hashlib.sha256(cd).digest(), ec.ECDSA(hashes.SHA256()))
        return {'id': b64u(self.cred_id), 'rawId': b64u(self.cred_id), 'type': 'public-key',
                'response': {'clientDataJSON': b64u(cd), 'authenticatorData': b64u(auth_data),
                             'signature': b64u(sig), 'userHandle': self.user_handle},
                'clientExtensionResults': {}, 'authenticatorAttachment': 'platform'}


@pytest.fixture
def https(app, client):
    app.config.update(PUBLIC_URL=ORIGIN, SERVER_NAME=HOST, PREFERRED_URL_SCHEME='https')
    return client


def add_passkey(client, device, name='Phone'):
    opts = client.post('/account/passkeys/options', json={'current_password': PASSWORD}).get_json()
    assert opts['rp']['id'] == HOST and opts['authenticatorSelection']['userVerification'] == 'required'
    resp = client.post('/account/passkeys', json={'credential': device.create(opts), 'name': name})
    assert resp.status_code == 200, resp.get_json()
    return resp


def _password(client):
    client.post('/logout')
    resp = client.post('/login', data={'username': 'jordan', 'password': PASSWORD})
    assert resp.headers['Location'].endswith('/login/code')


def test_passkey_instead_of_the_code(app, https):
    user = setup_admin(https)
    assert 'Add a passkey' in https.get('/account').data.decode()
    assert https.post('/account/passkeys/options', json={'current_password': 'wrong'}).status_code == 400
    phone = SoftKey()
    add_passkey(https, phone, "Jordan's iPhone")
    pk = Passkey.query.one()
    assert pk.user_id == user.id and pk.name == "Jordan's iPhone" and pk.transports == 'internal'
    assert "Jordan&#39;s iPhone" in https.get('/account').data.decode()

    # the sign-in page has no passkey button: the password always comes first
    https.post('/logout')
    assert 'passkey' not in https.get('/login').data.decode().lower()
    assert https.post('/login/passkey/options', json={}).status_code == 400  # no password yet
    _password(https)
    assert 'Use a passkey' in https.get('/login/code').data.decode()
    opts = https.post('/login/passkey/options', json={}).get_json()
    assert [c['id'] for c in opts['allowCredentials']] == [b64u(phone.cred_id)]
    resp = https.post('/login/passkey', json={'credential': phone.get(opts)})
    assert resp.get_json() == {'redirect': '/'}
    assert https.get('/account').status_code == 200  # signed in
    assert db.session.get(Passkey, pk.id).sign_count == 1
    assert AuditLog.query.filter_by(action='sign_in', detail='password + passkey').count() == 1

    # the same signed response can't be used twice (one-time challenge)
    _password(https)
    opts = https.post('/login/passkey/options', json={}).get_json()
    good = phone.get(opts)
    assert https.post('/login/passkey', json={'credential': good}).status_code == 200
    _password(https)
    assert https.post('/login/passkey', json={'credential': good}).status_code == 400


def test_bad_passkeys_are_refused(app, https):
    setup_admin(https)
    phone = SoftKey()
    add_passkey(https, phone)
    # another site's passkey (phishing page) and a stranger's key
    for device in (SoftKey(origin='https://finance-example.evil'), SoftKey()):
        device.cred_id, device.user_handle = phone.cred_id, phone.user_handle
        _password(https)
        opts = https.post('/login/passkey/options', json={}).get_json()
        assert https.post('/login/passkey', json={'credential': device.get(opts)}).status_code == 400
    # no face/finger/PIN check
    _password(https)
    opts = https.post('/login/passkey/options', json={}).get_json()
    assert https.post('/login/passkey', json={'credential': phone.get(opts, uv=False)}).status_code == 400
    assert https.get('/account').status_code == 302  # still signed out
    assert db.session.get(User, 1).failed_logins == 3


def test_someone_elses_passkey_after_your_password(app, https):
    from conftest import totp_code  # noqa: F401
    jordan = setup_admin(https)
    phone = SoftKey()
    add_passkey(https, phone)
    alex = User(username='alex', display_name='Alex', password_hash=jordan.password_hash, totp_enabled=True,
               totp_secret=jordan.totp_secret)
    db.session.add(alex)
    db.session.commit()
    https.post('/logout')
    https.post('/login', data={'username': 'alex', 'password': PASSWORD})
    # Alex has no passkey: nothing to offer, and Jordan's can't be used for her
    assert https.post('/login/passkey/options', json={}).status_code == 400
    assert https.post('/login/passkey', json={'credential': phone.get({'challenge': b64u(b'x' * 32)})}).status_code == 400
    assert https.get('/account').status_code == 302


def test_passkeys_only_at_the_https_address(app, client):
    app.config.update(PUBLIC_URL=ORIGIN)
    setup_admin(client)  # http://localhost, like signing in by IP
    page = client.get('/account').data.decode()
    assert f'Open <a href="{ORIGIN}/account#passkeys">' in page and 'Add a passkey' not in page
    client.post('/logout')
    assert 'Sign in with a passkey' not in client.get('/login').data.decode()
    assert client.post('/login/passkey/options', json={}).status_code == 404


def test_reset_removes_passkeys(app, https):
    user = setup_admin(https)
    add_passkey(https, SoftKey())
    from click.testing import CliRunner  # noqa: F401
    runner = app.test_cli_runner()
    result = runner.invoke(args=['reset-2fa', 'jordan'])
    assert result.exit_code == 0
    assert Passkey.query.count() == 0 and db.session.get(User, user.id).totp_enabled is False
