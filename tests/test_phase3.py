import base64
import io
from datetime import date, timedelta
from unittest import mock

from app import funds, investments, positions_csv, receipts, simplefin
from app.actual_sync import import_export
from app.crypto import set_setting
from app.extensions import db
from app.models import (Account, CategoryHint, Holding, InvestLink, ReceiptItem, ReceiptOrder)

TODAY = date.today()


def base_export(extra_txns=()):
    return {
        'accounts': [
            {'id': 'chk', 'name': 'Chase Checking', 'offbudget': False, 'closed': False, 'balance': 500000},
            {'id': 'cc', 'name': 'Chase Visa', 'offbudget': False, 'closed': False, 'balance': -50000},
            {'id': 'k', 'name': 'Fidelity 401k', 'offbudget': True, 'closed': False, 'balance': 10000000},
            {'id': 'tax', 'name': 'Schwab Brokerage', 'offbudget': True, 'closed': False, 'balance': 5000000},
        ],
        'categoryGroups': [{'id': 'g1', 'name': 'Living'}, {'id': 'g2', 'name': 'Kids'}],
        'categories': [{'id': 'c-house', 'name': 'Household', 'group_id': 'g1'},
                       {'id': 'c-groc', 'name': 'Groceries', 'group_id': 'g1'},
                       {'id': 'c-kids', 'name': 'Kids stuff', 'group_id': 'g2'},
                       {'id': 'c-shop', 'name': 'Shopping', 'group_id': 'g1'}],
        'payees': [{'id': 'p-amz', 'name': 'Amazon'}],
        'transactions': list(extra_txns),
    }


# --- SimpleFIN ----------------------------------------------------------------

def test_claim_setup_token():
    token = base64.b64encode(b'https://bridge.example/simplefin/claim/abc').decode()
    with mock.patch('app.simplefin.requests.post') as post:
        post.return_value.status_code = 200
        post.return_value.text = 'https://user:pass@bridge.example/simplefin\n'
        assert simplefin.claim(token) == 'https://user:pass@bridge.example/simplefin'
        assert post.call_args.args[0] == 'https://bridge.example/simplefin/claim/abc'
    with mock.patch('app.simplefin.requests.post') as post:
        post.return_value.status_code = 403
        try:
            simplefin.claim(token)
        except simplefin.SimpleFINError as e:
            assert 'already used' in str(e)
    try:
        simplefin.claim('not a token!!')
    except simplefin.SimpleFINError:
        pass
    else:
        raise AssertionError


def test_import_holdings_and_autolink(app):
    import_export(base_export())
    data = {'errlist': [], 'accounts': [
        {'id': 'sf1', 'name': 'Fidelity 401(k)', 'balance': '100000.00', 'conn_id': 'c1',
         'holdings': [{'symbol': 'FXAIX', 'description': 'Fidelity 500', 'shares': '400.5',
                       'market_value': '80000.00', 'cost_basis': '50000.00'},
                      {'symbol': 'SPAXX', 'market_value': '20000.00'}]},
        {'id': 'sf2', 'name': 'Individual', 'balance': '50000.00',
         'extra': {'holdings': [{'symbol': 'VTI', 'market_value': '50000'}]}},
        {'id': 'sf3', 'name': 'Checking', 'balance': '5000.00'},
    ], 'connections': [{'conn_id': 'c1', 'name': 'Fidelity'}]}
    accounts, holdings, warnings = simplefin.import_accounts(data)
    assert (accounts, holdings, warnings) == (3, 3, [])
    simplefin.auto_link()
    db.session.commit()
    assert db.session.get(InvestLink, 'sf1').actual_account_id == 'k'
    assert db.session.get(InvestLink, 'sf2').actual_account_id == 'tax'
    assert db.session.get(InvestLink, 'sf3').holdings_count == 0
    assert Holding.query.filter_by(account_id='k').count() == 2
    assert db.session.get(InvestLink, 'sf1').org == 'Fidelity'


# --- positions CSV ------------------------------------------------------------

FIDELITY = '''Account Number,Account Name,Symbol,Description,Quantity,Last Price,Current Value,Cost Basis Total
X1,ROTH IRA,FXAIX,FIDELITY 500 INDEX FUND,10.5,$200.00,"$2,100.00","$1,500.00"
X1,ROTH IRA,SPAXX**,HELD IN MONEY MARKET,,,$250.00,
X2,INDIVIDUAL,AAPL,APPLE INC,5,$200.00,"$1,000.00",$1200.00
X2,INDIVIDUAL,Pending Activity,,,,$10.00,

"The data and information in this spreadsheet is provided to you solely for your use"
'''

