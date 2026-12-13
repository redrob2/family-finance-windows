"""SimpleFIN Bridge: investment holdings (Actual already gets transactions).

A setup token is a base64-encoded claim URL. Claiming it (once) returns an
access URL with credentials built in; that URL is what gets stored, encrypted.
SimpleFIN asks clients to stay under ~24 requests a day, so holdings are
refreshed once a day.

The SimpleFIN spec doesn't define holdings; banks that report them do so as an
extension. They're looked for on the account and under `extra`, and the keys
each account sent are recorded so it's clear which accounts need a CSV.
"""
import base64
import binascii
import time
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit

import requests
from flask import current_app

from .crypto import get_setting, set_setting
from .extensions import db
from .models import Holding, InvestLink, utcnow


class SimpleFINError(Exception):
    pass


def claim(setup_token):
    """Exchange a setup token for an access URL. A token works only once."""
    token = ''.join((setup_token or '').split())
    try:
        claim_url = base64.b64decode(token + '=' * (-len(token) % 4), validate=False).decode().strip()
    except (binascii.Error, UnicodeDecodeError):
        raise SimpleFINError("That doesn't look like a SimpleFIN setup token.")
    if not claim_url.startswith('https://'):
        raise SimpleFINError("That doesn't look like a SimpleFIN setup token.")
    try:
        resp = requests.post(claim_url, timeout=30)
    except requests.RequestException:
        raise SimpleFINError("Couldn't reach SimpleFIN. Check the server's internet connection.")
    if resp.status_code == 403:
        raise SimpleFINError('SimpleFIN says this token was already used or does not exist. '
                             'Create a new one. If you did not use it yourself, tell SimpleFIN.')
    if resp.status_code != 200:
        raise SimpleFINError(f'SimpleFIN answered {resp.status_code} when claiming the token.')
    access = resp.text.strip()
    if not access.startswith('https://') or '@' not in access:
        raise SimpleFINError('SimpleFIN returned something unexpected instead of an access URL.')
    return access


def fetch(access_url):
    """GET /accounts with a one-day window, so little transaction data comes back."""
    parts = urlsplit(access_url)
    base = f'{parts.scheme}://{parts.hostname}{":" + str(parts.port) if parts.port else ""}{parts.path}'
    since = int(time.time()) - 86400
    try:
        resp = requests.get(f'{base}/accounts', params={'start-date': since},
                            auth=(parts.username or '', parts.password or ''), timeout=60)
    except requests.RequestException:
        raise SimpleFINError("Couldn't reach SimpleFIN.")
    if resp.status_code in (401, 403):
        raise SimpleFINError('SimpleFIN refused the saved access. Connect again with a new setup token.')
    if resp.status_code == 402:
        raise SimpleFINError('SimpleFIN says the subscription needs payment.')
    resp.raise_for_status()
    return resp.json()


def _cents(value):
    if value in (None, ''):
        return None
    try:
        return int((Decimal(str(value)) * 100).quantize(Decimal(1)))
    except (InvalidOperation, ValueError):
        return None


def _float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def raw_holdings(account):
    extra = account.get('extra') or {}
    for found in (account.get('holdings'), extra.get('holdings'), extra.get('positions'),
                  account.get('positions')):
        if isinstance(found, list):
            return found
    return []


def parse_holding(h):
    value = _cents(h.get('market_value') or h.get('market-value') or h.get('value'))
    if value is None:
        shares, price = _float(h.get('shares') or h.get('quantity')), _float(h.get('price'))
        value = round(shares * price * 100) if shares is not None and price is not None else None
    if value is None:
        return None
    return {
        'symbol': (h.get('symbol') or h.get('ticker') or '').strip().upper()[:32] or None,
        'description': (h.get('description') or h.get('name') or '')[:300] or None,
        'shares': _float(h.get('shares') or h.get('quantity')),
        'market_value': value,
        'cost_basis': _cents(h.get('cost_basis') or h.get('cost-basis')),
    }


