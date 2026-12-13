"""Retirement planning: will the money last?

Everything is in today's dollars (returns are "real", after inflation), so a
$60,000 spending goal means $60,000 of today's buying power every year.

Each simulated year:
  working:  balances grow by that year's return, plus contributions and match
  retired:  spending is covered first by Social Security and pensions, then
            from taxable savings, then pre-tax accounts (grossed up for income
            tax), then Roth/HSA last
A plan "succeeds" when the money lasts to the end of the plan. The share of
successful runs is the headline number.

These are planning estimates under stated assumptions, not predictions.
"""
import json
import math
import random
from dataclasses import dataclass, field
from datetime import date

from . import presets
from . import tax
from .crypto import get_setting, set_setting

# Real (after-inflation) yearly returns: average and volatility. Long-run
# figures in the range commonly used for planning; editable on the profile.
DEFAULT_ASSUMPTIONS = {
    'stock_return': 6.0,   # arithmetic mean, % real
    'stock_vol': 17.0,
    'bond_return': 2.0,
    'bond_vol': 6.0,
    'cash_return': 0.3,
    'tax_rate': 12.0,      # effective income tax on pre-tax withdrawals, %
    'stocks_at_retirement': 50.0,  # % stocks once retired (glide over 10 years)
    'work_tax_rate': 25.0,  # only used when taxes are switched off
    'inflation': 2.5,       # turns fixed payments (mortgage, most pensions) into today's dollars
    'gain_share': 40.0,     # % of a taxable-account sale that is gain (taxed)
    'survivor_spending': 75.0,  # % of household spending after one spouse dies
    'flex_cut': 0.0,        # % less retirement spending in a year after the markets fall (0 = never)
}

FULL_RETIREMENT_AGE = 67

# 2026 limits; the IRS raises these most years (irs.gov "retirement topics").
DEFAULT_LIMITS = {
    'k401': 24500, 'k401_catchup50': 8000, 'k401_catchup60_63': 11250,
    'ira': 7500, 'ira_catchup50': 1100,
    'hsa_self': 4400, 'hsa_family': 8750, 'hsa_catchup55': 1000,
    'total_415c': 72000,   # your + employer contributions to one 401(k), excluding catch-up
    'year': 2026,
}

PERSON_DEFAULTS = {
    'name': '', 'birth_year': None, 'retire_age': 65, 'salary': 0,
    'k401_pct': 0.0,       # your own 401(k) contribution, % of pay
    'roth_share': 0.0,     # % of your own 401(k) contribution that goes to Roth 401(k)
    'match_pct': 0.0, 'match_up_to': 0.0,   # employer adds match_pct% of yours, on up to match_up_to% of pay
    # Employer contribution you get automatically (no contribution needed), as
    # % of pay; can step up with age: [[from_age, pct], ...]
    'base_tiers': [],
    'employer_plan': '',   # a known employer formula (presets.EMPLOYER_PLANS) instead of the fields above
    'ira': 0, 'ss_monthly': 0, 'ss_claim_age': 67, 'pension_monthly': 0,
    # Part-time before retiring: from this age, work this many days of a 5-day week
    'pt_age': None, 'pt_days': 5, 'pt_extra_cost': 0,   # extra $/yr while part-time (e.g. health insurance)
    'pre65_health': 0,     # $/yr health insurance if retired before Medicare at 65
    'ira_roth': True,      # IRA contributions go to a Roth IRA
    'pension_cola': False,  # pension rises with inflation (most private pensions don't)
    'live_to': None,       # plan this person's lifetime to this age (blank: household plan-to age)
    'birth_month': None,   # 1-12; makes ages (and so retirement dates) right to the month's year
}

def with_employer_plan(person):
    """The person with their employer formula applied, if they have one."""
    plan = presets.EMPLOYER_PLANS.get(person.get('employer_plan') or '')
    if not plan:
        return person
    return dict(person, base_tiers=plan['base_tiers'], match_pct=plan['match_pct'],
                match_up_to=plan['match_up_to'])


HOUSEHOLD_DEFAULTS = {
    'plan_to_age': 95, 'spending': None, 'taxable_savings': 0, 'hsa': 0,
    'hsa_family': True,
    'pets_in_retirement': 0,   # yearly pet budget added to retirement spending
    'tax_state': presets.TAX_STATE,         # NY or SC (federal + that state), other (federal + flat state %), none
    'state_tax_rate': 0.0,     # flat state rate when tax_state is "other"
    # Big occasional costs, today's dollars
    'cars': 2, 'car_price': 35000, 'car_every': 10, 'car_next': 4, 'car_stop_age': 85,
    'home_repairs': 4000,      # per year beyond what's already in normal spending
    'travel': 10000, 'travel_years': 10,       # extra per year in the first years of retirement
    'late_care': 50000, 'late_care_years': 2,  # extra per year in the last years of the plan
    'medicare': True,          # add Medicare Part B + D premiums (and income surcharges) from 65
    'medicare_extra': 2400,    # per person per year on top: a supplement plan and out-of-pocket costs
    'aca': False,              # before 65: marketplace premium credit by income (pre65_health = the premium)
    'events': [],              # one-time money in/out: {label, year, amount} in today's dollars
    'members': [],             # pets: {name, kind, birth_year, weight_lb, annual_cost, notes}
    'critical': {},            # critical-documents checklist
}


