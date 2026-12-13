from datetime import date
from unittest import mock

from app import goals, planner, watchdog
from app.actual_sync import import_export
from app.extensions import db
from app.models import Account, Flag

TODAY = date(2026, 11, 1)


def test_social_security_factors():
    assert planner.ss_factor(67) == 1
    assert round(planner.ss_factor(62), 3) == 0.7
    assert round(planner.ss_factor(70), 2) == 1.24
    assert round(planner.ss_factor(65), 4) == round(1 - 24 * 5 / 900, 4)


def test_match_math():
    p = dict(planner.PERSON_DEFAULTS, salary=100000, k401_pct=4, match_pct=50, match_up_to=6)
    assert planner.employer_match(p) == 2000
    assert planner.missed_match(p) == 1000
    p['k401_pct'] = 10
    assert planner.employer_match(p) == 3000 and planner.missed_match(p) == 0


def _profile(**hh):
    prof = planner.load_profile()
    prof['people'][0].update(name='Jordan', birth_year=1985, retire_age=65, salary=120000, k401_pct=10,
                             match_pct=100, match_up_to=4, ss_monthly=2800)
    # Hand-checkable baseline: no taxes, no big occasional costs, no Medicare premiums, no inflation
    prof['household'].update(dict(dict(spending=70000, tax_state='none', cars=0, home_repairs=0, travel=0,
                                       late_care=0, medicare=False), **hh))
    prof['assumptions'].update(inflation=0)
    return prof


def _inputs(prof, balances, **o):
    return planner.inputs_from(prof, TODAY, dict({'balances': balances, 'stock_now': 0.8, 'fee': 0.001}, **o))


def test_simulation_responds_to_inputs(app):
    prof = _profile()
    rich = {'pretax': 3000000, 'roth': 500000, 'taxable': 500000}
    poor = {'pretax': 20000, 'roth': 0, 'taxable': 0}
    _, ok_rich = planner.simulate(_inputs(prof, rich), runs=400)
    _, ok_poor = planner.simulate(_inputs(prof, poor), runs=400)
    assert ok_rich > 0.95 and ok_rich > ok_poor
    # Spending less and retiring later both help
    _, base = planner.simulate(_inputs(prof, poor), runs=400)
    _, frugal = planner.simulate(_inputs(prof, poor, spend_factor=0.7), runs=400)
    _, later = planner.simulate(_inputs(prof, poor, retire_shift=3), runs=400)
    assert frugal >= base and later >= base


def test_simulation_is_repeatable(app):
    prof = _profile()
    b = {'pretax': 400000, 'roth': 50000, 'taxable': 20000}
    assert planner.simulate(_inputs(prof, b), runs=300)[1] == planner.simulate(_inputs(prof, b), runs=300)[1]


def test_no_market_risk_matches_hand_math(app):
    """With zero volatility the result is plain arithmetic: check it."""
    prof = _profile()
    prof['people'][0].update(birth_year=1961, retire_age=65, salary=0, k401_pct=0, ss_monthly=0)
    prof['household'].update(spending=40000, plan_to_age=75)
    prof['assumptions'].update(stock_return=0, stock_vol=0, bond_return=0, bond_vol=0, tax_rate=0)
    inp = _inputs(prof, {'pretax': 0, 'roth': 0, 'taxable': 450000}, stock_now=0.5, fee=0)
    # Age 65 now; ages 65..75 = 11 years of $40k = $440k needed: lasts
    paths, rate = planner.simulate(inp, runs=5)
    assert rate == 1 and round(paths[0][-1]) == 10000
    inp.balances = {'pretax': 0, 'roth': 0, 'taxable': 400000}
    assert planner.simulate(inp, runs=5)[1] == 0


def test_taxes_on_pretax_withdrawals(app):
    from app import tax
    prof = _profile(tax_state='NY')
    prof['people'][0].update(birth_year=TODAY.year - 66, retire_age=65, salary=0, k401_pct=0, ss_monthly=0)
    prof['household'].update(spending=80000, plan_to_age=66)
    prof['assumptions'].update(stock_vol=0, bond_vol=0, stock_return=0, bond_return=0)
    inp = _inputs(prof, {'pretax': 500000, 'roth': 0, 'taxable': 0}, fee=0)
    paths, _ = planner.simulate(inp, runs=1)
    withdrawn = 500000 - paths[0][0]
    # Whatever came out, after federal + NY tax at 66 (single filer), nets the $80k needed
    after_tax = withdrawn - tax.income_tax(withdrawn, ages=[66], retirement_income=withdrawn,
                                           status='single', year=TODAY.year)
    assert abs(after_tax - 80000) < 25
    assert 85000 < withdrawn < 100000


