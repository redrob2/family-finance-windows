"""Simplified household income tax: federal + state (New York or South Carolina),
in today's dollars.

Good enough for planning, not for filing. Covers:
  - federal brackets and standard deduction (married filing jointly, or single
    after a spouse dies), the extra deduction at 65+, and the temporary $6,000
    senior deduction (tax years 2025-2028)
  - how much Social Security is taxable (up to 85%, by "provisional income")
  - Social Security and Medicare payroll tax on wages
  - New York State: brackets, standard deduction, Social Security not taxed,
    and up to $20,000 a person of pension/IRA/401(k) income excluded from 59 1/2
  - South Carolina: the two rates and the income-adjusted deduction of Act 110 of
    2026, Social Security not taxed, the retirement and age-65 deductions, and
    44% of long-term gains left out
Not covered: itemized deductions, credits, the alternative minimum tax,
IRMAA Medicare surcharges, local taxes (NYC/Yonkers).

The brackets are indexed to inflation every year, so in today's dollars they
stay put. The Social Security thresholds ($32,000/$44,000) are *not* indexed,
so in today's dollars they shrink each year; callers pass the inflation
factor for that.

Figures are for tax year 2026. The New York rate schedule and standard
deductions were checked against Form IT-2105-I (2026), South Carolina's against
Act 110 of 2026 (H.4216) and S.C. Code 12-6-1150 and 12-6-1170. Check them each
year (irs.gov, tax.ny.gov, dor.sc.gov); the app raises an alert when TAX_YEAR is
behind. South Carolina's top rate drops further in years when revenue grows
enough; that isn't assumed here.
"""
from bisect import bisect_left

TAX_YEAR = 2026

FED = {
    'joint': {
        'standard': 32200, 'over65': 1650,
        'brackets': [(24800, .10), (100800, .12), (211400, .22), (403550, .24),
                     (512450, .32), (768700, .35), (float('inf'), .37)],
        'ss_base': 32000, 'ss_adjusted': 44000,
        'ltcg_zero_up_to': 98900,
    },
    'single': {
        'standard': 16100, 'over65': 2050,
        'brackets': [(12400, .10), (50400, .12), (105700, .22), (201775, .24),
                     (256225, .32), (640600, .35), (float('inf'), .37)],
        'ss_base': 25000, 'ss_adjusted': 34000,
        'ltcg_zero_up_to': 49450,
    },
}
SENIOR_DEDUCTION = 6000          # per person 65+, tax years 2025-2028
SENIOR_DEDUCTION_LAST_YEAR = 2028
LTCG_RATE = 0.15                 # above the 0% band (the 20% band is far above planning ranges)

FICA_SS_RATE, FICA_SS_WAGE_BASE = 0.062, 184500
MEDICARE_RATE = 0.0145

NY = {
    'joint': {
        'standard': 16050,
        'brackets': [(17150, .039), (23600, .044), (27900, .0515), (161550, .054),
                     (323200, .059), (2155350, .0685), (5000000, .0965),
                     (25000000, .103), (float('inf'), .109)],
    },
    'single': {
        'standard': 8000,
        'brackets': [(8500, .039), (11700, .044), (13900, .0515), (80650, .054),
                     (215400, .059), (1077550, .0685), (5000000, .0965),
                     (25000000, .103), (float('inf'), .109)],
    },
}
NY_RETIREMENT_EXCLUSION = 20000  # per person 59 1/2 or older
NY_RECAPTURE_FROM, NY_RECAPTURE_OVER = 107650, 50000

SC_BRACKETS = [(30000, .0199), (float('inf'), .0521)]   # the same single and joint
# The income-adjusted deduction (SCIAD): full up to `from` of federal adjusted
# gross income, then shrinking in a straight line to nothing `over` later
SC_DEDUCTION = {'joint': {'amount': 30000, 'from': 80000, 'over': 110000},
                'single': {'amount': 15000, 'from': 40000, 'over': 55000}}
SC_AGE65_DEDUCTION = 15000       # per person, against any income (includes the $10,000 for retirement income)
SC_RETIREMENT_DEDUCTION = 3000   # per person before 65, against retirement income
SC_GAINS_EXCLUDED = 0.44

# About what the next dollar of pay, and of long-term gains, costs in state tax
STATE_MARGINAL = {'NY': (.055, .054), 'SC': (.0521, .0521 * (1 - SC_GAINS_EXCLUDED))}


def bracket_tax(income, brackets):
    if income <= 0:
        return 0.0
    tax, lower = 0.0, 0.0
    for upper, rate in brackets:
        if income <= upper:
            return tax + (income - lower) * rate
        tax += (upper - lower) * rate
        lower = upper
    return tax


