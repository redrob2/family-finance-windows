"""Debts (payoff order, mortgage vs. investing) and college savings (529s).

Debt math is in real dollars and months; interest is monthly APR/12.
College projections are in today's dollars, with college costs assumed to
rise faster than general inflation.
"""
import json
from datetime import date

from .crypto import get_setting, set_setting
from .models import Account

DEBT_KINDS = ('credit', 'mortgage', 'loan')
MAX_MONTHS = 600


def _load(key, default):
    try:
        return json.loads(get_setting(key) or '') or default
    except ValueError:
        return default


# --- debts ---------------------------------------------------------------------------

def debt_info():
    return _load('debt_info', {})


def save_debt_info(info):
    set_setting('debt_info', json.dumps(info))


def debts():
    """Debts from Actual (balance as a positive dollar amount) plus the APR,
    payment and "paid in full each month" setting you entered."""
    info = debt_info()
    out = []
    for a in Account.query.filter_by(removed=False, closed=False).order_by(Account.name):
        if a.kind in DEBT_KINDS and a.balance < 0:
            d = info.get(a.id, {})
            out.append({'id': a.id, 'name': a.name, 'kind': a.kind, 'balance': -a.balance / 100,
                        'apr': d.get('apr'), 'min_payment': d.get('min_payment'),
                        'paid_monthly': bool(d.get('paid_monthly')),
                        'escrow': d.get('escrow')})
    return out


def paid_monthly_ids():
    """Accounts you pay off in full every month (no interest expected)."""
    return {k for k, v in debt_info().items() if v.get('paid_monthly')}


def payoff(items, extra=0.0, method='avalanche'):
    """Month-by-month payoff. Minimums go to every debt; `extra` plus the
    minimums of debts already paid off go to the target debt (highest APR
    first for avalanche, smallest balance first for snowball).
    Returns {'months', 'interest', 'order': [(name, month)], 'stuck': bool}."""
    # Balances cleared every month aren't debt being paid down
    ds = [dict(d, bal=float(d['balance'])) for d in items
          if d.get('apr') is not None and d.get('min_payment') and not d.get('paid_monthly')]
    if not ds:
        return None
    month, interest, order = 0, 0.0, []
    while any(d['bal'] > 0.005 for d in ds) and month < MAX_MONTHS:
        month += 1
        for d in ds:
            if d['bal'] > 0:
                i = d['bal'] * d['apr'] / 100 / 12
                d['bal'] += i
                interest += i
        budget = extra + sum(d['min_payment'] for d in ds)
        for d in ds:
            if d['bal'] > 0:
                pay = min(d['min_payment'], d['bal'])
                d['bal'] -= pay
                budget -= pay
        open_ = [d for d in ds if d['bal'] > 0.005]
        key = (lambda d: (-d['apr'], d['bal'])) if method == 'avalanche' else (lambda d: (d['bal'], -d['apr']))
        for d in sorted(open_, key=key):
            if budget <= 0:
                break
            pay = min(budget, d['bal'])
            d['bal'] -= pay
            budget -= pay
        for d in ds:
            if d['bal'] <= 0.005 and d['name'] not in [n for n, _ in order]:
                d['bal'] = 0
                order.append((d['name'], month))
    return {'months': month, 'interest': round(interest), 'order': order,
            'stuck': month >= MAX_MONTHS}


def mortgage_vs_invest(balance, apr, payment, extra, invest_return=7.0):
    """Compare two ways to use `extra` dollars a month, at the date the
    mortgage would be paid off on schedule:
      prepay: pay extra on the mortgage; once it's gone, invest the whole
              payment + extra each month
      invest: pay the normal payment and invest the extra every month
    Returns both investment totals, interest saved and months saved.
    (Nominal dollars; invest_return is a yearly % assumption.)"""
    r_m = apr / 100 / 12
    g_m = invest_return / 100 / 12

    def months_to_payoff(monthly):
        bal, n, interest = balance, 0, 0.0
        while bal > 0.005 and n < MAX_MONTHS:
            i = bal * r_m
            interest += i
            bal = bal + i - monthly
            n += 1
        return n, interest

    n_base, int_base = months_to_payoff(payment)
    n_fast, int_fast = months_to_payoff(payment + extra)
    if n_base >= MAX_MONTHS:
        return None
    prepay = 0.0
    for _ in range(n_base - n_fast):
        prepay = prepay * (1 + g_m) + payment + extra
    invest = 0.0
    for _ in range(n_base):
        invest = invest * (1 + g_m) + extra
    return {'months_saved': n_base - n_fast, 'interest_saved': round(int_base - int_fast),
            'prepay_total': round(prepay), 'invest_total': round(invest),
            'base_months': n_base, 'fast_months': n_fast, 'invest_return': invest_return}


# --- college ---------------------------------------------------------------------------

COLLEGE_COST_GROWTH = 1.5   # % a year above inflation
DEFAULT_COST = 30000        # today's $ per year (cost of attendance; varies a lot)


def college_goals():
    return _load('college_goals', [])


def save_college_goals(goals):
    set_setting('college_goals', json.dumps(goals))


def _real_return(years_left):
    """Age-based 529 style: ~5% real far from college, easing to ~1% at the start."""
    if years_left >= 10:
        return 0.05
    return 0.01 + 0.04 * max(years_left, 0) / 10


def project_college(goal, balance, today=None):
    today = today or date.today()
    start_year = int(goal['birth_year']) + int(goal.get('start_age', 18))
    years_until = max(start_year - today.year, 0)
    per_year = float(goal.get('cost_per_year') or DEFAULT_COST)
    share = float(goal.get('share', 100)) / 100
    years = int(goal.get('years', 4))
    growth = 1 + COLLEGE_COST_GROWTH / 100
    need = sum(per_year * share * growth ** (years_until + k) for k in range(years))

    def grow(start, monthly):
        bal = start
        for m in range(years_until * 12):
            r = _real_return(years_until - m / 12) / 12
            bal = bal * (1 + r) + monthly
        return bal

    monthly = float(goal.get('monthly') or 0)
    projected = grow(balance, monthly)
    lo, hi = 0.0, max(need, 1.0)
    for _ in range(40):
        mid = (lo + hi) / 2
        if grow(balance, mid) >= need:
            hi = mid
        else:
            lo = mid
    needed_monthly = hi if years_until > 0 else None
    return {'years_until': years_until, 'start_year': start_year, 'need': round(need),
            'projected': round(projected), 'covered': projected / need if need else None,
            'needed_monthly': round(needed_monthly) if needed_monthly is not None else None,
            'monthly': monthly}
