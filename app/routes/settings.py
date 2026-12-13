"""Settings: the Actual connection, people who can sign in, and the activity log."""
import ipaddress
import os
import re
import secrets
import threading
from urllib.parse import urlsplit

from flask import (Blueprint, current_app, flash, redirect, render_template,
                   request, url_for)
from flask_login import current_user, login_required

from ..actual_sync import (SyncError, actual_settings, is_configured, run_sync,
                           sync_running, test_connection)
from ..crypto import get_setting, has_setting, hash_password, set_setting
from ..extensions import db
from ..models import AuditLog, SyncRun, User
from ..security import admin_required, audit
from .auth import USERNAME_RE

bp = Blueprint('settings', __name__, url_prefix='/settings')

# Shown in place of a saved secret; posting it back means "keep what's saved"
KEEP = '••••••••'


def base_url(value, what):
    """Tidy a server address typed into a form. Returns (address, problem):
    adds http:// when it's missing, drops a trailing slash, and refuses
    anything that isn't just scheme://host[:port]."""
    value = (value or '').strip()
    if not value:
        return '', None
    if '://' not in value:
        value = 'http://' + value
    example = f'Use something like http://192.168.1.50:8123 for the {what}.'
    try:
        parts = urlsplit(value)
        host, port = parts.hostname, parts.port
    except ValueError:
        return value, f'"{value}" is not a valid address. {example}'
    if parts.scheme not in ('http', 'https') or not host or parts.path.strip('/') or parts.query:
        return value, f'"{value}" is not a valid address. {example}'
    if re.fullmatch(r'[\d.]+', host):
        try:
            ipaddress.IPv4Address(host)
        except ValueError:
            return value, f'"{host}" is not a valid IP address. {example}'
    return f'{parts.scheme}://{parts.netloc}', None


@bp.route('/', methods=['GET', 'POST'])
@login_required
@admin_required
def actual():
    report = None
    if request.method == 'POST':
        action = request.form.get('action')
        url, problem = base_url(request.form.get('server_url'), 'Actual server')
        sync_id = request.form.get('sync_id', '').strip()
        if problem:
            flash(problem, 'error')
            return redirect(url_for('settings.actual'))
        candidate = {
            'serverURL': url,
            'syncId': sync_id,
            'password': _secret_field('password', 'actual_password'),
            'budgetPassword': _secret_field('budget_password', 'actual_budget_password'),
        }
        if action == 'test':
            try:
                report = test_connection(candidate)
                audit('actual_test', 'ok')
            except SyncError as e:
                report = {'error': str(e)}
                audit('actual_test', f'failed: {e}')
            db.session.commit()
        else:
            set_setting('actual_server_url', url)
            set_setting('actual_sync_id', sync_id)
            set_setting('actual_password', candidate['password'], secret=True)
            set_setting('actual_budget_password', candidate['budgetPassword'], secret=True)
            audit('actual_settings_saved', url)
            db.session.commit()
            flash('Saved. Starting the first sync…' if not SyncRun.query.first() else 'Saved.', 'success')
            if not SyncRun.query.first():
                _sync_in_background('manual')
            return redirect(url_for('settings.actual'))
    s = actual_settings()
    runs = SyncRun.query.order_by(SyncRun.id.desc()).limit(10).all()
    return render_template('settings/actual.html', s=s, report=report, runs=runs, keep=KEEP,
                           has_password=has_setting('actual_password'),
                           has_budget_password=has_setting('actual_budget_password'),
                           configured=is_configured(), running=sync_running(),
                           interval=current_app.config['SYNC_INTERVAL_HOURS'])


def _secret_field(form_name, setting_key):
    value = request.form.get(form_name, '')
    if value == KEEP:
        return get_setting(setting_key) or ''
    return value


def _sync_in_background(trigger):
    app = current_app._get_current_object()
    if app.testing:
        return

    def work():
        with app.app_context():
            try:
                run_sync(trigger)
            except SyncError as e:
                app.logger.warning('Sync not started: %s', e)

    threading.Thread(target=work, daemon=True).start()


