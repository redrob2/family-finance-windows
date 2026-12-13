"""Copies the budget from Actual into this app's database.

The Node helper (actual/export.mjs) does the talking to Actual; this module
runs it, then replaces our copy of accounts, categories, payees and
transactions with what it returned. Actual stays the source of truth: nothing
is ever written back.
"""
import json
import os
import re
import subprocess
import tempfile
from datetime import date, timedelta

from flask import current_app
from sqlalchemy import insert

from .crypto import get_setting, set_setting
from .extensions import db
from .models import (Account, BalanceSnapshot, Category, CategoryGroup, Payee,
                     SyncRun, Transaction, utcnow)


class SyncError(Exception):
    pass


def actual_settings():
    return {
        'serverURL': (get_setting('actual_server_url') or current_app.config['ACTUAL_SERVER_URL'] or '').rstrip('/'),
        'password': get_setting('actual_password') or '',
        'syncId': (get_setting('actual_sync_id') or '').strip(),
        'budgetPassword': get_setting('actual_budget_password') or '',
    }


def is_configured():
    s = actual_settings()
    return bool(s['serverURL'] and s['password'] and s['syncId'])


def _friendly(message):
    m = message.lower()
    if 'network-failure' in m or 'econnrefused' in m or 'fetch failed' in m or 'enotfound' in m:
        return "Couldn't reach the Actual server. Check the server address and that Actual is running."
    if 'invalid-password' in m or 'unauthorized' in m or 'invalid password' in m:
        return 'Actual refused the server password.'
    if 'decrypt' in m or 'encrypt' in m or 'missing-key' in m:
        return "The budget is end-to-end encrypted and the budget encryption password is missing or wrong."
    if 'not found' in m or 'no budget' in m or 'file-not-found' in m:
        return "Actual has no budget with that sync ID (Actual -> Settings -> Advanced -> Sync ID)."
    if 'out-of-sync' in m or 'version' in m:
        return f'Actual and this app disagree on versions: {message}'
    return message


def run_helper(settings, test=False, script=None, extra=None):
    """Run a Node helper (export.mjs reads; apply.mjs writes approved changes)
    and return its parsed output."""
    cfg = current_app.config
    cache_dir = os.path.join(cfg['DATA_PATH'], 'actual-cache')
    os.makedirs(cache_dir, mode=0o700, exist_ok=True)
    fd, out_file = tempfile.mkstemp(prefix='actual-', suffix='.json', dir=cache_dir)
    os.close(fd)
    os.remove(out_file)
    payload = dict(settings, dataDir=cache_dir, outFile=out_file, test=test, **(extra or {}))
    helper = cfg['ACTUAL_HELPER']
    if script:
        helper = os.path.join(os.path.dirname(helper), script)
    try:
        proc = subprocess.run(
            [cfg['NODE_BINARY'], helper], input=json.dumps(payload), text=True,
            encoding='utf-8', capture_output=True, timeout=cfg['SYNC_TIMEOUT_SECONDS'],
            cwd=os.path.dirname(helper),
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))  # no console flashing up on Windows
    except FileNotFoundError:
        raise SyncError('Node.js was not found (needed to read Actual).')
    except subprocess.TimeoutExpired:
        raise SyncError(f"Actual didn't answer within {cfg['SYNC_TIMEOUT_SECONDS']} seconds.")
    try:
        if proc.returncode != 0:
            errors = [ln[6:].strip() for ln in proc.stderr.splitlines() if ln.startswith('ERROR:')]
            detail = errors[-1] if errors else (proc.stderr.strip().splitlines() or ['unknown error'])[-1]
            current_app.logger.warning('Actual helper failed: %s', proc.stderr[-2000:])
            raise SyncError(_friendly(detail))
        with open(out_file, encoding='utf-8') as f:
            return json.load(f)
    finally:
        for path in (out_file, out_file + '.part'):
            if os.path.exists(path):
                os.remove(path)


# --- guessing what kind of account it is -----------------------------------