def test_limits_and_catchup():
    limits = planner.DEFAULT_LIMITS
    assert planner.k401_limit(40, limits) == limits['k401']
    assert planner.k401_limit(55, limits) == limits['k401'] + limits['k401_catchup50']
    assert planner.k401_limit(61, limits) == limits['k401'] + limits['k401_catchup60_63']


def test_debt_payoff_avalanche_beats_snowball():
    items = [
        {'name': 'Card A', 'balance': 5000, 'apr': 24.0, 'min_payment': 150},
        {'name': 'Card B', 'balance': 1000, 'apr': 10.0, 'min_payment': 40},
        {'name': 'Car', 'balance': 12000, 'apr': 6.0, 'min_payment': 300},
    ]
    av = goals.payoff(items, 300, 'avalanche')
    sb = goals.payoff(items, 300, 'snowball')
    assert not av['stuck'] and av['interest'] <= sb['interest']
    assert av['order'][0][0] == 'Card A' and sb['order'][0][0] == 'Card B'
    assert goals.payoff(items, 0)['months'] > av['months']
    stuck = goals.payoff([{'name': 'X', 'balance': 10000, 'apr': 30, 'min_payment': 100}], 0)
    assert stuck['stuck']


def test_mortgage_vs_invest():
    r = goals.mortgage_vs_invest(300000, 6.5, 1896, 300, invest_return=7)
    assert r['months_saved'] > 0 and r['interest_saved'] > 0
    assert r['invest_total'] > 0 and r['prepay_total'] > 0
    # When investing earns much less than the mortgage rate, prepaying wins
    low = goals.mortgage_vs_invest(300000, 6.5, 1896, 300, invest_return=2)
    assert low['prepay_total'] > low['invest_total']


def test_college_projection():
    g = {'child': 'A', 'birth_year': 2020, 'cost_per_year': 30000, 'years': 4, 'share': 100, 'monthly': 0}
    p = goals.project_college(g, 10000, TODAY)
    assert p['years_until'] == 12 and p['need'] > 120000
    assert p['covered'] < 1 and p['needed_monthly'] > 0
    g['monthly'] = p['needed_monthly']
    assert goals.project_college(g, 10000, TODAY)['covered'] >= 0.99


def _setup(client):
    from conftest import setup_admin
    setup_admin(client)
    import_export({
        'accounts': [{'id': 'k', 'name': '401k', 'offbudget': True, 'closed': False, 'balance': 30000000},
                     {'id': 'cc', 'name': 'Visa', 'offbudget': False, 'closed': False, 'balance': -400000},
                     {'id': 'm', 'name': 'Mortgage', 'offbudget': True, 'closed': False, 'balance': -25000000},
                     {'id': 'c529', 'name': 'Kid 529', 'offbudget': True, 'closed': False, 'balance': 1500000}],
        'categoryGroups': [], 'categories': [], 'payees': [], 'transactions': []})
    db.session.commit()


def test_plan_pages(client):
    _setup(client)
    assert client.get('/plan/').status_code == 302  # goes to the profile first
    form = {'p0_name': 'Jordan', 'p0_birth_year': '1985', 'p0_retire_age': '62', 'p0_salary': '$120,000',
            'p0_k401_pct': '3', 'p0_match_pct': '100', 'p0_match_up_to': '5', 'p0_ss_monthly': '2800',
            'p0_ss_claim_age': '67', 'spending': '60000', 'plan_to_age': '95'}
    assert client.post('/plan/profile', data=form).status_code == 302
    assert planner.load_profile()['people'][0]['salary'] == 120000
    page = client.get('/plan/').data.decode()
    assert 'Chance the money lasts' in page and 'unclaimed' in page
    assert client.post('/plan/debts', data={'apr_cc': '22.9', 'min_cc': '120', 'apr_m': '6.5',
                                            'min_m': '1800', 'extra': '200'}).status_code == 302
    page = client.get('/plan/debts?extra=200').data.decode()
    assert 'Highest interest first' in page and 'Pay the mortgage early' in page
    client.post('/plan/college', data={'action': 'add', 'child': 'Kid', 'birth_year': '2019',
                                       'account_id': 'c529', 'cost_per_year': '30000', 'monthly': '200'})
    assert 'college in 2037' in client.get('/plan/college').data.decode()


def test_plan_checks_raise_alerts(client):
    _setup(client)
    client.post('/plan/profile', data={'p0_name': 'Jordan', 'p0_birth_year': '1985', 'p0_salary': '100000',
                                       'p0_k401_pct': '2', 'p0_match_pct': '100', 'p0_match_up_to': '6',
                                       'spending': '60000'})
    client.post('/plan/debts', data={'apr_cc': '24', 'min_cc': '100'})
    with mock.patch('app.notify.send_pending'):
        watchdog.run()
    titles = [f.title for f in Flag.query.filter_by(kind='plan')]
    assert any('employer match' in t for t in titles)
    assert any('24% APR' in t for t in titles)


