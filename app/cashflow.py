"""Cash ahead: the next few weeks of regular bills, paychecks and card
payments for each checking account, with the running balance.

Built from what the app already finds in your history (recurring.py), so it
needs no setup. Card payments are worked out from how you've paid each card:
the next one is the card's balance today (or the regular payment entered on
Plan -> Debts for a card that carries a balance), later ones the size of your
recent payments.
"""
import statistics
from collections import defaultdict
from datetime import date, timedelta

from . import finance
from .models import Account, Transaction


def _card_payments(checking_id, accounts, today, horizon):
    from .goals import debt_info
    info = debt_info()
    transfers = (Transaction.query.filter(Transaction.account_id == checking_id,
                                          Transaction.transfer_id.isnot(None),
                                          Transaction.amount < 0,
                                          Transaction.date >= today - timedelta(days=180))
                 .order_by(Transaction.date).all())
    partner = {}
    if transfers:
        ids = [t.transfer_id for t in transfers]
        for t in Transaction.query.filter(Transaction.id.in_(ids)):
            partner[t.id] = t.account_id
    paid = defaultdict(list)
    for t in transfers:
        card = accounts.get(partner.get(t.transfer_id))
        if card and card.kind == 'credit':
            paid[card.id].append(t)
    out = []
    for card_id, ts in paid.items():
        card = accounts[card_id]
        if card.closed or card.removed:
            continue
        day = min(round(statistics.median(t.date.day for t in ts)), 28)
        due = today.replace(day=day)
        if due <= today:
            due = finance.add_months(today, 1).replace(day=day)
        entered = info.get(card.id, {})
        regular = None
        if not entered.get('paid_monthly') and entered.get('min_payment'):
            regular = round(float(entered['min_payment']) * 100)
        recent = round(statistics.median(-t.amount for t in ts[-3:]))
        first = True
        while due <= horizon:
            if first:
                amount = -card.balance if card.balance < 0 else 0
                if regular:
                    amount = min(amount, regular)
            else:
                amount = regular or recent
            if amount > 0:
                out.append({'date': due, 'amount': -amount, 'name': f'{card.name} payment', 'kind': 'card',
                            'estimate': not first or None})
            first = False
            due = finance.add_months(due, 1).replace(day=day)
    return out


def forecast(days=60, today=None, series=None, accounts=None):
    """One entry per open checking account: its balance now, the events in
    the next `days` days in order with the balance after each, and the low
    point. Bills charged to cards are listed separately (they reach checking
    through the card payment)."""
    from .recurring import find_series
    today = today or date.today()
    horizon = today + timedelta(days=days)
    series = find_series(today=today) if series is None else series
    accounts = accounts or {a.id: a for a in Account.query.all()}
    out = []
    for acct in sorted(accounts.values(), key=lambda a: a.name):
        if acct.kind != 'checking' or acct.closed or acct.removed:
            continue
        events = []
        for s in series:
            if s.account_id != acct.id:
                continue
            when = max(s.next_expected, today + timedelta(days=1))
            while when <= horizon:
                amount = s.last_amount if s.fixed else s.typical  # a subscription at today's price
                events.append({'date': when, 'amount': amount if s.is_income else -amount,
                               'name': s.name, 'kind': 'income' if s.is_income else 'bill',
                               'cadence': s.cadence, 'estimate': not s.fixed or None})
                when += timedelta(days=round(s.interval_days))
        events += _card_payments(acct.id, accounts, today, horizon)
        events.sort(key=lambda e: (e['date'], -e['amount']))  # money in first on the same day
        balance = low = acct.balance
        low_date = None
        for e in events:
            balance += e['amount']
            e['balance'] = balance
            if balance < low:
                low, low_date = balance, e['date']
        out.append({'account': acct, 'start': acct.balance, 'events': events, 'end': balance,
                    'low': low, 'low_date': low_date,
                    'money_in': sum(e['amount'] for e in events if e['amount'] > 0),
                    'money_out': -sum(e['amount'] for e in events if e['amount'] < 0)})
    card_bills = []
    for s in series:
        acct = accounts.get(s.account_id)
        if s.is_income or acct is None or acct.kind != 'credit':
            continue
        when = max(s.next_expected, today + timedelta(days=1))
        while when <= horizon:
            card_bills.append({'date': when, 'amount': -(s.last_amount if s.fixed else s.typical),
                               'name': s.name, 'card': acct.name,
                               'estimate': not s.fixed or None})
            when += timedelta(days=round(s.interval_days))
    card_bills.sort(key=lambda e: e['date'])
    return out, card_bills
