"""Tags and the year-end summary.

Tags are written in Actual, in a transaction's notes: "#vacation", "#dogs".
Actual shows them as tags; here they get totals across categories. A tag on
a split transaction's notes counts for all of its parts.

The year-end summary gathers what tax time asks for: charitable giving,
medical costs, and money put into HSA, retirement and 529 accounts.
"""
import json
import re
from collections import defaultdict
from datetime import date

from .crypto import get_setting, set_setting
from .extensions import db
from .finance import _spending_rows
from .models import Account, Category, CategoryGroup, Transaction

TAG = re.compile(r'(?<![\w&/])#([A-Za-z][\w-]{0,39})')


def tags_in(text):
    return {m.lower() for m in TAG.findall(text or '')}


def _tagged(start, end):
    """(transaction, category, tags) for purchases with at least one tag."""
    rows = list(_spending_rows(start, end))
    parents = {t.parent_id for t, _ in rows if t.parent_id}
    parent_notes = {}
    if parents:
        parent_notes = {p.id: p.notes for p in Transaction.query.filter(Transaction.id.in_(parents))}
    for t, c in rows:
        tags = tags_in(t.notes) | tags_in(parent_notes.get(t.parent_id))
        if tags:
            yield t, c, tags


def tag_totals(start, end):
    """Per tag: spent (refunds subtracted), number of purchases, first and last date."""
    out = {}
    for t, _, tags in _tagged(start, end):
        for tag in tags:
            r = out.setdefault(tag, {'tag': tag, 'spent': 0, 'count': 0, 'first': t.date, 'last': t.date})
            r['spent'] -= t.amount
            r['count'] += 1
            r['first'], r['last'] = min(r['first'], t.date), max(r['last'], t.date)
    return sorted(out.values(), key=lambda r: -r['spent'])


def tag_detail(tag, start, end):
    """One tag: its purchases, and totals by category."""
    tag = tag.lower()
    groups = {g.id: g.name for g in CategoryGroup.query.all()}
    txns, by_cat = [], defaultdict(int)
    for t, c, tags in _tagged(start, end):
        if tag not in tags:
            continue
        label = (f'{groups[c.group_id]}: {c.name}' if c and c.group_id in groups else c.name) if c else 'Uncategorized'
        txns.append({'t': t, 'category': label})
        by_cat[label] -= t.amount
    txns.sort(key=lambda r: (r['t'].date, r['t'].id), reverse=True)
    return txns, sorted(by_cat.items(), key=lambda kv: -kv[1])


# --- year-end summary ---------------------------------------------------------------

KINDS = {
    'charity': ('Charitable giving',
                r'charit|donat|giving|tithe|church|non-?profit',
                None),
    'medical': ('Medical costs',
                r'medical|health|doctor|dental|dentist|pharmacy|prescription|vision|optical|optometr|'
                r'hospital|copay|therap|clinic',
                r'\bpet|\bvet|\bdog|\bcat\b|gym|fitness|beauty'),
}
CONTRIBUTION_KINDS = ('hsa', '401k', 'ira', 'roth', '529')


def _chosen():
    try:
        return json.loads(get_setting('yearend_categories') or '{}')
    except ValueError:
        return {}


def yearend_categories():
    """{kind: [category ids]}: your choice on the year-end page, or picked by name."""
    chosen = _chosen()
    cats = Category.query.filter_by(is_income=False).all()
    groups = {g.id: g.name for g in CategoryGroup.query.all()}
    out = {}
    for kind, (_, pattern, exclude) in KINDS.items():
        if kind in chosen:
            out[kind] = [c for c in chosen[kind]]
            continue
        # By the category's name or its group's ("Medical: Dentist"), but not "Pets: Vet"
        out[kind] = [c.id for c in cats
                     if re.search(pattern, f'{groups.get(c.group_id, "")} {c.name}', re.I)
                     and not (exclude and re.search(exclude, f'{groups.get(c.group_id, "")} {c.name}', re.I))]
    return out


def set_yearend_categories(mapping):
    set_setting('yearend_categories', json.dumps(mapping))


def year_end(year):
    start, end = date(year, 1, 1), date(year, 12, 31)
    chosen = yearend_categories()
    groups = {g.id: g.name for g in CategoryGroup.query.all()}
    names = {c.id: (f'{groups[c.group_id]}: {c.name}' if c.group_id in groups else c.name)
             for c in Category.query.all()}
    sections = {}
    rows = list(_spending_rows(start, end))
    for kind, (label, _, _) in KINDS.items():
        ids = set(chosen.get(kind, []))
        txns = [t for t, c in rows if c is not None and c.id in ids]
        by_payee = defaultdict(lambda: {'total': 0, 'count': 0})
        for t in txns:
            p = by_payee[t.payee_name or t.imported_payee or 'Unknown']
            p['total'] -= t.amount
            p['count'] += 1
        txns.sort(key=lambda t: (t.date, t.id))
        sections[kind] = {
            'label': label, 'total': -sum(t.amount for t in txns), 'categories': [names.get(i, '?') for i in ids],
            'payees': sorted(({'name': k, **v} for k, v in by_payee.items()), key=lambda r: -r['total']),
            'txns': [{'t': t, 'category': names.get(t.category_id, '')} for t in txns],
        }
    # Money into tax-advantaged accounts: every deposit, including transfers in
    accounts = (Account.query.filter(Account.kind.in_(CONTRIBUTION_KINDS), Account.removed.is_(False))
                .order_by(Account.kind, Account.name).all())
    contributions = []
    for a in accounts:
        q = (Transaction.query.filter(Transaction.account_id == a.id, Transaction.amount > 0,
                                      Transaction.is_parent.is_(False), Transaction.starting_balance.is_(False),
                                      Transaction.date >= start, Transaction.date <= end))
        ts = q.all()
        contributions.append({'account': a, 'total': sum(t.amount for t in ts), 'count': len(ts),
                              'owner': a.owner})
    return {'year': year, 'sections': sections, 'contributions': contributions,
            'tags': tag_totals(start, end)}


def year_end_csv(data):
    import csv
    import io
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(['Section', 'Date', 'Payee or account', 'Category', 'Amount'])
    for kind, s in data['sections'].items():
        for r in s['txns']:
            t = r['t']
            w.writerow([s['label'], t.date.isoformat(), t.payee_name or t.imported_payee or '', r['category'],
                        f'{-t.amount / 100:.2f}'])
    for c in data['contributions']:
        w.writerow(['Money into ' + c['account'].kind_label, '', c['account'].name, '', f'{c["total"] / 100:.2f}'])
    for t in data['tags']:
        w.writerow([f'Tag #{t["tag"]}', '', '', '', f'{t["spent"] / 100:.2f}'])
    return buf.getvalue()