_KIND_PATTERNS = [
    ('roth', r'\broth\b'),
    ('401k', r'401\s*\(?k\)?|403\s*\(?b\)?|\btsp\b|\b457\b|retirement plan'),
    ('ira', r'\bira\b|rollover|sep\b'),
    ('hsa', r'\bhsa\b|health savings'),
    ('529', r'\b529\b|college|education savings'),
    ('mortgage', r'mortgage|home loan|heloc'),
    ('loan', r'\bloan\b|auto|car payment|student|lending'),
    ('credit', r'credit|card|visa|mastercard|amex|american express|discover|sapphire|freedom|venture|quicksilver|rewards'),
    ('brokerage', r'brokerage|invest|individual|joint tenant|stock|etf|robinhood|webull|schwab|fidelity|vanguard|e\*?trade'),
    ('savings', r'saving|money market|\bmma\b|\bhysa\b|reserve|emergency|\bcd\b'),
    ('checking', r'checking|chk|debit|spending|everyday'),
    ('property', r'\bhouse\b|\bhome\b|vehicle|\bcar\b|truck|property|zillow|kbb'),
]


def guess_kind(name, off_budget, balance):
    lowered = name.lower()
    for kind, pattern in _KIND_PATTERNS:
        if re.search(pattern, lowered):
            return kind
    if balance < 0:
        return 'credit' if not off_budget else 'loan'
    return 'brokerage' if off_budget else 'checking'


# --- importing --------------------------------------------------------------

def _d(value):
    return date.fromisoformat(str(value)[:10])


def import_export(data):
    """Replace our copy with the helper's output. Returns (accounts, transactions)."""
    seen = set()
    for a in data.get('accounts', []):
        acct = db.session.get(Account, a['id'])
        balance = int(a.get('balance') or 0)
        if acct is None:
            acct = Account(id=a['id'], kind=guess_kind(a['name'], a.get('offbudget'), balance))
            db.session.add(acct)
        acct.name = a['name']
        acct.off_budget = bool(a.get('offbudget'))
        acct.closed = bool(a.get('closed'))
        acct.balance = balance
        acct.removed = False
        if not acct.kind_confirmed:
            acct.kind = guess_kind(acct.name, acct.off_budget, balance)
        seen.add(a['id'])
    for acct in Account.query.filter(Account.id.notin_(seen) if seen else db.true()).all():
        acct.removed = True
    db.session.flush()

    # Categories and payees: small tables, simply replaced
    Category.query.delete()
    CategoryGroup.query.delete()
    for g in data.get('categoryGroups', []):
        db.session.add(CategoryGroup(id=g['id'], name=g.get('name') or '', hidden=bool(g.get('hidden')),
                                     is_income=bool(g.get('is_income'))))
    income_groups = {g['id'] for g in data.get('categoryGroups', []) if g.get('is_income')}
    for c in data.get('categories', []):
        group_id = c.get('group_id') or c.get('cat_group')
        db.session.add(Category(id=c['id'], name=c.get('name') or '', group_id=group_id,
                                hidden=bool(c.get('hidden')),
                                is_income=bool(c.get('is_income')) or group_id in income_groups))
    Payee.query.delete()
    for p in data.get('payees', []):
        db.session.add(Payee(id=p['id'], name=p.get('name') or '',
                             transfer_account_id=p.get('transfer_acct')))
    db.session.flush()

    payee_names = {p['id']: p.get('name') for p in data.get('payees', [])}
    rows = []

    def add(t, parent_id=None, account=None, txn_date=None):
        subs = t.get('subtransactions') or []
        rows.append(dict(
            id=t['id'],
            account_id=t.get('account') or account,
            date=_d(t.get('date') or txn_date),
            amount=int(t.get('amount') or 0),
            payee_id=t.get('payee'),
            payee_name=payee_names.get(t.get('payee')),
            imported_payee=t.get('imported_payee'),
            category_id=t.get('category'),
            notes=t.get('notes'),
            cleared=bool(t.get('cleared')),
            transfer_id=t.get('transfer_id'),
            parent_id=parent_id or t.get('parent_id'),
            is_parent=bool(t.get('is_parent')) or bool(subs),
            starting_balance=bool(t.get('starting_balance_flag')),
        ))
        for s in subs:
            add(s, parent_id=t['id'], account=t.get('account'), txn_date=t.get('date'))

    for t in data.get('transactions', []):
        if t.get('tombstone'):
            continue
        add(t)
    # Same id can appear twice (a split part listed at top level and in its parent)
    unique = {r['id']: r for r in rows}
    Transaction.query.delete()
    if unique:
        db.session.execute(insert(Transaction), list(unique.values()))

    today = date.today()
    for acct in Account.query.filter_by(removed=False).all():
        snap = BalanceSnapshot.query.filter_by(account_id=acct.id, date=today).first()
        if snap is None:
            db.session.add(BalanceSnapshot(account_id=acct.id, date=today, balance=acct.balance))
        else:
            snap.balance = acct.balance
    return len(seen), len(unique)