def load_profile():
    try:
        raw = json.loads(get_setting('plan_profile') or '{}')
    except ValueError:
        raw = {}
    people = raw.get('people') or [{}, {}]
    people = [dict(PERSON_DEFAULTS, **p) for p in people[:2]]
    while len(people) < 2:
        people.append(dict(PERSON_DEFAULTS))
    return {
        'people': people,
        'household': dict(HOUSEHOLD_DEFAULTS, **(raw.get('household') or {})),
        'assumptions': dict(DEFAULT_ASSUMPTIONS, **(raw.get('assumptions') or {})),
        'limits': dict(DEFAULT_LIMITS, **(raw.get('limits') or {})),
    }


def save_profile(profile):
    set_setting('plan_profile', json.dumps(profile))


def age_of(person, today=None):
    """Age now. With a birth month, the age actually reached (the birthday
    counts from the start of its month); without one, the age reached this year."""
    today = today or date.today()
    age = today.year - int(person['birth_year'])
    month = person.get('birth_month')
    if month and today.month < int(month):
        age -= 1
    return age


def active_people(profile, today=None):
    out = []
    for p in profile['people']:
        if p.get('birth_year'):
            p = dict(with_employer_plan(p), age=age_of(p, today))
            out.append(p)
    return out


def is_ready(profile):
    people = active_people(profile)
    return bool(people) and profile['household'].get('spending')


# --- Social Security -----------------------------------------------------------

def ss_factor(claim_age, fra=FULL_RETIREMENT_AGE):
    """Share of the full-retirement-age benefit when claiming at claim_age:
    5/9% less a month for the first 36 months early, 5/12% beyond that; 8% more
    a year for waiting past full retirement age, up to 70."""
    months = round((claim_age - fra) * 12)
    if months >= 0:
        return 1 + min(months, (70 - fra) * 12) * (0.08 / 12)
    early = -months
    return 1 - min(early, 36) * (5 / 900) - max(early - 36, 0) * (5 / 1200)


# --- contributions ---------------------------------------------------------------

def employer_match(person):
    """Yearly match dollars: match_pct% of what you put in, on up to match_up_to% of pay."""
    salary = float(person.get('salary') or 0)
    matched = min(float(person.get('k401_pct') or 0), float(person.get('match_up_to') or 0))
    return salary * matched / 100 * float(person.get('match_pct') or 0) / 100


def base_pct(person, age):
    """The automatic employer contribution (% of pay) at a given age."""
    pct = 0.0
    for from_age, tier_pct in sorted((float(a), float(p)) for a, p in (person.get('base_tiers') or [])):
        if age >= from_age:
            pct = tier_pct
    return pct


def employer_total(person, age):
    """Everything the employer puts in a year at this age: automatic + match."""
    return float(person.get('salary') or 0) * base_pct(person, age) / 100 + employer_match(person)


def own_401k(person):
    """Your own 401(k) dollars a year, split (traditional, Roth)."""
    total = float(person.get('salary') or 0) * float(person.get('k401_pct') or 0) / 100
    roth = total * min(max(float(person.get('roth_share') or 0), 0), 100) / 100
    return total - roth, roth


def missed_match(person):
    """Yearly match left unclaimed by contributing less than the match limit."""
    salary = float(person.get('salary') or 0)
    gap = max(0.0, float(person.get('match_up_to') or 0) - float(person.get('k401_pct') or 0))
    return salary * gap / 100 * float(person.get('match_pct') or 0) / 100


def k401_limit(age, limits):
    base = limits['k401']
    if 60 <= age <= 63:
        return base + limits['k401_catchup60_63']
    if age >= 50:
        return base + limits['k401_catchup50']
    return base


def limit_usage(profile, today=None):
    """Planned contributions vs. this year's IRS limits, per person."""
    limits = profile['limits']
    hh = profile['household']
    rows = []
    for p in active_people(profile, today):
        k401 = sum(own_401k(p))  # traditional and Roth 401(k) share one limit
        rows.append({'who': p['name'] or 'Person', 'kind': '401(k)/403(b) (incl. Roth 401k)', 'planned': k401,
                     'limit': k401_limit(p['age'], limits)})
        ira_limit = limits['ira'] + (limits['ira_catchup50'] if p['age'] >= 50 else 0)
        rows.append({'who': p['name'] or 'Person', 'kind': 'IRA / Roth IRA', 'planned': float(p['ira'] or 0),
                     'limit': ira_limit})
    if hh.get('hsa') is not None:
        oldest = max((p['age'] for p in active_people(profile, today)), default=0)
        hsa_limit = (limits['hsa_family'] if hh.get('hsa_family') else limits['hsa_self']) + (
            limits['hsa_catchup55'] if oldest >= 55 else 0)
        rows.append({'who': 'Household', 'kind': 'HSA', 'planned': float(hh['hsa'] or 0), 'limit': hsa_limit})
    return rows