def marginal_rate(income, brackets):
    for upper, rate in brackets:
        if income <= upper:
            return rate
    return brackets[-1][1]


def ny_tax(taxable, agi, status):
    """New York tax with the "tax benefit recapture": above $107,650 of NY
    adjusted gross income, the saving from the lower brackets is taken back
    over the next $50,000 of income, bracket by bracket, until all taxable
    income is taxed at the bracket's own rate (the tax computation worksheets
    in the instructions)."""
    brackets = NY[status]['brackets']
    tax = bracket_tax(taxable, brackets)
    if agi <= NY_RECAPTURE_FROM or taxable <= 0:
        return tax
    k = next(i for i, (upper, _) in enumerate(brackets) if taxable <= upper)
    rate = brackets[k][1]
    if rate < 0.054:
        return tax
    if rate == 0.054:  # first worksheet: phase in a flat 5.4%
        return tax + (rate * taxable - tax) * min(1.0, (agi - NY_RECAPTURE_FROM) / NY_RECAPTURE_OVER)
    lower, prev_rate = brackets[k - 1]
    base = prev_rate * lower - bracket_tax(lower, brackets)      # already fully recaptured
    step = (rate - prev_rate) * lower                            # phased in over the next $50,000
    return tax + base + step * min(1.0, max(0.0, agi - lower) / NY_RECAPTURE_OVER)


def sc_tax(ordinary, gains, taxable_ss, ages, retirement_income, status, deflator=1.0):
    """South Carolina tax. The brackets follow inflation; the deductions and the
    incomes where the SCIAD shrinks are fixed in law, so in today's dollars they
    get smaller over the years (`deflator`). Social Security isn't taxed but does
    count in the federal income that shrinks the SCIAD."""
    d = SC_DEDUCTION[status]
    over = (ordinary + gains + taxable_ss) * deflator - d['from']
    sciad = d['amount'] * (1 - min(1.0, max(0.0, over / d['over'])))
    age65 = SC_AGE65_DEDUCTION * sum(1 for a in ages if a >= 65)
    under65 = min(retirement_income * deflator, SC_RETIREMENT_DEDUCTION * sum(1 for a in ages if 60 <= a < 65))
    income = ordinary + gains * (1 - SC_GAINS_EXCLUDED)
    return bracket_tax(max(0.0, income - (sciad + age65 + under65) / deflator), SC_BRACKETS)


def taxable_social_security(ss, other_income, status, deflator=1.0):
    """Taxable part of Social Security. `deflator` = (1 + inflation)^years, to
    turn the unindexed thresholds into today's dollars."""
    if ss <= 0:
        return 0.0
    f = FED[status]
    base, adjusted = f['ss_base'] / deflator, f['ss_adjusted'] / deflator
    provisional = other_income + 0.5 * ss
    if provisional <= base:
        return 0.0
    if provisional <= adjusted:
        return min(0.5 * (provisional - base), 0.5 * ss)
    return min(0.85 * ss, 0.85 * (provisional - adjusted) + min(0.5 * ss, 0.5 * (adjusted - base)))


def income_tax(ordinary, ss=0.0, gains=0.0, ages=(), retirement_income=0.0, status='joint',
               state='NY', year=TAX_YEAR, deflator=1.0, flat_state_rate=0.0):
    """Federal + state income tax for a year.

    ordinary          wages (after pre-tax 401k/HSA), pension, pre-tax withdrawals
    ss                Social Security received
    gains             long-term capital gains (from selling taxable investments)
    ages              ages of the people on the return (for 65+ deductions, state exclusions)
    retirement_income the part of `ordinary` that is pension/IRA/401(k) money (state exclusions)
    state             NY, SC, or anything else for flat_state_rate
    """
    f = FED[status]
    taxable_ss = taxable_social_security(ss, ordinary + gains, status, deflator)
    deduction = f['standard'] + f['over65'] * sum(1 for a in ages if a >= 65)
    if year <= SENIOR_DEDUCTION_LAST_YEAR:
        deduction += SENIOR_DEDUCTION * sum(1 for a in ages if a >= 65)
    ordinary_taxable = max(0.0, ordinary + taxable_ss - deduction)
    federal = bracket_tax(ordinary_taxable, f['brackets'])
    # Gains stack on top of ordinary income; 0% up to the threshold, then 15%
    zero_room = max(0.0, f['ltcg_zero_up_to'] - ordinary_taxable)
    federal += max(0.0, gains - zero_room) * LTCG_RATE

    if state == 'NY':
        n = NY[status]
        exclusion = min(retirement_income, NY_RETIREMENT_EXCLUSION * sum(1 for a in ages if a >= 60))
        ny_income = max(0.0, ordinary + gains - exclusion - n['standard'])  # NY doesn't tax Social Security
        state_tax = ny_tax(ny_income, max(0.0, ordinary + gains - exclusion), status)
    elif state == 'SC':
        state_tax = sc_tax(ordinary, gains, taxable_ss, ages, retirement_income, status, deflator)
    else:
        state_tax = max(0.0, ordinary + gains) * flat_state_rate
    return federal + state_tax


