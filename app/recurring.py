"""Finds repeating charges and deposits (subscriptions, bills, paychecks)
from transaction history alone.

A payee forms a series when it shows up at a steady rhythm (weekly, every two
weeks, monthly, quarterly or yearly) for an amount that stays roughly the same.
"""
import re
import statistics
from dataclasses import dataclass, field
from datetime import date, timedelta

from .extensions import db
from .models import Account, Category, Transaction

# (name, typical days between, allowed wobble in days, times per year)
CADENCES = [
    ('weekly', 7, 2, 52),
    ('every 2 weeks', 14, 3, 26),
    ('twice a month', 15, 4, 24),
    ('monthly', 30.4, 5, 12),
    ('quarterly', 91, 10, 4),
    ('yearly', 365, 20, 1),
]

_NOISE = re.compile(r"[#*]\s*\w+|\b\d{3,}\b|\bpos\b|\bdebit\b|\bpurchase\b|\bach\b|\bonline\b|"
                    r"\bpmt\b|\bpayment\b|\brecurring\b|[^a-z ]")


def payee_key(txn):
    """Groups the same merchant: Actual's payee if set, otherwise the bank's
    description with store numbers and noise words taken out."""
    if txn.payee_id:
        return f'p:{txn.payee_id}'
    raw = (txn.imported_payee or txn.payee_name or '').lower()
    cleaned = ' '.join(_NOISE.sub(' ', raw).split())[:60]
    return f'i:{cleaned}' if cleaned else None


def display_name(txn):
    return txn.payee_name or txn.imported_payee or 'Unknown'


@dataclass
class Series:
    key: str
    name: str
    cadence: str
    per_year: int
    typical: int          # cents, positive
    is_income: bool
    account_id: str
    last_date: date
    last_amount: int      # cents, positive
    prev_amount: int      # the charge before the last, positive
    count: int
    first_date: date
    fixed: bool = True    # same price every time (a subscription) vs. a bill that varies
    category: str = ''
    dates: list = field(default_factory=list)
    amounts: list = field(default_factory=list)
    txn_ids: list = field(default_factory=list)

    @property
    def interval_days(self):
        return next(c[1] for c in CADENCES if c[0] == self.cadence)

    @property
    def next_expected(self):
        return self.last_date + timedelta(days=round(self.interval_days))

    @property
    def yearly_cost(self):
        return (self.last_amount if self.fixed else self.typical) * self.per_year

    @property
    def monthly_cost(self):
        return round(self.yearly_cost / 12)


def load_transactions(since, until=None):
    """Real money in and out (no transfers, split parents or starting balances),
    up to today: scheduled future transactions in Actual haven't happened yet."""
    q = (db.session.query(Transaction)
         .filter(Transaction.is_parent.is_(False), Transaction.transfer_id.is_(None),
                 Transaction.starting_balance.is_(False), Transaction.date >= since,
                 Transaction.date <= (until or date.today()))
         .order_by(Transaction.date))
    return q.all()


def _cadence(gaps):
    if not gaps:
        return None
    med = statistics.median(gaps)
    for name, days, wobble, per_year in CADENCES:
        if abs(med - days) <= wobble:
            regular = sum(1 for g in gaps if abs(g - days) <= wobble * 1.5)
            if regular / len(gaps) >= 0.6:
                return name, per_year
    return None


def _biweekly_or_semimonthly(dates):
    """Every other Friday (26 a year) vs. the 1st and 15th (24 a year): paid on
    the same two days of the month means twice a month. Weekends shift a
    payday by up to 3 days, so nearby days count as the same day."""
    days = [d.day for d in dates]
    anchors = []
    for day in sorted(days, key=days.count, reverse=True):
        if all(min(abs(day - a), 31 - abs(day - a)) > 3 for a in anchors):
            anchors.append(day)
        if len(anchors) == 2:
            break
    near = sum(1 for d in days if any(min(abs(d - a), 31 - abs(d - a)) <= 3 for a in anchors))
    if len(anchors) == 2 and near / len(days) >= 0.85:
        return 'twice a month', 24
    return 'every 2 weeks', 26


def _fixed_price(amounts):
    """True when the amount stays put between charges, allowing the odd price
    change (a subscription), rather than moving every time (a utility bill)."""
    if len(amounts) < 2:
        return True
    pairs = list(zip(amounts, amounts[1:]))
    same = sum(1 for a, b in pairs if abs(a - b) <= max(a * 0.02, 50))
    return same / len(pairs) >= 0.7


def find_series(txns=None, today=None, min_count=3):
    """All repeating payees seen in the last ~15 months that are still active."""
    today = today or date.today()
    if txns is None:
        txns = load_transactions(today - timedelta(days=800), today)  # long enough to see a yearly charge twice
    from .finance import budget_account_ids
    budget = budget_account_ids()  # a 401(k) deposit isn't a paycheck
    categories = {c.id: c.name for c in Category.query.all()}
    groups = {}
    for t in txns:
        key = payee_key(t)
        if key is None or t.amount == 0 or t.account_id not in budget:
            continue
        # Money in and money out from the same payee are separate series
        groups.setdefault((key, t.amount > 0), []).append(t)

    out = []
    for (key, is_income), items in groups.items():
        # A payee can be charged twice a day (e.g. two subscriptions); keep the
        # rhythm per day and look at the most common amount band
        if len(items) < 2:
            continue
        amounts = [abs(t.amount) for t in items]
        typical = statistics.median(amounts)
        steady = [t for t in items if abs(abs(t.amount) - typical) <= max(typical * 0.2, 200)]
        dates = sorted({t.date for t in steady})
        gaps = [(b - a).days for a, b in zip(dates, dates[1:])]
        # A yearly charge is only seen about twice in the history kept, so two
        # charges a year apart are enough for that cadence
        yearly = bool(gaps) and all(345 <= g <= 385 for g in gaps)
        if len(steady) < (2 if yearly else min_count) or len(steady) / len(items) < 0.5:
            continue
        found = _cadence(gaps)
        if not found:
            continue
        cadence, per_year = found
        if cadence in ('every 2 weeks', 'twice a month'):
            cadence, per_year = _biweekly_or_semimonthly(dates)
        steady.sort(key=lambda t: (t.date, t.id))
        fixed = _fixed_price([abs(t.amount) for t in steady])
        # Groceries, gas, coffee: frequent but different every time - not a bill
        if not fixed and not is_income and per_year > 12:
            continue
        last = steady[-1]
        days = next(c[1] for c in CADENCES if c[0] == cadence)
        # Stopped: no charge for more than two cycles
        if (today - last.date).days > days * 2 + 7:
            continue
        out.append(Series(
            key=key, name=display_name(last), cadence=cadence, per_year=per_year,
            typical=round(statistics.median(abs(t.amount) for t in steady)),
            is_income=is_income, account_id=last.account_id, last_date=last.date,
            last_amount=abs(last.amount), prev_amount=abs(steady[-2].amount), count=len(steady),
            first_date=steady[0].date, fixed=fixed, category=categories.get(last.category_id, ''),
            dates=[t.date for t in steady], amounts=[abs(t.amount) for t in steady],
            txn_ids=[t.id for t in steady]))
    out.sort(key=lambda s: -s.yearly_cost)
    return out


def account_names():
    return {a.id: a.name for a in Account.query.all()}
