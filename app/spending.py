"""Spending explorer: where the money went over a chosen period, by category
group, then by category in a group, then by merchant in a category, for
everyone or one person (by who owns the account).

Colors follow the thing, not its rank this period: the 7 biggest groups (or
categories, or merchants) over all time each keep one series color, and the
rest share "Other", so changing the period or person never repaints a bar.
"""
import json
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta

from .crypto import get_setting, set_setting
from .extensions import db
from .finance import _spending_rows, add_months, data_start, month_end, month_key, month_start
from .models import Account, Category, CategoryGroup

SLOTS = 7          # series colors for named things; the 8th look is "Other"
DONUT_PARTS = 5    # a donut reads at a glance only with a few parts (+ Other)
MAX_PINS = 6

PERIODS = [('this', 'This month'), ('last', 'Past month'), ('6', 'Past 6 months'), ('12', 'Past 12 months'),
           ('all', 'All time'), ('custom', 'Dates…')]
VIEWS = [('share', 'Share'), ('donut', 'Donut'), ('stacked', 'Over time'), ('lines', 'Trend lines'),
         ('compare', 'Vs. before')]


@dataclass
class Period:
    key: str
    start: date
    end: date
    label: str
    prev_start: date = None
    prev_end: date = None
    history_start: date = None  # the earliest purchase the app knows about

    @property
    def prev_partial(self):
        """The period before starts earlier than the history does, so its total is too low."""
        return bool(self.prev_start and self.history_start and self.prev_start < self.history_start)

    @property
    def months(self):
        out, m = [], month_start(self.start)
        while m <= self.end:
            out.append(m)
            m = add_months(m, 1)
        return out


def period(key, start=None, end=None, today=None):
    p = _period(key, start, end, today)
    p.history_start = data_start()
    return p


def _period(key, start=None, end=None, today=None):
    today = today or date.today()
    this = month_start(today)
    first = data_start() or this
    if key == 'this':
        p = Period(key, this, today, f'{today:%B} so far')
        p.prev_start = add_months(this, -1)
        p.prev_end = min(month_end(p.prev_start), p.prev_start + (today - this))  # same days last month
        return p
    if key in ('last', '6', '12'):
        n = 1 if key == 'last' else int(key)
        s, e = add_months(this, -n), this - timedelta(days=1)
        label = f'{s:%B %Y}' if n == 1 else f'{s:%b %Y} – {e:%b %Y}'
        return Period(key, s, e, label, add_months(s, -n), s - timedelta(days=1))
    if key == 'all':
        return Period(key, first, today, f'Since {first:%b %d, %Y}')
    # custom dates, or anything unknown: a span of days, compared with the span before it
    try:
        s, e = date.fromisoformat(start or ''), date.fromisoformat(end or '')
    except ValueError:
        return _period('12', today=today)
    s, e = min(s, e), min(max(s, e), today)
    days = (e - s).days + 1
    return Period('custom', s, e, f'{s:%b %d, %Y} – {e:%b %d, %Y}', s - timedelta(days=days), s - timedelta(days=1))


def owners():
    """[(value, label)] for the person filter: whoever owns a spending account."""
    from .finance import budget_account_ids
    budget = budget_account_ids()
    names = sorted({(a.owner or 'joint') for a in Account.query.all() if a.id in budget},
                   key=lambda o: (o == 'joint', o.lower()))
    return [('', 'Everyone')] + [(o, 'Joint' if o == 'joint' else o) for o in names]


# --- the numbers ------------------------------------------------------------------

@dataclass
class Level:
    """Where you are: all groups, one group's categories, or one category's merchants."""
    kind: str            # groups / categories / merchants
    group: object = None
    category: object = None  # a Category, or 'none' for uncategorized
    crumbs: list = field(default_factory=list)


def level(group_id=None, category_id=None):
    if category_id:
        if category_id == 'none':
            return Level('merchants', None, 'none', [('Uncategorized', None)])
        cat = db.session.get(Category, category_id)
        if cat is not None and not cat.is_income:
            grp = cat.group
            return Level('merchants', grp, cat, [(grp.name if grp else 'No group', {'group': grp.id} if grp else None),
                                                 (cat.name, None)])
    if group_id:
        grp = db.session.get(CategoryGroup, group_id)
        if grp is not None and not grp.is_income:
            return Level('categories', grp, None, [(grp.name, None)])
    return Level('groups')


def _key(lv, t, c):
    """The bar this purchase belongs to at this level (None = not in this view)."""
    if lv.kind == 'groups':
        return (c.group_id or 'nogroup') if c else 'none'
    if lv.kind == 'categories':
        return c.id if (c and c.group_id == lv.group.id) else None
    if lv.category == 'none':
        return (t.payee_name or t.imported_payee or 'Unknown') if c is None else None
    return (t.payee_name or t.imported_payee or 'Unknown') if (c and c.id == lv.category.id) else None