# --- starting balances ---------------------------------------------------------------

def starting_balances():
    """Pre-tax, Roth/HSA and taxable totals (dollars) from Actual's balances."""
    from .models import Account
    buckets = {'pretax': 0.0, 'roth': 0.0, 'taxable': 0.0}
    kinds = {'401k': 'pretax', 'ira': 'pretax', 'roth': 'roth', 'hsa': 'roth', 'brokerage': 'taxable'}
    for a in Account.query.filter_by(removed=False, closed=False):
        bucket = kinds.get(a.kind)
        if bucket and a.include_in_net_worth and a.balance > 0:
            buckets[bucket] += a.balance / 100
    return buckets


RETIREMENT_KINDS = ('401k', 'ira', 'roth', 'hsa', 'brokerage')


def current_mix():
    """(stock share, cash share) of retirement and taxable investments, from
    known holdings; 529 college money is left out. Falls back to 80/0."""
    from . import investments
    pf = investments.build()
    totals = {}
    for p in pf.positions:
        if p.account.kind not in RETIREMENT_KINDS:
            continue
        for cls, pct in p.mix.items():
            totals[cls] = totals.get(cls, 0) + p.value * pct / 100
    whole = sum(totals.values())
    if not whole:
        return 0.8, 0.0
    stocks = sum(totals.get(k, 0) for k in ('us', 'intl', 'real_estate', 'other'))
    return stocks / whole, totals.get('cash', 0) / whole


def current_stock_share():
    return current_mix()[0]


def current_fee():
    """Average yearly fund fee on invested (non-cash) money, as a fraction.
    Money-market yields are already net of their fee."""
    from . import investments
    pf = investments.build()
    value = fee = 0.0
    for p in pf.positions:
        if p.account.kind not in RETIREMENT_KINDS or p.er is None:
            continue
        invested = p.value * (1 - p.mix.get('cash', 0) / 100)
        value += p.value
        fee += invested * p.er / 100
    return fee / value if value else 0.0


# --- the simulation ---------------------------------------------------------------

# IRS Uniform Lifetime Table (required minimum distributions), by age
RMD_DIVISOR = {73: 26.5, 74: 25.5, 75: 24.6, 76: 23.7, 77: 22.9, 78: 22.0, 79: 21.1, 80: 20.2,
               81: 19.4, 82: 18.5, 83: 17.7, 84: 16.8, 85: 16.0, 86: 15.2, 87: 14.4, 88: 13.7,
               89: 12.9, 90: 12.2, 91: 11.5, 92: 10.8, 93: 10.1, 94: 9.5, 95: 8.9, 96: 8.4,
               97: 7.8, 98: 7.3, 99: 6.8, 100: 6.4}


def rmd_start_age(birth_year):
    return 75 if birth_year >= 1960 else 73


def spousal_factor(claim_age, fra=FULL_RETIREMENT_AGE):
    """Share of the 50% spousal benefit when claimed early (no credit for waiting)."""
    early = max(0, round((fra - claim_age) * 12))
    return 1 - min(early, 36) * (25 / 3600) - max(early - 36, 0) * (5 / 1200)


@dataclass
class Inputs:
    """Everything one simulation needs. Money in today's dollars per year."""
    people: list               # person dicts (with 'age'), employer formulas applied
    ages: list
    retire_ages: list
    spending: float            # yearly retirement spending, not counting debt payments
    balances: dict             # pretax / roth / taxable
    plan_years: int
    stock_now: float
    stock_retired: float
    fee: float
    a: dict
    hh: dict
    limits: dict
    start_year: int
    debt_by_year: list = field(default_factory=list)  # nominal debt payments (P&I) per plan year
    cash_share: float = 0.0
    extra_savings: float = 0.0
    ss_claim_override: int = None     # one claim age for everyone...
    ss_claims: list = None            # ...or one per person
    convert: float = 0.0              # Roth conversion per year, between retirement and required withdrawals
    flex_cut: float = None            # overrides the assumption (share, 0-1)

    @property
    def first_retire_year(self):
        return min(r - age for r, age in zip(self.retire_ages, self.ages)) if self.ages else 0


def inputs_from(profile, today=None, overrides=None):
    o = overrides or {}
    today = today or date.today()
    people = active_people(profile, today)
    hh, a = profile['household'], profile['assumptions']
    ages = [p['age'] for p in people]
    retire = [int(o.get('retire_shift', 0)) + int(p['retire_age']) for p in people]
    # The plan runs until the last person reaches their "live to" age
    plan_years = max([max(1, int(p.get('live_to') or hh['plan_to_age']) - p['age'] + 1) for p in people] or [1])
    spending = (float(hh['spending'] or 0) + float(hh.get('pets_in_retirement') or 0)) * float(o.get('spend_factor', 1.0))
    if 'stock_now' in o:
        stock_now, cash_share = o['stock_now'], o.get('cash_share', 0.0)
    else:
        stock_now, cash_share = current_mix()
    return Inputs(
        people=people, ages=ages, retire_ages=retire, spending=spending,
        balances=o.get('balances') or starting_balances(), plan_years=plan_years,
        stock_now=stock_now, stock_retired=float(a['stocks_at_retirement']) / 100,
        fee=o['fee'] if 'fee' in o else current_fee(), a=a, hh=hh, limits=profile['limits'],
        start_year=today.year,
        debt_by_year=o['debt_by_year'] if 'debt_by_year' in o else debt_payments_by_year(plan_years),
        cash_share=cash_share, extra_savings=float(o.get('extra_savings', 0)),
        ss_claim_override=o.get('ss_claim_age'), ss_claims=o.get('ss_claims'),
        convert=float(o.get('convert', 0)), flex_cut=o.get('flex_cut'))