def test_age_based_employer_contribution():
    alex = dict(planner.PERSON_DEFAULTS, salary=100000, k401_pct=4, match_pct=50, match_up_to=4,
                base_tiers=[[0, 5], [45, 6], [50, 8], [65, 10]])
    assert [planner.base_pct(alex, a) for a in (40, 45, 49, 50, 64, 65, 70)] == [5, 6, 6, 8, 8, 10, 10]
    # automatic 5% plus 50% of her 4%
    assert planner.employer_total(alex, 40) == 5000 + 2000
    assert planner.employer_total(alex, 52) == 8000 + 2000
    assert planner.missed_match(alex) == 0


def test_roth_401k_split(app):
    p = dict(planner.PERSON_DEFAULTS, salary=100000, k401_pct=10, roth_share=40)
    assert planner.own_401k(p) == (6000, 4000)
    prof = _profile()
    prof['people'][0].update(roth_share=100, match_pct=0, ira=0)
    inp = _inputs(prof, {'pretax': 0, 'roth': 0, 'taxable': 0}, fee=0)
    year0 = planner.yearly_flows(inp)[0]
    assert year0['roth_add'] == 12000 and year0['pre_add'] == 0


def _flat(prof):
    prof['assumptions'].update(stock_return=0, stock_vol=0, bond_return=0, bond_vol=0, tax_rate=0,
                               work_tax_rate=25)
    return prof


def test_part_time_costs_money(app):
    prof = _flat(_profile())
    prof['people'][0].update(birth_year=TODAY.year - 55, retire_age=65, salary=100000, k401_pct=0,
                             match_pct=0, ss_monthly=0)
    prof['household'].update(spending=50000, plan_to_age=70, taxable_savings=10000)
    full = _inputs(prof, {'pretax': 0, 'roth': 0, 'taxable': 200000}, fee=0)
    paths_full, _ = planner.simulate(full, runs=1)
    prof['people'][0].update(pt_age=58, pt_days=3, pt_extra_cost=6000)
    part = _inputs(prof, {'pretax': 0, 'roth': 0, 'taxable': 200000}, fee=0)
    paths_part, _ = planner.simulate(part, runs=1)
    # From 58: 2 of 5 days of pay lost = $40k gross, $30k take-home, + $6k insurance,
    # minus the $10k a year no longer saved = $26k a year out of savings
    y58 = 3
    assert round(paths_full[0][y58] - paths_full[0][y58 - 1]) == 10000
    assert round(paths_part[0][y58] - paths_part[0][y58 - 1]) == -26000


def test_retiring_before_65_pays_health_insurance(app):
    prof = _flat(_profile())
    prof['people'][0].update(birth_year=TODAY.year - 60, retire_age=60, salary=0, ss_monthly=0,
                             pre65_health=12000)
    prof['household'].update(spending=40000, plan_to_age=70)
    inp = _inputs(prof, {'pretax': 0, 'roth': 0, 'taxable': 1000000}, fee=0)
    paths, _ = planner.simulate(inp, runs=1)
    assert round(paths[0][0]) == 1000000 - 52000           # age 60: spending + insurance
    assert round(paths[0][5] - paths[0][4]) == -40000       # age 65: Medicare, no more premiums


def test_household_pets(client):
    from app import household
    _setup(client)
    for name, age, weight in (('Bear', 7, 52), ('Moose', 8, 120), ('Daisy', 10, 55), ('Rocky', 11, 50)):
        client.post('/plan/household', data={'action': 'add_pet', 'name': name, 'kind': 'dog',
                                             'age': str(age), 'weight_lb': str(weight)})
    members = planner.load_profile()['household']['members']
    assert [m['name'] for m in members] == ['Bear', 'Moose', 'Daisy', 'Rocky']
    moose = household.describe(members[1])
    assert moose['size_key'] == 'giant' and moose['senior'] and moose['lifespan'] == (10, 13)
    assert household.describe(members[0])['size_key'] == 'large'
    page = client.get('/plan/household').data.decode()
    assert 'Moose' in page and 'Vet emergency reserve' in page and 'giant breeds' in page
    # Saving "Your details" must not wipe the pets
    client.post('/plan/profile', data={'p0_name': 'Jordan', 'p0_birth_year': '1985', 'spending': '60000'})
    assert len(planner.load_profile()['household']['members']) == 4
    client.post('/plan/household', data={'action': 'checklist', 'p0_will': 'on', 'pet_guardian': 'on'})
    critical = planner.load_profile()['household']['critical']
    assert critical['p0_will'] and critical['pet_guardian'] and not critical['p0_poa']
    # Pet budget in retirement is added to spending
    client.post('/plan/household', data={'action': 'update_pets', 'pets_in_retirement': '3000',
                                         **{f'age_{i}': str(a) for i, a in enumerate((7, 8, 10, 11))}})
    inp = planner.inputs_from(planner.load_profile(), overrides={'balances': {'pretax': 0, 'roth': 0, 'taxable': 0},
                                                                  'stock_now': .8, 'fee': 0})
    assert inp.spending == 63000


