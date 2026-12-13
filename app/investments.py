"""Investment math: allocation, fees, drift from your target, and findings.

Everything here is arithmetic on your own holdings plus widely used rules of
thumb. It explains trade-offs; it doesn't pick investments for you.
"""
import json
from collections import defaultdict
from dataclasses import dataclass, field

from .crypto import get_setting
from .funds import CLASSES, fund_table, info_for, mix_of
from .models import ASSET_CLASSES, Account, Holding

CLASS_LABELS = dict(ASSET_CLASSES)
INVEST_KINDS = ('401k', 'ira', 'roth', 'hsa', 'brokerage', '529')
TAX_TYPE = {'401k': 'tax-deferred', 'ira': 'tax-deferred', 'roth': 'tax-free', 'hsa': 'tax-free',
            '529': 'tax-free', 'brokerage': 'taxable'}
ASSUMED_RETURN = 0.06   # yearly, before fees; used only to show what fees cost over time
LOW_COST_ER = 0.05      # % a broad index fund typically charges


@dataclass
class Position:
    holding: Holding
    account: Account
    info: object
    known: bool
    mix: dict
    value: int

    @property
    def er(self):
        return self.info.expense_ratio

    @property
    def yearly_fee(self):
        return round(self.value * (self.er or 0) / 100)

    @property
    def gain(self):
        if self.holding.cost_basis is None:
            return None
        return self.value - self.holding.cost_basis

    @property
    def tax_type(self):
        return TAX_TYPE.get(self.account.kind, 'taxable') if self.account else 'taxable'


@dataclass
class Portfolio:
    positions: list
    accounts: list            # investment accounts (Actual)
    uncovered: dict           # account id -> balance with no holdings known
    by_class: dict = field(default_factory=dict)
    total: int = 0

    @property
    def covered(self):
        return sum(p.value for p in self.positions)

    @property
    def coverage(self):
        whole = self.covered + sum(self.uncovered.values())
        return self.covered / whole if whole > 0 else None

    @property
    def weighted_er(self):
        known = [p for p in self.positions if p.er is not None]
        value = sum(p.value for p in known)
        return sum(p.value * p.er for p in known) / value if value else None

    @property
    def yearly_fees(self):
        return sum(p.yearly_fee for p in self.positions)


def build():
    table = fund_table()
    accounts = [a for a in Account.query.filter_by(removed=False, closed=False)
                if a.kind in INVEST_KINDS]
    by_id = {a.id: a for a in accounts}
    positions = []
    for h in Holding.query.all():
        acct = by_id.get(h.account_id)
        if acct is None:
            continue
        info, known = info_for(h, table)
        positions.append(Position(h, acct, info, known, mix_of(info), h.market_value))
    held = {p.account.id for p in positions}
    uncovered = {a.id: a.balance for a in accounts if a.id not in held and a.balance > 0}
    pf = Portfolio(positions, accounts, uncovered)
    by_class = defaultdict(float)
    for p in positions:
        for cls, pct in p.mix.items():
            by_class[cls] += p.value * pct / 100
    pf.by_class = {k: round(v) for k, v in by_class.items()}
    pf.total = sum(pf.by_class.values())
    return pf


# --- target and drift -------------------------------------------------------

def get_target():
    try:
        target = json.loads(get_setting('target_allocation') or '{}')
    except ValueError:
        return {}
    return {k: float(v) for k, v in target.items() if k in CLASSES and float(v) > 0}


def drift(pf, target):
    """Rows of current vs. target, with the dollars to move to get back on target."""
    rows = []
    for cls, label in ASSET_CLASSES:
        current = pf.by_class.get(cls, 0)
        if not current and not target.get(cls):
            continue
        cur_pct = current * 100 / pf.total if pf.total else 0
        # With a target set, a class left out of it is meant to be 0%
        tgt_pct = target.get(cls, 0.0) if target else None
        move = round(pf.total * tgt_pct / 100 - current) if tgt_pct is not None else None
        rows.append({'cls': cls, 'label': label, 'value': current, 'pct': cur_pct,
                     'target': tgt_pct, 'diff': (cur_pct - tgt_pct) if tgt_pct is not None else None,
                     'move': move})
    return rows


def max_drift(rows):
    diffs = [abs(r['diff']) for r in rows if r['diff'] is not None]
    return max(diffs) if diffs else None


# --- fees -------------------------------------------------------------------

def fee_drag(value, er, years=30, r=ASSUMED_RETURN):
    """How much smaller `value` grows over `years` with this yearly fee than
    with none (no new contributions)."""
    return round(value * ((1 + r) ** years - (1 + r - er / 100) ** years))


def costly_funds(pf, threshold=0.25):
    out = []
    for p in pf.positions:
        # A money market's fee is netted out of the interest it pays; the
        # uninvested-cash finding covers those instead
        if p.mix.get('cash', 0) >= 50:
            continue
        if p.er is not None and p.er >= threshold and p.value >= 100000:
            saving = round(p.value * (p.er - LOW_COST_ER) / 100)
            out.append({'pos': p, 'saving': saving, 'drag': fee_drag(p.value, p.er - LOW_COST_ER)})
    out.sort(key=lambda x: -x['saving'])
    return out


# --- findings -----------------------------------------------------------------