def debt_schedule():
    """Debts with a payment entered (Plan → Debts), each with how many months
    of payments are left. Only principal + interest counts: escrow (property
    tax, insurance) continues after payoff and belongs in spending.
    Paid-in-full-monthly balances aren't included."""
    from . import goals
    out = []
    for d in goals.debts():
        if d['paid_monthly'] or d['kind'] == 'credit':
            continue
        pi = (float(d['min_payment']) - float(d.get('escrow') or 0)) if d.get('min_payment') else None
        if not pi or pi <= 0 or d.get('apr') is None:
            out.append(dict(d, months=None, pi=pi))
            continue
        plan = goals.payoff([dict(d, min_payment=pi)], 0)
        out.append(dict(d, months=None if plan is None or plan['stuck'] else plan['months'], pi=pi))
    return out


def debt_payments_by_year(plan_years, schedule=None):
    """Principal + interest still owed in each plan year (year 0 = the next 12
    months), in the dollars of the day they're paid (a fixed payment)."""
    schedule = debt_schedule() if schedule is None else schedule
    years = [0.0] * plan_years
    for d in schedule:
        if not d.get('months'):
            continue
        payment = float(d.get('pi') or d['min_payment'])
        for y in range(plan_years):
            months = max(0, min(12, d['months'] - 12 * y))
            if not months:
                break
            years[y] += payment * months
    return years


def big_costs_by_year(inp):
    """Occasional costs per plan year, today's dollars: (any time, retirement only)."""
    hh = inp.hh
    years = inp.plan_years
    anytime = [0.0] * years
    retired_only = [0.0] * years
    oldest = max(inp.ages) if inp.ages else 0
    cars, price = int(hh.get('cars') or 0), float(hh.get('car_price') or 0)
    every, first = max(1, int(hh.get('car_every') or 10)), int(hh.get('car_next') or 0)
    stop_age = int(hh.get('car_stop_age') or 85)
    for c in range(cars):
        y = first + round(c * every / max(cars, 1))
        while y < years and oldest + y < stop_age:
            anytime[y] += price
            y += every
    repairs = float(hh.get('home_repairs') or 0)
    for y in range(years):
        anytime[y] += repairs
    last_retire = max(r - a for r, a in zip(inp.retire_ages, inp.ages)) if inp.ages else 0
    travel, travel_years = float(hh.get('travel') or 0), int(hh.get('travel_years') or 0)
    for y in range(max(last_retire, 0), min(years, max(last_retire, 0) + travel_years)):
        retired_only[y] += travel
    care, care_years = float(hh.get('late_care') or 0), int(hh.get('late_care_years') or 0)
    for y in range(max(0, years - care_years), years):
        retired_only[y] += care
    return anytime, retired_only


def _stock_share(inp, year):
    """Glide from today's mix to the retirement mix over the 10 years before
    the first retirement. Never moves toward more stocks than you hold now."""
    goal = min(inp.stock_now, inp.stock_retired)
    first_retire = inp.first_retire_year
    start = first_retire - 10
    if year <= start:
        return inp.stock_now
    if year >= first_retire:
        return goal
    return inp.stock_now + (goal - inp.stock_now) * (year - start) / 10


def _tax_settings(inp):
    mode = inp.hh.get('tax_state') or presets.TAX_STATE
    if mode == 'none':
        return None
    return {'state': mode if mode in tax.STATE_MARGINAL else 'other',
            'flat_state_rate': float(inp.hh.get('state_tax_rate') or 0) / 100}