SCHWAB = '''"Positions for account Brokerage ...123 as of 10:00 AM ET, 2026/11/01"
""
"Symbol","Description","Quantity","Price","Market Value","Cost Basis"
"VTI","VANGUARD TOTAL STOCK MARKET ETF","100","$250.00","$25,000.00","$20,000.00"
"Cash & Cash Investments","--","--","--","$1,234.56","--"
"Account Total","--","--","--","$26,234.56","$20,000.00"
'''


def test_csv_fidelity_multi_account():
    positions, accounts = positions_csv.parse(FIDELITY)
    assert positions == [] and accounts == ['X1', 'X2']
    positions, _ = positions_csv.parse(FIDELITY, 'X1')
    assert [(p['symbol'], p['market_value'], p['cost_basis']) for p in positions] == [
        ('FXAIX', 210000, 150000), ('SPAXX', 25000, None)]


def test_csv_schwab_with_cash_and_totals():
    positions, _ = positions_csv.parse(SCHWAB.encode('utf-8-sig'))
    assert [(p['symbol'], p['market_value']) for p in positions] == [('VTI', 2500000), (None, 123456)]
    assert positions[1]['description'] == 'Cash & Cash Investments'


# --- funds and analysis --------------------------------------------------------

def test_fund_guesses():
    assert funds.guess('XYZQX', 'Vanguard Target Retirement 2055 Fund')[0].target_year == 2055
    assert funds.guess(None, 'Cash & Cash Investments')[0].cash == 100
    assert funds.guess('ABCDX', 'Some Total Bond Index')[0].bond == 100
    assert funds.guess('AAPL', 'APPLE INC')[0].single_stock
    mix = funds.target_date_mix(date.today().year + 30)
    assert mix['bond'] == 10 and mix['us'] + mix['intl'] == 90
    mix = funds.target_date_mix(date.today().year)
    assert mix['bond'] == 50


def _portfolio(app):
    import_export(base_export())
    k, tax = db.session.get(Account, 'k'), db.session.get(Account, 'tax')
    k.kind, k.kind_confirmed, tax.kind, tax.kind_confirmed = '401k', True, 'brokerage', True
    funds.seed_builtin()
    db.session.add_all([
        Holding(account_id='k', source='manual', symbol='EXPNX', description='Active Growth Fund',
                market_value=6000000),
        Holding(account_id='k', source='manual', symbol='SPAXX', market_value=1000000),
        Holding(account_id='k', source='manual', symbol='FXAIX', market_value=3000000),
        Holding(account_id='tax', source='manual', symbol='BND', market_value=1500000),
        Holding(account_id='tax', source='manual', symbol='TSLA', description='TESLA INC',
                market_value=2000000, cost_basis=3000000),
    ])
    from app.models import FundInfo
    db.session.add(FundInfo(symbol='EXPNX', name='Active Growth', us=100, expense_ratio=0.85))
    db.session.commit()
    return investments.build()


def test_portfolio_findings(app):
    pf = _portfolio(app)
    assert pf.total == 13500000
    assert pf.by_class['bond'] == 1500000 and pf.by_class['cash'] == 1000000
    kinds = {f['kind'] for f in investments.findings(pf)}
    assert {'high_fee', 'invest_cash', 'concentration', 'tlh', 'location'} <= kinds
    fee = next(f for f in investments.findings(pf) if f['kind'] == 'high_fee')
    assert '0.85%' in fee['title']


def test_drift_and_plan(app):
    pf = _portfolio(app)
    target = {'us': 70, 'intl': 20, 'bond': 10}
    rows = {r['cls']: r for r in investments.drift(pf, target)}
    assert rows['intl']['move'] == round(pf.total * 0.2)
    plan = investments.rebalance_plan(pf, target)
    assert plan['buys'] and plan['sells']
    assert abs(sum(r['move'] for r in plan['buys']) + sum(r['move'] for r in plan['sells'])) <= 2