def test_paid_in_full_debts(client):
    from datetime import timedelta
    from app.models import Transaction
    _setup(client)
    client.post('/plan/debts', data={'apr_cc': '24', 'min_cc': '100', 'paid_cc': 'on',
                                     'apr_m': '6.5', 'min_m': '1800'})
    items = goals.debts()
    card = next(d for d in items if d['id'] == 'cc')
    assert card['paid_monthly'] and goals.paid_monthly_ids() == {'cc'}
    plan = goals.payoff(items, 0)
    assert [name for name, _ in plan['order']] == ['Mortgage']  # the card isn't "debt to pay down"
    page = client.get('/plan/debts').data.decode()
    assert 'Paid in full each month: Visa' in page
    # No high-APR alert for it, but interest on it is serious
    db.session.add(Transaction(id='int1', account_id='cc', date=date.today() - timedelta(days=3),
                               amount=-4512, imported_payee='PURCHASE INTEREST CHARGE'))
    db.session.commit()
    with mock.patch('app.notify.send_pending'):
        watchdog.run()
    assert not [f for f in Flag.query.filter_by(kind='plan') if 'APR' in f.title]
    interest = Flag.query.filter_by(kind='fee').one()
    assert interest.severity == 'serious' and 'paid in full every month' in interest.detail


def test_debt_payments_stop_at_payoff(app):
    sched = [{'name': 'Mortgage', 'min_payment': 2000, 'months': 30},
             {'name': 'Car', 'min_payment': 500, 'months': 5}]
    years = planner.debt_payments_by_year(5, sched)
    assert years == [24000 + 2500, 24000, 12000, 0, 0]

    prof = _flat(_profile())
    prof['people'][0].update(birth_year=TODAY.year - 65, retire_age=65, salary=0, ss_monthly=0)
    prof['household'].update(spending=30000, plan_to_age=70)
    inp = _inputs(prof, {'pretax': 0, 'roth': 0, 'taxable': 1000000}, fee=0,
                  debt_by_year=planner.debt_payments_by_year(6, [{'min_payment': 1000, 'months': 24}]))
    # (no inflation in this test, so the fixed payment keeps its value)
    paths, _ = planner.simulate(inp, runs=1)
    assert round(paths[0][0]) == 1000000 - 42000          # spending + 12 mortgage payments
    assert round(paths[0][2] - paths[0][1]) == -30000     # year 3: mortgage gone


def test_debt_schedule_from_debts_page(client):
    _setup(client)
    client.post('/plan/debts', data={'apr_m': '6.5', 'min_m': '2200', 'apr_cc': '24', 'min_cc': '100',
                                     'paid_cc': 'on'})
    sched = planner.debt_schedule()
    assert [d['name'] for d in sched] == ['Mortgage']
    assert 150 < sched[0]['months'] < 200   # $250k at 6.5% with $2,200/mo: about 15 years
    client.post('/plan/profile', data={'p0_name': 'Jordan', 'p0_birth_year': '1985', 'spending': '60000'})
    page = client.get('/plan/').data.decode()
    assert 'Debt payments in the plan' in page and 'Mortgage' in page


# --- accuracy review: taxes, Social Security, limits, inflation, big costs ---------------

def test_tax_engine_spot_checks():
    from app import tax
    # $150k of wages, married filing jointly, no one 65+
    fed = (24800 * .10) + (100800 - 24800) * .12 + (150000 - 32200 - 100800) * .22
    ny = (17150 * .039 + (23600 - 17150) * .044 + (27900 - 23600) * .0515
          + (150000 - 16050 - 27900) * .054)
    # NY takes back part of the lower-bracket saving above $107,650 of income
    ny += (.054 * (150000 - 16050) - ny) * (150000 - 107650) / 50000
    assert abs(tax.income_tax(150000, ages=[40, 38]) - (fed + ny)) < 0.01
    # Social Security taxability (joint): provisional 50k -> $11,100 taxable
    assert tax.taxable_social_security(40000, 30000, 'joint') == 11100
    assert tax.taxable_social_security(40000, 0, 'joint') == 0
    # New York doesn't tax Social Security and excludes $20k of IRA money per person 60+
    assert tax.income_tax(40000, ss=0, ages=[66, 66], retirement_income=40000) == 0.0
    # Payroll tax stops at the wage base for Social Security, not Medicare
    assert round(tax.payroll_tax(200000), 2) == round(184500 * .062 + 200000 * .0145, 2)