def yearly_flows(inp):
    """Everything that doesn't depend on the markets, per plan year:
       pre_add, roth_add  contributions to the pre-tax and tax-free buckets
       cash               money left over (saved to taxable, > 0) or short (< 0)
       retired            True once nobody works (withdrawals are taxed via `table`)
       table              WithdrawalTable for retired years (tax on 401k/IRA money)
       gains_rate         tax on each dollar sold from the taxable account
       rmd                share of the pre-tax balance that must come out
       work_rate          marginal tax on pre-tax withdrawals while someone still works"""
    a, lim = inp.a, inp.limits
    infl = float(a.get('inflation', 2.5)) / 100
    work_tax_flat = float(a.get('work_tax_rate', 25.0)) / 100
    gain_share = float(a.get('gain_share', 40.0)) / 100
    survivor_share = float(a.get('survivor_spending', 75.0)) / 100
    taxes = _tax_settings(inp)
    n = len(inp.people)
    anytime, retired_only = big_costs_by_year(inp)
    live_to = [int(p.get('live_to') or inp.hh['plan_to_age']) for p in inp.people]
    claims = [int((inp.ss_claims[i] if inp.ss_claims else None) or inp.ss_claim_override
                  or p['ss_claim_age'] or FULL_RETIREMENT_AGE) for i, p in enumerate(inp.people)]
    pia = [float(p['ss_monthly'] or 0) * 12 for p in inp.people]   # benefit at full retirement age
    own_ss = [pia[i] * ss_factor(claims[i]) for i in range(n)]
    hsa_household = float(inp.hh.get('hsa') or 0)
    taxable_saving = float(inp.hh.get('taxable_savings') or 0)

    def tax_for(ordinary, ss, ages, retirement_income, status, y, gains=0.0):
        if taxes is None:
            return 0.0
        return tax.income_tax(ordinary, ss=ss, gains=gains, ages=ages, retirement_income=retirement_income,
                              status=status, state=taxes['state'], year=inp.start_year + y,
                              deflator=(1 + infl) ** y, flat_state_rate=taxes['flat_state_rate'])

    medicare_on = bool(inp.hh.get('medicare', True))
    medicare_each = (tax.MEDICARE_PART_B + tax.MEDICARE_PART_D + float(inp.hh.get('medicare_extra') or 0)
                     if medicare_on else 0.0)
    aca_on = bool(inp.hh.get('aca'))
    events = [0.0] * inp.plan_years
    for e in inp.hh.get('events') or []:
        try:
            y_e = int(e.get('year')) - inp.start_year
            if 0 <= y_e < inp.plan_years:
                events[y_e] += float(e.get('amount') or 0)
        except (TypeError, ValueError):
            continue

    def income_costs(income, status, on_medicare, aca_premium, household):
        """Health costs that rise with income: Medicare surcharges, and the
        marketplace premium after its credit (the full premium when off)."""
        cost = tax.irmaa(income, status, on_medicare) if medicare_on else 0.0
        if aca_premium:
            cost += tax.aca_premium(aca_premium, income, household) if aca_on else aca_premium
        return cost

    flows = []
    baseline_spend = None      # what pay covers today: spending + taxable saving
    debt0 = inp.debt_by_year[0] if inp.debt_by_year else 0.0
    last_ss = [0.0] * n
    for y in range(inp.plan_years):
        deflator = (1 + infl) ** y
        ages = [inp.ages[i] + y for i in range(n)]
        alive = [ages[i] <= live_to[i] for i in range(n)]
        alive_ages = [ages[i] for i in range(n) if alive[i]]
        status = 'joint' if sum(alive) == 2 else 'single'
        working = [alive[i] and ages[i] < inp.retire_ages[i] for i in range(n)]

        wages = pre_add = roth_add = trad_payroll = own_out = fica = pt_extra = health = pension = 0.0
        on_medicare, pre65_premium = 0, 0.0
        for i, p in enumerate(inp.people):
            if not working[i]:
                if alive[i]:
                    retired_years = y - (inp.retire_ages[i] - inp.ages[i])
                    p_real = float(p['pension_monthly'] or 0) * 12
                    if not p.get('pension_cola'):
                        p_real /= (1 + infl) ** max(retired_years, 0)  # a fixed pension shrinks with inflation
                    pension += p_real
                    if ages[i] < 65:
                        pre65_premium += float(p.get('pre65_health') or 0)   # counted in income_costs
                    elif medicare_on:
                        on_medicare += 1
                        health += medicare_each
                continue
            part_time = p.get('pt_age') and int(p.get('pt_days') or 5) < 5 and ages[i] >= int(p['pt_age'])
            frac = min(max(float(p.get('pt_days') or 5), 0), 5) / 5 if part_time else 1.0
            pay = float(p['salary'] or 0) * frac
            wages += pay
            fica += tax.payroll_tax(pay) if taxes is not None else 0.0
            trad, roth = own_401k(p)
            own = (trad + roth) * frac
            cap = k401_limit(ages[i], lim)
            scale = min(1.0, cap / own) if own else 0.0          # IRS limit on your own deferrals
            trad, roth = trad * frac * scale, roth * frac * scale
            employer = pay * base_pct(p, ages[i]) / 100 + employer_match(p) * frac
            employer = max(0.0, min(employer, float(lim.get('total_415c', 72000)) - trad - roth))
            ira_cap = lim['ira'] + (lim['ira_catchup50'] if ages[i] >= 50 else 0)
            ira = min(float(p['ira'] or 0), ira_cap)
            pre_add += trad + employer + (0 if p.get('ira_roth', True) else ira)
            roth_add += roth + (ira if p.get('ira_roth', True) else 0)
            trad_payroll += trad
            own_out += trad + roth + ira
            if part_time:
                pt_extra += float(p.get('pt_extra_cost') or 0)
        # HSA: only while someone works and is under 65 (Medicare ends eligibility)
        hsa = 0.0
        hsa_people = [i for i in range(n) if working[i] and ages[i] < 65]
        if hsa_people and hsa_household:
            hsa_cap = (lim['hsa_family'] if inp.hh.get('hsa_family') else lim['hsa_self']) + \
                lim['hsa_catchup55'] * sum(1 for i in hsa_people if ages[i] >= 55)
            hsa = min(hsa_household, hsa_cap)
        roth_add += hsa                                          # HSA money is tax-free for health costs

        # Social Security: own benefit, spousal top-up, survivor benefit
        ss = 0.0
        for i in range(n):
            if not alive[i] or ages[i] < claims[i]:
                continue
            benefit = own_ss[i]
            j = 1 - i if n == 2 else None
            if j is not None and alive[j] and ages[j] >= claims[j]:
                benefit = max(benefit, 0.5 * pia[j] * spousal_factor(claims[i]))
            if j is not None and not alive[j]:
                benefit = max(benefit, last_ss[j])             # survivor keeps the larger check
            last_ss[i] = benefit
            ss += benefit

        debt = (inp.debt_by_year[y] if y < len(inp.debt_by_year) else 0.0) / deflator
        any_working = any(working)
        rmd_ages = [ages[i] for i in range(n) if alive[i]
                    and ages[i] >= rmd_start_age(int(inp.people[i].get('birth_year') or inp.start_year - inp.ages[i]))]
        rmd = 1 / RMD_DIVISOR.get(min(max(rmd_ages), 100), 6.4) if rmd_ages else 0.0

        if any_working:
            ordinary = wages - trad_payroll - hsa + pension
            if taxes is None:   # taxes switched off: a flat share of pay, as before
                income_tax_y = max(0.0, wages - trad_payroll - hsa) * work_tax_flat
            else:
                income_tax_y = tax_for(ordinary, ss, alive_ages, pension, status, y)
            takehome = wages + pension + ss - own_out - hsa - fica - income_tax_y
            if baseline_spend is None:
                baseline_spend = takehome - taxable_saving
            health += income_costs(ordinary + ss, status, on_medicare, pre65_premium, sum(alive))
            cash = (takehome - baseline_spend + (debt0 - debt) - anytime[y] - pt_extra - health
                    + inp.extra_savings + events[y])
            # Marginal tax if pre-tax money has to be pulled while someone still works
            work_rate = 0.0 if taxes is None else min(
                0.6, tax.marginal_rate(max(0.0, ordinary), tax.FED[status]['brackets']) +
                tax.STATE_MARGINAL.get(taxes['state'], (taxes['flat_state_rate'],))[0])
            flows.append({'pre_add': pre_add, 'roth_add': roth_add, 'cash': cash, 'retired': False,
                          'table': None, 'gains_rate': gain_share * work_rate, 'rmd': rmd, 'work_rate': work_rate,
                          'spend_weight': 0.0, 'spend': 0.0, 'convert': 0.0})
            continue

        if baseline_spend is None:
            baseline_spend = 0.0
        spend = inp.spending * (survivor_share if status == 'single' and n == 2 else 1.0)
        need = spend + debt + anytime[y] + retired_only[y] + health
        # Tax and income-based health costs for a pre-tax withdrawal of w
        table = tax.WithdrawalTable(step=2000.0, tax_fn=
            lambda w, _p=pension, _ss=ss, _ages=alive_ages, _st=status, _y=y, _m=on_medicare,
            _a=pre65_premium, _h=sum(alive):
            tax_for(_p + w, _ss, _ages, _p + w, _st, _y) + income_costs(_p + w + _ss, _st, _m, _a, _h))
        cash = ss + pension - table.base - need + events[y]
        if taxes is None:
            gains_rate = 0.0
        else:
            base_taxable = max(0.0, pension + tax.taxable_social_security(ss, pension, status, deflator)
                               - tax.FED[status]['standard'])
            fed_cg = 0.0 if base_taxable + 20000 < tax.FED[status]['ltcg_zero_up_to'] else tax.LTCG_RATE
            state_rate = tax.STATE_MARGINAL.get(taxes['state'], (0, taxes['flat_state_rate']))[1]
            gains_rate = gain_share * (fed_cg + state_rate)
        flows.append({'pre_add': 0.0, 'roth_add': 0.0, 'cash': cash, 'retired': True, 'table': table,
                      'gains_rate': gains_rate, 'rmd': rmd, 'work_rate': 0.0,
                      'spend_weight': spend / inp.spending if inp.spending else 1.0, 'spend': spend,
                      # Roth conversions: after everyone retires, until withdrawals are required
                      'convert': inp.convert if rmd == 0.0 else 0.0,
                      # income tax alone (the table also carries income-based health costs)
                      'tax0': tax_for(pension, ss, alive_ages, pension, status, y),
                      'tax50': tax_for(pension + 50000, ss, alive_ages, pension + 50000, status, y)})
    return flows


