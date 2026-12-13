from datetime import date

from app import finance
from app.actual_sync import guess_kind, import_export, version_warning
from app.extensions import db
from app.models import Account, BalanceSnapshot, Transaction

TODAY = date(2026, 11, 15)


def sample_export():
    return {
        'serverVersion': '26.10.0', 'apiVersion': '26.10.0',
        'accounts': [
            {'id': 'chk', 'name': 'Chase Checking', 'offbudget': False, 'closed': False, 'balance': 500000},
            {'id': 'cc', 'name': 'Sapphire Visa', 'offbudget': False, 'closed': False, 'balance': -120000},
            {'id': 'k', 'name': 'Fidelity 401k', 'offbudget': True, 'closed': False, 'balance': 25000000},
        ],
        'categoryGroups': [
            {'id': 'g-inc', 'name': 'Income', 'is_income': True},
            {'id': 'g-food', 'name': 'Food'},
            {'id': 'g-home', 'name': 'Home'},
        ],
        'categories': [
            {'id': 'c-pay', 'name': 'Paycheck', 'group_id': 'g-inc', 'is_income': True},
            {'id': 'c-start', 'name': 'Starting Balances', 'group_id': 'g-inc', 'is_income': True},
            {'id': 'c-groc', 'name': 'Groceries', 'group_id': 'g-food'},
            {'id': 'c-rest', 'name': 'Restaurants', 'group_id': 'g-food'},
            {'id': 'c-util', 'name': 'Utilities', 'group_id': 'g-home'},
        ],
        'payees': [{'id': 'p-kroger', 'name': 'Kroger'}, {'id': 'p-job', 'name': 'Employer'},
                   {'id': 'p-xfer', 'name': '', 'transfer_acct': 'cc'}],
        'transactions': [
            {'id': 'sb', 'account': 'chk', 'date': '2025-01-01', 'amount': 300000,
             'category': 'c-start', 'starting_balance_flag': True},
            {'id': 'pay1', 'account': 'chk', 'date': '2026-10-01', 'amount': 600000,
             'payee': 'p-job', 'category': 'c-pay'},
            {'id': 'groc1', 'account': 'cc', 'date': '2026-10-05', 'amount': -15000,
             'payee': 'p-kroger', 'category': 'c-groc'},
            # A split: 100 groceries + 50 restaurant
            {'id': 'split', 'account': 'cc', 'date': '2026-10-06', 'amount': -15000, 'payee': 'p-kroger',
             'is_parent': True, 'subtransactions': [
                 {'id': 'split-a', 'amount': -10000, 'category': 'c-groc'},
                 {'id': 'split-b', 'amount': -5000, 'category': 'c-rest'}]},
            # Paying the card: a transfer, not spending
            {'id': 'xfer-out', 'account': 'chk', 'date': '2026-10-20', 'amount': -30000,
             'payee': 'p-xfer', 'transfer_id': 'xfer-in'},
            {'id': 'xfer-in', 'account': 'cc', 'date': '2026-10-20', 'amount': 30000,
             'transfer_id': 'xfer-out'},
            {'id': 'refund', 'account': 'cc', 'date': '2026-10-21', 'amount': 2000,
             'payee': 'p-kroger', 'category': 'c-groc'},
            {'id': 'uncat', 'account': 'chk', 'date': '2026-11-02', 'amount': -4000},
        ],
    }


def test_import_and_cash_flow(app):
    accounts, txns = import_export(sample_export())
    db.session.commit()
    assert accounts == 3
    assert txns == 10  # 8 listed + 2 split parts (the parent row is kept)
    assert Transaction.query.filter_by(is_parent=True).count() == 1
    assert db.session.get(Transaction, 'split-a').account_id == 'cc'

    flow = {m['month']: m for m in finance.monthly_cash_flow(2, TODAY)}
    oct_ = flow[date(2026, 10, 1)]
    assert oct_['income'] == 600000  # starting balance not counted
    # 150 + 150 (split parts) - 20 refund; card payment not counted
    assert oct_['spending'] == 28000
    assert flow[date(2026, 11, 1)]['spending'] == 4000  # uncategorized money out


def test_account_kinds_guessed_and_kept(app):
    import_export(sample_export())
    assert db.session.get(Account, 'k').kind == '401k'
    assert db.session.get(Account, 'cc').kind == 'credit'
    assert db.session.get(Account, 'chk').kind == 'checking'
    acct = db.session.get(Account, 'k')
    acct.kind, acct.kind_confirmed = 'roth', True
    db.session.commit()
    import_export(sample_export())
    assert db.session.get(Account, 'k').kind == 'roth'


