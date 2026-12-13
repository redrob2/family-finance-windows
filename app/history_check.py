"""One-time look over the whole history (for after importing older bank files
into Actual): money moved between your own accounts that isn't linked as a
transfer, transfers and card payments with no other side in Actual, and
possible duplicates where an import overlapped what was already there.
Nothing here calls Claude or changes anything; fixes are made in Actual.
"""
from collections import defaultdict
from datetime import date

from .categorize import _categories
from .finance import budget_account_ids
from .models import Account
from .recurring import display_name, load_transactions, payee_key
from .watchdog import TRANSFER_RE, text_of, unlinked_transfers

LONE_MIN = 2500  # $25: smaller "payments" are rarely card payments


def duplicates(txns):
    """Same account, amount and merchant within 2 days (same day for anything
    under $5, where repeat purchases are common). Parts of one split aren't."""
    by_key = defaultdict(list)
    for t in txns:
        key = payee_key(t)
        if key and t.amount:
            by_key[(t.account_id, t.amount, key)].append(t)
    out = []
    for (_, amount, _), items in by_key.items():
        if len(items) < 2:
            continue
        items.sort(key=lambda t: (t.date, t.id))
        for a, b in zip(items, items[1:]):
            gap = (b.date - a.date).days
            if (gap == 0 or (gap <= 2 and abs(amount) >= 500)) and not (a.parent_id and a.parent_id == b.parent_id):
                out.append((a, b))
    return sorted(out, key=lambda p: p[0].date, reverse=True)


def report(since=None):
    since = since or date(2000, 1, 1)
    txns = load_transactions(since)  # linked transfers are already left out
    accounts = {a.id: a for a in Account.query.filter_by(removed=False)}
    budget = budget_account_ids()
    names = dict(_categories())

    pairs = unlinked_transfers(txns, set(accounts), since)
    paired = {t.id for p in pairs for t in p}
    # Looks like a transfer or card payment, but the other side isn't in Actual
    # (or is a different amount): counted as spending or income until fixed
    lone = [t for t in txns
            if t.id not in paired and t.parent_id is None and abs(t.amount) >= LONE_MIN
            and t.account_id in budget and TRANSFER_RE.search(text_of(t))]
    lone.sort(key=lambda t: t.date, reverse=True)
    dups = duplicates(txns)

    def years(items, amount):
        by = defaultdict(lambda: [0, 0])
        for x in items:
            first = x[0] if isinstance(x, tuple) else x
            by[first.date.year][0] += 1
            by[first.date.year][1] += amount(x)
        return sorted(by.items(), reverse=True)

    return {
        'pairs': pairs, 'lone': lone, 'duplicates': dups, 'accounts': accounts, 'names': names,
        'display_name': display_name, 'text_of': text_of,
        'pair_years': years(pairs, lambda p: -p[0].amount),
        'lone_years': years(lone, lambda t: abs(t.amount)),
        'first': min((t.date for t in txns), default=None), 'count': len(txns),
    }
