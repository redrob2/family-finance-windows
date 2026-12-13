"""Numbers for the dashboard. Everything is in cents.

Cash flow only looks at on-budget accounts and skips transfers between your
own accounts, the parent rows of split transactions, and starting balances, so
moving money to savings or paying a credit card is never counted as spending.
"""
from collections import defaultdict
from datetime import date, timedelta

from sqlalchemy import and_, func
from sqlalchemy.orm import aliased

from .extensions import db
from .models import (ACCOUNT_KINDS, INVESTMENT_KINDS, Account, BalanceSnapshot, Category,
                     CategoryGroup, Transaction)


def budget_account():
    """SQL condition for accounts whose transactions are income and spending:
    on budget in Actual, and not a retirement/investment/property account
    (deposits into a 401(k) left on budget would otherwise count as income)."""
    return and_(Account.off_budget.is_(False), Account.kind.notin_(INVESTMENT_KINDS))


def budget_account_ids():
    return {a.id for a in Account.query.filter(budget_account())}


def month_start(d):
    return d.replace(day=1)


def add_months(d, n):
    y, m = divmod(d.month - 1 + n, 12)
    return date(d.year + y, m + 1, 1)


def month_end(d):
    return add_months(d, 1) - timedelta(days=1)


def month_key(d):
    return d.strftime('%Y-%m')


def active_accounts():
    return (Account.query.filter_by(removed=False, closed=False)
            .order_by(Account.name).all())


def balance_sheet():
    """Current net worth from Actual's balances, grouped by account kind."""
    accounts = [a for a in active_accounts() if a.include_in_net_worth]
    assets = sum(a.balance for a in accounts if a.balance > 0)
    liabilities = sum(a.balance for a in accounts if a.balance < 0)
    groups = defaultdict(list)
    for a in accounts:
        groups[a.group].append(a)
    totals = {g: sum(a.balance for a in accts) for g, accts in groups.items()}
    return {'net_worth': assets + liabilities, 'assets': assets,
            'liabilities': liabilities, 'groups': groups, 'group_totals': totals}


def _cash_flow_rows(start, end):
    """(date, amount, is_income, group name) for real income and spending."""
    q = (db.session.query(Transaction.date, Transaction.amount, Category.is_income,
                          CategoryGroup.name)
         .join(Account, Account.id == Transaction.account_id)
         .outerjoin(Category, Category.id == Transaction.category_id)
         .outerjoin(CategoryGroup, CategoryGroup.id == Category.group_id)
         .filter(budget_account(),
                 Transaction.is_parent.is_(False),
                 Transaction.transfer_id.is_(None),
                 Transaction.starting_balance.is_(False),
                 Transaction.date >= start, Transaction.date <= end))
    for d, amount, is_income, group in q:
        if is_income is None:
            # Uncategorized: money in counts as income, money out as spending
            is_income = amount > 0
            group = None
        yield d, amount, bool(is_income), group or 'Uncategorized'
    # Mortgage and loan payments made as transfers to that account in Actual are
    # still money that has to go out every month (and include interest and escrow)
    other = aliased(Transaction)
    dest = aliased(Account)
    q = (db.session.query(Transaction.date, Transaction.amount)
         .join(Account, Account.id == Transaction.account_id)
         .join(other, other.id == Transaction.transfer_id)
         .join(dest, dest.id == other.account_id)
         .filter(budget_account(), Transaction.is_parent.is_(False),
                 Transaction.amount < 0, dest.kind.in_(('mortgage', 'loan')),
                 Transaction.date >= start, Transaction.date <= end))
    for d, amount in q:
        yield d, amount, False, 'Debt payments'


def data_start():
    """Date of the earliest real transaction in a budget account: the start of
    the history this app knows about (Actual may hold only ~90 days at first)."""
    return (db.session.query(func.min(Transaction.date))
            .join(Account, Account.id == Transaction.account_id)
            .filter(budget_account(), Transaction.starting_balance.is_(False),
                    Transaction.transfer_id.is_(None), Transaction.is_parent.is_(False))
            .scalar())


def month_covered(month, start):
    """True when the data covers (nearly) the whole month: history starting in
    the first few days of a month counts for that month."""
    return start is not None and start <= month + timedelta(days=3)


def monthly_cash_flow(months=12, today=None):
    """Last `months` months including this one: income, spending, net.
    Months before the history starts are left out, and a month the history
    starts partway through is marked partial."""
    today = today or date.today()
    start = data_start()
    first = add_months(month_start(today), -(months - 1))
    data = {month_key(add_months(first, i)): {'income': 0, 'spending': 0}
            for i in range(months)}
    for d, amount, is_income, _ in _cash_flow_rows(first, month_end(today)):
        bucket = data[month_key(d)]
        if is_income:
            bucket['income'] += amount
        else:
            bucket['spending'] -= amount  # spending as a positive number; refunds lower it
    out = []
    for key, v in data.items():
        y, m = map(int, key.split('-'))
        month = date(y, m, 1)
        if start is None or month_end(month) < start:
            continue  # before any data
        out.append({'month': month, 'income': v['income'], 'spending': v['spending'],
                    'net': v['income'] - v['spending'], 'partial': not month_covered(month, start)})
    return out