def findings(pf, target=None):
    """Plain-language observations, most valuable first. Each is a dict with
    kind, title, detail, value (cents, for ordering) and key (stable id)."""
    from .filters import money
    out = []
    total = pf.total or 0

    for c in costly_funds(pf):
        p = c['pos']
        out.append({
            'kind': 'high_fee', 'key': f'fee:{p.holding.key}:{p.account.id}', 'value': c['saving'],
            'title': f'{p.info.name or p.holding.key} charges {p.er:.2f}% a year',
            'detail': (f'{money(p.yearly_fee, False)} a year on {money(p.value, False)} in {p.account.name}. '
                       f'Broad index funds covering the same kind of investment often cost {LOW_COST_ER:.2f}% or less: '
                       f'about {money(c["saving"], False)} a year less, roughly {money(c["drag"], False)} over 30 years '
                       f'at {ASSUMED_RETURN * 100:.0f}% growth. In a workplace plan, check which lower-cost funds it offers.')})

    if total > 0:
        for p in pf.positions:
            share = p.value / total
            if p.info.single_stock and share >= 0.10:
                out.append({
                    'kind': 'concentration', 'key': f'conc:{p.holding.key}', 'value': p.value,
                    'title': f'{share * 100:.0f}% of investments are in one stock ({p.holding.key})',
                    'detail': ('A single company can fall a lot further than the market as a whole. '
                               'A common guideline is to keep any one stock (including an employer\'s) '
                               'to 5-10% of investments.')})

    cash_by_acct = defaultdict(int)
    value_by_acct = defaultdict(int)
    for p in pf.positions:
        value_by_acct[p.account.id] += p.value
        cash_by_acct[p.account.id] += round(p.value * p.mix.get('cash', 0) / 100)
    for acct in pf.accounts:
        cash, value = cash_by_acct.get(acct.id, 0), value_by_acct.get(acct.id, 0)
        if value and cash >= 100000 and cash / value >= 0.05 and acct.kind != '529':
            out.append({
                'kind': 'invest_cash', 'key': f'cash:{acct.id}', 'value': cash,
                'title': f'{money(cash, False)} is sitting in cash in {acct.name}',
                'detail': (f'That is {cash * 100 / value:.0f}% of the account. Contributions sometimes land in the '
                           'cash or money-market position and never get invested; check that this is on purpose.')})

    taxable_bonds = sum(round(p.value * (p.mix.get('bond', 0) + p.mix.get('real_estate', 0)) / 100)
                        for p in pf.positions if p.tax_type == 'taxable')
    sheltered_stocks = sum(round(p.value * (p.mix.get('us', 0) + p.mix.get('intl', 0)) / 100)
                           for p in pf.positions if p.tax_type != 'taxable')
    if taxable_bonds >= 500000 and sheltered_stocks >= taxable_bonds:
        out.append({
            'kind': 'location', 'key': 'location', 'value': taxable_bonds // 10,
            'title': f'{money(taxable_bonds, False)} of bonds/REITs are in a taxable account',
            'detail': ('Bond interest and REIT dividends are taxed every year as ordinary income. With stocks in your '
                       'retirement accounts, swapping (bonds inside the 401k/IRA, stocks in the taxable account) can keep '
                       'the same overall mix and lower the yearly tax bill. Selling in a taxable account can trigger tax, '
                       'so this is usually done with new money or inside the retirement accounts.')})

    for p in pf.positions:
        gain = p.gain
        if p.tax_type == 'taxable' and gain is not None and gain <= -50000:
            out.append({
                'kind': 'tlh', 'key': f'tlh:{p.holding.key}:{p.account.id}', 'value': -gain // 4,
                'title': f'{p.holding.key} is down {money(-gain, False)} in {p.account.name}',
                'detail': ('Selling at a loss and buying a similar (not identical) fund keeps you invested and the '
                           'loss can offset gains, plus up to $3,000 a year of income. Avoid buying the same or a '
                           '"substantially identical" fund within 30 days before or after (the wash-sale rule), '
                           'including in an IRA.')})

    if target:
        rows = drift(pf, target)
        worst = max_drift(rows)
        if worst is not None and worst >= 5:
            biggest = max((r for r in rows if r['diff'] is not None), key=lambda r: abs(r['diff']))
            out.append({
                'kind': 'drift', 'key': 'drift', 'value': abs(biggest['move'] or 0) // 20,
                'title': f'{biggest["label"]} is {abs(biggest["diff"]):.0f} points '
                         f'{"over" if biggest["diff"] > 0 else "under"} your target',
                'detail': ('See the rebalancing plan below. Rebalancing inside 401k/IRA/HSA accounts, or by '
                           'directing new contributions, avoids selling in a taxable account.')})

    if pf.coverage is not None and pf.coverage < 0.9:
        missing = sum(pf.uncovered.values())
        out.append({
            'kind': 'coverage', 'key': 'coverage', 'value': 0,
            'title': f'Holdings unknown for {money(missing, False)} of investments',
            'detail': ('Those accounts show a balance but not what they hold, so the numbers above leave them out. '
                       'Upload a positions CSV or add holdings by hand under Holdings.')})
    out.sort(key=lambda f: -f['value'])
    return out


def rebalance_plan(pf, target):
    """Moves to reach the target, preferring tax-sheltered accounts."""
    rows = [r for r in drift(pf, target) if r['move']]
    sells = [r for r in rows if r['move'] < 0]
    buys = [r for r in rows if r['move'] > 0]
    sheltered = sum(p.value for p in pf.positions if p.tax_type != 'taxable')
    return {'sells': sells, 'buys': buys,
            'moved': sum(r['move'] for r in buys),
            'fits_sheltered': sum(r['move'] for r in buys) <= sheltered}
