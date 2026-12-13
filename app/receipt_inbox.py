"""Weekly import of Wegmans receipt files dropped in a folder (by a job on
another machine). Files are imported, then deleted; receipts already here are
skipped, so overlapping files are harmless. If there's nothing to import, or a
file can't be read, an email goes out, since otherwise a stopped job would go
unnoticed. An unreadable file is moved to a "failed" subfolder, never deleted.
"""
import json
import os
import time
from datetime import datetime, timedelta

from flask import current_app

from . import receipts
from .crypto import get_setting, set_setting
from .extensions import db
from .security import audit

DEFAULT_DIR = os.environ.get('WEGMANS_INBOX_DIR') or '/wegmans-inbox'
DEFAULT_DAY = 0   # Monday
DEFAULT_HOUR = 8
MAX_BYTES = 4 * 1024 * 1024
SETTLE_SECONDS = 60   # a newer file may still be being written
MIN_DAYS = 21         # each file should cover at least the past 3 weeks
DAYS = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday']


def _int(key, default, low, high):
    try:
        return min(max(int(get_setting(key)), low), high)
    except (TypeError, ValueError):
        return default


def config():
    try:
        last = json.loads(get_setting('wegmans_inbox_last') or 'null')
    except ValueError:
        last = None
    return {'enabled': get_setting('wegmans_inbox_on') == '1',
            'dir': get_setting('wegmans_inbox_dir') or DEFAULT_DIR,
            'day': _int('wegmans_inbox_day', DEFAULT_DAY, 0, 6),
            'hour': _int('wegmans_inbox_hour', DEFAULT_HOUR, 0, 23),
            'email': get_setting('wegmans_inbox_email') or '',
            'last': last}


def save_config(enabled, folder, day, hour, email=None):
    if email is not None:
        set_setting('wegmans_inbox_email', ', '.join(a.strip() for a in email.split(',') if '@' in a)[:300])
    was_on = get_setting('wegmans_inbox_on') == '1'
    set_setting('wegmans_inbox_on', '1' if enabled else '0')
    set_setting('wegmans_inbox_dir', (folder or '').strip() or DEFAULT_DIR)
    set_setting('wegmans_inbox_day', str(min(max(int(day), 0), 6)))
    set_setting('wegmans_inbox_hour', str(min(max(int(hour), 0), 23)))
    if enabled and not was_on:  # counts from now: no "no files" email for a slot already past
        set_setting('wegmans_inbox_ran_at', datetime.now().isoformat(timespec='seconds'))


def _last_slot(cfg, now):
    slot = now.replace(hour=cfg['hour'], minute=0, second=0, microsecond=0)
    slot -= timedelta(days=(slot.weekday() - cfg['day']) % 7)
    return slot if slot <= now else slot - timedelta(days=7)


def due(now=None):
    """The chosen day and hour has passed since the last run."""
    now = now or datetime.now()
    cfg = config()
    if not cfg['enabled']:
        return False
    try:
        ran = datetime.fromisoformat(get_setting('wegmans_inbox_ran_at') or '')
    except ValueError:
        return True
    return ran < _last_slot(cfg, now)


def next_run(now=None):
    now = now or datetime.now()
    return _last_slot(config(), now) + timedelta(days=7)


def folder_problem(path):
    if not path or not os.path.isabs(path):
        return ('Enter the folder as a full path, like C:\\Receipts.' if current_app.config['DESKTOP_APP'] else
                'Enter the folder as a full path inside the container, like /wegmans-inbox.')
    if not os.path.isdir(path):
        if current_app.config['DESKTOP_APP']:
            return f"{path} doesn't exist. Create it first, or pick another folder."
        return (f"{path} doesn't exist in the container. Map it to a share in the container's settings "
                '(Docker tab → Edit → Wegmans inbox).')
    if not os.access(path, os.R_OK | os.W_OK | os.X_OK):
        return f"The app can't read and delete files in {path}. Check the folder's permissions."
    return None


def _files(folder, now):
    """(ready, still being written): plain .json files, oldest first."""
    ready, fresh = [], []
    with os.scandir(folder) as it:
        for e in it:
            if e.name.lower().endswith('.json') and e.is_file(follow_symlinks=False):
                mtime = e.stat(follow_symlinks=False).st_mtime
                (fresh if now - mtime < SETTLE_SECONDS else ready).append((mtime, e.path, e.name))
    return sorted(ready), sorted(fresh)


def _set_aside(folder, path, name):
    """Move a file that can't be imported to failed/ so it's kept and not retried."""
    target = os.path.join(folder, 'failed')
    os.makedirs(target, exist_ok=True)
    os.replace(path, os.path.join(target, f'{datetime.now():%Y%m%d-%H%M%S}-{name}'))


