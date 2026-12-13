"""Sends watchdog alerts to phones through Home Assistant, and by email.

Both channels have their own minimum severity. Email can leave out the
details (amounts, merchants) so only "you have new alerts" leaves the house.
"""
import smtplib
import ssl
from email.message import EmailMessage

import requests
from flask import current_app

from .crypto import get_setting
from .extensions import db
from .models import SEVERITIES, Flag, NotificationLog, utcnow

SEVERITY_LABELS = {'info': 'Everything', 'warning': 'Warnings and serious', 'serious': 'Serious only'}


def app_link(path='/alerts'):
    base = (get_setting('app_url') or current_app.config.get('PUBLIC_URL') or '').rstrip('/')
    if not base or 'localhost' in base:
        return None
    return base + path


def _at_least(flags, minimum):
    floor = SEVERITIES.get(minimum, 2)
    return [f for f in flags if f.severity_rank >= floor]


def _log(channel, ok, summary, error=None):
    db.session.add(NotificationLog(channel=channel, ok=ok, summary=summary[:300],
                                   error=(error or '')[:2000] or None))


# --- Home Assistant ---------------------------------------------------------

def ha_config():
    return {
        'enabled': get_setting('ha_enabled') == '1',
        'url': (get_setting('ha_url') or '').rstrip('/'),
        'token': get_setting('ha_token') or '',
        'services': [s.strip().removeprefix('notify.') for s in (get_setting('ha_services') or '').split(',')
                     if s.strip()],
        'min': get_setting('ha_min') or 'warning',
    }


def send_ha(title, message, cfg=None, tag='finance'):
    """Push to every configured notify service; raises on the first failure."""
    cfg = cfg or ha_config()
    if not (cfg['url'] and cfg['token'] and cfg['services']):
        raise RuntimeError('Home Assistant address, token and at least one notify service are needed.')
    data = {'group': 'finance', 'tag': tag}
    link = app_link()
    if link:
        data.update(url=link, clickAction=link)
    for service in cfg['services']:
        try:
            resp = requests.post(f"{cfg['url']}/api/services/notify/{service}",
                                 headers={'Authorization': f"Bearer {cfg['token']}"},
                                 json={'title': title, 'message': message, 'data': data}, timeout=15)
        except requests.Timeout:
            raise RuntimeError(f"Home Assistant at {cfg['url']} didn't answer. Check the address and port.")
        except requests.RequestException:
            raise RuntimeError(f"Couldn't connect to Home Assistant at {cfg['url']}. "
                               'Check the address and that Home Assistant is running.')
        if resp.status_code == 401:
            raise RuntimeError('Home Assistant refused the token.')
        if resp.status_code == 404:
            raise RuntimeError(f"{cfg['url']} answered, but it isn't Home Assistant's API. "
                               'Check the address and port (Home Assistant uses 8123 by default).')
        if resp.status_code == 400:
            raise RuntimeError(f'Home Assistant has no notify service "{service}".')
        resp.raise_for_status()


# --- email ------------------------------------------------------------------

def email_config():
    return {
        'enabled': get_setting('email_enabled') == '1',
        'host': get_setting('smtp_host') or '',
        'port': int(get_setting('smtp_port') or 587),
        'security': get_setting('smtp_security') or 'starttls',
        'user': get_setting('smtp_user') or '',
        'password': get_setting('smtp_password') or '',
        'sender': get_setting('email_from') or get_setting('smtp_user') or '',
        'to': [a.strip() for a in (get_setting('email_to') or '').split(',') if a.strip()],
        'min': get_setting('email_min') or 'warning',
        'details': get_setting('email_details') == '1',
    }


def send_email(subject, body, cfg=None):
    cfg = cfg or email_config()
    if not (cfg['host'] and cfg['to'] and cfg['sender']):
        raise RuntimeError('Mail server, From and To addresses are needed.')
    msg = EmailMessage()
    msg['Subject'] = subject
    msg['From'] = cfg['sender']
    msg['To'] = ', '.join(cfg['to'])
    msg.set_content(body)
    context = ssl.create_default_context()
    if cfg['security'] == 'ssl':
        server = smtplib.SMTP_SSL(cfg['host'], cfg['port'], context=context, timeout=20)
    else:
        server = smtplib.SMTP(cfg['host'], cfg['port'], timeout=20)
    with server:
        if cfg['security'] == 'starttls':
            server.starttls(context=context)
        if cfg['user']:
            server.login(cfg['user'], cfg['password'])
        server.send_message(msg)


# --- sending new flags ------------------------------------------------------

def _app_name():
    return current_app.config['APP_NAME']


def _ha_messages(flags):
    if len(flags) <= 3:
        return [(f.title, (f.detail or '')[:240], f'finance-{f.id}') for f in flags]
    worst = sorted(flags, key=lambda f: -f.severity_rank)[:3]
    lines = '\n'.join(f'• {f.title}' for f in worst)
    return [(f'{_app_name()}: {len(flags)} new alerts', f'{lines}\n…and {len(flags) - 3} more.',
             'finance-summary')]


def _email_body(flags, details):
    link = app_link()
    if not details:
        body = (f'{_app_name()} has {len(flags)} new alert{"s" if len(flags) != 1 else ""} '
                'for you to look at.')
    else:
        parts = [f'{_app_name()} found {len(flags)} new thing{"s" if len(flags) != 1 else ""} to look at:\n']
        for f in sorted(flags, key=lambda f: -f.severity_rank):
            parts.append(f'[{f.severity.upper()}] {f.title}\n{f.detail or ""}\n')
        body = '\n'.join(parts)
    if link:
        body += f'\n\nOpen the app: {link}\n(Works on the home network or VPN.)'
    return body


def send_pending():
    """Notify about open flags that haven't been sent yet, then mark them sent."""
    pending = Flag.query.filter(Flag.notified_at.is_(None), Flag.status == 'open').all()
    if not pending:
        return 0
    ha, mail = ha_config(), email_config()
    if ha['enabled']:
        chosen = _at_least(pending, ha['min'])
        if chosen:
            try:
                for title, message, tag in _ha_messages(chosen):
                    send_ha(title, message, ha, tag)
                _log('ha', True, f'{len(chosen)} alert(s)')
            except Exception as e:  # noqa: BLE001 - logged and shown in Settings
                current_app.logger.warning('Home Assistant notification failed: %s', e)
                _log('ha', False, f'{len(chosen)} alert(s)', str(e))
    if mail['enabled']:
        chosen = _at_least(pending, mail['min'])
        if chosen:
            subject = (f'{_app_name()}: {chosen[0].title}' if len(chosen) == 1 and mail['details']
                       else f'{_app_name()}: {len(chosen)} new alert{"s" if len(chosen) != 1 else ""}')
            try:
                send_email(subject, _email_body(chosen, mail['details']), mail)
                _log('email', True, subject)
            except Exception as e:  # noqa: BLE001
                current_app.logger.warning('Email notification failed: %s', e)
                _log('email', False, subject, str(e))
    now = utcnow()
    for f in pending:
        f.notified_at = now
    db.session.commit()
    return len(pending)