def spending_by_group(today=None, history_months=6):
    """This month so far, last full month and the average of the months
    before it, per category group. The average only uses months the history
    fully covers; `avg` is None when there are none yet."""
    today = today or date.today()
    start = data_start()
    this_month = month_start(today)
    last_month = add_months(this_month, -1)
    hist_months = [add_months(last_month, -i) for i in range(1, history_months + 1)]
    covered = [m for m in hist_months if month_covered(m, start)]
    hist_start = min(covered) if covered else last_month
    groups = defaultdict(lambda: {'this': 0, 'last': 0, 'hist': 0})
    for d, amount, is_income, group in _cash_flow_rows(hist_start, month_end(today)):
        if is_income:
            continue
        if d >= this_month:
            groups[group]['this'] -= amount
        elif d >= last_month:
            groups[group]['last'] -= amount
        else:
            groups[group]['hist'] -= amount
    last_ok = month_covered(last_month, start)
    rows = []
    for name, v in groups.items():
        avg = round(v['hist'] / len(covered)) if covered else None
        rows.append({'group': name, 'this': v['this'], 'last': v['last'] if last_ok else None, 'avg': avg,
                     'change': (v['last'] - avg) if (avg is not None and last_ok) else None})
    rows.sort(key=lambda r: -max(r['last'] or 0, r['avg'] or 0, r['this']))
    return rows, len(covered)


def summary(today=None):
    """Headline numbers. Averages use only complete months the history covers;
    `history_months` says how many that is."""
    today = today or date.today()
    flow = monthly_cash_flow(13, today)
    complete = [m for m in flow[:-1] if not m['partial']] if flow and flow[-1]['month'] == month_start(today)         else [m for m in flow if not m['partial']]
    last3 = complete[-3:]
    last6 = complete[-6:]
    income3 = sum(m['income'] for m in last3)
    spend3 = sum(m['spending'] for m in last3)
    avg_spend6 = round(sum(m['spending'] for m in last6) / len(last6)) if last6 else 0
    sheet = balance_sheet()
    cash = sum(a.balance for a in sheet['groups'].get('cash', []))
    this_month = flow[-1] if flow and flow[-1]['month'] == month_start(today) else         {'month': month_start(today), 'income': 0, 'spending': 0, 'net': 0, 'partial': False}
    return {
        'sheet': sheet,
        'this_month': this_month,
        'last_month': complete[-1] if complete else None,
        'savings_rate': (income3 - spend3) / income3 if income3 > 0 else None,
        'savings_months': len(last3),
        'avg_monthly_spending': avg_spend6,
        'history_months': len(complete),
        'data_start': data_start(),
        'cash': cash,
        'emergency_months': cash / avg_spend6 if avg_spend6 > 0 else None,
    }


def net_worth_history(months=24, today=None):
    """Net worth at each month end. Uses saved balance snapshots where they
    exist (they capture market moves) and otherwise the running total of
    transactions, which is all Actual knows about older months."""
    today = today or date.today()
    accounts = [a for a in Account.query.filter_by(removed=False).all() if a.include_in_net_worth]
    ids = [a.id for a in accounts]
    if not ids:
        return []
    first = add_months(month_start(today), -(months - 1))
    ends = [min(month_end(add_months(first, i)), today) for i in range(months)]

    # Running totals: balance before the window, then add each month's change
    before = dict(db.session.query(Transaction.account_id, func.sum(Transaction.amount))
                  .filter(Transaction.account_id.in_(ids), Transaction.is_parent.is_(False),
                          Transaction.date < first)
                  .group_by(Transaction.account_id).all())
    changes = defaultdict(lambda: defaultdict(int))
    for acct, d, amount in (db.session.query(Transaction.account_id, Transaction.date, Transaction.amount)
                            .filter(Transaction.account_id.in_(ids), Transaction.is_parent.is_(False),
                                    Transaction.date >= first, Transaction.date <= today)):
        changes[acct][month_key(d)] += amount

    snaps = defaultdict(dict)  # account -> month -> last snapshot in that month
    for s in (BalanceSnapshot.query.filter(BalanceSnapshot.account_id.in_(ids),
                                           BalanceSnapshot.date >= first)
              .order_by(BalanceSnapshot.date)):
        snaps[s.account_id][month_key(s.date)] = s.balance

    totals = [0] * months
    for a in accounts:
        running = before.get(a.id) or 0
        gap = 0  # last snapshot minus the transaction total (market moves, adjustments)
        for i, end in enumerate(ends):
            key = month_key(end)
            running += changes[a.id].get(key, 0)
            if key in snaps[a.id]:
                gap = snaps[a.id][key] - running
            value = running + gap
            if i == months - 1:
                value = a.balance  # this month: Actual's current balance
            if a.closed and value == 0:
                continue
            totals[i] += value
    # Leave out leading months from before any data existed
    out = [{'month': month_start(end), 'value': v} for end, v in zip(ends, totals)]
    while len(out) > 1 and out[0]['value'] == 0:
        out.pop(0)
    return out