def mail_settings():
    """How failure emails go out: the alert mail server from Settings -> Alerts,
    or, if that isn't filled in, the Gmail account and app password already
    saved for reading order emails (Settings -> Connections)."""
    from .notify import email_config
    cfg = email_config()
    box = receipts.mail_config()
    if not cfg['host'] and box['host'] == 'imap.gmail.com' and box['user'] and box['password']:
        cfg.update(host='smtp.gmail.com', port=587, security='starttls', user=box['user'],
                   password=box['password'], sender=box['user'])
    extra = [a.strip() for a in (get_setting('wegmans_inbox_email') or '').split(',') if a.strip()]
    cfg['to'] = list(dict.fromkeys(cfg['to'] + extra)) or ([box['user']] if box['user'] else [])
    return cfg


def _email(subject, body):
    from .notify import _log, send_email
    cfg = mail_settings()
    app_name = current_app.config['APP_NAME']
    subject = f'{app_name}: {subject}'
    if not (cfg['host'] and cfg['to'] and cfg['sender']):
        current_app.logger.warning('Wegmans import problem, and email is not set up: %s', subject)
        return False
    try:
        send_email(subject, body, cfg)
        _log('email', True, subject)
        return True
    except Exception as e:  # noqa: BLE001 - recorded in Settings; the import result stands
        current_app.logger.warning('Wegmans import email failed: %s', e)
        _log('email', False, subject, str(e))
        return False


def _finish(status, message, now, mark_ran=True):
    result = {'at': now.isoformat(timespec='seconds'), 'status': status, 'message': message[:1000]}
    set_setting('wegmans_inbox_last', json.dumps(result))
    if mark_ran:
        set_setting('wegmans_inbox_ran_at', now.isoformat(timespec='seconds'))
    audit('wegmans_inbox', f'{status}: {message}'[:300], user=None)
    db.session.commit()
    return result


def run(now=None):
    """Import everything in the folder. Returns {at, status, message}; status is
    ok, none (no files), error, or waiting (a file is still being written)."""
    now = now or datetime.now()
    cfg = config()
    folder = cfg['dir']
    problem = folder_problem(folder)
    if problem:
        _email('Wegmans import failed', f'The weekly Wegmans receipt import could not run.\n\n{problem}')
        return _finish('error', problem, now)
    try:
        ready, fresh = _files(folder, time.time())
    except OSError as e:
        _email('Wegmans import failed', f'The weekly Wegmans receipt import could not read {folder}.\n\n{e}')
        return _finish('error', f"Couldn't read {folder}: {e}", now)
    if not ready and fresh:
        return _finish('waiting', f'{len(fresh)} file(s) are still being written; trying again at the next sync.',
                       now, mark_ran=False)
    if not ready:
        message = f'No .json files in {folder}.'
        _email('Wegmans import failed: no receipt files',
               f'The weekly Wegmans receipt import found no .json files in {folder}, so no receipts were '
               'imported this week.\n\nCheck that the job on the Linux VM ran and can write to that folder.')
        return _finish('none', message, now)

    new = old = files_ok = 0
    failed, warnings = [], []
    for _, path, name in ready:
        try:
            if os.path.getsize(path) > MAX_BYTES:
                raise receipts.ReceiptError('the file is larger than 4 MB')
            with open(path, encoding='utf-8') as f:
                data = json.load(f)
            added, known = receipts.import_receipts(data)
        except (ValueError, OSError, receipts.ReceiptError) as e:
            db.session.rollback()
            failed.append(f'{name}: {e}')
            try:
                _set_aside(folder, path, name)
            except OSError as e2:
                failed[-1] += f" (and it couldn't be moved to failed/: {e2})"
            continue
        new += added
        old += known
        files_ok += 1
        if not data.get('receipts'):
            warnings.append(f'{name} had no receipts in it.')
        days = data.get('days')
        if isinstance(days, (int, float)) and days < MIN_DAYS:
            warnings.append(f'{name} only covers {days:g} days; it should cover at least {MIN_DAYS}.')
        try:
            os.remove(path)
        except OSError as e:
            warnings.append(f"{name} was imported but couldn't be deleted: {e}")

    receipts.match_all()
    approved = receipts.approve_and_write()
    message = (f'{files_ok} file(s): {new} new receipt(s), {old} already here, {approved} approved and sent to Actual.'
               + (f' Problems: {"; ".join(failed)}.' if failed else '')
               + (f' Notes: {" ".join(warnings)}' if warnings else ''))
    if failed or warnings:
        lines = '\n'.join(f'- {x}' for x in failed + warnings)
        _email('Wegmans import needs a look' if files_ok else 'Wegmans import failed',
               f'The weekly Wegmans receipt import had problems:\n\n{lines}\n\n'
               f'{new} new receipt(s) were imported. Files that could not be read are in {folder}/failed.')
    return _finish('error' if failed else 'ok', message, now)


def run_if_due():
    if due():
        return run()
    return None

