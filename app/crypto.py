"""Keys, encrypted settings and password hashing."""
import base64
import hashlib
import os
import secrets

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from cryptography.fernet import Fernet, InvalidToken
from flask import current_app

from .extensions import db
from .models import Setting, utcnow

_hasher = PasswordHasher()  # Argon2id with the library's current recommended cost


def _key_dir(app):
    path = os.path.join(app.config['DATA_PATH'], 'keys')
    os.makedirs(path, mode=0o700, exist_ok=True)
    return path


def _read_or_create(path, make):
    """Read a key file, creating it (readable by the app user only) on first start."""
    if os.path.exists(path):
        with open(path, 'rb') as f:
            return f.read().strip()
    value = make()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'wb') as f:
        f.write(value)
    return value


def init_keys(app):
    if not app.config.get('SECRET_KEY'):
        app.config['SECRET_KEY'] = _read_or_create(
            os.path.join(_key_dir(app), 'secret_key'),
            lambda: secrets.token_hex(32).encode()).decode()
    master = app.config.get('MASTER_KEY')
    if master:
        key = master_key_from(master, os.path.join(_key_dir(app), 'master.salt'))
    else:
        key = _read_or_create(os.path.join(_key_dir(app), 'master.key'), Fernet.generate_key)
    app.extensions['fernet'] = Fernet(key)


def master_key_from(master, salt_path):
    """MASTER_KEY may be a ready-made Fernet key or any passphrase. A passphrase
    is stretched with scrypt (slow on purpose, so guessing it is expensive)
    using a random salt kept in the appdata folder."""
    try:
        Fernet(master.encode())
        return master.encode()
    except ValueError:
        pass
    if len(master) < 12:
        raise SystemExit('MASTER_KEY is too short: use a passphrase of at least 12 characters '
                         '(a few random words works well).')
    # Stored as hex text: key files are read back with whitespace trimmed
    salt = bytes.fromhex(_read_or_create(salt_path, lambda: secrets.token_hex(16).encode()).decode())
    raw = hashlib.scrypt(master.encode(), salt=salt, n=2 ** 15, r=8, p=1,
                         maxmem=64 * 1024 * 1024, dklen=32)
    return base64.urlsafe_b64encode(raw)


def encrypt(text):
    return current_app.extensions['fernet'].encrypt(text.encode()).decode()


def decrypt(token):
    try:
        return current_app.extensions['fernet'].decrypt(token.encode()).decode()
    except InvalidToken:
        # Wrong MASTER_KEY (e.g. changed in the template): treat as not set
        current_app.logger.error('A saved secret could not be decrypted - was MASTER_KEY changed?')
        return None


# --- settings ---------------------------------------------------------------

def get_setting(key, default=None):
    row = db.session.get(Setting, key)
    if row is None or row.value is None:
        return default
    return decrypt(row.value) if row.encrypted else row.value


def set_setting(key, value, secret=False):
    row = db.session.get(Setting, key) or Setting(key=key)
    if value is None or value == '':
        row.value = None
    else:
        row.value = encrypt(str(value)) if secret else str(value)
    row.encrypted = secret
    row.updated_at = utcnow()
    db.session.add(row)


def has_setting(key):
    row = db.session.get(Setting, key)
    return bool(row and row.value)


# --- passwords --------------------------------------------------------------

def hash_password(password):
    return _hasher.hash(password)


def check_password(stored_hash, password):
    try:
        return _hasher.verify(stored_hash, password)
    except (VerificationError, InvalidHashError):
        return False


def needs_rehash(stored_hash):
    try:
        return _hasher.check_needs_rehash(stored_hash)
    except InvalidHashError:
        return False


# A fixed hash so a wrong username takes as long as a wrong password
_DUMMY_HASH = None


def burn_password_check(password):
    global _DUMMY_HASH
    if _DUMMY_HASH is None:
        _DUMMY_HASH = _hasher.hash(secrets.token_hex(8))
    check_password(_DUMMY_HASH, password)


def password_problem(password, username=''):
    """None if the password is acceptable, otherwise a reason."""
    if len(password) < 12:
        return 'Use at least 12 characters (a few random words works well).'
    if username and username.lower() in password.lower():
        return "Don't include your username in the password."
    if len(set(password)) < 5:
        return 'That password is too repetitive.'
    return None
