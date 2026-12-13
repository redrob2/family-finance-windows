"""The watchdog: looks over synced transactions for things worth a second look.

Each check returns candidate flags. A flag's fingerprint makes it unique, so
re-running after every sync never raises the same thing twice, and a
Suppression ("this is expected for this payee") stops a kind of flag for a
payee for good.
"""
import re
import statistics
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta

from flask import current_app

from . import finance
from .crypto import get_setting, set_setting
from .extensions import db
from .filters import money
from .models import (ACCOUNT_KINDS, INVESTMENT_KINDS, Account, Category, Flag, Suppression, Transaction,
                     utcnow)
from .recurring import display_name, find_series, load_transactions, payee_key

# kind: (label, what it looks for)
CHECKS = {
    'duplicate': ('Possible duplicate charges', 'Same amount at the same place within 2 days'),
    'unusual': ('Unusual amount', "Much more than you usually pay this payee"),
    'price_up': ('Price increases', 'A subscription or bill went up'),
    'new_recurring': ('New recurring charges', 'A new subscription or bill has started'),
    'fee': ('Fees and interest', 'Overdraft, late, foreign transaction, ATM, interest charges'),
    'large': ('Large purchases', 'Any single purchase over your threshold'),
    'missed_income': ('Missing paycheck', 'A regular deposit is late'),
    'low_balance': ('Low balance ahead', 'Checking could dip below your threshold before the next paycheck'),
    'uncategorized': ('Uncategorized in Actual', 'Transactions left without a category'),
    'creep': ('Spending creeping up', 'A spending group well above its usual level'),
    'cash': ('Emergency fund and idle cash', 'Too little cash, or a lot more than you need sitting idle'),
    'plan': ('Planning check-ups', 'Unclaimed employer match, retirement plan falling short, high-interest debt'),
    'setup': ('Setup problems in Actual', 'Retirement or investment accounts left on budget, so their deposits look like income'),
    'transfer': ('Unlinked transfers', 'Money moved between your own accounts that Actual counts as spending and income'),
    'backup': ('Backups', "The scheduled backup outside appdata failed or hasn't run for days"),
    'investments': ('Investment check-ups', 'High fund fees, uninvested cash, one-stock risk, drift from your target, tax-loss opportunities'),
}

DEFAULTS = {
    'watch_large_purchase': '500',
    'watch_low_balance': '500',
    'watch_unusual_min': '25',
    'watch_lookback_days': '45',
}

FEE_RE = re.compile(
    r'overdraft|\bnsf\b|insufficient funds|late (payment )?(fee|charge)|returned (item|payment|check)|'
    r'foreign (transaction|exchange|txn)|\bintl\b.*fee|international.*fee|\bftf\b|atm (fee|surcharge)|'
    r'non-?network atm|service (charge|fee)|maintenance fee|monthly (service )?fee|annual fee|'
    r'interest charge|finance charge|purchase interest|interest charged|cash advance', re.I)
SERIOUS_FEE_RE = re.compile(r'interest|finance charge|overdraft|\bnsf\b|insufficient|late|returned', re.I)


def setting(key):
    return get_setting(key, DEFAULTS.get(key))


def dollars_setting(key):
    try:
        return round(float(setting(key)) * 100)
    except (TypeError, ValueError):
        return round(float(DEFAULTS[key]) * 100)


def enabled_checks():
    """Checks switched on. A check added after the choices were last saved
    (not in watch_checks_known) is on until someone switches it off."""
    raw = get_setting('watch_checks')
    if not raw:
        return set(CHECKS)
    saved = get_setting('watch_checks_known')
    known = set(saved.split(',')) if saved else set(CHECKS) - {'setup', 'transfer', 'backup'}
    return set(raw.split(',')) | (set(CHECKS) - known)


@dataclass
class Candidate:
    kind: str
    fingerprint: str
    title: str
    detail: str = ''
    severity: str = 'info'
    transaction_id: str = None
    related_ids: list = None
    payee_key: str = None
    account_id: str = None
    amount: int = None
    event_date: date = None