def test_spousal_and_survivor_social_security(app):
    prof = _profile()
    prof['people'][0].update(birth_year=TODAY.year - 67, retire_age=60, salary=0, k401_pct=0,
                             ss_monthly=3000, ss_claim_age=67, live_to=70)
    prof['people'][1].update(name='B', birth_year=TODAY.year - 67, retire_age=60, salary=0,
                             ss_monthly=1000, ss_claim_age=67)
    prof['household'].update(spending=0, plan_to_age=75)
    inp = _inputs(prof, {'pretax': 0, 'roth': 0, 'taxable': 0}, fee=0)
    flows = planner.yearly_flows(inp)
    # Both alive: 36k own + B's spousal top-up to half of A's (18k) -> 54k
    assert round(flows[0]['cash']) == 36000 + 18000
    # A dies after 70: B keeps the larger check (36k); spending drops to 75% (here 0)
    assert round(flows[4]['cash']) == 36000


def test_rmd_and_contribution_caps(app):
    prof = _profile()
    prof['people'][0].update(birth_year=1951, retire_age=60, salary=0, k401_pct=0, ss_monthly=0)
    prof['household'].update(spending=0, plan_to_age=80)
    flows = planner.yearly_flows(_inputs(prof, {'pretax': 0, 'roth': 0, 'taxable': 0}, fee=0))
    age0 = TODAY.year - 1951
    assert abs(flows[0]['rmd'] - 1 / planner.RMD_DIVISOR[age0]) < 1e-9
    prof = _profile()
    prof['people'][0].update(birth_year=TODAY.year - 40, salary=300000, k401_pct=15, match_pct=0, ira=10000)
    year0 = planner.yearly_flows(_inputs(prof, {'pretax': 0, 'roth': 0, 'taxable': 0}, fee=0))[0]
    assert round(year0['pre_add']) == 24500  # own deferrals capped at the IRS limit
    assert year0['roth_add'] == 7500        # Roth IRA capped too


def test_lost_pay_counts_only_take_home(app):
    """When one spouse retires, only their take-home pay (after their own
    401(k)/IRA saving and tax) stops covering spending."""
    prof = _profile()
    prof['assumptions'].update(work_tax_rate=25)
    prof['people'][0].update(birth_year=TODAY.year - 60, retire_age=61, salary=150000, k401_pct=15,
                             match_pct=0, ira=7500, ss_monthly=0)
    prof['people'][1].update(name='B', birth_year=TODAY.year - 55, retire_age=65, salary=50000,
                             k401_pct=0, ss_monthly=0)
    flows = planner.yearly_flows(_inputs(prof, {'pretax': 0, 'roth': 0, 'taxable': 0}, fee=0))
    # Year 0 both work: cash = taxable saving (0). Year 1 A has retired:
    # (150k - 22.5k 401k - 7.5k IRA) - 25% of (150k - 22.5k) = 88,125 less
    assert round(flows[0]['cash']) == 0
    assert round(flows[1]['cash']) == -88125


def test_fixed_payments_shrink_with_inflation(app):
    prof = _profile()
    prof['assumptions'].update(inflation=2.5)
    prof['people'][0].update(birth_year=TODAY.year - 65, retire_age=65, salary=0, ss_monthly=0,
                             pension_monthly=1000)
    prof['household'].update(spending=0, plan_to_age=90)
    inp = _inputs(prof, {'pretax': 0, 'roth': 0, 'taxable': 0}, fee=0,
                  debt_by_year=[24000.0] * 26)
    flows = planner.yearly_flows(inp)
    # Year 10: pension and mortgage both worth 1/1.025^10 of their face value
    d = 1.025 ** 10
    assert abs(flows[10]['cash'] - (12000 / d - 24000 / d)) < 0.01
    prof['people'][0]['pension_cola'] = True
    inp = _inputs(prof, {'pretax': 0, 'roth': 0, 'taxable': 0}, fee=0, debt_by_year=[0.0] * 26)
    assert abs(planner.yearly_flows(inp)[10]['cash'] - 12000) < 0.01


