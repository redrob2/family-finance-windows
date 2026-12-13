"""✨ Suggest a value for a planning field.

Claude gets the household snapshot (as for questions), what's typed on the
form right now (saved or not), and what the field means. For facts that
change each year (IRS limits, insurance prices) it may search the web, with
general terms only. The answer is a suggestion with an explanation; nothing
is filled in until someone clicks "Use this".
"""
import re

from . import ai, planner, presets

# field (without the p0_/p1_ prefix): (label, unit, what it means / how to think about it)
FIELDS = {
    'retire_age': ('Retirement age', 'age', 'The age this person plans to stop working. Consider Social Security '
                   '(62-70), Medicare at 65, and the household plan.'),
    'salary': ('Salary', '$/yr', 'Current gross yearly pay. Infer from paycheck deposits in the snapshot if you can; '
               'take-home pay is lower than gross because of taxes and 401(k) contributions.'),
    'k401_pct': ('401(k) contribution', '% of pay', "This person's own contribution. At least enough to get the full "
                 'employer match; the IRS yearly limit caps it.'),
    'roth_share': ('Share of 401(k) going to Roth', '%', 'Roth = taxed now, tax-free later; traditional = deducted now, '
                   'taxed later. Depends on tax bracket now vs. expected in retirement.'),
    'match_pct': ('Employer match rate', '% of contributions', 'How much the employer adds per dollar contributed.'),
    'match_up_to': ('Employer match limit', '% of pay', 'Pay percentage up to which contributions are matched.'),
    'ira': ('IRA / Roth IRA contributions', '$/yr', 'Yearly IRA or Roth IRA savings; the IRS limit caps it (Roth IRA '
            'has income limits; a "backdoor" Roth exists for high earners).'),
    'ss_monthly': ('Social Security benefit at 67', '$/month (today\'s dollars)',
                   'Estimated monthly benefit at full retirement age. Best source: ssa.gov my Social Security. '
                   'Without it, estimate from salary and age with the benefit formula and say it is rough.'),
    'ss_claim_age': ('Age to start Social Security', 'age', '62-70. Waiting raises the benefit ~8%/yr after 67; '
                     'health, other income and a spouse\'s benefit matter.'),
    'pension_monthly': ('Pension', '$/month', 'Only if this person has a defined-benefit pension; otherwise 0.'),
    'pt_age': ('Age to go part-time', 'age', 'Only if they plan to; leave empty otherwise.'),
    'pt_days': ('Days a week while part-time', 'days of 5', ''),
    'pt_extra_cost': ('Extra yearly costs while part-time', '$/yr', 'Mainly health insurance if part-time loses '
                      'employer coverage (or a higher premium share), for this person.'),
    'pre65_health': ('Health insurance if retired before 65', '$/yr', 'Marketplace (ACA) or COBRA premiums plus '
                     'typical out-of-pocket costs for this person until Medicare at 65, before subsidies.'),
    'spending': ('Yearly retirement spending, not counting debt payments', '$/yr (today\'s dollars)',
                 'Base it on current spending in the snapshot, minus mortgage/loan payments (added separately until '
                 'payoff) and work costs (commuting, etc.), plus travel/hobbies and healthcare after 65 (Medicare '
                 'premiums). Keep property tax and home insurance.'),
    'taxable_savings': ('Other saving to a taxable account', '$/yr', 'Regular investing outside retirement accounts.'),
    'hsa': ('HSA contributions', '$/yr', 'Household HSA contributions; the IRS limit depends on self/family coverage.'),
    'plan_to_age': ('Plan until age', 'age', 'How long the money should last, for the younger person. Many planners '
                    'use 90-95 to be safe.'),
    'a_stock_return': ('Expected stock return after inflation', '%/yr (arithmetic mean)',
                       'Long-run planning assumption for a diversified stock portfolio.'),
    'a_stock_vol': ('Stock volatility', '% standard deviation', ''),
    'a_bond_return': ('Expected bond return after inflation', '%/yr', ''),
    'a_bond_vol': ('Bond volatility', '% standard deviation', ''),
    'a_cash_return': ('Cash return after inflation', '%/yr', ''),
    'a_tax_rate': ('Effective tax on pre-tax withdrawals in retirement', '%', 'Federal + state, as a share of the '
                   'withdrawal, for this household\'s expected retirement income.'),
    'a_work_tax_rate': ('Tax on pay', '%', 'Income + payroll taxes as a share of gross pay, for this household now.'),
    'a_stocks_at_retirement': ('Stocks once retired', '% of investments', 'Common target-date funds hold ~40-50% '
                               'stocks at retirement; depends on risk tolerance and other income.'),
    'live_to': ('Plan to age', 'age', 'How long to plan for this person. Planners often use 90-95; '
                'family history and health matter.'),
    'cars': ('Cars to replace', 'count', 'How many vehicles the household keeps replacing.'),
    'car_price': ('Cost per car after trade-in', '$ (today)', 'Typical net cost of the kind of car they buy, '
                  'from their spending history if visible.'),
    'car_every': ('Years between car replacements', 'years', ''),
    'car_next': ('Years until the next car replacement', 'years', ''),
    'car_stop_age': ('Age to stop replacing cars', 'age', ''),
    'home_repairs': ('Home repairs and upgrades beyond normal spending', '$/yr', 'A common guide is 1-2% of '
                     'the home value a year; subtract what their history already shows for home maintenance.'),
    'travel': ('Extra travel early in retirement', '$/yr', ''),
    'travel_years': ('Years of extra travel', 'years', ''),
    'late_care': ('Late-life care', '$/yr', 'Assisted living or home care costs where the household lives.'),
    'late_care_years': ('Years of late-life care', 'years', 'Typical need is 1-3 years.'),
    'state_tax_rate': ('Flat state income tax rate', '%', ''),
    'medicare_extra': ('Medicare supplement and out-of-pocket costs per person', '$/yr',
                       'On top of Part B and D premiums (added separately): a Medigap or Advantage plan '
                       'premium plus typical out-of-pocket costs for one person over 65 where the household lives.'),
    'a_flex_cut': ('Spending cut in a year after the markets fall', '%', 'How much retirement spending '
                   'could realistically be trimmed for a year; 0 if none. Often 5-15% (travel, dining out).'),
    'a_inflation': ('Inflation', '%/yr', 'Long-run assumption, e.g. the Fed target of 2% or a bit above.'),
    'a_gain_share': ('Gain share of taxable-account sales', '%', 'How much of a sale is gain vs. original cost.'),
    'a_survivor_spending': ('Household spending after one spouse dies', '% of joint spending', 'Often 70-80%.'),
    'l_total_415c': ('401(k) total contribution limit (you + employer)', '$', 'IRS 415(c) limit.'),
    'l_year': ('Year of the IRS limits', 'year', 'The current tax year.'),
    'l_k401': ('401(k) employee limit', '$', 'IRS elective deferral limit for the current year.'),
    'l_k401_catchup50': ('401(k) catch-up, age 50+', '$', ''),
    'l_k401_catchup60_63': ('401(k) catch-up, ages 60-63', '$', ''),
    'l_ira': ('IRA limit', '$', ''),
    'l_ira_catchup50': ('IRA catch-up, age 50+', '$', ''),
    'l_hsa_self': ('HSA limit, self-only', '$', ''),
    'l_hsa_family': ('HSA limit, family', '$', ''),
    'l_hsa_catchup55': ('HSA catch-up, age 55+', '$', ''),
}
# Facts that change every year: worth a web search
SEARCHABLE = {'pt_extra_cost', 'pre65_health', 'late_care', 'car_price', 'medicare_extra'} | {k for k in FIELDS if k.startswith('l_')}