def with_spending(flows, base, new):
    """The same yearly flows with retirement spending changed from base to new."""
    return [dict(f, cash=f['cash'] - (new - base) * f['spend_weight'], spend=f['spend_weight'] * new)
            for f in flows]


def simulate(inp, runs=2000, seed=7, flows=None, detail=None):
    """Returns per-run yearly total balances and whether each run lasted. With
    a `detail` dict, also fills in per-run lists: 'tax' (income tax and
    income-based health costs paid in retirement), 'end_pre', 'end_roth',
    'end_taxable'."""
    rng = random.Random(seed)
    a = inp.a
    sm, sv = a['stock_return'] / 100, a['stock_vol'] / 100
    bm, bv = a['bond_return'] / 100, a['bond_vol'] / 100
    cm = float(a.get('cash_return', 0.3)) / 100
    shares = [_stock_share(inp, y) for y in range(inp.plan_years)]
    flows = flows if flows is not None else yearly_flows(inp)
    cash_share = min(max(inp.cash_share, 0.0), 1.0)
    flex = inp.flex_cut if inp.flex_cut is not None else float(a.get('flex_cut', 0.0)) / 100
    track = detail is not None
    if track:
        detail.update(tax=[], end_pre=[], end_roth=[], end_taxable=[])

    paths, successes = [], 0
    for _ in range(runs):
        pre, roth, tx = inp.balances['pretax'], inp.balances['roth'], inp.balances['taxable']
        path, ok = [], True
        paid, last_r = 0.0, 0.0
        for y in range(inp.plan_years):
            f = flows[y]
            z1, z2 = rng.gauss(0, 1), rng.gauss(0, 1)
            stock_r = sm + sv * z1
            bond_r = bm + bv * (0.1 * z1 + 0.995 * z2)
            s = min(shares[y], 1.0 - cash_share)
            r = s * stock_r + cash_share * cm + (1 - s - cash_share) * bond_r - inp.fee
            pre = pre * (1 + r) + f['pre_add']
            roth = roth * (1 + r) + f['roth_add']
            tx = tx * (1 + r)
            need = -f['cash']
            if flex and last_r < 0 and f['spend']:
                need -= flex * f['spend']        # belt-tightening the year after a market drop
            last_r = r
            if need < 0:
                tx += -need
                need = 0.0
            rmd_w = pre * f['rmd'] if pre > 0 else 0.0
            # 1. taxable account (only the gains part is taxed)
            if need > 0 and tx > 0:
                take = min(tx, need / (1 - f['gains_rate']))
                tx -= take
                need -= take * (1 - f['gains_rate'])
                paid += take * f['gains_rate']
            # 2. pre-tax 401(k)/IRA, at least the required minimum distribution
            if f['retired']:
                w = f['table'].gross_for(need) if need > 0 else 0.0
                w = min(max(w, rmd_w), max(pre, 0.0))
                net = f['table'].net_of(w) if w > 0 else 0.0
            else:
                w = min(max(need / (1 - f['work_rate']), rmd_w) if need > 0 else rmd_w, max(pre, 0.0))
                net = w * (1 - f['work_rate'])
            pre -= w
            need -= net
            paid += w - net
            if f['retired']:
                paid += f['table'].base
            if need < 0:            # an RMD larger than needed: the rest is reinvested
                tx += -need
                need = 0.0
            # Roth conversion on top: its tax comes from the taxable account when
            # there is one, otherwise out of the converted money
            if f['convert'] and pre > 0 and need <= 0:
                c = min(f['convert'], pre)
                cost = (w + c - f['table'].net_of(w + c)) - (w - net)
                pre -= c
                from_tx = min(max(tx, 0.0), cost)
                tx -= from_tx
                roth += c - (cost - from_tx)
                paid += cost
            # 3. Roth / HSA last
            if need > 0:
                take = min(roth, need)
                roth -= take
                need -= take
            if need > 1:
                ok = False
            path.append(max(pre, 0) + max(roth, 0) + max(tx, 0))
            if not ok:
                path.extend([0.0] * (inp.plan_years - y - 1))
                break
        successes += ok
        paths.append(path)
        if track:
            detail['tax'].append(paid)
            detail['end_pre'].append(max(pre, 0.0) if ok else 0.0)
            detail['end_roth'].append(max(roth, 0.0) if ok else 0.0)
            detail['end_taxable'].append(max(tx, 0.0) if ok else 0.0)
    return paths, successes / runs