def test_big_costs(app):
    prof = _profile(cars=2, car_price=30000, car_every=10, car_next=2, car_stop_age=85,
                    home_repairs=3000, travel=8000, travel_years=3, late_care=40000, late_care_years=2)
    prof['people'][0].update(birth_year=TODAY.year - 60, retire_age=62)
    prof['household'].update(plan_to_age=90)
    inp = _inputs(prof, {'pretax': 0, 'roth': 0, 'taxable': 0}, fee=0)
    anytime, retired = planner.big_costs_by_year(inp)
    assert anytime[2] == 30000 + 3000 and anytime[7] == 30000 + 3000 and anytime[12] == 33000
    assert anytime[3] == 3000 and anytime[25] == 3000   # no cars from 85
    assert retired[2] == retired[4] == 8000 and retired[5] == 0
    assert retired[-1] == retired[-2] == 40000 and retired[-3] == 0


def test_retired_surplus_is_saved(app):
    prof = _profile()
    prof['people'][0].update(birth_year=TODAY.year - 70, retire_age=65, salary=0, ss_monthly=5000,
                             ss_claim_age=67)
    prof['household'].update(spending=40000, plan_to_age=72)
    prof['assumptions'].update(stock_vol=0, bond_vol=0, stock_return=0, bond_return=0)
    paths, _ = planner.simulate(_inputs(prof, {'pretax': 0, 'roth': 0, 'taxable': 0}, fee=0), runs=1)
    assert round(paths[0][0]) == 60000 * planner.ss_factor(67) - 40000


def test_escrow_is_left_out_of_the_payoff(client):
    _setup(client)
    client.post('/plan/debts', data={'apr_m': '6.5', 'min_m': '2900', 'esc_m': '700'})
    sched = planner.debt_schedule()
    assert sched[0]['pi'] == 2200 and sched[0]['escrow'] == 700
    years = planner.debt_payments_by_year(3, sched)
    assert years[0] == 2200 * 12            # only principal + interest stops at payoff
    page = client.get('/plan/debts').data.decode()
    assert 'of which escrow' in page


def test_college_costs_keep_rising_during_college():
    g = {'child': 'A', 'birth_year': 2020, 'cost_per_year': 30000, 'years': 4, 'share': 100, 'monthly': 0}
    p = goals.project_college(g, 0, TODAY)
    expected = sum(30000 * 1.015 ** (12 + k) for k in range(4))
    assert p['need'] == round(expected)


def test_ny_tax_matches_the_2026_schedule_and_recapture():
    from app import tax
    # Rate schedule, Form IT-2105-I (2026), married filing jointly
    assert abs(tax.bracket_tax(161550, tax.NY['joint']['brackets']) - 8391) < 1
    assert abs(tax.bracket_tax(323200, tax.NY['joint']['brackets']) - 17928) < 1
    assert abs(tax.bracket_tax(5000000, tax.NY['joint']['brackets']) - 417939) < 2
    assert abs(tax.bracket_tax(215400, tax.NY['single']['brackets']) - 12141) < 1
    # Below $107,650 of NY AGI: the schedule as is
    assert tax.ny_tax(90000, 100000, 'joint') == tax.bracket_tax(90000, tax.NY['joint']['brackets'])
    # Fully recaptured: every dollar at the bracket's own rate
    assert round(tax.ny_tax(150000, 170000, 'joint'), 2) == round(0.054 * 150000, 2)
    assert round(tax.ny_tax(200000, 250000, 'joint'), 2) == round(0.059 * 200000, 2)
    # Partway: half of the 5.4% benefit at $132,650 of AGI
    table = tax.bracket_tax(110000, tax.NY['joint']['brackets'])
    assert round(tax.ny_tax(110000, 132650, 'joint'), 2) == round(table + (0.054 * 110000 - table) / 2, 2)


# --- Medicare, marketplace subsidies, birth months, events, flexible spending, scenarios ------

def test_medicare_premiums_and_income_surcharges(app):
    from app import tax
    assert tax.irmaa(200000, 'joint', 2) == 0
    assert round(tax.irmaa(230000, 'joint', 2), 2) == round(2 * (81.20 + 14.50) * 12, 2)
    assert tax.irmaa(120000, 'single', 1) > 0 and tax.irmaa(120000, 'joint', 2) == 0
    empty = {'pretax': 0, 'roth': 0, 'taxable': 0}
    inp = _inputs(_profile(medicare=True, medicare_extra=1000), empty)
    with_m = planner.yearly_flows(inp)
    without = planner.yearly_flows(_inputs(_profile(), empty))
    y = 66 - inp.ages[0]                                             # retired at 65
    each = tax.MEDICARE_PART_B + tax.MEDICARE_PART_D + 1000
    assert abs((without[y]['cash'] - with_m[y]['cash']) - each) < 0.01
    assert with_m[10]['cash'] == without[10]['cash']                 # nothing while working


