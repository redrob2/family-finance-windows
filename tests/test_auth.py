import re

from app.crypto import get_setting
from app.extensions import db
from app.models import AuditLog, Setting, User

from conftest import PASSWORD, setup_admin, totp_code


def test_first_run_goes_to_setup(client):
    resp = client.get('/')
    assert resp.status_code == 302 and resp.headers['Location'].endswith('/setup')


def test_setup_needs_the_code(client):
    resp = client.post('/setup', data={'setup_code': 'WRONG', 'username': 'jordan',
                                       'password': PASSWORD, 'confirm': PASSWORD})
    assert b"setup code isn" in resp.data
    assert User.query.count() == 0


def test_setup_rejects_short_password(client):
    resp = client.post('/setup', data={'setup_code': get_setting('setup_code_plain'),
                                       'username': 'jordan', 'password': 'short', 'confirm': 'short'})
    assert b'12 characters' in resp.data


def test_setup_enroll_and_sign_in(client):
    user = setup_admin(client)
    assert user.totp_enabled and user.is_admin
    assert client.get('/').status_code == 200
    # Setup code is gone after use
    assert get_setting('setup_code_hash') is None
    assert client.get('/setup').status_code == 302


def test_password_alone_is_not_enough(client, app):
    user = setup_admin(client)
    client.post('/logout')
    resp = client.post('/login', data={'username': 'jordan', 'password': PASSWORD})
    assert resp.headers['Location'].endswith('/login/code')
    # Not signed in yet
    assert client.get('/').status_code == 302
    resp = client.post('/login/code', data={'code': '000000'})
    assert b"didn" in resp.data
    resp = client.post('/login/code', data={'code': totp_code(user, 30)})
    assert resp.status_code == 302
    assert client.get('/').status_code == 200


def test_sign_in_returns_to_requested_page(client):
    user = setup_admin(client)
    client.post('/logout')
    client.post('/login?next=/plan/household', data={'username': 'jordan', 'password': PASSWORD})
    resp = client.post('/login/code', data={'code': totp_code(user, 30)})
    assert resp.headers['Location'].endswith('/plan/household')
    client.post('/logout')
    client.post('/login?next=//evil.example/x', data={'username': 'jordan', 'password': PASSWORD})
    db.session.get(User, user.id).totp_last_step = 0  # allow reusing a code in this test
    db.session.commit()
    resp = client.post('/login/code', data={'code': totp_code(user)})
    assert resp.headers['Location'].endswith('/') and 'evil' not in resp.headers['Location']


def test_code_cannot_be_reused(client):
    user = setup_admin(client)  # used the current code to enroll
    client.post('/logout')
    client.post('/login', data={'username': 'jordan', 'password': PASSWORD})
    resp = client.post('/login/code', data={'code': user.enroll_code})
    assert resp.status_code == 200  # rejected: already used to enroll


def test_recovery_code_signs_in_once(client):
    client.get('/')
    code = get_setting('setup_code_plain')
    client.post('/setup', data={'setup_code': code, 'username': 'jordan', 'password': PASSWORD,
                                'confirm': PASSWORD})
    client.get('/login/enroll')
    user = User.query.one()
    resp = client.post('/login/enroll', data={'code': totp_code(user)})
    recovery = re.findall(r'<code>([0-9a-f]{6}-[0-9a-f]{6})</code>', resp.data.decode())
    assert len(recovery) == 10
    client.post('/logout')
    client.post('/login', data={'username': 'jordan', 'password': PASSWORD})
    assert client.post('/login/code', data={'code': recovery[0]}).status_code == 302
    client.post('/logout')
    client.post('/login', data={'username': 'jordan', 'password': PASSWORD})
    assert client.post('/login/code', data={'code': recovery[0]}).status_code == 200


def test_lockout_after_wrong_passwords(client, app):
    setup_admin(client)
    client.post('/logout')
    for _ in range(app.config['MAX_FAILED_LOGINS']):
        client.post('/login', data={'username': 'jordan', 'password': 'nope nope nope'})
    resp = client.post('/login', data={'username': 'jordan', 'password': PASSWORD})
    assert b'locked' in resp.data
    assert AuditLog.query.filter_by(action='account_locked').count() == 1


def test_outside_network_refused(client):
    resp = client.get('/login', environ_base={'REMOTE_ADDR': '8.8.8.8'})
    assert resp.status_code == 403
    assert client.get('/healthz', environ_base={'REMOTE_ADDR': '8.8.8.8'}).status_code == 200
    assert client.get('/login', environ_base={'REMOTE_ADDR': '100.101.102.103'}).status_code != 403