class Context:
    """Everything the checks need, loaded once."""

    def __init__(self, today=None):
        self.today = today or date.today()
        self.lookback = self.today - timedelta(days=int(setting('watch_lookback_days')))
        self.txns = load_transactions(self.today - timedelta(days=460), self.today)
        self.recent = [t for t in self.txns if t.date >= self.lookback]
        self.accounts = {a.id: a for a in Account.query.all()}
        self.on_budget = finance.budget_account_ids()
        self.income_cats = {c.id for c in Category.query.filter_by(is_income=True)}
        self.series = find_series(self.txns, self.today)
        self.series_by_key = {(s.key, s.is_income): s for s in self.series}

    def is_spending(self, t):
        return t.amount < 0 and t.account_id in self.on_budget and t.category_id not in self.income_cats

    def acct_name(self, account_id):
        a = self.accounts.get(account_id)
        return a.name if a else 'an account'


# --- checks -----------------------------------------------------------------

def check_duplicates(ctx):
    by_key = defaultdict(list)
    for t in ctx.txns:
        if t.amount <= -500 and t.date >= ctx.lookback - timedelta(days=2):
            by_key[(t.account_id, t.amount, payee_key(t))].append(t)
    for (account, amount, key), items in by_key.items():
        if key is None or len(items) < 2:
            continue
        items.sort(key=lambda t: (t.date, t.id))
        for a, b in zip(items, items[1:]):
            close = (b.date - a.date).days <= 2 and b.date >= ctx.lookback
            same_split = a.parent_id is not None and a.parent_id == b.parent_id
            if close and not same_split:
                yield Candidate(
                    'duplicate', f'dup:{a.id}:{b.id}', severity='warning',
                    title=f'{display_name(b)} charged {money(-amount)} twice',
                    detail=(f'{a.date:%b %d} and {b.date:%b %d} on {ctx.acct_name(account)}. '
                            'If you only bought once, ask the merchant or card company to reverse one.'),
                    transaction_id=b.id, related_ids=[a.id, b.id], payee_key=key,
                    account_id=account, amount=amount, event_date=b.date)


def check_unusual(ctx):
    min_diff = dollars_setting('watch_unusual_min')
    history = defaultdict(list)
    for t in ctx.txns:
        if ctx.is_spending(t):
            history[payee_key(t)].append(t)
    for key, items in history.items():
        if key is None:
            continue
        for t in items:
            if t.date < ctx.lookback:
                continue
            past = [abs(p.amount) for p in items
                    if p.id != t.id and ctx.today - timedelta(days=400) <= p.date < t.date]
            if len(past) < 4:
                continue
            med = statistics.median(past)
            mad = statistics.median(abs(x - med) for x in past) * 1.4826
            amount = abs(t.amount)
            if amount > max(med * 1.75, med + 4 * mad) and amount - med >= min_diff and amount > max(past):
                yield Candidate(
                    'unusual', f'unusual:{t.id}', severity='warning',
                    title=f'{display_name(t)}: {money(amount)} is much more than usual',
                    detail=(f'You usually pay about {money(round(med))} here (most ever before: '
                            f'{money(max(past))}). {t.date:%b %d} on {ctx.acct_name(t.account_id)}.'),
                    transaction_id=t.id, payee_key=key, account_id=t.account_id,
                    amount=t.amount, event_date=t.date)


def check_price_up(ctx):
    for s in ctx.series:
        if s.is_income or not s.fixed or s.last_date < ctx.lookback:
            continue
        diff = s.last_amount - s.prev_amount
        if diff >= max(50, s.prev_amount * 0.02):
            yearly = diff * s.per_year
            yield Candidate(
                'price_up', f'price:{s.key}:{s.txn_ids[-1]}',
                severity='warning' if yearly >= 2400 else 'info',
                title=f'{s.name} went up from {money(s.prev_amount)} to {money(s.last_amount)}',
                detail=(f'Charged {s.cadence}, so that is {money(yearly)} more a year '
                        f'({money(s.yearly_cost)} a year in total). Worth checking for a cheaper plan '
                        'or whether you still use it.'),
                transaction_id=s.txn_ids[-1], payee_key=s.key, account_id=s.account_id,
                amount=-s.last_amount, event_date=s.last_date)