def test_marketplace_subsidy_and_cliff():
    from app import tax
    # Two people, $60,000 of income: 2.84x the poverty line -> pay about 9.5% of income
    paid = tax.aca_premium(20000, 60000, 2)
    assert abs(paid - 60000 * (.0844 + (.0996 - .0844) * (60000 / 21150 - 2.5) / 0.5)) < 0.01
    assert tax.aca_premium(20000, 4 * 21150 + 1, 2) == 20000      # over the limit: the whole premium
    assert tax.aca_premium(3000, 60000, 2) == 3000                # never more than the premium
    # The withdrawal table copes with the cliff: the lookup still nets enough
    table = tax.WithdrawalTable(step=2000.0, tax_fn=lambda w: tax.income_tax(w, ages=[62, 62], state='none')
                                + tax.aca_premium(24000, w, 2))
    for target in (30000, 60000, 70000, 76000, 90000, 150000):
        w = table.gross_for(target)
        assert table.net_of(w) >= target - 1, target
    assert table.gross_for(60000) < table.gross_for(90000)


def test_birth_month_sets_the_age(app):
    person = {'birth_year': 1984, 'birth_month': 12}
    assert planner.age_of(person, date(2026, 11, 15)) == 41       # birthday not reached yet
    assert planner.age_of(dict(person, birth_month=11), date(2026, 11, 15)) == 42
    assert planner.age_of({'birth_year': 1984}, date(2026, 11, 15)) == 42
    prof = _profile()
    before = planner.inputs_from(prof, date(2026, 11, 15)).ages[0]
    prof['people'][0]['birth_month'] = 12
    assert planner.inputs_from(prof, date(2026, 11, 15)).ages == [before - 1]


def test_one_time_events(app):
    empty = {'pretax': 0, 'roth': 0, 'taxable': 0}
    base = planner.yearly_flows(_inputs(_profile(), empty))
    prof = _profile(events=[{'label': 'Inheritance', 'year': TODAY.year + 5, 'amount': 100000},
                            {'label': 'Roof', 'year': TODAY.year + 30, 'amount': -40000},
                            {'label': 'Too late', 'year': TODAY.year + 200, 'amount': 5}])
    flows = planner.yearly_flows(_inputs(prof, empty))
    assert round(flows[5]['cash'] - base[5]['cash']) == 100000     # while working
    assert round(flows[30]['cash'] - base[30]['cash']) == -40000   # in retirement
    assert flows[6]['cash'] == base[6]['cash']


def test_flexible_spending_and_claim_ages(app):
    prof = _profile(spending=100000)
    tight = {'pretax': 100000, 'roth': 0, 'taxable': 0}
    _, fixed = planner.simulate(_inputs(prof, tight), runs=500)
    _, flexible = planner.simulate(_inputs(prof, tight, flex_cut=0.15), runs=500)
    assert flexible > fixed
    inp = _inputs(prof, tight, ss_claims=[62])
    early = planner.yearly_flows(inp)
    late = planner.yearly_flows(_inputs(prof, tight, ss_claims=[70]))
    y66, y71 = 66 - inp.ages[0], 71 - inp.ages[0]
    assert early[y66]['cash'] > late[y66]['cash']                  # collecting vs. not yet
    assert late[y71]['cash'] > early[y71]['cash']                  # the bigger check later


def test_roth_conversions_move_money_and_cost_tax(app):
    prof = _profile(tax_state='NY')
    balances = {'pretax': 1500000, 'roth': 0, 'taxable': 400000}
    none, conv = {}, {}
    planner.simulate(_inputs(prof, balances), runs=300, detail=none)
    inp = _inputs(prof, balances, convert=50000)
    planner.simulate(inp, runs=300, detail=conv)
    first = inp.start_year + 65 - inp.ages[0]
    assert planner.conversion_window(inp) == (first, first + 9)    # ages 65-74; required withdrawals from 75
    median = planner.percentile
    assert median(conv['end_roth'], .5) > median(none['end_roth'], .5)
    assert median(conv['end_pre'], .5) < median(none['end_pre'], .5)
    assert all(t >= 0 for t in conv['tax']) and len(conv['tax']) == 300