def test_investment_pages(client):
    from conftest import setup_admin
    setup_admin(client)
    _portfolio(client.application)
    page = client.get('/investments/').data.decode()
    assert 'Average fund fee' in page and '0.85%' in page
    assert client.post('/investments/target', data={'t_us': '60', 't_intl': '30', 't_bond': '10'}).status_code == 302
    assert investments.get_target() == {'us': 60.0, 'intl': 30.0, 'bond': 10.0}
    resp = client.post('/investments/target', data={'t_us': '60'}, follow_redirects=True)
    assert 'needs to add up to 100' in resp.data.decode()
    assert client.get('/investments/holdings').status_code == 200
    resp = client.post('/investments/holdings', data={
        'action': 'csv', 'account_id': 'tax',
        'file': (io.BytesIO(SCHWAB.encode()), 'positions.csv')}, content_type='multipart/form-data')
    assert resp.status_code == 302
    assert {h.symbol for h in Holding.query.filter_by(account_id='tax')} == {'VTI', None}


# --- receipts -------------------------------------------------------------------

AMAZON_HTML = '''<html><head><style>.x{}</style></head><body>
<table><tr><td>Order #</td><td>112-1234567-7654321</td></tr></table>
<table>
<tr><td>Pampers Swaddlers Diapers Size 2, 84 Count</td><td>$45.99</td></tr>
<tr><td>Bounty Paper Towels, 12 Rolls</td><td>$29.99</td></tr>
<tr><td>Anker USB-C Charger</td><td>Qty: 2</td><td>$19.98</td></tr>
</table>
<p>Item(s) Subtotal: $95.96</p><p>Shipping &amp; Handling: $0.00</p>
<p>Estimated tax to be collected: $6.72</p>
<p>Order Total: $102.68</p></body></html>'''


def test_parse_amazon_order():
    text = receipts.html_to_text(AMAZON_HTML)
    order = receipts.parse_order(text, 'amazon', 'Your Amazon.com order #112-1234567-7654321')
    assert order['total'] == 10268 and order['tax'] == 672
    assert order['order_ref'] == '112-1234567-7654321'
    names = [i['name'] for i in order['items']]
    assert names == ['Pampers Swaddlers Diapers Size 2, 84 Count', 'Bounty Paper Towels, 12 Rolls',
                     'Anker USB-C Charger']
    assert order['items'][2]['quantity'] == 2


def _order_with_charge(app):
    day = TODAY - timedelta(days=3)
    import_export(base_export([
        {'id': 'amz1', 'account': 'cc', 'date': (day + timedelta(days=1)).isoformat(), 'amount': -10268,
         'payee': 'p-amz', 'category': 'c-shop', 'imported_payee': 'AMAZON MKTPL*2K4'},
        {'id': 'amz2', 'account': 'cc', 'date': day.isoformat(), 'amount': -999, 'payee': 'p-amz'},
    ]))
    order = receipts.parse_order(receipts.html_to_text(AMAZON_HTML), 'amazon')
    row = ReceiptOrder(message_id='<m1@amazon.com>', **{k: v for k, v in order.items() if k != 'items'})
    row.order_date = day
    for it in order['items']:
        row.items.append(ReceiptItem(**it))
    db.session.add(row)
    db.session.commit()
    return row


def test_match_and_suggest(app):
    order = _order_with_charge(app)
    assert receipts.match_all() == 1
    assert order.transaction_id == 'amz1' and order.match_kind == 'auto'
    cats = [i.category_id for i in order.items]
    # diapers -> Kids, paper towels -> Household, charger -> charge's current category
    assert cats == ['c-kids', 'c-house', 'c-shop']


def test_suggest_uses_group_names(app):
    from app.models import Category, CategoryGroup
    order = _order_with_charge(app)
    Category.query.filter_by(id='c-kids').update({'name': 'Activities'})  # group is still "Kids"
    db.session.commit()
    receipts.match_all()
    assert order.items[0].category_id == 'c-kids'


def test_split_adds_up_exactly(app):
    order = _order_with_charge(app)
    receipts.match_all()
    change = receipts.plan_change(order)
    subs = change['subtransactions']
    assert sum(s['amount'] for s in subs) == -10268
    assert {s['category'] for s in subs} == {'c-kids', 'c-house', 'c-shop'}
    assert change['expectAmount'] == -10268 and change['expectCategory'] == 'c-shop'
    for item in order.items:
        item.category_id = 'c-house'
    change = receipts.plan_change(order)
    assert change['category'] == 'c-house' and 'subtransactions' not in change