def test_removed_accounts_flagged(app):
    import_export(sample_export())
    data = sample_export()
    data['accounts'] = data['accounts'][:2]
    data['transactions'] = [t for t in data['transactions'] if t['account'] != 'k']
    import_export(data)
    assert db.session.get(Account, 'k').removed


def test_balance_sheet_and_snapshot(app):
    import_export(sample_export())
    db.session.commit()
    sheet = finance.balance_sheet()
    assert sheet['net_worth'] == 500000 - 120000 + 25000000
    assert sheet['liabilities'] == -120000
    assert BalanceSnapshot.query.count() == 3


def test_net_worth_history_ends_at_current_balance(app):
    import_export(sample_export())
    db.session.commit()
    hist = finance.net_worth_history(3, date.today())
    assert hist[-1]['value'] == finance.balance_sheet()['net_worth']


def test_guess_kind():
    assert guess_kind('Vanguard Roth IRA', True, 1) == 'roth'
    assert guess_kind('Mortgage - Rocket', True, -1) == 'mortgage'
    assert guess_kind('Ally Savings', False, 1) == 'savings'
    assert guess_kind('HSA Health', True, 1) == 'hsa'
    assert guess_kind('Mystery', False, -5) == 'credit'


def test_version_warning():
    assert version_warning('26.10.0', '26.10.0') is None
    assert version_warning('26.11.1', '26.10.0')


def test_dashboard_renders(client):
    from conftest import setup_admin
    setup_admin(client)
    client.post('/settings/', data={'action': 'save', 'server_url': 'http://x:1',
                                    'sync_id': 'abc', 'password': 'pw'})
    import_export(sample_export())
    db.session.commit()
    page = client.get('/').data.decode()
    assert 'Net worth' in page and '<svg class="viz"' in page
    assert client.get('/accounts').status_code == 200
    assert 'Kroger' in client.get('/transactions?q=kro').data.decode()


def test_short_history_averages_only_covered_months(app):
    """With ~3 months of data (SimpleFIN's first import), months before the
    history starts must not count as $0 spending."""
    today = date(2026, 11, 15)
    txns = []
    n = 0
    for month in (8, 9, 10, 11):
        for day in (5, 20):
            n += 1
            txns.append({'id': f's{n}', 'account': 'chk', 'date': f'2026-{month:02d}-{day:02d}',
                         'amount': -50000, 'category': 'c-groc'})
        n += 1
        txns.append({'id': f'i{n}', 'account': 'chk', 'date': f'2026-{month:02d}-01',
                     'amount': 300000, 'category': 'c-pay'})
    data = sample_export()
    data['transactions'] = txns
    import_export(data)
    db.session.commit()
    s = finance.summary(today)
    assert s['history_months'] == 3                # Aug, Sep, Oct
    assert s['avg_monthly_spending'] == 100000     # $1,000 a month, not $500
    assert round(s['savings_rate'], 2) == round((900000 - 300000) / 900000, 2)
    rows, covered = finance.spending_by_group(today)
    assert covered == 2                            # Aug, Sep before last month (Oct)
    food = next(r for r in rows if r['group'] == 'Food')
    assert food['avg'] == 100000 and food['change'] == 0
    flow = finance.monthly_cash_flow(12, today)
    assert flow[0]['month'] == date(2026, 8, 1)    # nothing shown before the history


def test_history_starting_mid_month_is_partial(app):
    data = sample_export()
    data['transactions'] = [
        {'id': 'a', 'account': 'chk', 'date': '2026-08-17', 'amount': -10000, 'category': 'c-groc'},
        {'id': 'b', 'account': 'chk', 'date': '2026-09-10', 'amount': -40000, 'category': 'c-groc'},
    ]
    import_export(data)
    db.session.commit()
    s = finance.summary(date(2026, 10, 5))
    assert s['history_months'] == 1 and s['avg_monthly_spending'] == 40000
    flow = finance.monthly_cash_flow(12, date(2026, 10, 5))
    assert flow[0]['partial'] and not flow[1]['partial']


