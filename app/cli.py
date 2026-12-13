"""Commands for the container console (Unraid: Docker tab -> app icon -> Console):

    flask --app run:app sync                 pull from Actual now
    flask --app run:app reset-2fa USERNAME   lost phone and recovery codes
    flask --app run:app reset-password USERNAME
    flask --app run:app backup               encrypted backup to the backups folder now
    flask --app run:app restore-backup FILE --to /backups/restored
"""
import time

import click

from .extensions import db
from .models import User


def register_cli(app):
    @app.cli.command('sync')
    def sync_cmd():
        """Pull everything from Actual once."""
        from .actual_sync import SyncError, run_sync
        try:
            run = run_sync('manual')
        except SyncError as e:
            raise click.ClickException(str(e))
        click.echo(f'{run.status}: {run.accounts} accounts, {run.transactions} transactions'
                   + (f' - {run.message}' if run.message else ''))

    @app.cli.command('watchdog')
    @click.option('--no-notify', is_flag=True, help="Save alerts but don't send them")
    def watchdog_cmd(no_notify):
        """Run the watchdog checks on the data already synced."""
        from . import watchdog
        new = watchdog.run(notify=not no_notify)
        for f in new:
            click.echo(f'[{f.severity}] {f.title}')
        click.echo(f'{len(new)} new alert(s)')

    @app.cli.command('sync-scheduler')
    @click.option('--hours', default=None, type=float, help='Hours between syncs')
    def sync_scheduler(hours):
        """Sync with Actual every few hours (runs forever)."""
        from .actual_sync import SyncError, is_configured, run_sync
        hours = hours or app.config['SYNC_INTERVAL_HOURS']
        click.echo(f'[sync] every {hours:g} hours')
        time.sleep(60)  # let the web server finish starting
        while True:
            try:
                if is_configured():
                    run = run_sync('schedule')
                    click.echo(f'[sync] {run.status}: {run.message or ""}')
            except SyncError as e:
                click.echo(f'[sync] skipped: {e}')
            except Exception as e:  # noqa: BLE001 - keep the loop alive
                click.echo(f'[sync] error: {e}')
            try:
                from . import receipt_inbox
                result = receipt_inbox.run_if_due()
                if result:
                    click.echo(f"[wegmans] {result['status']}: {result['message']}")
            except Exception as e:  # noqa: BLE001
                db.session.rollback()
                click.echo(f'[wegmans] error: {e}')
            try:
                from . import backup
                backup.run_if_due()
            except Exception as e:  # noqa: BLE001
                click.echo(f'[backup] error: {e}')
            db.session.remove()
            time.sleep(hours * 3600)

    @app.cli.command('backup')
    def backup_cmd():
        """Write an encrypted backup to the backups folder now."""
        from . import backup
        try:
            click.echo(f'Written: {backup.run("manual")}')
        except backup.BackupError as e:
            raise click.ClickException(str(e))

    @app.cli.command('restore-backup')
    @click.argument('path')
    @click.option('--to', 'target', required=True, help='Empty folder to unpack into')
    def restore_cmd(path, target):
        """Unpack an encrypted backup (asks for the backup passphrase)."""
        from . import backup
        passphrase = click.prompt('Backup passphrase', hide_input=True)
        try:
            backup.restore(path, passphrase, target)
        except backup.BackupError as e:
            raise click.ClickException(str(e))
        click.echo(f'Unpacked finance.db and keys/ into {target}. Stop the container, copy them into the '
                   'appdata folder (replacing what is there), and start it again. If you used a MASTER_KEY, '
                   'keep the same one in the container settings.')

    def _user(username):
        user = User.query.filter(db.func.lower(User.username) == username.lower()).first()
        if user is None:
            raise click.ClickException(f'No user named {username}')
        return user

    @app.cli.command('reset-2fa')
    @click.argument('username')
    def reset_2fa(username):
        """Remove someone's authenticator; they set up a new one at next sign-in."""
        from .security import audit
        user = _user(username)
        user.totp_enabled, user.totp_secret, user.totp_last_step = False, None, 0
        user.recovery_codes.clear()
        user.passkeys.clear()
        user.failed_logins, user.locked_until = 0, None
        user.session_version += 1
        audit('2fa_reset', 'from the container console', user=user)
        db.session.commit()
        click.echo(f'{user.username} will set up a new authenticator at next sign-in.')

    @app.cli.command('reset-password')
    @click.argument('username')
    def reset_password(username):
        """Give someone a temporary password (they must change it)."""
        import secrets
        from .crypto import hash_password
        from .security import audit
        user = _user(username)
        temp = secrets.token_urlsafe(12)
        user.password_hash = hash_password(temp)
        user.must_change_password = True
        user.failed_logins, user.locked_until = 0, None
        user.session_version += 1
        audit('password_reset', 'from the container console', user=user)
        db.session.commit()
        click.echo(f'Temporary password for {user.username}: {temp}')