def test_apply_writes_learns_and_resyncs(app):
    order = _order_with_charge(app)
    receipts.match_all()
    order.status = 'queued'
    db.session.commit()
    fake = {'results': [{'id': 'amz1', 'ok': True, 'message': 'updated'}]}
    with mock.patch('app.actual_sync.run_helper', return_value=fake) as helper, \
            mock.patch('app.actual_sync.run_sync') as resync:
        receipts.apply_queued()
        assert helper.call_args.kwargs['script'] == 'apply.mjs'
        assert helper.call_args.kwargs['extra']['changes'][0]['id'] == 'amz1'
        assert resync.called
    assert db.session.get(ReceiptOrder, order.id).status == 'applied'
    assert CategoryHint.query.filter_by(word='pampers', category_id='c-kids').count() == 1


def test_apply_reports_refusals(app):
    order = _order_with_charge(app)
    receipts.match_all()
    order.status = 'queued'
    db.session.commit()
    fake = {'results': [{'id': 'amz1', 'ok': False, 'message': 'the amount changed in Actual since; left alone'}]}
    with mock.patch('app.actual_sync.run_helper', return_value=fake), mock.patch('app.actual_sync.run_sync'):
        receipts.apply_queued()
    o = db.session.get(ReceiptOrder, order.id)
    assert o.status == 'failed' and 'amount changed' in o.result


def test_review_page_and_approve(client):
    from conftest import setup_admin
    setup_admin(client)
    order = _order_with_charge(client.application)
    receipts.match_all()
    page = client.get('/review/').data.decode()
    assert 'Pampers' in page and 'Approve' in page
    form = {'action': 'approve'}
    for it in order.items:
        form[f'inc_{it.id}'] = 'on'
        form[f'cat_{it.id}'] = 'c-house'
    assert client.post(f'/review/{order.id}', data=form).status_code == 302
    o = db.session.get(ReceiptOrder, order.id)
    assert o.status == 'queued' and all(i.category_id == 'c-house' for i in o.items)


def test_sender_and_subject_filters():
    assert receipts._sender_store('Amazon.com <auto-confirm@amazon.com>') == 'amazon'
    assert receipts._sender_store('"Walmart" <help@walmart.com>') == 'walmart'
    assert receipts._sender_store('phish@amazon.com.evil.net') is None
    assert receipts.NOT_ORDER.search('Shipped: "Pampers..." and 2 more items')
    assert receipts.ORDER_SUBJECT.search('Your Amazon.com order #112-1234567-7654321')
    import email
    good = email.message_from_string('Authentication-Results: mx.google.com; dkim=pass header.i=@amazon.com '
                                     'header.s=x; spf=pass\n\n')
    bad = email.message_from_string('Authentication-Results: mx.google.com; dkim=fail header.i=@amazon.com\n\n')
    sub = email.message_from_string('Authentication-Results: mx.google.com; dkim=pass header.d=email.amazon.com\n\n')
    spoof = email.message_from_string('Authentication-Results: mx.google.com; dkim=pass header.d=evil.net\n\n')
    lookalike = email.message_from_string('Authentication-Results: x; dkim=pass header.d=amazon.com.evil.net\n\n')
    assert not receipts._authenticated(lookalike, 'amazon')
    assert receipts._authenticated(good, 'amazon') and receipts._authenticated(sub, 'amazon')
    assert not receipts._authenticated(bad, 'amazon')
    assert not receipts._authenticated(spoof, 'amazon')
    assert receipts._authenticated(email.message_from_string('\n'), 'amazon')


def test_connections_page(client):
    from conftest import setup_admin
    setup_admin(client)
    assert client.get('/settings/connections').status_code == 200
    set_setting('simplefin_access', 'https://u:p@bridge/simplefin', secret=True)
    db.session.commit()
    assert 'Connected' in client.get('/settings/connections').data.decode()


# --- Wegmans receipts (file from the bookmark) ------------------------------------

def _wegmans_file(day):
    return {'source': 'wegmans', 'receipts': [
        {'id': 'r1', 'date': day.isoformat(), 'total': 61.40, 'tax': 1.40, 'store': 'Springfield',
         'items': [{'name': 'Wegmans Bananas', 'price': 2.10, 'department': 'Produce'},
                   {'name': 'Genesee Cream Ale 12pk', 'price': 15.99, 'department': 'Beer'},
                   {'name': 'Club savings', 'price': -2.00},
                   {'name': 'Allergy Tablets', 'price': 0.01, 'department': 'More Departments'},
                   {'name': 'Purina Pro Plan 18lb', 'price': 43.91, 'quantity': 1, 'department': 'Pet Care'}]},
    ]}