@bp.route('/sync', methods=['POST'])
@login_required
def sync_now():
    if not is_configured():
        flash('Set up the Actual connection first.', 'error')
    elif sync_running():
        flash('A sync is already running.', 'info')
    else:
        audit('sync_requested')
        db.session.commit()
        _sync_in_background('manual')
        flash('Sync started. It usually takes under a minute; refresh to see the new numbers.', 'info')
    return redirect(request.referrer if _same_site(request.referrer) else url_for('main.dashboard'))


def _same_site(url):
    return bool(url) and url.startswith(request.host_url)


# --- people -----------------------------------------------------------------

@bp.route('/people', methods=['GET', 'POST'])
@login_required
@admin_required
def people():
    temp = None
    if request.method == 'POST':
        action = request.form.get('action')
        if action == 'add':
            username = request.form.get('username', '').strip()
            name = request.form.get('display_name', '').strip() or username
            if not USERNAME_RE.match(username):
                flash('Usernames are 2-64 letters, numbers, dots, dashes or underscores.', 'error')
            elif User.query.filter(db.func.lower(User.username) == username.lower()).first():
                flash('That username is taken.', 'error')
            else:
                temp = _temp_password()
                user = User(username=username, display_name=name, password_hash=hash_password(temp),
                            must_change_password=True,
                            is_admin=request.form.get('is_admin') == 'on')
                db.session.add(user)
                audit('user_added', username)
                db.session.commit()
                temp = {'username': username, 'password': temp}
        else:
            user = db.session.get(User, request.form.get('user_id', type=int) or 0)
            if user is None:
                flash('No such person.', 'error')
            elif user.id == current_user.id:
                flash('Change your own account from the Account page.', 'error')
            elif action == 'reset':
                # New temporary password and a fresh authenticator on next sign-in
                password = _temp_password()
                user.password_hash = hash_password(password)
                user.must_change_password = True
                user.totp_enabled, user.totp_secret, user.totp_last_step = False, None, 0
                user.recovery_codes.clear()
                user.passkeys.clear()
                user.failed_logins, user.locked_until = 0, None
                user.session_version += 1
                audit('user_reset', user.username)
                db.session.commit()
                temp = {'username': user.username, 'password': password}
            elif action == 'toggle_active':
                user.active = not user.active
                user.session_version += 1
                audit('user_enabled' if user.active else 'user_disabled', user.username)
                db.session.commit()
            elif action == 'toggle_admin':
                user.is_admin = not user.is_admin
                audit('user_admin_changed', f'{user.username} admin={user.is_admin}')
                db.session.commit()
    users = User.query.order_by(User.created_at).all()
    return render_template('settings/people.html', users=users, temp=temp)


def _temp_password():
    words = secrets.token_urlsafe(12)
    return f'{words[:4]}-{words[4:8]}-{words[8:12]}-{words[12:]}'


@bp.route('/activity')
@login_required
def activity():
    page = max(request.args.get('page', 1, type=int), 1)
    q = AuditLog.query.order_by(AuditLog.id.desc())
    rows = q.offset((page - 1) * 100).limit(100).all()
    return render_template('settings/activity.html', rows=rows, page=page,
                           more=q.count() > page * 100)


# --- alerts -----------------------------------------------------------------

def _choice(name, allowed, default):
    value = request.form.get(name)
    return value if value in allowed else default