def errors_of(data):
    out = []
    for e in (data.get('errlist') or []):
        out.append(e.get('msg') or e.get('code') or str(e))
    for e in (data.get('errors') or []):
        out.append(e if isinstance(e, str) else str(e))
    return out


def import_accounts(data, today=None):
    """Save links and holdings from a fetch. Returns (accounts, holdings, warnings)."""
    today = today or date.today()
    connections = {c.get('conn_id'): c.get('name') for c in (data.get('connections') or [])}
    n_accounts = n_holdings = 0
    for a in data.get('accounts') or []:
        sf_id = str(a.get('id'))
        link = db.session.get(InvestLink, sf_id) or InvestLink(sf_account_id=sf_id, sf_name='')
        org = a.get('org') or {}
        link.sf_name = (a.get('name') or 'Account')[:200]
        link.org = (connections.get(a.get('conn_id')) or org.get('name') or org.get('domain') or '')[:200]
        link.balance = _cents(a.get('balance'))
        link.keys_seen = ','.join(sorted(set(a) | {f'extra.{k}' for k in (a.get('extra') or {})}))[:500]
        link.last_seen = utcnow()
        db.session.add(link)
        n_accounts += 1

        parsed = [p for p in (parse_holding(h) for h in raw_holdings(a)) if p]
        link.holdings_count = len(parsed)
        if not parsed:
            continue  # keep any CSV/manual holdings for this account as they are
        Holding.query.filter_by(sf_account_id=sf_id, source='simplefin').delete()
        for p in parsed:
            db.session.add(Holding(source='simplefin', sf_account_id=sf_id,
                                   account_id=link.actual_account_id, as_of=today, **p))
            n_holdings += 1
    return n_accounts, n_holdings, errors_of(data)


def is_connected():
    return bool(get_setting('simplefin_access'))


def sync_holdings(force=False):
    """Fetch from SimpleFIN at most once a day (unless forced)."""
    access = get_setting('simplefin_access')
    if not access:
        return None
    last = get_setting('simplefin_last_fetch')
    if not force and last:
        try:
            if datetime.now(timezone.utc) - datetime.fromisoformat(last) < timedelta(hours=20):
                return None
        except ValueError:
            pass
    try:
        data = fetch(access)
        accounts, holdings, warnings = import_accounts(data)
        set_setting('simplefin_last_fetch', datetime.now(timezone.utc).isoformat(timespec='seconds'))
        set_setting('simplefin_last_result',
                    f'{accounts} accounts, {holdings} holdings' + (f' · {"; ".join(warnings)[:300]}' if warnings else ''))
        db.session.commit()
        return accounts, holdings, warnings
    except SimpleFINError as e:
        db.session.rollback()
        set_setting('simplefin_last_result', f'Failed: {e}')
        db.session.commit()
        raise
    except Exception as e:  # noqa: BLE001 - recorded for the settings page
        db.session.rollback()
        current_app.logger.exception('SimpleFIN fetch failed')
        set_setting('simplefin_last_result', f'Failed: {e}')
        db.session.commit()
        raise SimpleFINError(str(e))


def auto_link():
    """Match SimpleFIN accounts to Actual accounts by balance (and name) where
    there's one clear answer; the rest are linked by hand."""
    from .models import Account
    actual = Account.query.filter_by(removed=False, closed=False).all()
    for link in InvestLink.query.filter(InvestLink.actual_account_id.is_(None)):
        if link.balance is None:
            continue
        close = [a for a in actual if abs(a.balance - link.balance) <= max(abs(link.balance) * 0.002, 100)]
        named = [a for a in close if _name_overlap(a.name, link.sf_name)]
        pick = named if len(named) == 1 else close if len(close) == 1 else []
        if pick:
            link.actual_account_id = pick[0].id
            Holding.query.filter_by(sf_account_id=link.sf_account_id).update(
                {'account_id': pick[0].id})


def _name_overlap(a, b):
    words = lambda s: {w for w in ''.join(c.lower() if c.isalnum() else ' ' for c in s).split() if len(w) > 2}
    return bool(words(a) & words(b))
