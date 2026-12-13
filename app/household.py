"""Household members beyond the two of you: pets, and what they mean for planning.

Dog figures are rough US averages by size, meant as starting points. Size
matters most: big dogs reach their senior years sooner and have shorter
lives, and their care costs more. Enter your own yearly cost per pet to override.
"""
import re
from datetime import date, timedelta

from .models import Category, CategoryGroup, Transaction

# size: (label, weight upper bound lb, typical lifespan (low, high), senior from age,
#        yearly cost now (today's $), emergency reserve suggestion)
# Typical lifespans set 2-3 years above common published averages
DOG_SIZES = [
    ('small', 'Small (under 20 lb)', 20, (15, 19), 10, 1300, 1500),
    ('medium', 'Medium (20–50 lb)', 50, (13, 17), 8, 1700, 2000),
    ('large', 'Large (50–90 lb)', 90, (12, 15), 7, 2200, 3000),
    ('giant', 'Giant (90+ lb)', 10 ** 6, (10, 13), 6, 3000, 4000),
]
CAT = ('cat', 'Cat', None, (13, 17), 11, 1200, 1500)
SENIOR_COST_FACTOR = 1.5  # more vet visits, bloodwork, medications

PET_WORDS = re.compile(r'\bpets?\b|\bdogs?\b|\bcats?\b|\bvet|veterinar|animal|groom|kennel|boarding', re.I)
PET_PAYEES = re.compile(r'chewy|petco|petsmart|pet supplies|banfield|vca\b|bluepearl|animal hospital|'
                        r'veterinar|\bvet\b|rover|wag\b|trupanion|nationwide pet|healthy paws|embrace pet|'
                        r'lemonade pet|pumpkin pet|fetch pet|spot pet|bark ?box|ollie|farmer.?s dog', re.I)


def size_of(member):
    if member.get('kind') == 'cat':
        return CAT
    weight = float(member.get('weight_lb') or 0)
    for size in DOG_SIZES:
        if weight < size[2]:
            return size
    return DOG_SIZES[-1]


def age_of(member, today=None):
    today = today or date.today()
    by = member.get('birth_year')
    return today.year - int(by) if by else None


def describe(member, today=None):
    """Planning facts for one pet."""
    key, label, _, (life_lo, life_hi), senior_at, cost, reserve = size_of(member)
    age = age_of(member, today)
    senior = age is not None and age >= senior_at
    estimate = cost * (SENIOR_COST_FACTOR if senior else 1)
    yearly = float(member['annual_cost']) if member.get('annual_cost') else estimate
    remaining = None
    if age is not None:
        remaining = (max(life_lo - age, 0), max(life_hi - age, 1))
    return {'name': member.get('name') or 'Pet', 'kind': member.get('kind', 'dog'), 'size': label,
            'size_key': key, 'age': age, 'senior': senior, 'senior_at': senior_at,
            'lifespan': (life_lo, life_hi), 'remaining': remaining, 'estimate': round(estimate),
            'yearly': round(yearly), 'custom_cost': bool(member.get('annual_cost')),
            'reserve': reserve if senior else reserve // 2, 'weight': member.get('weight_lb'),
            'notes': member.get('notes') or ''}


def pet_spending(days=365, today=None):
    """What the household actually spent on pets, from Actual: anything in a
    pet/vet category, or paid to a known pet store, vet or pet insurer."""
    today = today or date.today()
    pet_cats = set()
    groups = {g.id: g.name for g in CategoryGroup.query.all()}
    for c in Category.query.all():
        if PET_WORDS.search(c.name) or PET_WORDS.search(groups.get(c.group_id, '')):
            pet_cats.add(c.id)
    total, by_payee = 0, {}
    q = Transaction.query.filter(Transaction.is_parent.is_(False), Transaction.transfer_id.is_(None),
                                 Transaction.date > today - timedelta(days=days), Transaction.date <= today)
    for t in q:
        payee = ' '.join(filter(None, [t.payee_name, t.imported_payee]))
        if t.category_id in pet_cats or PET_PAYEES.search(payee):
            total -= t.amount
            name = t.payee_name or t.imported_payee or 'Other'
            by_payee[name] = by_payee.get(name, 0) - t.amount
    top = sorted(by_payee.items(), key=lambda kv: -kv[1])[:6]
    return {'total': total, 'top': top, 'categories': len(pet_cats)}


def summary(members, today=None):
    pets = [describe(m, today) for m in members]
    return {
        'pets': pets,
        'yearly': sum(p['yearly'] for p in pets),
        'reserve': sum(p['reserve'] for p in pets),
        'seniors': sum(1 for p in pets if p['senior']),
    }


# --- critical documents checklist ---------------------------------------------

PERSON_ITEMS = [
    ('will', 'Will (or trust)', 'Says who inherits and who handles things. Without one, state law decides.'),
    ('poa', 'Financial power of attorney', 'Lets the other person handle accounts if one of you is incapacitated.'),
    ('health_directive', 'Healthcare directive and proxy', 'Medical wishes, and who can speak for you.'),
    ('beneficiaries', '401(k)/IRA/HSA beneficiaries checked', 'Beneficiary forms override a will; check them after any life change.'),
    ('life_insurance', 'Life insurance', 'Enough to cover the mortgage and give the other person time; through work often ends when the job does.'),
    ('disability', 'Long-term disability insurance', 'Replaces part of pay if one of you can\'t work; often through work.'),
]
HOUSEHOLD_ITEMS = [
    ('pet_guardian', 'Someone named to take the dogs', 'Who takes them if something happens to both of you; a will or pet trust can leave money for their care.'),
    ('pet_records', 'Vet records, microchip numbers and meds written down', 'So a caretaker or emergency vet has what they need.'),
    ('account_list', 'List of accounts and where documents are', 'One place (a password manager works) the other person can find.'),
    ('emergency_fund', 'Emergency fund covers 3–6 months plus a vet reserve', ''),
]


def checklist_status(critical, people):
    """Counts of checked items, for the summary."""
    done = total = 0
    for i, _ in enumerate(people):
        for key, _, _ in PERSON_ITEMS:
            total += 1
            done += bool(critical.get(f'p{i}_{key}'))
    for key, _, _ in HOUSEHOLD_ITEMS:
        total += 1
        done += bool(critical.get(key))
    return done, total