def _alcohol_and_pets():
    from app.models import Category, CategoryGroup
    db.session.add_all([CategoryGroup(id='g3', name='Dogs'),
                        Category(id='c-alc', name='Alcohol', group_id='g1'),
                        Category(id='c-dogfood', name='Food & supplies', group_id='g3')])
    db.session.commit()


def test_wegmans_import_match_and_suggest(app):
    day = TODAY - timedelta(days=4)
    import_export(base_export([{'id': 'weg1', 'account': 'cc', 'date': (day + timedelta(days=2)).isoformat(),
                                'amount': -6140, 'category': 'c-groc', 'imported_payee': 'WEGMANS #23 SPRINGFIELD'}]))
    _alcohol_and_pets()
    assert receipts.import_receipts(_wegmans_file(day)) == (1, 0)
    assert receipts.import_receipts(_wegmans_file(day)) == (0, 1)  # already imported
    order = ReceiptOrder.query.filter_by(store='wegmans').one()
    # the club discount came off the beer
    assert [(i.name, i.price, i.department) for i in order.items][1] == ('Genesee Cream Ale 12pk', 1399, 'Beer')
    assert receipts.match_all() == 1 and order.transaction_id == 'weg1'
    # no Produce or Other category here: bananas and the catch-all item stay with the charge
    assert order.items[2].department == 'More Departments'
    assert [i.category_id for i in order.items] == ['c-groc', 'c-alc', 'c-groc', 'c-dogfood']
    subs = receipts.plan_change(order)['subtransactions']
    assert sum(s['amount'] for s in subs) == -6140

    # a choice made on Review is remembered for the department
    order.items[0].category_id = 'c-house'
    receipts.learn(order)
    db.session.commit()
    other = ReceiptOrder(message_id='wegmans:r2', store='wegmans', order_date=day, total=500,
                         items=[ReceiptItem(name='Apples', price=500, department='Produce')])
    db.session.add(other)
    receipts.suggest(other)
    assert other.items[0].category_id == 'c-house'


def test_wegmans_departments_match_category_names(app):
    from app.models import Category, CategoryGroup
    import_export(base_export([{'id': 'weg2', 'account': 'cc', 'date': TODAY.isoformat(), 'amount': -10000,
                                'imported_payee': 'WEGMANS #23'}]))
    db.session.add_all([CategoryGroup(id='gg', name='Groceries'), CategoryGroup(id='gf', name='Fun')]
                       + [Category(id=f'w-{n}', name=label, group_id='gg') for n, label in
                          [('bak', 'Bakery'), ('dai', 'Dairy'), ('pro', 'Produce'), ('pre', 'Prepared Foods'),
                           ('alc', 'Alcohol'), ('oth', 'Other Departments (e.g., meds)')]]
                       + [Category(id='f-bak', name='Bakery', group_id='gf')])  # same name, not food shopping
    db.session.commit()
    rows = [('Croissant 4 Pack', 'Bakery'), ('Grade AA Large Eggs', 'Dairy'), ('Green Peppers', 'Produce & Floral'),
            ('Large Cold Sub', 'Prepared Foods'), ('Prison City IPA', 'Wine, Beer & Spirits'),
            ('Allergy Tablets', 'More Departments'), ('Pepperoni', 'Uncategorized')]
    receipts.import_receipts({'source': 'wegmans', 'receipts': [{
        'id': 'r9', 'date': TODAY.isoformat(), 'total': 100.0,
        'items': [{'name': n, 'price': 10.0, 'department': d} for n, d in rows]}]})
    order = ReceiptOrder.query.filter_by(message_id='wegmans:r9').one()
    assert receipts.match_all() == 1
    assert [i.category_id for i in order.items] == ['w-bak', 'w-dai', 'w-pro', 'w-pre', 'w-alc', 'w-oth', 'w-oth']
    # catch-alls aren't learned as a department; real departments are
    order.items[1].category_id = 'w-pre'
    order.items[6].category_id = 'w-pre'
    receipts.learn(order)
    assert CategoryHint.query.filter_by(word='dept:dairy').count() == 1
    assert CategoryHint.query.filter(CategoryHint.word.like('dept:unc%')).count() == 0
    # only_empty fills gaps and leaves choices alone
    order.items[0].category_id = None
    order.items[2].category_id = 'w-bak'
    receipts.suggest(order, only_empty=True)
    assert order.items[0].category_id == 'w-bak' and order.items[2].category_id == 'w-bak'
    assert order.items[1].category_id == 'w-pre'  # already chosen: kept