def _totals(lv, start, end, who, by_month=False):
    accounts = {a.id: (a.owner or 'joint') for a in Account.query.all()}
    totals = defaultdict(int)
    months = defaultdict(lambda: defaultdict(int))
    for t, c in _spending_rows(start, end):
        if who and accounts.get(t.account_id) != who:
            continue
        k = _key(lv, t, c)
        if k is None:
            continue
        totals[k] -= t.amount  # spent is positive; refunds count against it
        if by_month:
            months[k][month_key(t.date)] -= t.amount
    return totals, months


def _names(lv, keys):
    if lv.kind == 'merchants':
        return {k: k for k in keys}
    if lv.kind == 'categories':
        return {c.id: c.name for c in Category.query.filter(Category.id.in_(list(keys)))}
    names = {g.id: g.name for g in CategoryGroup.query.filter(CategoryGroup.id.in_(list(keys)))}
    names.update({'none': 'Uncategorized', 'nogroup': 'No group'})
    return names


def _slots(lv):
    """Stable colors: the SLOTS biggest at this level over all time (everyone)."""
    totals, _ = _totals(lv, date(2000, 1, 1), date.today(), None)
    ranked = sorted((k for k, v in totals.items() if v > 0), key=lambda k: -totals[k])
    return {k: f's{i + 1}' for i, k in enumerate(ranked[:SLOTS])}


def explore(per, lv, who=''):
    """Everything the page and its charts need."""
    totals, months = _totals(lv, per.start, per.end, who, by_month=True)
    prev = {}
    if per.prev_start:
        prev, _ = _totals(lv, per.prev_start, per.prev_end, who)
    slots = _slots(lv)
    names = _names(lv, set(totals) | set(prev))
    month_keys = [month_key(m) for m in per.months]
    grand = sum(v for v in totals.values() if v > 0)
    rows = []
    for k, v in totals.items():
        if v == 0 and not prev.get(k):
            continue
        rows.append({'key': k, 'name': names.get(k, k), 'total': v, 'slot': slots.get(k, 'other'),
                     'share': v / grand if grand and v > 0 else 0,
                     'prev': prev.get(k, 0) if per.prev_start else None,
                     'monthly': [months[k].get(m, 0) for m in month_keys]})
    for k, v in prev.items():  # spent before, nothing now
        if k not in totals and v:
            rows.append({'key': k, 'name': names.get(k, k), 'total': 0, 'slot': slots.get(k, 'other'), 'share': 0,
                         'prev': v, 'monthly': [0] * len(month_keys)})
    rows.sort(key=lambda r: (-r['total'], r['name'].lower()))
    for r in rows:
        r['change'] = (r['total'] - r['prev']) if r['prev'] is not None else None
        r['link'] = _drill(lv, r['key'])

    # Chart series: the named colors present, then everything else as Other
    named = [r for r in rows if r['slot'] != 'other']
    named.sort(key=lambda r: int(r['slot'][1:]))
    rest = [r for r in rows if r['slot'] == 'other']
    series = [{'key': r['key'], 'name': r['name'], 'cls': r['slot'], 'total': r['total'], 'monthly': r['monthly']}
              for r in named]
    if rest:
        series.append({'name': 'Other', 'cls': 'other', 'total': sum(r['total'] for r in rest),
                       'monthly': [sum(r['monthly'][i] for r in rest) for i in range(len(month_keys))]})
    prev_total = sum(v for v in prev.values()) if per.prev_start else None
    return {'rows': rows, 'series': series, 'grand': grand, 'net': sum(totals.values()),
            'prev_total': prev_total, 'months': per.months, 'level': lv}


def _drill(lv, key):
    if lv.kind == 'groups':
        return {'category': 'none'} if key == 'none' else (None if key == 'nogroup' else {'group': key})
    if lv.kind == 'categories':
        return {'category': key}
    return None


def donut_series(series):
    """The DONUT_PARTS biggest named parts this period, the rest folded into Other."""
    parts = sorted((s for s in series if s['cls'] != 'other' and s['total'] > 0), key=lambda s: -s['total'])
    keep, fold = parts[:DONUT_PARTS], parts[DONUT_PARTS:]
    other = sum(s['total'] for s in fold) + sum(max(s['total'], 0) for s in series if s['cls'] == 'other')
    return keep + ([{'name': 'Other', 'cls': 'other', 'total': other}] if other > 0 else [])


# --- pinned to the dashboard --------------------------------------------------------

PIN_FIELDS = ('view', 'period', 'start', 'end', 'group', 'category', 'who')


def pins(user):
    try:
        data = json.loads(get_setting(f'spending_pins:{user.id}') or '[]')
    except ValueError:
        return []
    return [p for p in data if isinstance(p, dict)][:MAX_PINS]


def pin(user, params, title):
    current = pins(user)
    if len(current) >= MAX_PINS:
        return False
    entry = {k: str(params.get(k) or '')[:40] for k in PIN_FIELDS}
    entry['title'] = (title or '').strip()[:60] or 'Spending'
    set_setting(f'spending_pins:{user.id}', json.dumps(current + [entry]))
    return True


def unpin(user, index):
    current = pins(user)
    if 0 <= index < len(current):
        current.pop(index)
        set_setting(f'spending_pins:{user.id}', json.dumps(current))
