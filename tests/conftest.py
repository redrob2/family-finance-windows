import os
import sys
import time

import pyotp
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app  # noqa: E402
from app.crypto import decrypt, get_setting  # noqa: E402
from app.extensions import db  # noqa: E402
from app.models import User  # noqa: E402

PASSWORD = 'correct horse battery staple'


@pytest.fixture
def app():
    app = create_app('testing')
    with app.app_context():
        yield app
        db.session.remove()
        db.drop_all()


@pytest.fixture
def client(app):
    return app.test_client()


def totp_code(user, offset=0):
    secret = decrypt(user.totp_secret)
    return pyotp.TOTP(secret).at(time.time() + offset)


def setup_admin(client, username='jordan'):
    """Run first-time setup and enrollment; returns the signed-in client's user."""
    code = get_setting('setup_code_plain')
    resp = client.post('/setup', data={'setup_code': code, 'username': username,
                                       'display_name': 'Jordan', 'password': PASSWORD,
                                       'confirm': PASSWORD})
    assert resp.status_code == 302 and resp.headers['Location'].endswith('/login/enroll')
    client.get('/login/enroll')  # creates the secret
    user = User.query.filter_by(username=username).one()
    user.enroll_code = totp_code(user)
    resp = client.post('/login/enroll', data={'code': user.enroll_code})
    assert b'recovery codes' in resp.data
    return user