def percentile(values, q):
    values = sorted(values)
    if not values:
        return 0.0
    k = (len(values) - 1) * q
    lo, hi = math.floor(k), math.ceil(k)
    return values[lo] + (values[hi] - values[lo]) * (k - lo)


def summarize(inp, paths, rate):
    years = inp.plan_years
    bands = []
    for y in range(years):
        col = [p[y] for p in paths]
        bands.append({'age': inp.ages[0] + y if inp.ages else y, 'p10': percentile(col, 0.10),
                      'p50': percentile(col, 0.50), 'p90': percentile(col, 0.90)})
    first_retire = inp.first_retire_year
    # Balances are year-end, so "at retirement" is the end of the last working year
    at_ret = bands[min(max(first_retire - 1, 0), years - 1)]
    return {'success': rate, 'bands': bands, 'at_retirement': at_ret, 'end': bands[-1],
            'first_retire_year': first_retire}


def first_retirement_taxes(inp):
    """Estimated tax in the first fully retired year, for the explanation."""
    flows = yearly_flows(inp)
    for y, f in enumerate(flows):
        if f['retired']:
            return {'year': inp.start_year + y, 'base_tax': f['tax0'], 'tax_on_50k': f['tax50'] - f['tax0']}
    return None


def run(profile, today=None, overrides=None, runs=2000):
    inp = inputs_from(profile, today, overrides)
    paths, rate = simulate(inp, runs)
    return inp, summarize(inp, paths, rate)


