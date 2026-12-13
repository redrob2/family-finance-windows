"""Encrypted backups to a folder outside appdata (another Unraid share or disk).

Each backup is one file holding a consistent copy of the database and the
keys folder, so it can rebuild the app on its own. It's encrypted with a
key made from a backup passphrase you choose: without the passphrase the
file is unreadable, so a copy of the backup share alone exposes nothing.
The passphrase itself isn't stored; only the key made from it is (encrypted,
like the other secrets), so scheduled backups can run.

    file = b'FFBK1' + salt (16 bytes) + Fernet token of a .tar.gz

Restore with:  flask --app run:app restore-backup FILE --to FOLDER
"""
import base64
import io
import os
import sqlite3
import tarfile
import tempfile
from datetime import datetime, timedelta

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
from flask import current_app

from .crypto import get_setting, set_setting
from .extensions import db

MAGIC = b'FFBK1'
PREFIX = 'finance-backup-'
SUFFIX = '.ffbk'
DEFAULT_DIR = os.environ.get('BACKUP_DIR') or '/backups'
DEFAULT_KEEP = 14
EVERY_HOURS = 23  # once a day, at the first sync after this long


class BackupError(Exception):
    pass


def _derive(passphrase, salt):
    kdf = Scrypt(salt=salt, length=32, n=2 ** 15, r=8, p=1)
    return base64.urlsafe_b64encode(kdf.derive(passphrase.encode()))


def config():
    try:
        keep = max(1, min(int(get_setting('backup_keep') or DEFAULT_KEEP), 365))
    except ValueError:
        keep = DEFAULT_KEEP
    return {
        'enabled': get_setting('backup_enabled') == '1',
        'dir': get_setting('backup_dir') or DEFAULT_DIR,
        'keep': keep,
        'has_key': bool(get_setting('backup_key')),
        'last_ok': get_setting('backup_last_ok'),
        'last_error': get_setting('backup_last_error'),
        'last_file': get_setting('backup_last_file'),
    }


def set_passphrase(passphrase):
    if len(passphrase or '') < 12:
        raise BackupError('Use a passphrase of at least 12 characters (a few random words works well).')
    salt = os.urandom(16)
    set_setting('backup_key', _derive(passphrase, salt).decode(), secret=True)
    set_setting('backup_salt', base64.b64encode(salt).decode())


def folder_problem(path):
    """Why backups can't be written to this folder, or None."""
    if not path or not os.path.isabs(path):
        return ('Enter the folder as a full path, like D:\\Backups.' if current_app.config['DESKTOP_APP'] else
                'Enter the folder as a full path inside the container, like /backups.')
    data = os.path.realpath(current_app.config['DATA_PATH'])
    real = os.path.realpath(path)
    if real == data or real.startswith(data + os.sep):
        return "That folder is inside the app's own data: a backup there is lost with it. Use a different folder."
    if not os.path.isdir(path):
        if current_app.config['DESKTOP_APP']:
            return f"{path} doesn't exist. Create it first, or pick another folder."
        return (f"{path} doesn't exist in the container. Map it to a share or disk in the container's "
                'settings on Unraid (Docker tab → Edit → Backups folder).')
    if not os.access(path, os.W_OK):
        return f"The app can't write to {path}. Check the folder's permissions."
    return None


def _bundle():
    """The database (SQLite's own backup API, so it's consistent while the
    app runs) and the keys folder, as .tar.gz bytes."""
    uri = current_app.config['SQLALCHEMY_DATABASE_URI']
    if not uri.startswith('sqlite:///'):
        raise BackupError('Only the built-in SQLite database can be backed up.')
    db_path = uri[len('sqlite:///'):]
    buf = io.BytesIO()
    with tempfile.TemporaryDirectory() as tmp:
        copy = os.path.join(tmp, 'finance.db')
        src, dst = sqlite3.connect(db_path), sqlite3.connect(copy)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        with tarfile.open(fileobj=buf, mode='w:gz') as tar:
            tar.add(copy, arcname='finance.db')
            keys = os.path.join(current_app.config['DATA_PATH'], 'keys')
            if os.path.isdir(keys):
                for name in sorted(os.listdir(keys)):
                    tar.add(os.path.join(keys, name), arcname=f'keys/{name}')
    return buf.getvalue()