def _wegmans_groceries():
    from app.models import Category, CategoryGroup
    db.session.add_all([CategoryGroup(id='gg', name='Groceries'), CategoryGroup(id='gp', name='Personal')]
                       + [Category(id=f'w-{n}', name=label, group_id='gg') for n, label in
                          [('mea', 'Meat'), ('pre', 'Prepared Foods'), ('oth', 'Other Departments (e.g., meds)')]]
                       + [Category(id='p-toi', name='Toiletries', group_id='gp')])
    db.session.commit()


def test_wegmans_department_rules_and_your_table(app):
    import_export(base_export())
    _wegmans_groceries()
    # an Amazon approval taught "toothpaste" -> Toiletries; at Wegmans it still goes to Other
    db.session.add(CategoryHint(word='toothpaste', category_id='p-toi', count=5))
    db.session.commit()
    rows = [('Boar\'s Head Turkey', 'Deli'), ('Crest Toothpaste', 'More Departments'),
            ('TopCare Allergy Tablets', 'Uncategorized'), ('Vitamin D3', 'Health & Beauty'),
            ('Large Cold Sub', 'Uncategorized')]
    order = ReceiptOrder(message_id='wegmans:r7', store='wegmans', order_date=TODAY, total=5000,
                         items=[ReceiptItem(name=n, price=1000, department=d) for n, d in rows])
    db.session.add(order)
    receipts.suggest(order)
    assert [i.category_id for i in order.items] == ['w-mea', 'w-oth', 'w-oth', 'w-oth', 'w-oth']
    # your own table wins over everything
    receipts.set_department_map({'Deli': 'w-pre'})
    db.session.commit()
    receipts.suggest(order)
    assert order.items[0].category_id == 'w-pre'
    shown = {r['name']: r for r in receipts.department_rows()}
    assert shown['Deli']['chosen'] == 'w-pre' and shown['Deli']['auto'] == 'w-mea'
    assert shown['Pharmacy']['how'] == 'built-in rule' and shown['More Departments']['how'] == 'catch-all'


def test_wegmans_department_table_page(client):
    from conftest import setup_admin
    setup_admin(client)
    import_export(base_export())
    _wegmans_groceries()
    order = ReceiptOrder(message_id='wegmans:r8', store='wegmans', order_date=TODAY, total=1000,
                         items=[ReceiptItem(name='Turkey', price=1000, department='Deli')])
    db.session.add(order)
    db.session.commit()
    page = client.get('/review/wegmans').data.decode()
    assert 'Wegmans department' in page and 'Automatic: Groceries: Meat (built-in rule)' in page
    names = [r['name'] for r in receipts.department_rows()]
    form = {f'dname_{i}': n for i, n in enumerate(names)}
    form[f'dcat_{names.index("Deli")}'] = 'w-pre'
    resp = client.post('/review/wegmans/departments', data=form, follow_redirects=True)
    assert 'Departments saved; 1 waiting receipt updated' in resp.data.decode()
    assert receipts.department_map() == {'deli': 'w-pre'}
    assert db.session.get(ReceiptOrder, order.id).items[0].category_id == 'w-pre'


def test_wegmans_import_rejects_other_files(app):
    for bad in ({'receipts': []}, {'source': 'wegmans'}, {'source': 'wegmans', 'receipts': [{'date': 'x', 'total': 1}]},
                {'source': 'wegmans', 'receipts': [{'date': TODAY.isoformat(), 'total': 'lots'}]}):
        try:
            receipts.import_receipts(bad)
        except receipts.ReceiptError:
            continue
        raise AssertionError(bad)