def check_new_recurring(ctx):
    for s in find_series(ctx.txns, ctx.today, min_count=2):
        if s.is_income or s.first_date < ctx.today - timedelta(days=100) or s.last_date < ctx.lookback:
            continue
        if s.per_year < 4:
            continue
        yield Candidate(
            'new_recurring', f'newrec:{s.key}', severity='info',
            title=f'New recurring charge: {s.name}, {money(s.last_amount)} {s.cadence}',
            detail=(f'Started {s.first_date:%b %d}; about {money(s.yearly_cost)} a year. '
                    'If this is a free trial that turned paid, or something you did not sign up for, '
                    'cancel it now.'),
            transaction_id=s.txn_ids[-1], related_ids=s.txn_ids, payee_key=s.key,
            account_id=s.account_id, amount=-s.last_amount, event_date=s.last_date)


def check_fees(ctx):
    from .goals import paid_monthly_ids
    paid_in_full = paid_monthly_ids()
    for t in ctx.recent:
        if t.amount >= 0:
            continue
        text = ' '.join(filter(None, [t.imported_payee, t.payee_name, t.notes]))
        if not FEE_RE.search(text):
            continue
        serious = bool(SERIOUS_FEE_RE.search(text))
        what = 'Interest charged' if re.search(r'interest|finance charge', text, re.I) else 'Fee'
        detail = f'{t.date:%b %d} on {ctx.acct_name(t.account_id)}: "{text[:120]}".'
        if what == 'Interest charged' and t.account_id in paid_in_full:
            detail += (' This card is set to be paid in full every month, so a payment was probably '
                       'missed, late or short of the statement balance. Check the last payment; card '
                       'issuers often refund the interest once if you call.')
            serious = True
        elif what == 'Interest charged':
            detail += (' Interest means a card balance was carried over. Paying the full statement '
                       'balance each month avoids it.')
        else:
            detail += ' Many banks refund a first-time fee if you call and ask.'
        yield Candidate('fee', f'fee:{t.id}', severity='serious' if serious else 'warning',
                        title=f'{what}: {money(-t.amount)} at {display_name(t)}', detail=detail,
                        transaction_id=t.id, payee_key=payee_key(t), account_id=t.account_id,
                        amount=t.amount, event_date=t.date)


def check_large(ctx):
    threshold = dollars_setting('watch_large_purchase')
    for t in ctx.recent:
        if not ctx.is_spending(t) or -t.amount < threshold:
            continue
        s = ctx.series_by_key.get((payee_key(t), False))
        if s and s.typical >= threshold * 0.8:
            continue  # the mortgage, rent, insurance... expected every time
        yield Candidate('large', f'large:{t.id}', severity='info',
                        title=f'Large purchase: {money(-t.amount)} at {display_name(t)}',
                        detail=f'{t.date:%b %d} on {ctx.acct_name(t.account_id)}.',
                        transaction_id=t.id, payee_key=payee_key(t), account_id=t.account_id,
                        amount=t.amount, event_date=t.date)


def check_missed_income(ctx):
    for s in ctx.series:
        if not s.is_income or s.per_year < 12 or s.typical < 20000:
            continue
        expected = s.next_expected
        grace = 3 if s.per_year > 12 else 5
        # Paychecks land early when payday falls on a weekend; only flag when clearly late
        if ctx.today > expected + timedelta(days=grace):
            yield Candidate(
                'missed_income', f'missedinc:{s.key}:{expected}', severity='warning',
                title=f'{s.name} deposit is late',
                detail=(f'It usually arrives {s.cadence} (about {money(s.typical)}); the last one was '
                        f'{s.last_date:%b %d} and the next was due around {expected:%b %d}.'),
                payee_key=s.key, account_id=s.account_id, amount=s.typical, event_date=expected)


def check_low_balance(ctx):
    from .cashflow import forecast
    threshold = dollars_setting('watch_low_balance')
    accounts, _ = forecast(21, ctx.today, ctx.series, ctx.accounts)
    for f in accounts:
        acct, low, low_day = f['account'], f['low'], f['low_date']
        if low_day and low < threshold:
            week = ctx.today.isocalendar()
            bills = [e for e in f['events'] if e['amount'] < 0]
            biggest = ', '.join(f"{e['name']} {money(-e['amount'])} ({e['date']:%b %d})"
                                for e in sorted(bills, key=lambda e: e['amount'])[:3])
            yield Candidate(
                'low_balance', f'lowbal:{acct.id}:{week.year}-{week.week}',
                severity='serious' if low < 0 else 'warning',
                title=f'{acct.name} could drop to {money(low)} around {low_day:%b %d}',
                detail=(f'Now {money(acct.balance)}. Coming up: {biggest}. Based on your regular bills '
                        'and paychecks; move money over before then to avoid an overdraft. '
                        'See Recurring -> Cash ahead for the day-by-day list.'),
                account_id=acct.id, amount=low, event_date=low_day)


