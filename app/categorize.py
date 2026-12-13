"""Claude's category suggestions: for uncategorized purchases, and on request
a re-check of purchases that already have a category.

Sent to Claude for each transaction: date, amount, the bank's description,
the payee name and the account *type*. Also sent: the household's category
names and examples of how they've categorized merchants before. Nothing is
written to Actual until someone approves a suggestion on the Review page.
"""
import re
from collections import Counter, defaultdict
from datetime import date, timedelta

from . import ai
from .extensions import db
from .finance import budget_account
from .models import Account, Category, CategoryGroup, CategorySuggestion, Transaction, utcnow

LOOKBACK_DAYS = 90
BATCH = 60
MAX_PER_RUN = 100

SCHEMA = {
    'type': 'object',
    'properties': {
        'suggestions': {
            'type': 'array',
            'items': {
                'type': 'object',
                'properties': {
                    't': {'type': 'integer', 'description': 'Transaction number from the list'},
                    'c': {'type': 'integer', 'description': 'Category number, or 0 if no category fits'},
                    'confidence': {'type': 'string', 'enum': ['high', 'medium', 'low']},
                    'reason': {'type': 'string', 'description': 'A few words: why this category'},
                },
                'required': ['t', 'c', 'confidence', 'reason'],
                'additionalProperties': False,
            },
        },
    },
    'required': ['suggestions'],
    'additionalProperties': False,
}

SYSTEM = """You categorize a household's bank and card transactions into the household's
own budget categories. Bank descriptions are often cryptic: decode payment
processor prefixes (SQ *, TST*, PAYPAL *, AMZN Mktp, etc.), store numbers and
city names. Prefer the household's own past choices for the same merchant.
Only choose from the numbered categories given. Use 0 when nothing fits or you
can't tell; "low" confidence when it's a reasonable guess but could be wrong.
Money moved between the household's own accounts (to or from savings, a credit
card payment, a transfer to a brokerage, IRA or loan account) is a transfer,
not spending: answer 0 and start the reason with "Transfer:"."""

_TRANSFER = re.compile(r'\btransfer|\bxfer\b|\bto sav|\bfrom sav|online banking payment|\bautopay\b|'
                       r'payment thank you|card payment|\bach pmt\b', re.I)


def looks_like_transfer(txn, sug=None):
    """A move between the household's own accounts, by its description or
    Claude's reason: belongs in Actual as a transfer, not a category."""
    text = ' '.join(filter(None, [txn.imported_payee, txn.payee_name, sug.reason if sug else None]))
    return bool(_TRANSFER.search(text))

RECHECK = """

These purchases already have a category (shown last). The household has added
more specific categories since, or wants a second look. Give the best category
for each. Keep the current one unless another clearly fits better, e.g. a more
specific category (a pet store under a pets category rather than groceries).
When the current category is right, answer with its number."""

AGAIN = """

These were asked about before and the earlier suggestion (shown last) wasn't
accepted or was unsure. Look again carefully: suggest a different category if
one fits, or 0 if you really can't tell."""


def candidates(today=None, limit=MAX_PER_RUN):
    """Recent uncategorized purchases in budget accounts that don't have a
    suggestion yet (no transfers, split parents or starting balances)."""
    today = today or date.today()
    done = {t for (t,) in db.session.query(CategorySuggestion.transaction_id)}
    q = (Transaction.query.join(Account, Account.id == Transaction.account_id)
         .filter(budget_account(), Transaction.category_id.is_(None),
                 Transaction.transfer_id.is_(None), Transaction.is_parent.is_(False),
                 Transaction.starting_balance.is_(False), Transaction.amount < 0,
                 Transaction.date >= today - timedelta(days=LOOKBACK_DAYS), Transaction.date <= today)
         .order_by(Transaction.date.desc()))
    return [t for t in q if t.id not in done][:limit]


OLDER_LIMIT = 300
TOKENS_PER_BATCH = (4000, 2500)  # rough input/output for one batch of BATCH purchases


def older_candidates(start, end):
    """Uncategorized purchases between two dates with no suggestion yet, newest first."""
    done = {t for (t,) in db.session.query(CategorySuggestion.transaction_id)}
    q = (Transaction.query.join(Account, Account.id == Transaction.account_id)
         .filter(budget_account(), Transaction.category_id.is_(None),
                 Transaction.transfer_id.is_(None), Transaction.is_parent.is_(False),
                 Transaction.starting_balance.is_(False), Transaction.amount < 0,
                 Transaction.date >= start, Transaction.date <= end)
         .order_by(Transaction.date.desc()))
    return [t for t in q if t.id not in done]