def test_wegmans_page_and_upload(client):
    import json
    from conftest import setup_admin
    setup_admin(client)
    import_export(base_export())
    assert 'Wegmans receipts' in client.get('/review/wegmans').data.decode()
    body = json.dumps(_wegmans_file(TODAY - timedelta(days=1))).encode()
    resp = client.post('/review/import', data={'file': (io.BytesIO(body), 'wegmans-receipts.json')},
                       content_type='multipart/form-data', follow_redirects=True)
    assert '1 new receipt imported' in resp.data.decode()
    resp = client.post('/review/import', data={'file': (io.BytesIO(b'not json'), 'x.json')},
                       content_type='multipart/form-data', follow_redirects=True)
    assert 'a receipts file from the bookmark' in resp.data.decode()


def test_wegmans_bookmarklet_link():
    from urllib.parse import unquote
    link = receipts.wegmans_bookmarklet()
    assert link.startswith('javascript:') and '%0A' in link
    code = unquote(link[len('javascript:'):])
    assert code.startswith('(async () => {') and code.rstrip().endswith('})();')
    assert not any(line.startswith('//') for line in code.splitlines()) and 'aria-description$="total price"' in code


def test_upload_flags_an_old_bookmark(client):
    import json
    from conftest import setup_admin
    setup_admin(client)
    import_export(base_export())
    old = _wegmans_file(TODAY - timedelta(days=1))                 # no "bookmark" field: an old copy
    resp = client.post('/review/import', data={'file': (io.BytesIO(json.dumps(old).encode()), 'w.json')},
                       content_type='multipart/form-data', follow_redirects=True)
    assert 'older copy of the Wegmans bookmark' in resp.data.decode()
    new = dict(_wegmans_file(TODAY - timedelta(days=2)), bookmark=receipts.WEGMANS_BOOKMARK_VERSION,
               pages=3, ended='reached 180 days back')
    new['receipts'][0]['id'] = 'r2'
    page = client.post('/review/import', data={'file': (io.BytesIO(json.dumps(new).encode()), 'w.json')},
                       content_type='multipart/form-data', follow_redirects=True).data.decode()
    assert 'older copy' not in page and 'read 3 page(s) of the list and stopped because reached 180 days back' in page
    assert 'version %d' % receipts.WEGMANS_BOOKMARK_VERSION in client.get('/review/wegmans').data.decode()


def test_exact_wegmans_matches_are_approved_on_upload(client):
    import json
    from conftest import setup_admin
    from app.crypto import set_setting
    setup_admin(client)
    day = TODAY - timedelta(days=3)
    import_export(base_export([
        {'id': 'w-ok', 'account': 'cc', 'date': day.isoformat(), 'amount': -2000, 'imported_payee': 'WEGMANS #23'},
        {'id': 'w-nocat', 'account': 'cc', 'date': day.isoformat(), 'amount': -3000, 'imported_payee': 'WEGMANS #23'},
    ]))

    def receipt(rid, total, dept):
        return {'id': rid, 'date': day.isoformat(), 'total': total,
                'items': [{'name': 'Eggs', 'price': total, 'department': dept}]}

    def upload(*rows):
        data = {'source': 'wegmans', 'bookmark': receipts.WEGMANS_BOOKMARK_VERSION, 'receipts': list(rows)}
        return client.post('/review/import', data={'file': (io.BytesIO(json.dumps(data).encode()), 'w.json')},
                           content_type='multipart/form-data', follow_redirects=True).data.decode()

    # "Grocery" -> Groceries by name; "Hardware" finds no category and the charge has none
    page = upload(receipt('a', 20.0, 'Grocery'), receipt('b', 30.0, 'Hardware'), receipt('c', 45.0, 'Grocery'))
    assert '1 matched exactly with every item categorized' in page
    by_id = {o.message_id: o for o in ReceiptOrder.query.all()}
    assert by_id['wegmans:a'].status == 'queued' and by_id['wegmans:a'].decided_by_id
    assert by_id['wegmans:b'].status == 'new'          # an item without a category waits
    assert by_id['wegmans:c'].status == 'new'          # no charge of that amount: waits
    # Switched off: everything waits
    set_setting('wegmans_auto_approve', '0')
    db.session.commit()
    import_export(base_export([{'id': 'w-two', 'account': 'cc', 'date': day.isoformat(), 'amount': -1500,
                                'imported_payee': 'WEGMANS #23'}]))
    page = upload(receipt('d', 15.0, 'Grocery'))
    assert 'approved' not in page.split('imported', 1)[1][:200]
    assert ReceiptOrder.query.filter_by(message_id='wegmans:d').one().status == 'new'
    assert client.post('/review/wegmans/auto', data={'auto': 'on'}).status_code == 302
    assert receipts.auto_approve_on()


