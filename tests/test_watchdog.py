from datetime import date, timedelta
from unittest import mock

from app import notify, watchdog
from app.actual_sync import import_export
from app.crypto import set_setting
from app.extensions import db
from app.models import Account, Flag, NotificationLog, Suppression
from app.recurring import find_series

TODAY = date(2026, 11, 15)


class Builder:
    """Builds an Actual-style export with a few months of normal life."""

    def __init__(self):
        self.txns = []
        self.n = 0
        self.accounts = {
            'chk': ('Chase Checking', False, 0), 'cc': ('Sapphire Visa', False, 0),
        }

    def add(self, account, day, amount, payee=None, category='c-misc', **extra):
        self.n += 1
        t = {'id': f't{self.n}', 'account': account, 'date': day.isoformat(), 'amount': amount,
             'payee': payee, 'category': category}
        t.update(extra)
        self.txns.append(t)
        return t['id']

    def monthly(self, account, payee, amount, day_of_month, months, category='c-misc', last=None):
        d = TODAY.replace(day=day_of_month)
        out = []
        for i in range(months, 0, -1):
            m = (d.month - 1 - i + 1) % 12 + 1
            y = d.year + (d.month - 1 - i + 1) // 12
            dd = date(y, m, day_of_month)
            if dd <= TODAY:
                amt = last if (last is not None and i == 1) else amount
                out.append(self.add(account, dd, amt, payee, category))
        return out

    def export(self, balances=None):
        balances = balances or {}
        return {
            'accounts': [{'id': k, 'name': v[0], 'offbudget': v[1], 'closed': False,
                          'balance': balances.get(k, v[2])} for k, v in self.accounts.items()],
            'categoryGroups': [{'id': 'g-inc', 'name': 'Income', 'is_income': True},
                               {'id': 'g-x', 'name': 'Living'}, {'id': 'g-fun', 'name': 'Fun'}],
            'categories': [{'id': 'c-pay', 'name': 'Paycheck', 'group_id': 'g-inc', 'is_income': True},
                           {'id': 'c-misc', 'name': 'Misc', 'group_id': 'g-x'},
                           {'id': 'c-fun', 'name': 'Fun', 'group_id': 'g-fun'}],
            'payees': [{'id': p, 'name': p.title()} for p in
                       ('netflix', 'kroger', 'employer', 'gym', 'bestbuy', 'bank', 'rent', 'newapp')],
            'transactions': self.txns,
        }


def load(b, **balances):
    import_export(b.export(balances))
    db.session.commit()


def flags_of(kind, today=TODAY):
    with mock.patch('app.notify.send_pending'):
        watchdog.run(today=today)
    return Flag.query.filter_by(kind=kind).all()


def test_recurring_series_and_price_increase(app):
    b = Builder()
    b.monthly('cc', 'netflix', -1599, 8, 8, last=-1799)
    load(b)
    series = find_series(today=TODAY)
    assert len(series) == 1 and series[0].cadence == 'monthly'
    assert series[0].last_amount == 1799 and series[0].prev_amount == 1599
    flags = flags_of('price_up')
    assert len(flags) == 1 and '$15.99 to $17.99' in flags[0].title


def test_variable_bills_and_groceries_are_not_price_flagged(app):
    b = Builder()
    for i, amt in enumerate([-18000, -24000, -31000, -22000, -27000, -30500]):
        b.add('chk', date(2026, 5 + i, 12), amt, 'bank')  # electric bill, varies
    for i in range(20):  # weekly groceries, different every time
        b.add('cc', TODAY - timedelta(days=7 * i + 1), -(15000 + (i * 3700) % 9000), 'kroger')
    load(b)
    series = {s.name: s for s in find_series(today=TODAY)}
    assert 'Kroger' not in series
    assert series['Bank'].fixed is False
    assert flags_of('price_up') == []


def test_duplicate_charge(app):
    b = Builder()
    b.add('cc', TODAY - timedelta(days=3), -4523, 'bestbuy')
    b.add('cc', TODAY - timedelta(days=2), -4523, 'bestbuy')
    b.add('cc', TODAY - timedelta(days=20), -4523, 'bestbuy')  # too far apart
    load(b)
    flags = flags_of('duplicate')
    assert len(flags) == 1 and 'twice' in flags[0].title