def older_by_year():
    """[(year, purchases waiting, estimated cents)] for the Review page."""
    by = defaultdict(int)
    for t in older_candidates(date(2000, 1, 1), date.today()):
        by[t.date.year] += 1
    return [(y, n, estimate_cents(n)) for y, n in sorted(by.items(), reverse=True)]


def estimate_cents(n):
    """Rough cost of asking about n purchases, from the per-token prices in ai."""
    batches = -(-n // BATCH)
    tin, tout = TOKENS_PER_BATCH
    return batches * (tin * ai.PRICE_PER_MTOK['input'] + tout * ai.PRICE_PER_MTOK['output']) / 1e6 * 100


def suggest_older(start, end, user=None):
    """Claude's suggestions for older uncategorized purchases (up to OLDER_LIMIT
    per run, newest first). Returns (asked, suggested, left for another run)."""
    txns = older_candidates(start, end)
    over = max(0, len(txns) - OLDER_LIMIT)
    txns = txns[:OLDER_LIMIT]
    if not txns:
        return 0, 0, 0
    answers = _ask(txns, user)
    made = 0
    for t in txns:
        if t.id in answers:
            _put(t, 'uncategorized', *answers[t.id])
            made += 1
    db.session.commit()
    return len(txns), made, over


def _categories():
    groups = {g.id: g.name for g in CategoryGroup.query.all()}
    cats = [c for c in Category.query.filter_by(hidden=False, is_income=False)]
    cats.sort(key=lambda c: (groups.get(c.group_id, ''), c.name))
    return [(c.id, f'{groups.get(c.group_id, "")}: {c.name}' if c.group_id in groups else c.name) for c in cats]


def _examples(limit=60):
    """How the household has categorized merchants before: 'Kroger -> Food: Groceries'."""
    names = dict(_categories())
    counts = defaultdict(Counter)
    since = date.today() - timedelta(days=400)
    for t in Transaction.query.filter(Transaction.category_id.isnot(None), Transaction.amount < 0,
                                      Transaction.date >= since):
        if t.category_id in names:
            who = t.payee_name or t.imported_payee
            if who:
                counts[who][t.category_id] += 1
    ranked = sorted(counts.items(), key=lambda kv: -sum(kv[1].values()))[:limit]
    return [f'{who} -> {names[c.most_common(1)[0][0]]}' for who, c in ranked]


def _ask(txns, user, extra='', shown=None):
    """Claude's (category id, confidence, reason) for each transaction, in
    batches. `shown` is (column heading, {transaction id: text}) for one more
    column, e.g. the current category."""
    cats = _categories()
    if not cats:
        raise ai.AIError('No categories found in Actual yet.')
    cat_lines = '\n'.join(f'{i}. {name}' for i, (_, name) in enumerate(cats, start=1))
    examples = '\n'.join(_examples()) or '(none yet)'
    column, values = shown or ('', {})
    out = {}
    for start in range(0, len(txns), BATCH):
        batch = txns[start:start + BATCH]
        lines = '\n'.join(
            f'{i}. {t.date.isoformat()} | ${-t.amount / 100:.2f} | {t.imported_payee or ""} | '
            f'{t.payee_name or ""} | {t.account.kind_label if t.account else ""}'
            + (f' | {values.get(t.id) or "none"}' if column else '')
            for i, t in enumerate(batch, start=1))
        prompt = (f'Categories:\n{cat_lines}\n\nPast choices (merchant -> category):\n{examples}\n\n'
                  'Transactions (number | date | amount | bank description | payee | account type'
                  + (f' | {column}' if column else '') + f'):\n{lines}\n\n'
                  'Suggest a category number for every transaction.')
        data = ai.call('categorize', SYSTEM + extra, prompt, user=user, effort='low', schema=SCHEMA)
        for s in data.get('suggestions', []):
            t_idx, c_idx = s.get('t'), s.get('c')
            if not isinstance(t_idx, int) or not 1 <= t_idx <= len(batch):
                continue
            cat_id = cats[c_idx - 1][0] if isinstance(c_idx, int) and 1 <= c_idx <= len(cats) else None
            confidence = s.get('confidence') if s.get('confidence') in ('high', 'medium', 'low') else 'low'
            reason = (s.get('reason') or '')[:300]
            if reason.lower().startswith('transfer'):
                cat_id = None  # a move between own accounts: no spending category
            out[batch[t_idx - 1].id] = (cat_id, confidence if cat_id else 'low', reason)
    return out


def _put(txn, kind, cat_id, confidence, reason, status='new'):
    """Create or reuse the transaction's suggestion row."""
    sug = CategorySuggestion.query.filter_by(transaction_id=txn.id).first()
    if sug is None:
        sug = CategorySuggestion(transaction_id=txn.id)
        db.session.add(sug)
    sug.kind, sug.from_category_id = kind, txn.category_id
    sug.category_id, sug.confidence, sug.reason = cat_id, confidence, reason
    sug.status, sug.result, sug.decided_by_id, sug.decided_at = status, None, None, None
    return sug


def suggest(user=None, today=None):
    """Ask Claude about uncategorized purchases. Returns the number of new suggestions."""
    txns = candidates(today)
    if not txns:
        return 0
    answers = _ask(txns, user)
    made = 0
    for t in txns:
        if t.id in answers and not CategorySuggestion.query.filter_by(transaction_id=t.id).first():
            _put(t, 'uncategorized', *answers[t.id])
            made += 1
    db.session.commit()
    return made


# --- re-checking purchases that already have a category -----------------------

RECHECK_LIMIT = 300


def _open_ids():
    return {t for (t,) in db.session.query(CategorySuggestion.transaction_id)
            .filter(CategorySuggestion.status.in_(('new', 'queued', 'failed')))}


def _receipt_ids():
    """Charges linked to a store receipt: the receipt decides their split."""
    from .models import ReceiptOrder
    return {t for (t,) in db.session.query(ReceiptOrder.transaction_id)
            .filter(ReceiptOrder.transaction_id.isnot(None))}


def _purchases(start, end):
    """Single-category purchases in budget accounts (no transfers, splits or
    starting balances), newest first."""
    return (Transaction.query.join(Account, Account.id == Transaction.account_id)
            .filter(budget_account(), Transaction.transfer_id.is_(None),
                    Transaction.is_parent.is_(False), Transaction.parent_id.is_(None),
                    Transaction.starting_balance.is_(False), Transaction.amount < 0,
                    Transaction.date >= start, Transaction.date <= end)
            .order_by(Transaction.date.desc()))


def recheck_candidates(start, end, scope=''):
    """Categorized purchases in the date range, limited to one category
    ('<id>') or group ('g:<id>') when given."""
    q = _purchases(start, end).filter(Transaction.category_id.isnot(None))
    if scope.startswith('g:'):
        q = q.join(Category, Category.id == Transaction.category_id).filter(Category.group_id == scope[2:])
    elif scope:
        q = q.filter(Transaction.category_id == scope)
    skip = _open_ids() | _receipt_ids()
    return [t for t in q if t.id not in skip]


def recheck(start, end, scope='', user=None):
    """Ask Claude to look again at categorized purchases. Only the ones it would
    change become suggestions. Returns (checked, suggested, left out over the limit)."""
    txns = recheck_candidates(start, end, scope)
    over = max(0, len(txns) - RECHECK_LIMIT)
    txns = txns[:RECHECK_LIMIT]
    if not txns:
        return 0, 0, 0
    names = dict(_categories())
    answers = _ask(txns, user, RECHECK, ('current category', {t.id: names.get(t.category_id) for t in txns}))
    made = 0
    for t in txns:
        cat_id, confidence, reason = answers.get(t.id, (None, 'low', ''))
        if cat_id and cat_id != t.category_id:
            _put(t, 'recheck', cat_id, confidence, reason)
            made += 1
    db.session.commit()
    return len(txns), made, over


def ask_again(ids, user=None):
    """A fresh look at suggestions that were dismissed, unsure or had no guess.
    Returns the number asked about."""
    rows = [s for s in CategorySuggestion.query.filter(CategorySuggestion.id.in_(ids))
            if s.status in ('new', 'failed', 'dismissed')]
    txns = {t.id: t for t in Transaction.query.filter(Transaction.id.in_([s.transaction_id for s in rows]))}
    rows = [s for s in rows if s.transaction_id in txns]
    if not rows:
        return 0
    names = dict(_categories())
    earlier = {s.transaction_id: names.get(s.category_id) or 'no guess' for s in rows}
    answers = _ask([txns[s.transaction_id] for s in rows], user, AGAIN, ('earlier suggestion', earlier))
    for s in rows:
        t = txns[s.transaction_id]
        cat_id, confidence, reason = answers.get(t.id, (None, 'low', ''))
        _put(t, 'recheck' if t.category_id else 'uncategorized', cat_id, confidence, reason)
    db.session.commit()
    return len(rows)


def same_merchant(txn, category_id, days=400):
    """Other purchases from the same merchant in a different category, that
    approving one change can take along."""
    from .recurring import payee_key
    key = payee_key(txn)
    if not key:
        return []
    skip = _open_ids() | _receipt_ids() | {txn.id}
    return [t for t in _purchases(date.today() - timedelta(days=days), date.today())
            if t.id not in skip and t.category_id != category_id and payee_key(t) == key]


def merchant_counts(suggestions):
    """{suggestion id: other purchases from the same merchant in a different
    category}, for the Review page."""
    from .recurring import payee_key
    open_ = [s for s in suggestions if s.category_id]
    if not open_:
        return {}
    txns = {t.id: t for t in Transaction.query.filter(Transaction.id.in_([s.transaction_id for s in open_]))}
    skip = _open_ids() | _receipt_ids()
    by_key = defaultdict(list)
    for t in _purchases(date.today() - timedelta(days=400), date.today()):
        if t.id not in skip:
            by_key[payee_key(t)].append(t)
    out = {}
    for s in open_:
        t = txns.get(s.transaction_id)
        key = payee_key(t) if t else None
        n = sum(1 for o in by_key.get(key, ()) if o.category_id != s.category_id) if key else 0
        if n:
            out[s.id] = n
    return out


def refresh():
    """Suggestions whose transaction changed in Actual meanwhile (got a category,
    or a different one than when it was checked), or disappeared, are closed,
    so the list only shows what still needs a decision."""
    open_ = CategorySuggestion.query.filter(CategorySuggestion.status.in_(('new', 'failed'))).all()
    if not open_:
        return
    txns = {t.id: t for t in Transaction.query.filter(
        Transaction.id.in_([s.transaction_id for s in open_]))}
    for s in open_:
        t = txns.get(s.transaction_id)
        if t is None:
            s.status, s.result = 'resolved', 'No longer in Actual.'
        elif t.transfer_id:
            s.status, s.result = 'resolved', 'Made a transfer in Actual.'
        elif t.is_parent:
            s.status, s.result = 'resolved', 'Split in Actual (by a receipt or by hand).'
        elif s.kind == 'uncategorized' and t.category_id is not None:
            s.status, s.result = 'resolved', 'Categorized in Actual.'
        elif s.kind != 'uncategorized' and t.category_id != s.from_category_id:
            s.status, s.result = 'resolved', 'Changed in Actual.'
    db.session.commit()


def plan_change(sug):
    """The change to send to Actual for an approved suggestion (or None)."""
    t = db.session.get(Transaction, sug.transaction_id)
    if t is None or not sug.category_id:
        return None
    return {'id': t.id, 'account': t.account_id, 'date': t.date.isoformat(),
            'expectAmount': t.amount, 'expectCategory': t.category_id, 'category': sug.category_id}


def run_after_sync():
    """New uncategorized purchases get suggestions after each sync, if switched on."""
    if not ai.available('categorize'):
        return 0
    refresh()
    return suggest()


def decide(ids, action, user, categories=None, merchant=()):
    """Approve (optionally with changed categories) or dismiss suggestions.
    Approved ones in `merchant` take the same merchant's other purchases
    along to the same category. Returns the number of purchases changed."""
    n = 0
    sugs = CategorySuggestion.query.filter(CategorySuggestion.id.in_(ids),
                                           CategorySuggestion.status.in_(('new', 'failed'))).all()
    for sug in sugs:
        if action == 'approve':
            chosen = (categories or {}).get(sug.id, sug.category_id)
            if not chosen:
                continue
            sug.category_id = chosen
            sug.status, sug.result = 'queued', 'Waiting to be written to Actual…'
        else:
            sug.status, sug.result = 'dismissed', 'Dismissed.'
        sug.decided_by_id, sug.decided_at = user.id, utcnow()
        n += 1
    db.session.flush()
    if action == 'approve':
        for sug in sugs:
            txn = db.session.get(Transaction, sug.transaction_id) if sug.id in merchant else None
            if txn is None or sug.status != 'queued':
                continue
            for other in same_merchant(txn, sug.category_id):
                extra = _put(other, 'merchant', sug.category_id, sug.confidence,
                             'Same merchant as an approved change.', status='queued')
                extra.result = 'Waiting to be written to Actual…'
                extra.decided_by_id, extra.decided_at = user.id, utcnow()
                n += 1
            db.session.flush()
    db.session.commit()
    return n