def check_uncategorized(ctx):
    old = [t for t in ctx.recent if t.category_id is None and t.account_id in ctx.on_budget
           and t.date <= ctx.today - timedelta(days=7)]
    if len(old) >= 5:
        week = ctx.today.isocalendar()
        yield Candidate('uncategorized', f'uncat:{week.year}-{week.week}', severity='info',
                        title=f'{len(old)} transactions have no category in Actual',
                        detail='Categorize them in Actual so spending reports and alerts stay accurate.')


def check_creep(ctx):
    month = finance.add_months(ctx.today.replace(day=1), -1)
    rows, covered = finance.spending_by_group(ctx.today)
    if covered < 3:
        return  # not enough history yet to know what "usual" is
    for g in rows:
        if g['avg'] is None or g['last'] is None:
            continue
        if g['avg'] > 0 and g['last'] > g['avg'] * 1.25 and g['last'] - g['avg'] >= 10000:
            extra = g['last'] - g['avg']
            yield Candidate(
                'creep', f'creep:{g["group"]}:{month:%Y-%m}', severity='info',
                title=f'{g["group"]} spending was {money(extra, False)} above usual in {month:%B}',
                detail=(f'{money(g["last"], False)} vs. a typical {money(g["avg"], False)} a month. '
                        f'If that keeps up it is about {money(extra * 12, False)} a year.'),
                payee_key=f'group:{g["group"]}', amount=-extra, event_date=month)


def check_cash(ctx):
    s = finance.summary(ctx.today)
    months = s['emergency_months']
    spend = s['avg_monthly_spending']
    if months is None or spend <= 0 or s['history_months'] < 2:
        return
    quarter = f'{ctx.today.year}-Q{(ctx.today.month - 1) // 3 + 1}'
    if months < 3:
        yield Candidate('cash', f'cash-low:{quarter}', severity='warning',
                        title=f'Emergency fund covers {months:.1f} months',
                        detail=(f'{money(s["cash"], False)} in cash vs. about {money(spend, False)} of '
                                'spending a month. Three to six months is the usual target.'),
                        payee_key='cash', amount=s['cash'])
    elif s['cash'] > spend * 6 + 500000:
        extra = s['cash'] - spend * 6
        yield Candidate('cash', f'cash-idle:{quarter}', severity='info',
                        title=f'About {money(extra, False)} more cash than a 6-month cushion',
                        detail=('Cash beyond the emergency fund loses ground to inflation unless it earns '
                                'a good rate. Check it is in a high-yield savings account, or put it toward '
                                'goals or investing (see the planning pages as they arrive).'),
                        payee_key='cash', amount=extra)


def check_setup(ctx):
    from . import planner, tax
    if ctx.today.year > tax.TAX_YEAR:
        yield Candidate(
            'setup', f'taxyear:{ctx.today.year}', severity='info',
            title=f'Tax tables are still for {tax.TAX_YEAR}',
            detail=('The retirement plan works out taxes from federal and state brackets and deductions for '
                    f'{tax.TAX_YEAR}. They change every year: an app update is needed for {ctx.today.year} '
                    '(the figures are in app/tax.py). Until then the plan is slightly off, not wrong.'),
            payee_key='setup:taxyear')
    limits_year = int(planner.load_profile()['limits'].get('year') or 0)
    if limits_year and ctx.today.year > limits_year:
        yield Candidate(
            'setup', f'limits:{ctx.today.year}', severity='info',
            title=f'IRS contribution limits are still the {limits_year} ones',
            detail=('401(k), IRA and HSA limits usually rise each year. Update them under Plan → Your details → '
                    'IRS limits (the ✨ button on each field looks up the current figure).'),
            payee_key='setup:limits')
    for a in ctx.accounts.values():
        if a.kind in INVESTMENT_KINDS and not a.off_budget and not a.closed and not a.removed:
            yield Candidate(
                'setup', f'onbudget:{a.id}', severity='warning',
                title=f'{a.name} is on budget in Actual',
                detail=(f'It is set as "{ACCOUNT_KINDS[a.kind][0]}" here, but Actual has it as a budget account, '
                        'so contributions, employer money and gains there count as income in Actual. This app '
                        'now leaves the account out of income and spending either way. In Actual, make it an '
                        'off-budget (tracking) account. If it really is a bank account, change its type on the '
                        'Accounts page instead.'),
                payee_key=f'setup:{a.id}', account_id=a.id)