def test_unusual_amount(app):
    b = Builder()
    for i in range(8):
        b.add('cc', TODAY - timedelta(days=30 + i * 9), -12000 - i * 100, 'kroger')
    b.add('cc', TODAY - timedelta(days=2), -41000, 'kroger')
    load(b)
    flags = flags_of('unusual')
    assert len(flags) == 1 and '$410.00' in flags[0].title


def test_fee_and_interest(app):
    b = Builder()
    b.add('chk', TODAY - timedelta(days=4), -3500, None, imported_payee='OVERDRAFT FEE ITEM 1234')
    b.add('cc', TODAY - timedelta(days=5), -295, None, imported_payee='FOREIGN TRANSACTION FEE')
    b.add('cc', TODAY - timedelta(days=6), -8812, None, imported_payee='PURCHASE INTEREST CHARGE')
    load(b)
    flags = {f.title.split(':')[0]: f for f in flags_of('fee')}
    assert flags['Fee'].severity in ('serious', 'warning')
    assert flags['Interest charged'].severity == 'serious'
    assert len(Flag.query.filter_by(kind='fee').all()) == 3


def test_large_purchase_skips_regular_rent(app):
    b = Builder()
    b.monthly('chk', 'rent', -180000, 1, 6)
    b.add('cc', TODAY - timedelta(days=3), -129900, 'bestbuy')
    load(b)
    flags = flags_of('large')
    assert [f.amount for f in flags] == [-129900]


def test_missed_paycheck(app):
    b = Builder()
    for i in range(1, 8):
        b.add('chk', TODAY - timedelta(days=14 * i + 10), 300000, 'employer', 'c-pay')
    load(b)
    flags = flags_of('missed_income')
    assert len(flags) == 1 and 'late' in flags[0].title


def test_low_balance_forecast(app):
    b = Builder()
    b.monthly('chk', 'rent', -180000, 20, 6)
    for i in range(0, 8):
        b.add('chk', TODAY - timedelta(days=14 * i + 1), 150000, 'employer', 'c-pay')
    load(b, chk=90000)
    acct = db.session.get(Account, 'chk')
    assert acct.kind == 'checking'
    flags = flags_of('low_balance')
    assert len(flags) == 1 and 'could drop' in flags[0].title


def test_new_recurring(app):
    b = Builder()
    b.add('cc', TODAY - timedelta(days=40), -999, 'newapp')
    b.add('cc', TODAY - timedelta(days=10), -999, 'newapp')
    load(b)
    flags = flags_of('new_recurring')
    assert len(flags) == 1 and 'Newapp' in flags[0].title


def test_flags_not_repeated_and_suppression(app):
    b = Builder()
    b.add('cc', TODAY - timedelta(days=3), -4523, 'bestbuy')
    b.add('cc', TODAY - timedelta(days=2), -4523, 'bestbuy')
    load(b)
    assert len(flags_of('duplicate')) == 1
    assert len(flags_of('duplicate')) == 1  # second run adds nothing
    flag = Flag.query.filter_by(kind='duplicate').one()
    db.session.add(Suppression(kind='duplicate', payee_key=flag.payee_key))
    db.session.delete(flag)
    db.session.commit()
    assert flags_of('duplicate') == []


def test_first_run_is_quiet_then_notifies(app):
    set_setting('ha_enabled', '1')
    set_setting('ha_url', 'http://ha:8123')
    set_setting('ha_token', 'tok', secret=True)
    set_setting('ha_services', 'mobile_app_phone')
    db.session.commit()
    b = Builder()
    b.add('chk', TODAY - timedelta(days=4), -3500, None, imported_payee='OVERDRAFT FEE')
    load(b)
    with mock.patch('app.notify.requests.post') as post:
        post.return_value.status_code = 200
        watchdog.run(today=TODAY)
        assert post.call_count == 0  # baseline: old news, no pings
        b.add('chk', TODAY - timedelta(days=1), -3500, None, imported_payee='LATE FEE')
        load(b)
        watchdog.run(today=TODAY)
        assert post.call_count == 1
        url = post.call_args.args[0]
        assert url == 'http://ha:8123/api/services/notify/mobile_app_phone'
        assert post.call_args.kwargs['headers']['Authorization'] == 'Bearer tok'
    assert NotificationLog.query.filter_by(ok=True).count() == 1