def test_upgrade_adds_missing_columns_with_backup(tmp_path, monkeypatch):
    """An older database (missing a column the code now has) is upgraded in
    place, after a backup copy is taken."""
    import os
    import sqlite3
    import config
    from app import create_app
    from app.migrate import missing_columns, upgrade
    data = tmp_path / 'data'
    # The data folder has to be set before the app is built
    monkeypatch.setattr(config.DevelopmentConfig, 'DATA_PATH', str(data))
    monkeypatch.setattr(config.DevelopmentConfig, 'SQLALCHEMY_DATABASE_URI', f'sqlite:///{data}/finance.db')
    app = create_app('development')
    with app.app_context():
        with db.engine.begin() as conn:
            conn.exec_driver_sql('ALTER TABLE flag DROP COLUMN note')
            conn.exec_driver_sql('ALTER TABLE account DROP COLUMN include_in_net_worth')
        assert {(t, c.name) for t, c in missing_columns()} == {('flag', 'note'),
                                                                 ('account', 'include_in_net_worth')}
        changes = upgrade()
        assert 'added flag.note' in changes and missing_columns() == []
        assert len(os.listdir(data / 'backups')) == 1
        assert upgrade() == []  # nothing left to do, no new backup
        assert len(os.listdir(data / 'backups')) == 1
        con = sqlite3.connect(data / 'finance.db')
        con.execute("INSERT INTO account (id, name, off_budget, closed, balance, kind, kind_confirmed, owner, removed) "
                    "VALUES ('x', 'X', 0, 0, 0, 'other', 0, 'joint', 0)")
        assert con.execute("SELECT include_in_net_worth FROM account WHERE id='x'").fetchone()[0] == 1
        con.close()
        db.session.remove()
        db.engine.dispose()


def test_group_and_category_breakdown(app):
    from app.models import ReceiptItem, ReceiptOrder
    import_export(sample_export())
    db.session.add(ReceiptOrder(message_id='wegmans:x', store='wegmans', order_date=date(2026, 10, 5), total=15000,
                                status='applied', transaction_id='groc1',
                                items=[ReceiptItem(name='Eggs', price=500, quantity=2, category_id='c-groc'),
                                       ReceiptItem(name='Beer', price=1500, category_id='c-rest')]))
    db.session.commit()
    rows, covered, months = finance.group_breakdown('g-food', TODAY)
    by = {r['name']: r for r in rows}
    # October: Kroger 150 + the groceries part of the split 100 - a 20 refund; restaurants 50 (the split)
    assert by['Groceries']['last'] == 23000 and by['Restaurants']['last'] == 5000
    assert by['Groceries']['this'] == 0 and by['Groceries']['avg'] is None  # no full month before October
    assert len(by['Groceries']['trend']) == 12 and by['Groceries']['trend'][0] is None  # before the history
    assert months[-1] == date(2026, 11, 1)
    d = finance.category_detail('c-groc', TODAY)
    assert d['monthly']['year'] == 23000 and sum(m['year'] for m in d['merchants']) == 23000
    assert [i['name'] for i in d['receipt_items']] == ['Eggs'] and d['receipt_items'][0]['quantity'] == 2
    assert finance.category_detail('none', TODAY)['monthly']['this'] == 4000  # the uncategorized purchase


def test_spending_pages(client):
    from conftest import setup_admin
    setup_admin(client)
    client.post('/settings/', data={'action': 'save', 'server_url': 'http://x:1', 'sync_id': 'abc', 'password': 'pw'})
    import_export(sample_export())
    db.session.commit()
    assert '/spending/group?name=Food' in client.get('/').data.decode()
    page = client.get('/spending/group?name=Food').data.decode()
    assert 'Groceries' in page and 'Restaurants' in page and '/spending/category/c-groc' in page
    page = client.get('/spending/category/c-groc').data.decode()
    assert 'Food: Groceries' in page and 'Where it was spent' in page and 'Kroger' in page
    assert client.get('/spending/group?name=Uncategorized').headers['Location'].endswith('/spending/category/none')
    assert client.get('/spending/category/none').status_code == 200
    assert client.get('/spending/category/c-pay').status_code == 404  # income isn't spending
    assert client.get('/spending/group?name=Nope').status_code == 404


def test_net_worth_keeps_last_snapshot_gap(app):
    """A month without a sync keeps the gap between the last snapshot and the
    transaction total (market moves), instead of dipping back."""
    import_export(sample_export())
    db.session.add_all([BalanceSnapshot(account_id='k', date=date(2026, 8, 20), balance=24000000),
                        BalanceSnapshot(account_id='chk', date=date(2026, 8, 20), balance=0),
                        BalanceSnapshot(account_id='cc', date=date(2026, 8, 20), balance=0)])
    db.session.commit()
    hist = {h['month']: h['value'] for h in finance.net_worth_history(6, TODAY)}
    # The 401(k) has no transactions: August's snapshot carries through September
    assert hist[date(2026, 9, 1)] >= 24000000 and hist[date(2026, 8, 1)] >= 24000000