def test_forwarded_header_ignored_without_trust_proxy(client):
    resp = client.get('/login', environ_base={'REMOTE_ADDR': '8.8.8.8'},
                      headers={'X-Forwarded-For': '192.168.1.5'})
    assert resp.status_code == 403


def test_security_headers(client):
    resp = client.get('/setup')
    assert "script-src 'self'" in resp.headers['Content-Security-Policy']
    assert resp.headers['Cache-Control'] == 'no-store'
    assert resp.headers['X-Frame-Options'] == 'DENY'


def test_new_person_must_change_password_and_enroll(client):
    setup_admin(client)
    resp = client.post('/settings/people', data={'action': 'add', 'username': 'partner',
                                                 'display_name': 'Partner', 'is_admin': 'on'})
    temp = re.search(r'<code class="secret">([^<]+)</code>', resp.data.decode()).group(1)
    client.post('/logout')
    resp = client.post('/login', data={'username': 'partner', 'password': temp})
    assert resp.headers['Location'].endswith('/login/new-password')
    resp = client.post('/login/new-password', data={'password': 'another long passphrase',
                                                    'confirm': 'another long passphrase'})
    assert resp.headers['Location'].endswith('/login/enroll')
    assert client.get('/').status_code == 302  # still not signed in
    client.get('/login/enroll')
    partner = User.query.filter_by(username='partner').one()
    client.post('/login/enroll', data={'code': totp_code(partner)})
    assert client.get('/').status_code == 200


def test_password_change_signs_out_other_devices(app, client):
    user = setup_admin(client)
    other = app.test_client()
    other.post('/login', data={'username': 'jordan', 'password': PASSWORD})
    other.post('/login/code', data={'code': totp_code(user, 30)})
    assert other.get('/').status_code == 200
    client.post('/account', data={'action': 'password', 'current_password': PASSWORD,
                                  'password': 'a brand new passphrase', 'confirm': 'a brand new passphrase'})
    assert other.get('/').status_code == 302
    assert client.get('/').status_code == 200


def test_secrets_are_encrypted_at_rest(client):
    setup_admin(client)
    client.post('/settings/', data={'action': 'save', 'server_url': 'http://192.168.1.50:4444',
                                    'sync_id': 'abc', 'password': 'actual-pass-123'})
    row = db.session.get(Setting, 'actual_password')
    assert row.encrypted and 'actual-pass-123' not in row.value
    assert get_setting('actual_password') == 'actual-pass-123'
    # Saved secret is never sent back to the browser
    page = client.get('/settings/').data.decode()
    assert 'actual-pass-123' not in page


def test_master_key_accepts_passphrase(tmp_path):
    import pytest
    from cryptography.fernet import Fernet
    from app.crypto import master_key_from
    salt = str(tmp_path / 'master.salt')
    key = master_key_from('four random words here', salt)
    assert Fernet(key).decrypt(Fernet(key).encrypt(b'x')) == b'x'
    for _ in range(20):  # same salt file, same key, every restart
        assert master_key_from('four random words here', salt) == key
    assert master_key_from('other random words here', salt) != key
    ready = Fernet.generate_key().decode()
    assert master_key_from(ready, salt) == ready.encode()
    with pytest.raises(SystemExit):
        master_key_from('short', salt)


def test_enroll_page_draws_qr_code(client):
    code = get_setting('setup_code_plain')
    client.post('/setup', data={'setup_code': code, 'username': 'jordan', 'password': PASSWORD,
                                'confirm': PASSWORD})
    page = client.get('/login/enroll').data.decode()
    assert '<svg' in page and '&lt;svg' not in page


def test_cookie_secure_only_over_https(app, client):
    """The same app works by IP over http and at an https name through a proxy."""
    from conftest import PASSWORD, setup_admin
    setup_admin(client)
    client.post('/logout')
    form = {'username': 'jordan', 'password': PASSWORD}
    session_cookie = lambda r: next(c for c in r.headers.getlist('Set-Cookie') if c.startswith('ff_session='))  # noqa: E731
    resp = client.post('/login', data=form)
    assert 'Secure' not in session_cookie(resp) and 'Strict-Transport-Security' not in resp.headers
    resp = client.post('/login', data=form, base_url='https://finance.example.test')
    assert 'Secure' in session_cookie(resp) and 'Strict-Transport-Security' in resp.headers