TRANSFER_RE = re.compile(r'\btransfer|\bxfer\b|\bto sav|\bfrom sav|\bto chk|\bfrom chk|\bto checking|'
                         r'\bfrom checking|online banking payment|\bautopay\b|payment thank you|'
                         r'card payment|e-?payment|\bach pmt\b', re.I)


def unlinked_transfers(txns, accounts, since):
    """(money out, money in) pairs that look like one move between two of the
    household's accounts but aren't linked as a transfer in Actual: the same
    amount within 3 days, and at least one side described as a transfer or
    card payment. Each transaction is used once."""
    def text(t):
        return ' '.join(filter(None, [t.imported_payee, t.payee_name]))
    ins = defaultdict(list)
    for t in txns:
        if t.amount >= 5000 and t.parent_id is None and t.account_id in accounts:
            ins[t.amount].append(t)
    used, pairs = set(), []
    for out in sorted(txns, key=lambda t: (t.date, t.id)):
        if out.amount > -5000 or out.parent_id is not None or out.account_id not in accounts or out.date < since:
            continue
        best = None
        for cand in ins.get(-out.amount, ()):
            if cand.id in used or cand.account_id == out.account_id or abs((cand.date - out.date).days) > 3:
                continue
            if not (TRANSFER_RE.search(text(out)) or TRANSFER_RE.search(text(cand))):
                continue
            if best is None or abs((cand.date - out.date).days) < abs((best.date - out.date).days):
                best = cand
        if best is not None:
            used.add(best.id)
            pairs.append((out, best))
    return pairs


def check_transfers(ctx):
    live = {a.id for a in ctx.accounts.values() if not a.removed}
    for out, into in unlinked_transfers(ctx.txns, live, ctx.lookback):
        both = out.account_id in ctx.on_budget and into.account_id in ctx.on_budget
        effect = ('It counts as both spending and income' if both else
                  'It counts as spending' if out.account_id in ctx.on_budget else 'It counts as income')
        yield Candidate(
            'transfer', f'xfer:{out.id}:{into.id}', severity='info',
            title=(f'{money(-out.amount)} from {ctx.acct_name(out.account_id)} to '
                   f'{ctx.acct_name(into.account_id)} isn\'t linked as a transfer'),
            detail=(f'Out {out.date:%b %d} ("{text_of(out)[:60]}"), in {into.date:%b %d} ("{text_of(into)[:60]}"). '
                    f'{effect} until it is a transfer. In Actual, open the one in '
                    f'{ctx.acct_name(out.account_id)}, set its payee to {ctx.acct_name(into.account_id)} '
                    '(under Transfer To/From), then delete the plain duplicate left in the other account.'),
            transaction_id=out.id, related_ids=[out.id, into.id], payee_key=payee_key(out),
            account_id=out.account_id, amount=out.amount, event_date=out.date)


def check_backup(ctx):
    from . import backup
    days = backup.stale_days()
    if days is None:
        return
    cfg = backup.config()
    week = ctx.today.isocalendar()
    yield Candidate(
        'backup', f'backup:{week.year}-{week.week}', severity='warning',
        title=('Backups outside appdata have never worked' if days == float('inf')
               else f'The last good backup was {days} days ago'),
        detail=(f'Latest problem: {cfg["last_error"] or "none recorded"}. '
                'Check Settings -> Backups: the backups folder has to exist and be writable (on a server, '
                "mapped to a share in the container's settings)."))


def text_of(t):
    return ' '.join(filter(None, [t.imported_payee, t.payee_name]))


def check_investments(ctx):
    from . import investments
    pf = investments.build()
    if not pf.positions:
        return
    quarter = f'{ctx.today.year}-Q{(ctx.today.month - 1) // 3 + 1}'
    severity = {'high_fee': 'warning', 'invest_cash': 'warning', 'concentration': 'warning'}
    for f in investments.findings(pf, investments.get_target()):
        if f['kind'] == 'coverage':
            continue
        yield Candidate('investments', f'inv:{f["key"]}:{quarter}', severity=severity.get(f['kind'], 'info'),
                        title=f['title'], detail=f['detail'], payee_key=f'inv:{f["key"]}'[:200])