@bp.route('/alerts', methods=['GET', 'POST'])
@login_required
@admin_required
def alerts():
    from .. import notify, watchdog
    from ..models import NotificationLog, Suppression
    if request.method == 'POST':
        action = request.form.get('action')
        if action == 'save_checks':
            chosen = [k for k in watchdog.CHECKS if request.form.get(f'check_{k}') == 'on']
            set_setting('watch_checks', ','.join(chosen) or 'none')
            set_setting('watch_checks_known', ','.join(watchdog.CHECKS))
            for key in ('watch_large_purchase', 'watch_low_balance', 'watch_unusual_min'):
                value = request.form.get(key, '').replace('$', '').replace(',', '').strip()
                try:
                    set_setting(key, str(max(float(value), 0)))
                except ValueError:
                    flash(f'"{value}" is not an amount.', 'error')
            url, problem = base_url(request.form.get('app_url'), 'app address')
            if problem:
                flash(problem, 'error')
            else:
                set_setting('app_url', url)
            audit('alert_settings_saved')
            flash('Saved.', 'success')
        elif action in ('save_ha', 'test_ha'):
            services = request.form.get('ha_services', '').strip()
            ha_url, problem = base_url(request.form.get('ha_url'), 'Home Assistant address')
            if problem:
                flash(problem, 'error')
                return redirect(url_for('settings.alerts'))
            cfg = {
                'enabled': request.form.get('ha_enabled') == 'on',
                'url': ha_url,
                'token': _secret_field('ha_token', 'ha_token'),
                'services': [s.strip().removeprefix('notify.') for s in services.split(',') if s.strip()],
                'min': _choice('ha_min', notify.SEVERITY_LABELS, 'warning'),
            }
            if action == 'test_ha':
                try:
                    notify.send_ha(f'{current_app.config["APP_NAME"]} test',
                                   'Alerts from the finance app will look like this.', cfg, 'finance-test')
                    flash('Sent. Check your phone.', 'success')
                    audit('ha_test', 'ok')
                except Exception as e:  # noqa: BLE001 - shown to the admin
                    flash(f'Home Assistant test failed: {e}', 'error')
                    audit('ha_test', f'failed: {e}')
            else:
                set_setting('ha_enabled', '1' if cfg['enabled'] else '0')
                set_setting('ha_url', cfg['url'])
                set_setting('ha_token', cfg['token'], secret=True)
                set_setting('ha_services', services)
                set_setting('ha_min', cfg['min'])
                audit('ha_settings_saved', cfg['url'])
                flash('Home Assistant settings saved.', 'success')
        elif action in ('save_email', 'test_email'):
            cfg = {
                'enabled': request.form.get('email_enabled') == 'on',
                'host': request.form.get('smtp_host', '').strip(),
                'port': request.form.get('smtp_port', type=int) or 587,
                'security': _choice('smtp_security', ('starttls', 'ssl', 'none'), 'starttls'),
                'user': request.form.get('smtp_user', '').strip(),
                'password': _secret_field('smtp_password', 'smtp_password'),
                'sender': request.form.get('email_from', '').strip(),
                'to': [a.strip() for a in request.form.get('email_to', '').split(',') if a.strip()],
                'min': _choice('email_min', notify.SEVERITY_LABELS, 'warning'),
                'details': request.form.get('email_details') == 'on',
            }
            sender = cfg['sender']
            cfg['sender'] = sender or cfg['user']
            if action == 'test_email':
                try:
                    notify.send_email(f'{current_app.config["APP_NAME"]} test email',
                                      'Alerts from the finance app will arrive like this.', cfg)
                    flash(f'Sent to {", ".join(cfg["to"])}.', 'success')
                    audit('email_test', 'ok')
                except Exception as e:  # noqa: BLE001
                    flash(f'Email test failed: {e}', 'error')
                    audit('email_test', f'failed: {e}')
            else:
                set_setting('email_enabled', '1' if cfg['enabled'] else '0')
                set_setting('smtp_host', cfg['host'])
                set_setting('smtp_port', cfg['port'])
                set_setting('smtp_security', cfg['security'])
                set_setting('smtp_user', cfg['user'])
                set_setting('smtp_password', cfg['password'], secret=True)
                set_setting('email_from', sender)
                set_setting('email_to', ', '.join(cfg['to']))
                set_setting('email_min', cfg['min'])
                set_setting('email_details', '1' if cfg['details'] else '0')
                audit('email_settings_saved', cfg['host'])
                flash('Email settings saved.', 'success')
        elif action == 'unsuppress':
            row = db.session.get(Suppression, request.form.get('suppression_id', type=int) or 0)
            if row:
                audit('suppression_removed', row.label)
                db.session.delete(row)
        elif action == 'run_now':
            new = watchdog.run()
            flash(f'Checked: {len(new)} new alert{"s" if len(new) != 1 else ""}.', 'success')
        db.session.commit()
        return redirect(url_for('settings.alerts'))

    return render_template(
        'settings/alerts.html', checks=watchdog.CHECKS, enabled=watchdog.enabled_checks(),
        s={k: watchdog.setting(k) for k in watchdog.DEFAULTS}, app_url=get_setting('app_url') or '',
        ha=notify.ha_config(), has_ha_token=has_setting('ha_token'),
        mail=notify.email_config(), has_smtp_password=has_setting('smtp_password'),
        severities=notify.SEVERITY_LABELS, keep=KEEP,
        suppressions=Suppression.query.order_by(Suppression.created_at.desc()).all(),
        log=NotificationLog.query.order_by(NotificationLog.id.desc()).limit(10).all())