def test_wegmans_listing_the_same_receipt_twice(app):
    import_export(base_export())
    items = [{'name': n, 'price': 5.0, 'department': 'Produce'} for n in ('Apples', 'Pears', 'Kale')]
    f = {'source': 'wegmans', 'receipts': [
        {'id': 'a', 'date': TODAY.isoformat(), 'total': 15.0, 'items': items},
        {'id': 'b', 'date': TODAY.isoformat(), 'total': 15.0, 'items': list(reversed(items))},
        {'id': 'c', 'date': TODAY.isoformat(), 'total': 3.3, 'items': [{'name': 'Coffee', 'price': 3.3}]},
        {'id': 'd', 'date': TODAY.isoformat(), 'total': 3.3, 'items': [{'name': 'Coffee', 'price': 3.3}]}]}
    assert receipts.import_receipts(f) == (3, 1)  # the 3-item copy is skipped; two coffees are two trips
    f['receipts'].append({'id': 'e', 'date': TODAY.isoformat(), 'total': 15.0, 'items': items})
    assert receipts.import_receipts(f) == (0, 5)


def test_wegmans_suggestions_from_real_mistakes(app):
    """Cases seen in real data: old approvals beating a same-name category,
    shared words dragging a catch-all item into Meat, soda read as alcohol."""
    from app.models import Category, CategoryGroup
    import_export(base_export([{'id': 'w9', 'account': 'cc', 'date': TODAY.isoformat(), 'amount': -6000,
                                'category': 'c-groc', 'imported_payee': 'WEGMANS #23'}]))
    db.session.add_all([CategoryGroup(id='gg', name='Groceries')]
                       + [Category(id=f'w-{n}', name=label, group_id='gg') for n, label in
                          [('gro', 'Grocery'), ('pre', 'Prepared Foods'), ('mea', 'Meat'), ('alc', 'Alcohol'),
                           ('oth', 'Other Departments')]])
    db.session.commit()
    # earlier approvals: prepared foods went to Grocery; "thin" chicken to Meat; paper towels to Household
    old = ReceiptOrder(message_id='wegmans:old', store='wegmans', order_date=TODAY, total=3000, items=[
        ReceiptItem(name='Southwest Chicken Salad', price=1000, department='Prepared Foods', category_id='w-gro'),
        ReceiptItem(name='Thin Sliced Chicken Breast', price=1000, department='Meat', category_id='w-mea'),
        ReceiptItem(name='Wegmans Paper Towels, 12 Rolls', price=1000, department='More Departments',
                    category_id='c-house')])
    db.session.add(old)
    db.session.flush()
    receipts.learn(old)
    db.session.commit()
    order = ReceiptOrder(message_id='wegmans:new', store='wegmans', order_date=TODAY, total=6000,
                         transaction_id='w9', items=[
        ReceiptItem(name='Chicken Pad Thai', price=1500, department='Prepared Foods'),
        ReceiptItem(name='Always Ultra Thin Pads', price=700, department='More Departments'),
        ReceiptItem(name='Wegmans Paper Towels, 12 Rolls', price=1600, department='More Departments'),
        ReceiptItem(name='MUG Soda, Root Beer', price=600, department='Grocery'),
        ReceiptItem(name='Canada Dry Ginger Ale', price=1600)])
    db.session.add(order)
    receipts.suggest(order)
    # ginger ale with no department isn't alcohol: it stays with the charge (Groceries here)
    assert [i.category_id for i in order.items] == ['w-pre', 'w-oth', 'c-house', 'w-gro', 'c-groc']


def test_suggestion_for_a_split_charge_is_closed(app):
    from app import categorize
    from app.models import CategorySuggestion
    import_export(base_export([{'id': 'sp', 'account': 'cc', 'date': TODAY.isoformat(), 'amount': -2000,
                                'subtransactions': [{'id': 'sp1', 'amount': -1000, 'category': 'c-groc'},
                                                    {'id': 'sp2', 'amount': -1000, 'category': 'c-house'}]}]))
    db.session.add(CategorySuggestion(transaction_id='sp', category_id='c-groc', status='failed',
                                      result='Not changed: already split in Actual; left alone.'))
    db.session.commit()
    categorize.refresh()
    assert CategorySuggestion.query.one().status == 'resolved'