def check_plan(ctx):
    from . import goals, planner
    year = ctx.today.year
    profile = planner.load_profile()
    for p in planner.active_people(profile, ctx.today):
        missed = planner.missed_match(p)
        if missed >= 100:
            who = p['name'] or 'Someone'
            yield Candidate('plan', f'match:{who}:{year}', severity='warning',
                            title=f'{who} is leaving about {money(round(missed * 100), False)} a year of employer match unclaimed',
                            detail=(f'The employer matches up to {p["match_up_to"]:g}% of pay, and the plan has '
                                    f'{p["k401_pct"]:g}% going in. Raising the contribution to the match limit '
                                    'captures it.'),
                            payee_key=f'plan:match:{who}')
    for d in goals.debts():
        if d['kind'] == 'credit' and not d['paid_monthly'] and d['apr'] and d['apr'] >= 15 and d['balance'] >= 500:
            yearly = round(d['balance'] * d['apr'])  # cents: balance $ x APR % = cents a year
            yield Candidate('plan', f'apr:{d["id"]}:{year}-{ctx.today.month}', severity='warning',
                            title=f'{d["name"]} carries {money(round(d["balance"] * 100), False)} at {d["apr"]:g}% APR',
                            detail=(f'About {money(yearly, False)} a year in interest if the balance stays. '
                                    'See Plan → Debts for the fastest way to pay it down.'),
                            payee_key=f'plan:apr:{d["id"]}', account_id=d['id'])
    if planner.is_ready(profile):
        _, result = planner.run(profile, ctx.today, runs=600)
        if result['success'] < 0.7:
            quarter = f'{year}-Q{(ctx.today.month - 1) // 3 + 1}'
            yield Candidate('plan', f'odds:{quarter}', severity='warning',
                            title=f'Retirement plan: {result["success"] * 100:.0f}% chance the money lasts',
                            detail='Plan → Retirement shows what moves it most: retiring later, saving more, or spending less.',
                            payee_key='plan:odds')


ALL_CHECKS = {
    'duplicate': check_duplicates, 'unusual': check_unusual, 'price_up': check_price_up,
    'new_recurring': check_new_recurring, 'fee': check_fees, 'large': check_large,
    'missed_income': check_missed_income, 'low_balance': check_low_balance,
    'uncategorized': check_uncategorized, 'creep': check_creep, 'cash': check_cash,
    'investments': check_investments,
    'plan': check_plan,
    'setup': check_setup, 'transfer': check_transfers, 'backup': check_backup,
}


def run(today=None, notify=True):
    """Run every enabled check, save new flags, send notifications.
    Returns the list of new Flag rows."""
    ctx = Context(today)
    enabled = enabled_checks()
    suppressed = {(s.kind, s.payee_key) for s in Suppression.query.all()}
    known = {fp for (fp,) in db.session.query(Flag.fingerprint)}
    new = []
    for kind, check in ALL_CHECKS.items():
        if kind not in enabled:
            continue
        try:
            for c in check(ctx):
                if c.fingerprint in known or (c.kind, c.payee_key) in suppressed:
                    continue
                known.add(c.fingerprint)
                flag = Flag(kind=c.kind, fingerprint=c.fingerprint[:200], severity=c.severity,
                            title=c.title[:300], detail=c.detail, transaction_id=c.transaction_id,
                            related_ids=','.join(c.related_ids) if c.related_ids else None,
                            payee_key=(c.payee_key or '')[:200] or None, account_id=c.account_id,
                            amount=c.amount, event_date=c.event_date)
                db.session.add(flag)
                new.append(flag)
        except Exception:  # noqa: BLE001 - one broken check must not stop the others
            current_app.logger.exception('Watchdog check %s failed', kind)

    # First run: everything found describes the past, so file it without pinging phones
    if not get_setting('watchdog_baseline_done'):
        for f in new:
            f.notified_at = utcnow()
        set_setting('watchdog_baseline_done', utcnow().isoformat(timespec='seconds'))
    db.session.commit()

    if notify:
        from .notify import send_pending
        send_pending()
    return new


def open_count():
    return Flag.query.filter_by(status='open').count()