def sustainable_spending(profile, target=0.90, today=None, runs=800):
    """Highest yearly retirement spending (today's $, not counting debt
    payments) that still succeeds `target` of the time."""
    inp = inputs_from(profile, today)
    base = inp.spending
    flows = yearly_flows(inp)
    lo, hi = 0.0, max(base, 50000) * 3
    for _ in range(14):
        mid = (lo + hi) / 2
        _, rate = simulate(inp, runs, seed=11, flows=with_spending(flows, base, mid))
        if rate >= target:
            lo = mid
        else:
            hi = mid
    return round(lo / 100) * 100


def what_ifs(profile, today=None):
    """Success rates under a few changes people commonly consider."""
    cases = [
        ('Retire 2 years later', {'retire_shift': 2}),
        ('Retire 2 years earlier', {'retire_shift': -2}),
        ('Spend 10% less in retirement', {'spend_factor': 0.9}),
        ('Save $500 a month more', {'extra_savings': 6000}),
        ('Claim Social Security at 70', {'ss_claim_age': 70}),
        ('Spend 10% less in years after the markets fall', {'flex_cut': 0.10}),
    ]
    out = []
    common = {'balances': starting_balances(), 'stock_now': current_stock_share(), 'fee': current_fee()}
    for label, o in cases:
        _, s = run(profile, today, dict(common, **o), runs=1000)
        out.append({'label': label, 'success': s['success']})
    return out


SS_CLAIM_AGES = (62, 65, 67, 70)


def ss_grid(profile, today=None, runs=500):
    """Chance the money lasts for each combination of claim ages. Returns
    {'ages', 'rows': [{'age', 'cells': [{'age', 'success', 'current', 'best'}]}], 'people'}:
    rows are the first person's claim age, cells the second's (one cell each
    for a single person)."""
    people = active_people(profile, today)
    if not people or not any(float(p['ss_monthly'] or 0) for p in people):
        return None
    common = {'balances': starting_balances(), 'stock_now': current_stock_share(), 'fee': current_fee()}
    second = SS_CLAIM_AGES if len(people) == 2 else (None,)
    now = [int(p['ss_claim_age'] or FULL_RETIREMENT_AGE) for p in people]
    rows, best = [], None
    for a in SS_CLAIM_AGES:
        cells = []
        for b in second:
            claims = [a] if b is None else [a, b]
            _, res = run(profile, today, dict(common, ss_claims=claims), runs=runs)
            cell = {'age': b, 'success': res['success'], 'current': claims == now, 'best': False}
            cells.append(cell)
            if best is None or cell['success'] > best['success']:
                best = cell
        rows.append({'age': a, 'cells': cells})
    best['best'] = True
    return {'ages': SS_CLAIM_AGES, 'rows': rows, 'people': [p['name'] or f'Person {i + 1}' for i, p in enumerate(people)],
            'current_listed': all(c in SS_CLAIM_AGES for c in now), 'current': now}


def conversion_window(inp):
    """(first year, last year) in which Roth conversions are modeled, or None."""
    years = [inp.start_year + y for y, f in enumerate(yearly_flows(inp)) if f['retired'] and f['rmd'] == 0.0]
    return (years[0], years[-1]) if years else None


def roth_conversions(profile, today=None, amounts=(0, 25000, 50000, 100000), runs=1000):
    """Compare converting a fixed amount a year from pre-tax to Roth, between
    retiring and the start of required withdrawals. Per amount: chance the money
    lasts, typical lifetime tax in retirement, and what's typically left."""
    common = {'balances': starting_balances(), 'stock_now': current_stock_share(), 'fee': current_fee()}
    inp0 = inputs_from(profile, today, common)
    window = conversion_window(inp0)
    if window is None or inp0.balances['pretax'] <= 0:
        return None
    rows = []
    for amount in amounts:
        inp = inputs_from(profile, today, dict(common, convert=amount))
        detail = {}
        _, rate = simulate(inp, runs, detail=detail)
        rows.append({'amount': amount, 'success': rate,
                     'tax': percentile(detail['tax'], 0.5),
                     'end': percentile([a + b + c for a, b, c in zip(detail['end_pre'], detail['end_roth'],
                                                                     detail['end_taxable'])], 0.5),
                     'end_pre': percentile(detail['end_pre'], 0.5),
                     'end_roth': percentile(detail['end_roth'], 0.5)})
    return {'rows': rows, 'window': window}
