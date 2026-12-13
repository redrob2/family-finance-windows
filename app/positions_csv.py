"""Reads a brokerage "positions" CSV (Fidelity, Vanguard, Schwab and similar).

Exports differ in layout, so this looks for the header row by its column
names, skips totals and footnotes, and understands "$1,234.56", "(12.00)"
and "--". When one file covers several accounts, pick which one to import.
"""
import csv
import io
import re
from decimal import Decimal, InvalidOperation

COLUMNS = {
    'symbol': ('symbol', 'ticker'),
    'description': ('description', 'investment name', 'security description', 'name', 'security'),
    'shares': ('quantity', 'shares', 'qty', 'share quantity'),
    'value': ('current value', 'market value', 'total value', 'value', 'mkt val', 'market value ($)',
              'mkt val (market value)'),
    'cost': ('cost basis total', 'cost basis', 'total cost', 'cost basis ($)', 'cost'),
    'account': ('account name', 'account number', 'account', 'account #'),
}
_SKIP = re.compile(r'\b(account total|total|pending activity|subtotal)\b', re.I)


class CSVError(Exception):
    pass


def money(text):
    if text is None:
        return None
    t = str(text).strip().replace('$', '').replace(',', '')
    if t in ('', '--', 'n/a', 'N/A', '-'):
        return None
    neg = t.startswith('(') and t.endswith(')')
    t = t.strip('()').strip()
    if t.startswith('+'):
        t = t[1:]
    try:
        cents = int((Decimal(t) * 100).quantize(Decimal(1)))
    except InvalidOperation:
        return None
    return -cents if neg else cents


def number(text):
    try:
        return float(str(text).replace(',', '').strip())
    except (TypeError, ValueError):
        return None


def _find_header(rows):
    for i, row in enumerate(rows):
        lowered = [c.strip().lower() for c in row]
        cols = {}
        for key, names in COLUMNS.items():
            for idx, cell in enumerate(lowered):
                if cell in names or (key == 'value' and cell.startswith('current value')):
                    cols.setdefault(key, idx)
        if 'value' in cols and ('symbol' in cols or 'description' in cols):
            return i, cols
    return None, None


def parse(content, account_filter=None):
    """Returns (positions, accounts_in_file). positions: list of dicts with
    symbol, description, shares, market_value, cost_basis."""
    if isinstance(content, bytes):
        content = content.decode('utf-8-sig', errors='replace')
    rows = list(csv.reader(io.StringIO(content)))
    start, cols = _find_header(rows)
    if start is None:
        raise CSVError("Couldn't find a positions table in that file (looked for Symbol and Value columns).")

    def cell(row, key):
        idx = cols.get(key)
        return row[idx].strip() if idx is not None and idx < len(row) else ''

    accounts, out = [], []
    for row in rows[start + 1:]:
        if not any(c.strip() for c in row):
            if out:
                break  # a blank line ends the table (Vanguard puts transactions after it)
            continue
        if len(row) < 2:
            continue
        symbol = cell(row, 'symbol').upper().rstrip('*')
        description = cell(row, 'description')
        value = money(cell(row, 'value'))
        acct = cell(row, 'account')
        if value is None or (not symbol and not description):
            continue
        if _SKIP.search(symbol) or (not symbol and _SKIP.search(description)):
            continue
        if acct and acct not in accounts:
            accounts.append(acct)
        if account_filter and acct and acct != account_filter:
            continue
        if not re.fullmatch(r'[A-Z0-9.\-]{1,12}', symbol or ''):
            # e.g. Schwab puts "Cash & Cash Investments" in the Symbol column
            if symbol and (not description or description == '--'):
                description = cell(row, 'symbol')
            symbol = ''
        out.append({'symbol': symbol or None, 'description': description[:300] or None,
                    'shares': number(cell(row, 'shares')), 'market_value': value,
                    'cost_basis': money(cell(row, 'cost'))})
    if len(accounts) > 1 and not account_filter:
        return [], accounts
    if not out:
        raise CSVError('Found the table but no positions in it.')
    return out, accounts