def test_scenarios_page(client):
    from unittest import mock
    from conftest import setup_admin
    setup_admin(client)
    prof = _profile(tax_state='NY')
    prof['people'][1].update(name='Alex', birth_year=1988, retire_age=65, salary=90000, ss_monthly=2300)
    planner.save_profile(prof)
    db.session.commit()
    with mock.patch('app.planner.SS_CLAIM_AGES', (62, 67)), \
            mock.patch('app.planner.starting_balances',
                       return_value={'pretax': 800000, 'roth': 50000, 'taxable': 50000}):
        page = client.get('/plan/scenarios').data.decode()
    assert 'When to start Social Security' in page and 'Alex starts at' in page
    assert 'Roth conversions' in page and 'Nothing (your plan)' in page
    assert '>now<' in page                                          # both start at 67 in the plan
    # The new fields save from the form
    form = {'p0_birth_year': '1985', 'p0_birth_month': '12', 'p0_retire_age': '65', 'spending': '70000',
            'medicare': 'on', 'medicare_extra': '3000', 'aca': 'on', 'a_flex_cut': '10',
            'ev_label_0': 'Downsize', 'ev_year_0': str(date.today().year + 20), 'ev_amount_0': '250000',
            'ev_label_1': 'No year', 'ev_amount_1': '5'}
    client.post('/plan/profile', data=form)
    saved = planner.load_profile()
    assert saved['people'][0]['birth_month'] == 12 and saved['assumptions']['flex_cut'] == 10
    assert saved['household']['medicare'] and saved['household']['aca']
    assert saved['household']['medicare_extra'] == 3000
    assert saved['household']['events'] == [{'label': 'Downsize', 'year': date.today().year + 20, 'amount': 250000.0}]
    assert 'Downsize' in client.get('/plan/profile').data.decode()


def test_south_carolina_tax_2026():
    """By hand from Act 110 of 2026 and S.C. Code 12-6-1150 and 12-6-1170."""
    from app import tax

    def sc(*a, **k):  # the state part alone
        return tax.income_tax(*a, state='SC', **k) - tax.income_tax(*a, state='none', **k)
    near = lambda a, b: abs(a - b) < 0.01  # noqa: E731
    # The act's own table: 1.99% to $30,000, then 5.21% minus $966
    assert near(tax.bracket_tax(30000, tax.SC_BRACKETS), 597) and near(tax.bracket_tax(100000, tax.SC_BRACKETS), 5210 - 966)
    # Joint, $150,000 of pay: the $30,000 deduction loses 70,000/110,000 of itself
    deduction = 30000 * (1 - 70000 / 110000)
    assert near(sc(150000, ages=[40, 38]), (150000 - deduction) * .0521 - 966)
    assert near(sc(60000, ages=[40, 38]), 30000 * .0199)                    # full deduction
    assert near(sc(190000, ages=[40, 38]), 190000 * .0521 - 966)           # none left
    assert near(sc(67500, ages=[40], status='single'), (67500 - 7500) * .0521 - 966)  # half of $15,000
    # Retired at 67, $80,000 from IRAs: $30,000 + 2 x $15,000 off
    assert near(sc(80000, ages=[67, 67], retirement_income=80000), 20000 * .0199)
    # Before 65 only $3,000 a person, and only of retirement income
    assert near(sc(50000, ages=[62, 62], retirement_income=50000), 14000 * .0199)
    assert near(sc(50000, ages=[62, 62], retirement_income=2000), 18000 * .0199)
    # Social Security isn't taxed, though it does shrink the deduction
    assert sc(30000, ss=40000, ages=[67, 67], retirement_income=30000) == 0
    assert sc(100000, ss=40000, ages=[67, 67], retirement_income=100000) > sc(100000, ages=[67, 67], retirement_income=100000)
    # 44% of long-term gains left out
    assert near(sc(40000, gains=20000, ages=[40, 40]), (40000 + 20000 * .56 - 30000) * .0199)
    # The fixed dollar amounts lose value to inflation
    assert sc(60000, ages=[40, 38], deflator=2.0) > sc(60000, ages=[40, 38])


def test_state_choice_changes_the_plan(app, client):
    _setup(client)
    form = {'p0_name': 'A', 'p0_birth_year': '1960', 'spending': '60000'}
    for state in ('SC', 'NY', 'other'):
        client.post('/plan/profile', data=dict(form, tax_state=state))
        assert planner.load_profile()['household']['tax_state'] == state
    client.post('/plan/profile', data=dict(form, tax_state='SC'))
    assert 'value="SC" selected' in client.get('/plan/profile').data.decode()
    assert client.get('/plan/').status_code == 200

    def tax0(state):
        prof = _profile(tax_state=state, spending=90000)
        prof['people'][0].update(birth_year=TODAY.year - 67, retire_age=60, salary=0, k401_pct=0, ss_monthly=0)
        return planner.yearly_flows(_inputs(prof, {'pretax': 900000, 'roth': 0, 'taxable': 0}, fee=0))[0]['tax50']
    assert 0 < tax0('other') < tax0('SC')  # "other" at 0%: federal only