SYSTEM = ai.BASE_SYSTEM + """

You are helping fill in one field of their retirement planning form. Use the
household snapshot and the form values given. If you search the web, search
only for general facts (e.g. "2027 401k contribution limit", "average ACA
premium age 60"); never put the household's names, ages, income or other
personal numbers in a search.

Reply with a short explanation (at most 80 words: what you based it on, and
what would make it more accurate), then on the last line exactly:
VALUE: <a single number, no $ or % signs or commas>
CONFIDENCE: <high|medium|low>"""


class AutofillError(Exception):
    pass


def field_key(name):
    """'p1_ss_monthly' -> ('ss_monthly', 1); 'spending' -> ('spending', None)."""
    m = re.fullmatch(r'p([01])_([a-z0-9_]+)', name or '')
    if m:
        return m.group(2), int(m.group(1))
    return name, None


def supported(name):
    key, _ = field_key(name)
    return key in FIELDS


def suggest(name, form, user):
    """Suggestion for form field `name`, given the current form values."""
    key, person = field_key(name)
    if key not in FIELDS:
        raise AutofillError("There's no suggestion for that field.")
    label, unit, guidance = FIELDS[key]
    prof = planner.load_profile()
    who = ''
    if person is not None:
        name_typed = (form.get(f'p{person}_name') or '').strip()
        who = name_typed or ('the first person' if person == 0 else 'the second person')
    # Only the form's own fields, trimmed, are passed on
    values = {k: str(v)[:40] for k, v in form.items()
              if re.fullmatch(r'(p[01]_)?[a-z0-9_]+', k) and k != 'csrf_token' and str(v).strip()}
    if prof['people'][1].get('employer_plan') or prof['people'][0].get('employer_plan'):
        values['employer_formulas'] = {p.get('name') or f'person {i + 1}': presets.EMPLOYER_PLANS[p['employer_plan']]['description']
                                       for i, p in enumerate(prof['people']) if p.get('employer_plan')}
    prompt = (f'Field: {label}' + (f' for {who}' if who else '') + f' ({unit}).\n'
              f'What it means: {guidance}\n\n'
              f'Current form values (may be unsaved): {values}\n\n'
              'Suggest a value.')
    text, sources = ai.call('autofill', [SYSTEM, ai._snapshot_block(ai.build_context())], prompt, user=user,
                            effort='medium', max_tokens=8000, web_search=key in SEARCHABLE, with_sources=True)
    return parse(text, sources)


def parse(text, sources=()):
    value = re.search(r'VALUE:\s*(-?[\d,]*\.?\d+)', text)
    if not value:
        raise AutofillError("Claude didn't give a clear number. Try again, or fill it in yourself.")
    confidence = re.search(r'CONFIDENCE:\s*(high|medium|low)', text, re.I)
    explanation = re.split(r'\n?\s*VALUE:', text)[0].strip()
    number = float(value.group(1).replace(',', ''))
    return {'value': f'{number:g}' if number != int(number) else str(int(number)),
            'explanation': explanation,
            'confidence': confidence.group(1).lower() if confidence else 'medium',
            'sources': [{'title': t, 'url': u} for t, u in sources]}
