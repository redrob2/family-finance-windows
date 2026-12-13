"""Planning: retirement, debts, college."""
import hashlib
import json
import time
from datetime import date

from flask import Blueprint, flash, jsonify, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from .. import charts, finance, goals, planner, tax, presets
from ..extensions import db
from ..models import Account
from ..security import audit

bp = Blueprint('plan', __name__, url_prefix='/plan')


@bp.context_processor
def _tabs():
    # The College tab only shows once there's a goal (it's reachable from Household)
    return {'has_college_goals': bool(goals.college_goals())}

_cache = {}
CACHE_SECONDS = 600


def _cached(key, fn):
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < CACHE_SECONDS:
        return hit[1]
    value = fn()
    if len(_cache) > 20:
        _cache.clear()
    _cache[key] = (time.time(), value)
    return value


@bp.route('/')
@login_required
def retirement():
    profile = planner.load_profile()
    if not planner.is_ready(profile):
        flash('Fill in the basics first: birth year, retirement age and yearly spending.', 'info')
        return redirect(url_for('plan.profile'))
    balances = planner.starting_balances()
    stock, fee = planner.current_stock_share(), planner.current_fee()
    key = hashlib.sha256(json.dumps([profile, balances, round(stock, 4), round(fee, 6),
                                     date.today().year], sort_keys=True).encode()).hexdigest()

    def compute():
        common = {'balances': balances, 'stock_now': stock, 'fee': fee}
        inp, result = planner.run(profile, overrides=common)
        return {'inp': inp, 'result': result,
                'sustainable': planner.sustainable_spending(profile),
                'what_ifs': planner.what_ifs(profile)}

    data = _cached(key, compute)
    inp, result = data['inp'], data['result']
    cents = [{k: (round(v * 100) if k != 'age' else v) for k, v in b.items()} for b in result['bands']]
    chart = charts.band_chart(cents, 'Range of investment balances by age', marker=result['first_retire_year'])
    people = planner.active_people(profile)
    saving_now = sum(sum(planner.own_401k(p)) + planner.employer_total(p, p['age']) + float(p['ira'] or 0)
                     for p in people if p['age'] < int(p['retire_age']))
    saving_now += float(profile['household']['taxable_savings'] or 0) + float(profile['household']['hsa'] or 0)
    employer = [(p['name'] or 'Person', planner.base_pct(p, p['age']), p.get('base_tiers') or [], p)
                for p in people if p.get('base_tiers')]
    this_year = date.today().year
    debt_rows = [dict(d, ends=(this_year + (date.today().month - 1 + d['months']) // 12) if d['months'] else None)
                 for d in planner.debt_schedule()]
    return render_template(
        'plan/retirement.html', saving_now=saving_now, employer=employer, debt_rows=debt_rows,
        tax_note=planner.first_retirement_taxes(inp), profile=profile, people=people, inp=inp, result=result, chart=chart,
        bands=cents, sustainable=data['sustainable'], what_ifs=data['what_ifs'], balances=balances,
        stock=stock, fee=fee, limits=planner.limit_usage(profile),
        missed=[(p['name'] or 'Person', planner.missed_match(p)) for p in people if planner.missed_match(p) > 0],
        ss_rows=[(p['name'] or 'Person', p['ss_claim_age'], float(p['ss_monthly'] or 0) * planner.ss_factor(int(p['ss_claim_age'])))
                 for p in people if p['ss_monthly']])


@bp.route('/scenarios')
@login_required
def scenarios():
    """Side-by-side comparisons that take a while to compute: Social Security
    claim ages and Roth conversions."""
    profile = planner.load_profile()
    if not planner.is_ready(profile):
        flash('Fill in the basics first: birth year, retirement age and yearly spending.', 'info')
        return redirect(url_for('plan.profile'))
    balances = planner.starting_balances()
    key = 'scen:' + hashlib.sha256(json.dumps(
        [profile, balances, round(planner.current_stock_share(), 4), round(planner.current_fee(), 6),
         date.today().year], sort_keys=True).encode()).hexdigest()
    data = _cached(key, lambda: {'grid': planner.ss_grid(profile), 'roth': planner.roth_conversions(profile)})
    return render_template('plan/scenarios.html', grid=data['grid'], roth=data['roth'], profile=profile,
                           people=planner.active_people(profile))


def _num(name, default=None, cast=float):
    raw = (request.form.get(name) or '').replace('$', '').replace(',', '').replace('%', '').strip()
    if raw == '':
        return default
    try:
        return cast(float(raw)) if cast is int else cast(raw)
    except ValueError:
        return default


def _suggested_spending():
    """Today's yearly spending (dollars) without what the plan adds separately:
    mortgage/loan principal + interest (until payoff) and pet costs (the pet
    budget). Escrow, property tax and insurance stay in."""
    from .. import household
    s = finance.summary()
    monthly = s['avg_monthly_spending'] / 100
    debt_pi = sum(float(d['pi']) for d in planner.debt_schedule() if d.get('pi') and d.get('months'))
    pets = household.pet_spending()['total'] / 100 / 12
    return round(max(0.0, monthly - debt_pi - pets) * 12, -2), round(debt_pi * 12), round(pets * 12)


def _events():
    """One-time money in/out rows: label, calendar year, amount (+ in, - out)."""
    this_year = date.today().year
    out = []
    for row in range(12):
        amount, year = _num(f'ev_amount_{row}'), _num(f'ev_year_{row}', None, int)
        if not amount:
            continue
        if year is None or not this_year <= year <= this_year + 80:
            flash(f'A one-time event needs a year between {this_year} and {this_year + 80}; it was left out.', 'error')
            continue
        out.append({'label': (request.form.get(f'ev_label_{row}') or '').strip()[:60] or 'One-time event',
                    'year': year, 'amount': amount})
    return sorted(out, key=lambda e: e['year'])


def _tiers(i):
    """Up to four (from age, % of pay) rows for the automatic employer contribution."""
    tiers = []
    for row in range(4):
        pct = _num(f'p{i}_tier{row}_pct')
        if pct is None:
            continue
        tiers.append([_num(f'p{i}_tier{row}_age', 0, int) or 0, pct])
    return sorted(tiers)


@bp.route('/profile', methods=['GET', 'POST'])
@login_required
def profile():
    prof = planner.load_profile()
    if request.method == 'POST':
        people = []
        for i in range(2):
            people.append({
                'name': (request.form.get(f'p{i}_name') or '').strip()[:40],
                'birth_year': _num(f'p{i}_birth_year', None, int),
                'retire_age': _num(f'p{i}_retire_age', 65, int),
                'salary': _num(f'p{i}_salary', 0),
                'k401_pct': _num(f'p{i}_k401_pct', 0),
                'roth_share': min(100, max(0, _num(f'p{i}_roth_share', 0))),
                'base_tiers': _tiers(i),
                'employer_plan': (request.form.get(f'p{i}_employer_plan')
                                  if request.form.get(f'p{i}_employer_plan') in presets.EMPLOYER_PLANS else ''),
                'match_pct': _num(f'p{i}_match_pct', 0),
                'match_up_to': _num(f'p{i}_match_up_to', 0),
                'ira': _num(f'p{i}_ira', 0),
                'ss_monthly': _num(f'p{i}_ss_monthly', 0),
                'ss_claim_age': min(70, max(62, _num(f'p{i}_ss_claim_age', 67, int))),
                'pension_monthly': _num(f'p{i}_pension_monthly', 0),
                'pt_age': _num(f'p{i}_pt_age', None, int),
                'pt_days': min(5, max(0, _num(f'p{i}_pt_days', 5))),
                'pt_extra_cost': _num(f'p{i}_pt_extra_cost', 0),
                'pre65_health': _num(f'p{i}_pre65_health', 0),
                'ira_roth': request.form.get(f'p{i}_ira_type', 'roth') != 'traditional',
                'pension_cola': request.form.get(f'p{i}_pension_cola') == 'on',
                'live_to': _num(f'p{i}_live_to', None, int),
                'birth_month': (_num(f'p{i}_birth_month', None, int)
                                if 1 <= (_num(f'p{i}_birth_month', 0, int) or 0) <= 12 else None),
            })
        this_year = date.today().year
        for p in people:
            if p['birth_year'] and not (this_year - 100 < p['birth_year'] <= this_year - 16):
                flash(f'{p["birth_year"]} is not a likely birth year.', 'error')
                return redirect(url_for('plan.profile'))
        prof['people'] = people
        # Update only this form's fields: pets and the checklist live here too
        prof['household'].update({
            'plan_to_age': min(110, max(70, _num('plan_to_age', 95, int))),
            'spending': _num('spending', None),
            'taxable_savings': _num('taxable_savings', 0),
            'hsa': _num('hsa', 0),
            'hsa_family': request.form.get('hsa_family') == 'on',
            'tax_state': request.form.get('tax_state') if request.form.get('tax_state') in ('NY', 'SC', 'other') else presets.TAX_STATE,
            'state_tax_rate': min(15.0, max(0.0, _num('state_tax_rate', 0))),
            'cars': min(6, max(0, _num('cars', 0, int))), 'car_price': _num('car_price', 0),
            'car_every': max(1, _num('car_every', 10, int)), 'car_next': max(0, _num('car_next', 0, int)),
            'car_stop_age': _num('car_stop_age', 85, int),
            'home_repairs': _num('home_repairs', 0),
            'travel': _num('travel', 0), 'travel_years': max(0, _num('travel_years', 0, int)),
            'late_care': _num('late_care', 0), 'late_care_years': max(0, _num('late_care_years', 0, int)),
            'medicare': request.form.get('medicare') == 'on',
            'medicare_extra': max(0, _num('medicare_extra', 0)),
            'aca': request.form.get('aca') == 'on',
            'events': _events(),
        })
        for k in planner.DEFAULT_ASSUMPTIONS:
            prof['assumptions'][k] = _num(f'a_{k}', planner.DEFAULT_ASSUMPTIONS[k])
        for k in planner.DEFAULT_LIMITS:
            prof['limits'][k] = _num(f'l_{k}', planner.DEFAULT_LIMITS[k], int)
        planner.save_profile(prof)
        audit('plan_profile_saved')
        db.session.commit()
        flash('Saved.', 'success')
        return redirect(url_for('plan.retirement') if planner.is_ready(prof) else url_for('plan.profile'))
    s = finance.summary()
    from .. import ai
    from ..autofill import FIELDS
    suggestion = _suggested_spending()
    household_keys = {'spending', 'taxable_savings', 'hsa', 'plan_to_age', 'cars', 'car_price', 'car_every',
                      'car_next', 'car_stop_age', 'home_repairs', 'travel', 'travel_years', 'late_care',
                      'late_care_years', 'state_tax_rate', 'medicare_extra'}
    person_keys = [k for k in FIELDS if not k.startswith(('a_', 'l_')) and k not in household_keys]
    ai_fields = [f'p{i}_{k}' for i in range(2) for k in person_keys] + [k for k in FIELDS if k not in person_keys]
    return render_template('plan/profile.html', prof=prof, employer_plans=presets.EMPLOYER_PLANS,
                           ai_fields=','.join(ai_fields) if ai.available('autofill') else '',
                           ages={i: planner.age_of(p) if p.get('birth_year') else None
                                 for i, p in enumerate(prof['people'])}, suggested_spending=suggestion[0], suggested_debt=suggestion[1], suggested_pets=suggestion[2],
                           assumptions=planner.DEFAULT_ASSUMPTIONS, limits=planner.DEFAULT_LIMITS,
                           medicare_base=round((tax.MEDICARE_PART_B + tax.MEDICARE_PART_D) * 100),
                           tax_year=tax.TAX_YEAR,
                           aca_limit=round(4 * (tax.POVERTY_LINE + tax.POVERTY_LINE_EACH_MORE) * 100))


@bp.route('/debts', methods=['GET', 'POST'])
@login_required
def debts():
    if request.method == 'POST':
        info = goals.debt_info()
        for d in goals.debts():
            apr, minimum = _num(f'apr_{d["id"]}'), _num(f'min_{d["id"]}')
            escrow = _num(f'esc_{d["id"]}') if d['kind'] == 'mortgage' else None
            if escrow is not None and minimum is not None and escrow >= minimum:
                flash(f'The escrow for {d["name"]} must be less than the whole payment.', 'error')
                escrow = None
            info[d['id']] = {'apr': apr, 'min_payment': minimum, 'escrow': escrow,
                             'paid_monthly': request.form.get(f'paid_{d["id"]}') == 'on'}
        goals.save_debt_info(info)
        audit('debt_info_saved')
        db.session.commit()
        flash('Saved.', 'success')
        return redirect(url_for('plan.debts', extra=request.form.get('extra') or 0))
    items = goals.debts()
    extra = max(0.0, request.args.get('extra', 0, type=float))
    # Payoff math uses principal + interest; escrow doesn't pay the loan down
    items = [dict(d, min_payment=d['min_payment'] - float(d.get('escrow') or 0)) if d.get('min_payment') else d
             for d in items]
    avalanche = goals.payoff(items, extra, 'avalanche')
    snowball = goals.payoff(items, extra, 'snowball')
    minimum_only = goals.payoff(items, 0, 'avalanche')
    mortgage = next((d for d in items if d['kind'] == 'mortgage' and d['apr'] and d['min_payment']
                     and not d['paid_monthly']), None)
    mvi = None
    mort_extra = request.args.get('mort_extra', 200, type=float)
    mort_return = request.args.get('mort_return', 7.0, type=float)
    if mortgage:
        pi = mortgage['min_payment'] - float(mortgage.get('escrow') or 0)
        mvi = goals.mortgage_vs_invest(mortgage['balance'], mortgage['apr'], pi, mort_extra, mort_return)
    return render_template('plan/debts.html', items=items, extra=extra, avalanche=avalanche,
                           snowball=snowball, minimum_only=minimum_only, mortgage=mortgage, mvi=mvi,
                           mort_extra=mort_extra, mort_return=mort_return)


@bp.route('/college', methods=['GET', 'POST'])
@login_required
def college():
    goal_list = goals.college_goals()
    accounts = [a for a in Account.query.filter_by(removed=False, closed=False).order_by(Account.name)
                if a.kind == '529']
    if request.method == 'POST':
        action = request.form.get('action')
        if action == 'add':
            birth = _num('birth_year', None, int)
            if not birth or not request.form.get('child'):
                flash("Enter the child's name and birth year.", 'error')
            else:
                goal_list.append({
                    'child': request.form.get('child', '').strip()[:40], 'birth_year': birth,
                    'account_id': request.form.get('account_id') or None,
                    'start_age': _num('start_age', 18, int), 'years': _num('years', 4, int),
                    'cost_per_year': _num('cost_per_year', goals.DEFAULT_COST),
                    'share': _num('share', 100), 'monthly': _num('monthly', 0)})
        elif action == 'remove':
            idx = request.form.get('index', type=int)
            if idx is not None and 0 <= idx < len(goal_list):
                goal_list.pop(idx)
        goals.save_college_goals(goal_list)
        audit('college_goals_saved')
        db.session.commit()
        return redirect(url_for('plan.college'))
    balances = {a.id: a.balance / 100 for a in accounts}
    rows = []
    for i, g in enumerate(goal_list):
        bal = balances.get(g.get('account_id'), 0)
        rows.append({'i': i, 'goal': g, 'balance': bal, 'p': goals.project_college(g, bal)})
    return render_template('plan/college.html', rows=rows, accounts=accounts, default_cost=goals.DEFAULT_COST,
                           growth=goals.COLLEGE_COST_GROWTH)


@bp.route('/household', methods=['GET', 'POST'])
@login_required
def household():
    from .. import household as hh_mod
    prof = planner.load_profile()
    hh = prof['household']
    members = hh.setdefault('members', [])
    critical = hh.setdefault('critical', {})
    people = planner.active_people(prof) or [dict(planner.PERSON_DEFAULTS, name='You')]
    if request.method == 'POST':
        action = request.form.get('action')
        this_year = date.today().year
        if action == 'add_pet':
            name = (request.form.get('name') or '').strip()[:40]
            age = _num('age', None, int)
            if not name or age is None or not 0 <= age <= 35:
                flash('Enter a name and an age.', 'error')
                return redirect(url_for('plan.household'))
            members.append({'name': name, 'kind': request.form.get('kind') if request.form.get('kind') in ('dog', 'cat', 'other') else 'dog',
                            'birth_year': this_year - age, 'weight_lb': _num('weight_lb', None),
                            'annual_cost': _num('annual_cost', None),
                            'notes': (request.form.get('notes') or '').strip()[:200]})
            audit('household_pet_added', name)
        elif action == 'update_pets':
            for i, m in enumerate(members):
                age = _num(f'age_{i}', None, int)
                if age is not None and 0 <= age <= 35:
                    m['birth_year'] = this_year - age
                m['weight_lb'] = _num(f'weight_{i}', m.get('weight_lb'))
                m['annual_cost'] = _num(f'cost_{i}', None)
                m['notes'] = (request.form.get(f'notes_{i}') or '').strip()[:200]
            hh['pets_in_retirement'] = _num('pets_in_retirement', 0) or 0
            audit('household_pets_updated')
        elif action == 'remove_pet':
            idx = request.form.get('index', type=int)
            if idx is not None and 0 <= idx < len(members):
                audit('household_pet_removed', members[idx].get('name'))
                members.pop(idx)
        elif action == 'checklist':
            keys = [f'p{i}_{k}' for i in range(len(people)) for k, _, _ in hh_mod.PERSON_ITEMS]
            keys += [k for k, _, _ in hh_mod.HOUSEHOLD_ITEMS]
            for k in keys:
                critical[k] = request.form.get(k) == 'on'
            for i in range(len(people)):
                critical[f'p{i}_life_amount'] = _num(f'p{i}_life_amount', None)
            critical['reviewed'] = date.today().isoformat()
            audit('household_checklist_saved')
        planner.save_profile(prof)
        db.session.commit()
        flash('Saved.', 'success')
        return redirect(url_for('plan.household'))
    summary = hh_mod.summary(members)
    spent = hh_mod.pet_spending()
    s = finance.summary()
    done, total = hh_mod.checklist_status(critical, people)
    return render_template('plan/household.html', members=members, summary=summary, spent=spent,
                           people=people, critical=critical, person_items=hh_mod.PERSON_ITEMS,
                           household_items=hh_mod.HOUSEHOLD_ITEMS, done=done, total=total,
                           cash=s['cash'] / 100, months=s['emergency_months'],
                           monthly_spend=s['avg_monthly_spending'] / 100,
                           pets_in_retirement=hh.get('pets_in_retirement') or 0)


@bp.route('/autofill', methods=['POST'])
@login_required
def autofill():
    """✨ Suggest one field's value. JSON in: {field, values}; JSON out."""
    from .. import ai
    from .. import autofill as af
    body = request.get_json(silent=True) or {}
    field = str(body.get('field') or '')[:40]
    values = body.get('values') if isinstance(body.get('values'), dict) else {}
    values = {str(k)[:40]: str(v)[:60] for k, v in list(values.items())[:120]}
    if not ai.available('autofill'):
        return jsonify(error='Suggestions are turned off (Settings → Claude).'), 400
    if not af.supported(field):
        return jsonify(error="There's no suggestion for that field."), 400
    try:
        result = af.suggest(field, values, current_user._get_current_object())
    except (ai.AIError, af.AutofillError) as e:
        return jsonify(error=str(e)), 400
    audit('claude_autofill', field)
    db.session.commit()
    return jsonify(result)