def test_email_without_details(app):
    flag = Flag(kind='fee', fingerprint='x', severity='serious', title='Fee: $35 at Bank',
                detail='secret detail')
    body = notify._email_body([flag], details=False)
    assert '$35' not in body and 'secret' not in body
    assert '$35' in notify._email_body([flag], details=True)


def test_alert_pages(client):
    from conftest import setup_admin
    setup_admin(client)
    b = Builder()
    b.add('cc', TODAY - timedelta(days=3), -4523, 'bestbuy')
    b.add('cc', TODAY - timedelta(days=2), -4523, 'bestbuy')
    b.monthly('cc', 'netflix', -1599, 8, 6)
    load(b)
    flags_of('duplicate')
    page = client.get('/alerts').data.decode()
    assert 'twice' in page
    flag = Flag.query.filter_by(kind='duplicate').one()
    client.post(f'/alerts/{flag.id}', data={'action': 'expected'})
    assert db.session.get(Flag, flag.id).status == 'expected'
    assert Suppression.query.count() == 1
    assert 'Netflix' in client.get('/recurring').data.decode()
    assert client.get('/settings/alerts').status_code == 200
    assert client.post('/settings/alerts', data={'action': 'save_checks', 'check_fee': 'on',
                                                 'watch_large_purchase': '$1,000',
                                                 'watch_low_balance': '300',
                                                 'watch_unusual_min': '25'}).status_code == 302
    assert watchdog.enabled_checks() == {'fee'}
    assert watchdog.dollars_setting('watch_large_purchase') == 100000


def test_twice_a_month_vs_every_two_weeks(app):
    b = Builder()
    for m in range(5, 11):
        b.add('chk', date(2026, m, 1), 300000, 'employer', 'c-pay')
        b.add('chk', date(2026, m, 15), 300000, 'employer', 'c-pay')
    load(b)
    s = find_series(today=TODAY)[0]
    assert s.cadence == 'twice a month' and s.per_year == 24

    db.session.rollback()
    b = Builder()
    for i in range(12):
        b.add('chk', TODAY - timedelta(days=14 * i + 3), 300000, 'employer', 'c-pay')
    import_export(b.export())
    db.session.commit()
    s = find_series(today=TODAY)[0]
    assert s.cadence == 'every 2 weeks' and s.per_year == 26


def test_future_transactions_ignored(app):
    b = Builder()
    b.add('cc', TODAY + timedelta(days=5), -250000, 'bestbuy')
    load(b)
    assert flags_of('large') == []


def test_server_addresses_are_checked():
    from app.routes.settings import base_url
    assert base_url('192.168.1.50:8123', 'x') == ('http://192.168.1.50:8123', None)
    assert base_url('http://192.168.1.50:8123/', 'x') == ('http://192.168.1.50:8123', None)
    assert base_url('https://ha.local', 'x') == ('https://ha.local', None)
    assert base_url('', 'x') == ('', None)
    for bad in ('http://192/168.1.222:8123', 'http://192.168.1:8123', 'http://192.168.1.50:8123/lovelace',
                'ftp://192.168.1.50', 'http://'):
        assert base_url(bad, 'x')[1], bad


def test_ha_connection_error_is_readable(app):
    import requests
    cfg = {'url': 'http://192.168.1.50:8123', 'token': 't', 'services': ['mobile_app_x']}
    with mock.patch('app.notify.requests.post', side_effect=requests.ConnectionError('boom')):
        try:
            notify.send_ha('t', 'm', cfg)
        except RuntimeError as e:
            assert "Couldn't connect to Home Assistant at http://192.168.1.50:8123" in str(e)
        else:
            raise AssertionError('expected an error')


def test_ha_wrong_server_is_explained(app):
    cfg = {'url': 'http://192.168.1.50:8123', 'token': 't', 'services': ['mobile_app_x']}
    with mock.patch('app.notify.requests.post') as post:
        post.return_value.status_code = 404
        try:
            notify.send_ha('t', 'm', cfg)
        except RuntimeError as e:
            assert "isn't Home Assistant" in str(e)
        else:
            raise AssertionError('expected an error')


