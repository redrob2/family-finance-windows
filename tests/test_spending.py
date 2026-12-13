"""Spending explorer: periods, drill-down, person filter, stable colors, pinned charts."""
from datetime import date

from app import spending as sp
from app.actual_sync import import_export
from app.extensions import db
from app.finance import add_months, month_start
from app.models import Account

TODAY = date.today()
THIS = month_start(TODAY)


def d(months_back, day=10):
    m = add_months(THIS, -months_back)
    return m.replace(day=min(day, 28)).isoformat()


def export():
    groups = [{'id': f'g{i}', 'name': n} for i, n in enumerate(
        ['Groceries', 'Dogs', 'Home', 'Fun', 'Health', 'Shopping', 'Travel', 'Gifts', 'Books'])]
    groups.append({'id': 'g-inc', 'name': 'Income', 'is_income': True})
    cats = [{'id': f'c{i}', 'name': g['name'] + ' stuff', 'group_id': g['id']} for i, g in enumerate(groups[:-1])]
    cats += [{'id': 'c-bak', 'name': 'Bakery', 'group_id': 'g0'},
             {'id': 'c-pay', 'name': 'Paycheck', 'group_id': 'g-inc', 'is_income': True}]
    txns, n = [], 0

    def add(acct, when, amount, cat, payee=None):
        nonlocal n
        n += 1
        txns.append({'id': f't{n}', 'account': acct, 'date': when, 'amount': amount, 'category': cat,
                     'imported_payee': payee or f'STORE {cat}'})

    # 9 groups, biggest first: Groceries (c0) ... Books (c8) smallest
    for back in range(1, 13):
        for i in range(9):
            add('jordan-card', d(back), -(10000 - i * 1000), f'c{i}')
    add('alex-card', d(1, 3), -5000, 'c-bak', 'WEGMANS')
    add('alex-card', d(1, 4), -2500, 'c0', 'WEGMANS')
    add('alex-card', d(1, 5), -1200, None, 'MYSTERY SHOP')       # uncategorized
    add('jordan-card', d(1, 6), 1000, 'c1', 'PETCO REFUND')        # a refund counts against spending
    add('chk', d(1, 1), 500000, 'c-pay', 'PAYROLL')             # income isn't spending
    add('jordan-card', d(13), -99999, 'c0')                        # before the past 12 months
    return {'accounts': [{'id': i, 'name': nm, 'offbudget': False, 'closed': False, 'balance': 0}
                         for i, nm in (('jordan-card', 'Amex (1111)'), ('alex-card', 'Amex (2222)'), ('chk', 'Checking'))],
            'categoryGroups': groups, 'categories': cats, 'payees': [], 'transactions': txns}


def load():
    import_export(export())
    db.session.get(Account, 'jordan-card').owner = 'Jordan'
    db.session.get(Account, 'alex-card').owner = 'Alex'
    db.session.commit()


def test_periods_are_full_calendar_months(app):
    today = date(2026, 11, 27)
    last = sp.period('last', today=today)
    assert (last.start, last.end) == (date(2026, 10, 1), date(2026, 10, 31))
    assert (last.prev_start, last.prev_end) == (date(2026, 9, 1), date(2026, 9, 30))
    six = sp.period('6', today=today)
    assert (six.start, six.end, len(six.months)) == (date(2026, 5, 1), date(2026, 10, 31), 6)
    assert (six.prev_start, six.prev_end) == (date(2025, 11, 1), date(2026, 4, 30))
    this = sp.period('this', today=today)
    assert (this.start, this.end, this.prev_start, this.prev_end) == (
        date(2026, 11, 1), today, date(2026, 10, 1), date(2026, 10, 27))
    custom = sp.period('custom', '2026-03-10', '2026-03-01', today=today)  # reversed dates are swapped
    assert (custom.start, custom.end, custom.prev_end) == (date(2026, 3, 1), date(2026, 3, 10), date(2026, 2, 28))
    assert sp.period('custom', 'junk', '', today=today).key == '12'