def run(reason='schedule'):
    """Write one encrypted backup and prune old ones. Returns the file path;
    raises BackupError (also recorded for the Settings page and alerts)."""
    cfg = config()
    try:
        if not cfg['has_key']:
            raise BackupError('Set a backup passphrase first.')
        problem = folder_problem(cfg['dir'])
        if problem:
            raise BackupError(problem)
        key = get_setting('backup_key')
        salt = base64.b64decode(get_setting('backup_salt'))
        data = MAGIC + salt + Fernet(key.encode()).encrypt(_bundle())
        name = f'{PREFIX}{datetime.now():%Y%m%d-%H%M%S}{SUFFIX}'
        path = os.path.join(cfg['dir'], name)
        part = path + '.part'
        with open(part, 'wb') as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(part, path)
        old = sorted(f for f in os.listdir(cfg['dir']) if f.startswith(PREFIX) and f.endswith(SUFFIX))
        for f in old[:-cfg['keep']]:
            os.remove(os.path.join(cfg['dir'], f))
    except (BackupError, OSError) as e:
        set_setting('backup_last_error', f'{datetime.now():%Y-%m-%d %H:%M}: {e}'[:300])
        db.session.commit()
        raise BackupError(str(e)) from e
    set_setting('backup_last_ok', datetime.now().isoformat(timespec='seconds'))
    set_setting('backup_last_error', '')
    set_setting('backup_last_file', f'{name} ({len(data) / 1e6:.1f} MB)')
    from .security import audit
    audit('backup', f'{reason}: {name}', user=None)
    db.session.commit()
    return path


def due(now=None):
    cfg = config()
    if not cfg['enabled']:
        return False
    if not cfg['last_ok']:
        return True
    try:
        return (now or datetime.now()) - datetime.fromisoformat(cfg['last_ok']) >= timedelta(hours=EVERY_HOURS)
    except ValueError:
        return True


def run_if_due():
    if due():
        try:
            return run('schedule')
        except BackupError as e:
            current_app.logger.warning('Backup failed: %s', e)
    return None


def stale_days(now=None):
    """Days since the last good backup when backups are on (None when off or fine)."""
    cfg = config()
    if not cfg['enabled']:
        return None
    if not cfg['last_ok']:
        return float('inf') if cfg['last_error'] else None
    try:
        days = ((now or datetime.now()) - datetime.fromisoformat(cfg['last_ok'])).days
    except ValueError:
        return None
    return days if days >= 3 else None


def decrypt_file(path, passphrase):
    with open(path, 'rb') as f:
        raw = f.read()
    if not raw.startswith(MAGIC):
        raise BackupError("That isn't a backup file from this app.")
    salt, token = raw[len(MAGIC):len(MAGIC) + 16], raw[len(MAGIC) + 16:]
    try:
        return Fernet(_derive(passphrase, salt)).decrypt(token)
    except InvalidToken:
        raise BackupError('Wrong passphrase (or the file is damaged).')


def restore(path, passphrase, target):
    """Unpack a backup into `target` (finance.db and keys/). Refuses to
    overwrite an existing database."""
    bundle = decrypt_file(path, passphrase)
    if os.path.exists(os.path.join(target, 'finance.db')):
        raise BackupError(f'{target} already has a finance.db. Restore into an empty folder.')
    os.makedirs(os.path.join(target, 'keys'), mode=0o700, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(bundle), mode='r:gz') as tar:
        for m in tar.getmembers():
            ok = m.isfile() and (m.name == 'finance.db' or (m.name.startswith('keys/') and '/' not in m.name[5:]
                                                            and m.name[5:] not in ('', '.', '..')))
            if not ok:
                continue
            with tar.extractfile(m) as src:
                dest = os.path.join(target, m.name)
                fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, 'wb') as out:
                    out.write(src.read())
    return target