def kind_choices():
    return [(k, v[0]) for k, v in ACCOUNT_KINDS.items()]


# --- drill-down: categories in a group, merchants and items in a category ------

def _spending_rows(start, end):
    """(transaction, category or None) for each purchase in a budget account:
    no transfers, split parents (their parts count instead), starting balances,
    income categories, or uncategorized money coming in."""
    q = (db.session.query(Transaction, Category)
         .join(Account, Account.id == Transaction.account_id)
         .outerjoin(Category, Category.id == Transaction.category_id)
         .filter(budget_account(), Transaction.is_parent.is_(False),
                 Transaction.transfer_id.is_(None), Transaction.starting_balance.is_(False),
                 Transaction.date >= start, Transaction.date <= end))
    for t, c in q:
        if c is not None and c.is_income:
            continue
        if c is None and t.amount > 0:
            continue
        yield t, c


def _breakdown(items, today, history_months=6, trend_months=12):
    """items: (date, key, amount in cents, negative = spent). Per key: this
    month, last month, the average of the covered months before it, the change,
    and a monthly trend (None for months before the history starts)."""
    start = data_start()
    this_month = month_start(today)
    last_month = add_months(this_month, -1)
    hist = [add_months(last_month, -i) for i in range(1, history_months + 1)]
    covered = [m for m in hist if month_covered(m, start)]
    trend = [add_months(this_month, -i) for i in range(trend_months - 1, -1, -1)]
    totals = defaultdict(lambda: defaultdict(int))
    counts = defaultdict(int)
    for d, key, amount in items:
        totals[key][month_key(d)] -= amount
        counts[key] += 1
    last_ok = month_covered(last_month, start)
    rows = []
    for key, by_month in totals.items():
        avg = round(sum(by_month.get(month_key(m), 0) for m in covered) / len(covered)) if covered else None
        last = by_month.get(month_key(last_month), 0) if last_ok else None
        rows.append({'key': key, 'this': by_month.get(month_key(this_month), 0), 'last': last, 'avg': avg,
                     'change': (last - avg) if (avg is not None and last is not None) else None,
                     'year': sum(by_month.get(month_key(m), 0) for m in trend), 'count': counts[key],
                     'trend': [by_month.get(month_key(m), 0) if (m == this_month or month_covered(m, start)) else None
                               for m in trend]})
    rows.sort(key=lambda r: -max(r['last'] or 0, r['avg'] or 0, r['this'], r['year'] / 12))
    return rows, len(covered), trend


def is_up(row):
    """Last month clearly above the usual: more than $25 and 15% over."""
    return row['change'] is not None and row['change'] > 2500 and row['change'] > (row['avg'] or 0) * 0.15


def group_breakdown(group_id, today=None):
    """Spending per category in one category group."""
    today = today or date.today()
    first = add_months(month_start(today), -12)
    names = {c.id: c.name for c in Category.query.filter_by(group_id=group_id)}
    items = ((t.date, c.id, t.amount) for t, c in _spending_rows(first, month_end(today))
             if c is not None and c.group_id == group_id)
    rows, covered, months = _breakdown(items, today)
    for r in rows:
        r['name'] = names.get(r['key'], '?')
        r['up'] = is_up(r)
    return rows, covered, months


def category_detail(category_id, today=None):
    """One category ('none' = uncategorized): monthly totals, the merchants
    behind it, and items from approved store receipts."""
    from .models import ReceiptItem, ReceiptOrder
    today = today or date.today()
    first = add_months(month_start(today), -12)
    want = None if category_id == 'none' else category_id
    txns = [t for t, c in _spending_rows(first, month_end(today)) if (c.id if c else None) == want]
    monthly, covered, months = _breakdown(((t.date, 'all', t.amount) for t in txns), today)
    merchants, _, _ = _breakdown(((t.date, t.payee_name or t.imported_payee or 'Unknown', t.amount)
                                  for t in txns), today)
    for m in merchants:
        m['name'] = m['key']
        m['up'] = is_up(m)
    items = []
    if want:
        by_name = {}
        q = (db.session.query(ReceiptItem, ReceiptOrder).join(ReceiptOrder)
             .filter(ReceiptItem.category_id == want, ReceiptItem.included.is_(True),
                     ReceiptOrder.status == 'applied', ReceiptOrder.order_date >= today - timedelta(days=183)))
        for item, order in q:
            row = by_name.setdefault(item.name.lower(), {'name': item.name, 'store': order.store, 'times': 0,
                                                         'quantity': 0, 'total': 0, 'last': order.order_date})
            row['times'] += 1
            row['quantity'] += item.quantity or 1
            row['total'] += item.price
            row['last'] = max(row['last'], order.order_date)
        items = sorted(by_name.values(), key=lambda r: -r['total'])[:50]
    return {'monthly': monthly[0] if monthly else None, 'covered': covered, 'months': months,
            'merchants': merchants[:40], 'receipt_items': items, 'count': len(txns)}