def test_groups_categories_merchants_and_people(app):
    load()
    lv = sp.level()
    data = sp.explore(sp.period('last'), lv)
    rows = {r['name']: r for r in data['rows']}
    assert rows['Groceries']['total'] == 10000 + 5000 + 2500
    assert rows['Dogs']['total'] == 9000 - 1000                 # refund subtracted
    assert rows['Uncategorized']['total'] == 1200
    assert 'Income' not in rows
    assert rows['Groceries']['prev'] == 10000 and rows['Groceries']['change'] == 7500
    assert rows['Groceries']['link'] == {'group': 'g0'} and rows['Uncategorized']['link'] == {'category': 'none'}
    # colors: the 7 biggest groups over all time, the rest share Other
    assert rows['Groceries']['slot'] == 's1' and rows['Books']['slot'] == 'other'
    assert [s['cls'] for s in data['series']][-1] == 'other'
    assert len(data['series']) == 8

    # same colors whatever the period or person
    jordan = {r['name']: r for r in sp.explore(sp.period('12'), lv, 'Jordan')['rows']}
    assert jordan['Groceries']['slot'] == 's1' and jordan['Groceries']['total'] == 12 * 10000
    alex = {r['name']: r for r in sp.explore(sp.period('last'), lv, 'Alex')['rows']}
    assert set(alex) == {'Groceries', 'Uncategorized'} and alex['Groceries']['total'] == 7500

    cats = {r['name']: r for r in sp.explore(sp.period('last'), sp.level('g0'))['rows']}
    assert cats == {**cats} and cats['Bakery']['total'] == 5000 and cats['Groceries stuff']['total'] == 12500
    assert cats['Bakery']['link'] == {'category': 'c-bak'}

    shops = {r['name']: r['total'] for r in sp.explore(sp.period('last'), sp.level(None, 'c0'))['rows']}
    assert shops == {'STORE c0': 10000, 'WEGMANS': 2500}
    none = {r['name']: r['total'] for r in sp.explore(sp.period('last'), sp.level(None, 'none'))['rows']}
    assert none == {'MYSTERY SHOP': 1200}
    assert sp.owners() == [('', 'Everyone'), ('Alex', 'Alex'), ('Jordan', 'Jordan'), ('joint', 'Joint')]


def test_donut_keeps_a_few_parts():
    series = [{'name': f'n{i}', 'cls': f's{i + 1}', 'total': 100 - i} for i in range(7)]
    series.append({'name': 'Other', 'cls': 'other', 'total': 30})
    parts = sp.donut_series(series)
    assert [p['cls'] for p in parts] == ['s1', 's2', 's3', 's4', 's5', 'other']
    assert parts[-1]['total'] == 95 + 94 + 30


def test_page_every_view_period_and_drill(client):
    from conftest import setup_admin
    setup_admin(client)
    load()
    for view, _ in sp.VIEWS:
        for key, _ in sp.PERIODS:
            resp = client.get(f'/spending?view={view}&period={key}')
            assert resp.status_code == 200, (view, key)
    page = client.get('/spending?period=last').data.decode()
    assert 'Groceries' in page and '/spending?view=share&amp;period=last&amp;group=g0' in page and 'Pin to dashboard' in page
    page = client.get('/spending?period=last&group=g0&view=stacked').data.decode()
    assert 'All spending' in page and 'Bakery' in page and '<svg class="viz"' in page
    page = client.get('/spending?period=last&category=c0').data.decode()
    assert 'WEGMANS' in page and '/transactions?q=WEGMANS' in page
    page = client.get('/spending?period=12&who=Alex&view=donut').data.decode()
    assert 'viz-donut' in page and "Alex's accounts" in page
    page = client.get('/spending?period=custom&start=2020-01-01&end=2020-02-01').data.decode()
    assert 'No spending in this period' in page
    assert client.get('/spending?who=Nobody').status_code == 200  # unknown person: everyone


def test_pin_to_dashboard_and_unpin(client):
    from conftest import setup_admin
    from app.crypto import set_setting
    setup_admin(client)
    load()
    set_setting('actual_server_url', 'http://actual.example.test')  # the dashboard needs Actual set up
    set_setting('actual_password', 'x', secret=True)
    set_setting('actual_sync_id', 'budget')
    db.session.commit()
    resp = client.post('/spending/pin', data={'view': 'stacked', 'period': '6', 'group': 'g0', 'title': 'Groceries 6m'},
                       follow_redirects=True)
    assert 'Pinned to the dashboard' in resp.data.decode()
    page = client.get('/').data.decode()
    assert 'Groceries 6m' in page and 'Unpin' in page and '<svg class="viz"' in page
    for i in range(sp.MAX_PINS - 1):
        client.post('/spending/pin', data={'view': 'share', 'period': 'last', 'title': f'p{i}'})
    resp = client.post('/spending/pin', data={'view': 'share', 'period': 'last'}, follow_redirects=True)
    assert 'Unpin one first' in resp.data.decode()
    client.post('/spending/unpin/0')
    assert 'Groceries 6m' not in client.get('/').data.decode()


def test_comparison_before_the_history_is_flagged(app):
    load()  # purchases go back 13 months
    assert sp.period('last').prev_partial is False
    assert sp.period('12').prev_partial is True
    assert sp.period('all').prev_partial is False  # nothing before "all time" to compare


def test_chart_pieces_open_what_is_inside(client):
    from conftest import setup_admin
    setup_admin(client)
    load()
    for view in ('donut', 'stacked', 'lines', 'share'):
        page = client.get(f'/spending?view={view}&period=12').data.decode()
        assert 'id="spending-root"' in page
        assert 'data-href="/spending?view=' + view + '&amp;period=12&amp;group=g0"' in page, view
    page = client.get('/spending?view=stacked&period=12&group=g0').data.decode()
    assert 'data-href="/spending?view=stacked&amp;period=12&amp;category=c-bak"' in page
    # "Other" has nothing behind it to open
    page = client.get('/spending?view=donut&period=12').data.decode()
    assert 'Other: ' in page and 'Other: $' in page