# --- health costs that depend on income ------------------------------------------
# 2026 figures (cms.gov, healthcare.gov); they are indexed, so they stay put in
# today's dollars. Check them each year with the brackets above.
MEDICARE_PART_B = 202.90 * 12      # standard premium, per person per year
MEDICARE_PART_D = 38.99 * 12       # national base premium; plans vary
# IRMAA: extra Part B + Part D premium per person per year once income passes
# each threshold (single, joint, extra). Uses the same year's income; the real
# rule looks back two years.
IRMAA = [(109000, 218000, (81.20 + 14.50) * 12), (137000, 274000, (202.90 + 37.50) * 12),
         (171000, 342000, (324.60 + 60.40) * 12), (205000, 410000, (446.30 + 83.30) * 12),
         (500000, 750000, (487.00 + 91.00) * 12)]

# ACA marketplace: what a household is expected to pay toward the benchmark
# premium, as a share of income, by income as a multiple of the poverty line.
# No help above 4x the poverty line (the 2021-2025 extension has ended).
POVERTY_LINE, POVERTY_LINE_EACH_MORE = 15650, 5500
ACA_SHARE = [(1.33, .0210), (1.50, .0419), (2.00, .0660), (2.50, .0844), (3.00, .0996), (4.00, .0996)]


def irmaa(income, status, people):
    """Medicare income surcharge for `people` enrollees (0 below the first threshold)."""
    if people <= 0:
        return 0.0
    extra = 0.0
    for single, joint, amount in IRMAA:
        if income > (joint if status == 'joint' else single):
            extra = amount
    return extra * people


def aca_premium(premium, income, household):
    """What the household pays of a marketplace premium after the premium tax
    credit: at most a set share of income, and all of it above 4x poverty."""
    if premium <= 0:
        return 0.0
    line = POVERTY_LINE + POVERTY_LINE_EACH_MORE * (max(household, 1) - 1)
    ratio = max(income, 0.0) / line
    if ratio > 4.0:
        return premium
    lower_ratio, lower_share = 0.0, ACA_SHARE[0][1]
    share = ACA_SHARE[-1][1]
    for upper_ratio, upper_share in ACA_SHARE:
        if ratio <= upper_ratio:
            span = upper_ratio - lower_ratio
            share = lower_share + (upper_share - lower_share) * (ratio - lower_ratio) / span if span else upper_share
            break
        lower_ratio, lower_share = upper_ratio, upper_share
    return min(premium, share * max(income, 0.0))


def payroll_tax(wages):
    """Employee Social Security + Medicare tax on one person's wages."""
    return min(wages, FICA_SS_WAGE_BASE) * FICA_SS_RATE + wages * MEDICARE_RATE


class WithdrawalTable:
    """Net cash from withdrawing W pre-tax dollars in a given year, given the
    year's other income; inverted by interpolation so the simulation can ask
    "how much must come out of the 401(k)/IRA to net this much?" quickly."""

    def __init__(self, tax_fn, step=1000.0, limit=600000.0):
        self.base = tax_fn(0.0)
        self.w = [i * step for i in range(int(limit / step) + 1)]
        self.net = [w - (tax_fn(w) - self.base) for w in self.w]
        # Income cliffs (Medicare surcharges, losing the ACA credit) can make the
        # net dip as the withdrawal grows; `best` is the most net reachable up to
        # each step, so the lookup finds the smallest withdrawal that is enough
        self.best, top = [], float('-inf')
        for v in self.net:
            top = max(top, v)
            self.best.append(top)

    def net_of(self, w):
        i = min(int(w // (self.w[1] - self.w[0])), len(self.w) - 2)
        w0, w1 = self.w[i], self.w[i + 1]
        n0, n1 = self.net[i], self.net[i + 1]
        return n0 + (n1 - n0) * (w - w0) / (w1 - w0)

    def gross_for(self, net):
        if net <= 0:
            return 0.0
        i = bisect_left(self.best, net)
        if i >= len(self.net):
            return self.w[-1] + (net - self.net[-1]) / 0.6  # beyond the table: assume ~40% marginal
        if i == 0:
            return 0.0
        w0, w1 = self.w[i - 1], self.w[i]
        n0, n1 = self.net[i - 1], self.net[i]
        if n1 <= n0 or net <= n0:   # just past a cliff: the next step is the first that is enough
            return w1
        return w0 + (w1 - w0) * (net - n0) / (n1 - n0)