def test_yearly_charges_are_recurring(app):
    b = Builder()
    b.add('cc', TODAY - timedelta(days=380), -13900, 'gym')
    b.add('cc', TODAY - timedelta(days=15), -13900, 'gym')
    load(b)
    series = {s.name: s for s in find_series(today=TODAY)}
    assert series['Gym'].cadence == 'yearly' and series['Gym'].yearly_cost == 13900


def test_mortgage_transfers_count_as_spending(app):
    from app import finance
    data = Builder().export()
    data['accounts'].append({'id': 'mort', 'name': 'Home Loan', 'offbudget': True, 'closed': False,
                             'balance': -20000000})
    data['transactions'] = [
        {'id': 'pay', 'account': 'chk', 'date': '2026-10-01', 'amount': 500000, 'category': 'c-pay'},
        {'id': 'm-out', 'account': 'chk', 'date': '2026-10-03', 'amount': -250000, 'transfer_id': 'm-in'},
        {'id': 'm-in', 'account': 'mort', 'date': '2026-10-03', 'amount': 250000, 'transfer_id': 'm-out'},
    ]
    import_export(data)
    db.session.commit()
    oct_ = finance.monthly_cash_flow(2, TODAY)[0]
    assert oct_['spending'] == 250000
    rows, _ = finance.spending_by_group(TODAY)
    assert any(r['group'] == 'Debt payments' for r in rows)


def test_401k_left_on_budget_is_not_income(app):
    from app import finance
    b = Builder()
    b.accounts['k'] = ('Acme 401(k) Plan', False, 0)  # on budget in Actual by mistake
    b.monthly('chk', 'employer', 300000, 1, 4, category='c-pay')
    for month in (8, 9, 10, 11):
        b.add('k', date(2026, month, 3), 80000, category=None, imported_payee='D MyCompass Ind Moderate')
    load(b)
    assert db.session.get(Account, 'k').kind == '401k'
    flow = finance.monthly_cash_flow(3, TODAY)
    assert [m['income'] for m in flow] == [300000, 300000, 300000]  # the 401(k) deposits aren't income
    assert [s.name for s in find_series(today=TODAY) if s.is_income] == ['Employer']
    flags = flags_of('setup')
    assert len(flags) == 1 and 'on budget' in flags[0].title and flags[0].account_id == 'k'


def test_unlinked_transfer_is_flagged(app):
    b = Builder()
    b.accounts['sav'] = ('Joint Savings', False, 0)
    day = TODAY - timedelta(days=5)
    b.add('chk', day, -50000, category=None, imported_payee='Online Transfer to Savings 8765')
    b.add('sav', day + timedelta(days=1), 50000, category=None, imported_payee='Online Transfer from Checking 1234')
    # same amounts, but nothing says transfer: a paycheck and the rent
    b.add('chk', day, 200000, 'employer', 'c-pay')
    b.add('cc', day, -200000, 'rent')
    # already linked in Actual
    b.add('chk', day, -7000, category=None, imported_payee='Transfer to Sav', transfer_id='x2')
    b.add('sav', day, 7000, category=None, transfer_id='x1', id='x2')
    load(b)
    flags = flags_of('transfer')
    assert len(flags) == 1
    assert 'Chase Checking to Joint Savings' in flags[0].title and 'spending and income' in flags[0].detail


def test_new_checks_are_on_after_old_saved_choices(app):
    set_setting('watch_checks', 'duplicate,fee')  # saved before these checks existed
    assert watchdog.enabled_checks() == {'duplicate', 'fee', 'setup', 'transfer', 'backup'}
    set_setting('watch_checks_known', ','.join(watchdog.CHECKS))  # saved again with them switched off
    assert watchdog.enabled_checks() == {'duplicate', 'fee'}


def test_yearly_reminders(app):
    from app import tax
    b = Builder()
    b.add('chk', TODAY, -1000, 'kroger')
    load(b)
    assert not [f for f in flags_of('setup') if 'Tax tables' in f.title]
    later = date(tax.TAX_YEAR + 1, 1, 10)
    titles = [f.title for f in flags_of('setup', today=later)]
    assert any('Tax tables are still for' in t for t in titles)
    assert any('IRS contribution limits' in t for t in titles)