def sync_running():
    stale = utcnow() - timedelta(seconds=current_app.config['SYNC_TIMEOUT_SECONDS'] + 60)
    return SyncRun.query.filter(SyncRun.status == 'running', SyncRun.started_at > stale).first() is not None


def run_sync(trigger='schedule'):
    """Pull everything from Actual. Returns the SyncRun row."""
    if not is_configured():
        raise SyncError('Actual is not set up yet (Settings -> Actual).')
    if sync_running():
        raise SyncError('A sync is already running.')
    run = SyncRun(trigger=trigger)
    db.session.add(run)
    db.session.commit()
    run_id = run.id
    try:
        data = run_helper(actual_settings())
        accounts, txns = import_export(data)
        run = db.session.get(SyncRun, run_id)
        run.status = 'ok'
        run.accounts, run.transactions = accounts, txns
        run.server_version = data.get('serverVersion')
        run.message = version_warning(data.get('serverVersion'), data.get('apiVersion'))
        set_setting('last_sync_ok', utcnow().isoformat(timespec='seconds'))
    except Exception as e:  # noqa: BLE001 - every failure is recorded on the run
        db.session.rollback()
        run = db.session.get(SyncRun, run_id)
        run.status = 'error'
        if isinstance(e, SyncError):
            run.message = str(e)
        else:
            run.message = f'Unexpected error: {e}'
            current_app.logger.exception('Sync failed')
    run.finished_at = utcnow()
    db.session.commit()
    if run.status == 'ok':
        _after_sync()
        _suggest_categories()
        try:
            from . import watchdog
            new = watchdog.run()
            if new:
                current_app.logger.info('Watchdog: %d new alert(s)', len(new))
        except Exception:  # noqa: BLE001 - the sync itself worked; don't mark it failed
            db.session.rollback()
            current_app.logger.exception('Watchdog failed after sync')
        _monthly_report()
    return run


def _after_sync():
    """Holdings from SimpleFIN (once a day) and new order emails. Failures are
    logged and shown on the Connections page; they never fail the sync."""
    from . import receipts, simplefin
    try:
        if simplefin.sync_holdings():
            simplefin.auto_link()
            db.session.commit()
    except Exception:  # noqa: BLE001
        db.session.rollback()
        current_app.logger.warning('SimpleFIN update failed', exc_info=True)
    try:
        if receipts.mail_config()['enabled']:
            receipts.fetch()
        receipts.match_all()
    except Exception:  # noqa: BLE001
        db.session.rollback()
        current_app.logger.warning('Reading order emails failed', exc_info=True)
    try:
        receipts.approve_and_write()
    except Exception:  # noqa: BLE001 - a receipt problem never fails the sync
        db.session.rollback()
        current_app.logger.warning('Approving matched receipts failed', exc_info=True)


def _suggest_categories():
    from . import categorize
    try:
        n = categorize.run_after_sync()
        if n:
            current_app.logger.info('Claude suggested categories for %d purchases', n)
    except Exception:  # noqa: BLE001 - recorded in Settings → Claude usage
        db.session.rollback()
        current_app.logger.warning('Category suggestions failed', exc_info=True)


def _monthly_report():
    from . import ai
    try:
        report = ai.run_monthly()
        if report:
            current_app.logger.info('Monthly report for %s written', report.month)
    except Exception:  # noqa: BLE001 - shown in Settings → Claude usage
        db.session.rollback()
        current_app.logger.warning('Monthly report failed', exc_info=True)


def version_warning(server, api):
    """Actual's reader must match the server's version (year.month); say so if not."""
    if not server or not api:
        return None
    if server.split('.')[:2] != api.split('.')[:2]:
        return (f'Actual server is {server} but this app reads with {api}. '
                'Update this app (or pin ACTUAL_API_VERSION) if syncing starts failing.')
    return None


def test_connection(settings):
    """Sign in and open the budget without importing; returns a short report."""
    data = run_helper(settings, test=True)
    names = [a['name'] for a in data.get('accounts', []) if not a.get('closed')]
    return {'accounts': names, 'serverVersion': data.get('serverVersion'),
            'apiVersion': data.get('apiVersion'),
            'warning': version_warning(data.get('serverVersion'), data.get('apiVersion'))}