# --- connections: SimpleFIN and email -----------------------------------------

@bp.route('/connections', methods=['GET', 'POST'])
@login_required
@admin_required
def connections():
    from .. import receipts, simplefin
    from ..models import InvestLink
    if request.method == 'POST':
        action = request.form.get('action')
        if action == 'sf_claim':
            try:
                access = simplefin.claim(request.form.get('setup_token'))
                set_setting('simplefin_access', access, secret=True)
                audit('simplefin_connected')
                db.session.commit()
                result = simplefin.sync_holdings(force=True)
                simplefin.auto_link()
                flash(f'Connected. Found {result[0]} accounts and {result[1]} holdings.', 'success')
            except simplefin.SimpleFINError as e:
                db.session.rollback()
                flash(str(e), 'error')
        elif action == 'sf_fetch':
            try:
                result = simplefin.sync_holdings(force=True)
                simplefin.auto_link()
                if result:
                    flash(f'Updated: {result[0]} accounts, {result[1]} holdings.', 'success')
            except simplefin.SimpleFINError as e:
                flash(str(e), 'error')
        elif action == 'sf_disconnect':
            set_setting('simplefin_access', None, secret=True)
            audit('simplefin_disconnected')
            flash('Disconnected here. Also remove this app connection in the SimpleFIN Bridge dashboard.', 'info')
        elif action in ('mail_save', 'mail_test'):
            cfg = {
                'enabled': request.form.get('receipts_enabled') == 'on',
                'host': request.form.get('imap_host', '').strip() or 'imap.gmail.com',
                'user': request.form.get('imap_user', '').strip(),
                'password': _secret_field('imap_password', 'imap_password'),
                'folder': request.form.get('imap_folder', '').strip() or '[Gmail]/All Mail',
            }
            if action == 'mail_test':
                try:
                    n = receipts.test_connection(cfg)
                    flash(f'Connected. {n} emails from known stores in the last 30 days.', 'success')
                    audit('mail_test', 'ok')
                except receipts.ReceiptError as e:
                    flash(str(e), 'error')
                    audit('mail_test', f'failed: {e}')
            else:
                set_setting('receipts_enabled', '1' if cfg['enabled'] else '0')
                set_setting('imap_host', cfg['host'])
                set_setting('imap_user', cfg['user'])
                set_setting('imap_password', cfg['password'], secret=True)
                set_setting('imap_folder', cfg['folder'])
                audit('mail_settings_saved', cfg['user'])
                flash('Saved.', 'success')
        elif action == 'mail_fetch':
            try:
                n = receipts.fetch()
                m = receipts.match_all()
                flash(f'Read {n} new orders; matched {m} to charges.', 'success')
            except receipts.ReceiptError as e:
                flash(str(e), 'error')
        db.session.commit()
        return redirect(url_for('settings.connections'))
    return render_template(
        'settings/connections.html', sf_connected=simplefin.is_connected(),
        sf_last=get_setting('simplefin_last_result'), sf_when=get_setting('simplefin_last_fetch'),
        links=InvestLink.query.count(), mail=receipts.mail_config(),
        has_mail_password=has_setting('imap_password'), mail_last=get_setting('receipts_last_fetch'),
        keep=KEEP)