def _sign_in_remembered(client, user):
    user.totp_last_step = 0  # the test reuses one code; the app rightly refuses a reused one
    db.session.commit()
    client.post('/logout')
    client.post('/login', data={'username': 'jordan', 'password': PASSWORD})
    resp = client.post('/login/code', data={'code': totp_code(user, 30), 'remember': 'on'})
    cookie = next(c for c in resp.headers.getlist('Set-Cookie') if c.startswith('ff_device='))
    assert 'HttpOnly' in cookie and 'Max-Age=2592000' in cookie
    return resp


def test_remembered_device_skips_the_code_for_30_days(app, client):
    from datetime import timedelta
    from app.models import TrustedDevice, utcnow
    user = setup_admin(client)
    client.post('/logout')
    client.post('/login', data={'username': 'jordan', 'password': PASSWORD})
    assert 'Remember this device for 30 days' in client.get('/login/code').data.decode()
    _sign_in_remembered(client, user)
    device = TrustedDevice.query.one()
    assert device.token_hash not in client.get_cookie('ff_device').value  # only the hash is stored
    page = client.get('/account').data.decode()
    assert 'Remembered devices' in page and 'this one' in page

    client.post('/logout')
    resp = client.post('/login', data={'username': 'jordan', 'password': PASSWORD})
    assert resp.headers['Location'] == '/'  # no code this time
    assert client.get('/').status_code == 200
    assert AuditLog.query.filter_by(action='sign_in', detail='password on a remembered device').count() == 1

    # still needs the right password
    client.post('/logout')
    resp = client.post('/login', data={'username': 'jordan', 'password': 'wrong password'})
    assert b'Wrong username or password' in resp.data
    # a forged token is ignored
    client.set_cookie('ff_device', f'{device.id}.not-the-token')
    resp = client.post('/login', data={'username': 'jordan', 'password': PASSWORD})
    assert resp.headers['Location'].endswith('/login/code')
    # after 30 days the code is asked again
    _sign_in_remembered(client, user)
    newest = TrustedDevice.query.order_by(TrustedDevice.id.desc()).first()
    newest.expires_at = utcnow() - timedelta(minutes=1)
    db.session.commit()
    client.post('/logout')
    resp = client.post('/login', data={'username': 'jordan', 'password': PASSWORD})
    assert resp.headers['Location'].endswith('/login/code')
    assert db.session.get(TrustedDevice, newest.id) is None


def test_remembered_device_is_for_one_person(app, client):
    user = setup_admin(client)
    _sign_in_remembered(client, user)
    client.post('/logout')
    partner = User(username='alex', display_name='Alex', password_hash=user.password_hash, totp_enabled=True,
                   totp_secret=user.totp_secret)
    db.session.add(partner)
    db.session.commit()
    resp = client.post('/login', data={'username': 'alex', 'password': PASSWORD})
    assert resp.headers['Location'].endswith('/login/code')


def test_sign_out_everywhere_forgets_devices(app, client):
    from app.models import TrustedDevice
    user = setup_admin(client)
    _sign_in_remembered(client, user)
    client.post('/account', data={'action': 'signout_all', 'current_password': PASSWORD})
    assert TrustedDevice.query.count() == 0
    client.post('/logout')
    resp = client.post('/login', data={'username': 'jordan', 'password': PASSWORD})
    assert resp.headers['Location'].endswith('/login/code')
    # a password change ends it too
    _sign_in_remembered(client, user)
    client.post('/account', data={'action': 'password', 'current_password': PASSWORD,
                                  'password': 'a brand new passphrase', 'confirm': 'a brand new passphrase'})
    client.post('/logout')
    resp = client.post('/login', data={'username': 'jordan', 'password': 'a brand new passphrase'})
    assert resp.headers['Location'].endswith('/login/code')


def test_installable_app_files_are_public_and_hold_no_data(client):
    resp = client.get('/manifest.webmanifest')  # before any account exists, and signed out
    assert resp.status_code == 200 and resp.mimetype == 'application/manifest+json'
    data = resp.get_json()
    assert data['display'] == 'standalone' and data['start_url'] == '/'
    assert any(i['sizes'] == '512x512' for i in data['icons'])
    sw = client.get('/sw.js')
    assert sw.status_code == 200 and sw.mimetype == 'text/javascript' and 'cache' not in sw.data.decode().lower()


def test_side_menu_and_hidden_pane(client):
    setup_admin(client)
    page = client.get('/').data.decode()
    assert 'id="sidebar"' in page and 'class="nav-heading">Planning' in page and 'sidebar-hidden' not in page
    client.set_cookie('ff_sidebar', 'hidden')
    assert 'sidebar-hidden' in client.get('/').data.decode()