# --- Claude -------------------------------------------------------------------

@bp.route('/claude', methods=['GET', 'POST'])
@login_required
@admin_required
def claude():
    from .. import ai
    from ..models import AiCall
    if request.method == 'POST':
        action = request.form.get('action')
        key = _secret_field('anthropic_key', 'anthropic_key').strip()
        if action == 'save':
            set_setting('anthropic_key', key, secret=True)
            for name in ('ai_enabled', 'ai_report', 'ai_ask', 'ai_explain', 'ai_categorize', 'ai_autofill', 'ai_merchants',
                         'ai_report_email', 'ai_report_ha'):
                set_setting(name, '1' if request.form.get(name) == 'on' else '0')
            try:
                set_setting('ai_cap', str(max(0.0, float(request.form.get('ai_cap') or ai.DEFAULT_CAP_DOLLARS))))
            except ValueError:
                flash('The monthly cap should be a dollar amount.', 'error')
            audit('claude_settings_saved')
            flash('Saved.', 'success')
        elif action == 'test':
            set_setting('anthropic_key', key, secret=True)
            set_setting('ai_enabled', '1')
            db.session.commit()
            try:
                reply = ai.call('test', 'Reply with exactly: OK', 'Connection test.', effort='low', max_tokens=200)
                flash(f'Connected to {ai.MODEL}. Reply: {reply[:40]}', 'success')
                audit('claude_test', 'ok')
            except ai.AIError as e:
                flash(str(e), 'error')
                audit('claude_test', f'failed: {e}')
        db.session.commit()
        return redirect(url_for('settings.claude'))
    calls = AiCall.query.order_by(AiCall.id.desc()).limit(15).all()
    return render_template('settings/claude.html', cfg=ai.config(), has_key=has_setting('anthropic_key'),
                           keep=KEEP, spent=ai.month_spend_cents() / 100, calls=calls, model=ai.MODEL)


@bp.route('/backups', methods=['GET', 'POST'])
@login_required
@admin_required
def backups():
    from .. import backup
    if request.method == 'POST':
        action = request.form.get('action')
        if action == 'save':
            folder = (request.form.get('backup_dir') or '').strip() or backup.DEFAULT_DIR
            set_setting('backup_dir', folder)
            set_setting('backup_keep', str(request.form.get('backup_keep') or backup.DEFAULT_KEEP))
            passphrase = request.form.get('passphrase') or ''
            if passphrase:
                if passphrase != request.form.get('confirm'):
                    flash("The two passphrases don't match.", 'error')
                    return redirect(url_for('settings.backups'))
                try:
                    backup.set_passphrase(passphrase)
                    audit('backup_passphrase_set')
                except backup.BackupError as e:
                    flash(str(e), 'error')
                    return redirect(url_for('settings.backups'))
            on = request.form.get('backup_enabled') == 'on'
            if on and not get_setting('backup_key'):
                flash('Set a backup passphrase to turn backups on.', 'error')
                on = False
            set_setting('backup_enabled', '1' if on else '0')
            audit('backup_settings_saved', f'{"on" if on else "off"}, {folder}')
            db.session.commit()
            problem = backup.folder_problem(folder)
            if on and problem:
                flash(problem, 'error')
            else:
                flash('Saved.', 'success')
        elif action == 'now':
            try:
                path = backup.run('manual')
                flash(f'Backup written: {path}', 'success')
            except backup.BackupError as e:
                flash(f'Backup failed: {e}', 'error')
        return redirect(url_for('settings.backups'))
    cfg = backup.config()
    files = []
    if cfg['dir'] and os.path.isdir(cfg['dir']):
        try:
            names = sorted((f for f in os.listdir(cfg['dir'])
                            if f.startswith(backup.PREFIX) and f.endswith(backup.SUFFIX)), reverse=True)
            files = [(n, os.path.getsize(os.path.join(cfg['dir'], n))) for n in names[:30]]
        except OSError:
            pass
    return render_template('settings/backups.html', cfg=cfg, files=files,
                           problem=backup.folder_problem(cfg['dir']))
