"""Cash ahead, Claude for receipt items and photos, tags, year-end summary, backups."""
import io
import json
import os
from datetime import date, timedelta
from unittest import mock

import pytest

from app import backup, cashflow, receipts, reports
from app.actual_sync import import_export
from app.crypto import set_setting
from app.extensions import db
from app.models import Account, ReceiptOrder
from test_ai import FakeClient, fake_response

TODAY = date.today()


def export(txns=(), accounts=None):
    return {
        'accounts': accounts or [
            {'id': 'chk', 'name': 'Chase Checking', 'offbudget': False, 'closed': False, 'balance': 150000},
            {'id': 'cc', 'name': 'Chase Visa', 'offbudget': False, 'closed': False, 'balance': -40000},
            {'id': 'hsa', 'name': 'HealthEquity HSA', 'offbudget': True, 'closed': False, 'balance': 300000},
        ],
        'categoryGroups': [{'id': 'g-inc', 'name': 'Income', 'is_income': True}, {'id': 'g1', 'name': 'Living'},
                           {'id': 'g2', 'name': 'Medical'}, {'id': 'g3', 'name': 'Dogs'}],
        'categories': [{'id': 'c-pay', 'name': 'Paycheck', 'group_id': 'g-inc', 'is_income': True},
                       {'id': 'c-groc', 'name': 'Groceries', 'group_id': 'g1'},
                       {'id': 'c-alc', 'name': 'Alcohol', 'group_id': 'g1'},
                       {'id': 'c-give', 'name': 'Charitable donations', 'group_id': 'g1'},
                       {'id': 'c-doc', 'name': 'Doctor', 'group_id': 'g2'},
                       {'id': 'c-vet', 'name': 'Vet', 'group_id': 'g3'},
                       {'id': 'c-dogfood', 'name': 'Food', 'group_id': 'g3'}],
        'payees': [{'id': p, 'name': p.title()} for p in ('rent', 'employer', 'netflix')],
        'transactions': list(txns),
    }


def months_back(n, day):
    out = []
    for i in range(n, 0, -1):
        m = TODAY.month - i
        y = TODAY.year + (m - 1) // 12
        m = (m - 1) % 12 + 1
        out.append(date(y, m, min(day, 28)))
    return out


@pytest.fixture
def claude(app):
    set_setting('ai_enabled', '1')
    set_setting('anthropic_key', 'sk-ant-test', secret=True)
    db.session.commit()
    holder = {}

    def install(*responses):
        holder['client'] = FakeClient(responses)
        return holder['client']

    with mock.patch('app.ai._client', side_effect=lambda key: holder['client']):
        yield install


# --- cash ahead -----------------------------------------------------------------------

def test_cash_ahead_projects_bills_paychecks_and_card_payment(app):
    txns, n = [], 0
    for d in months_back(6, 3):
        n += 1
        txns.append({'id': f'r{n}', 'account': 'chk', 'date': d.isoformat(), 'amount': -120000, 'payee': 'rent'})
    for i in range(1, 9):
        n += 1
        txns.append({'id': f'p{n}', 'account': 'chk', 'date': (TODAY - timedelta(days=14 * i - 3)).isoformat(),
                     'amount': 90000, 'payee': 'employer', 'category': 'c-pay'})
    for d in months_back(4, 10):  # card paid from checking each month, as a transfer
        n += 1
        txns += [{'id': f'x{n}', 'account': 'chk', 'date': d.isoformat(), 'amount': -35000, 'transfer_id': f'y{n}'},
                 {'id': f'y{n}', 'account': 'cc', 'date': d.isoformat(), 'amount': 35000, 'transfer_id': f'x{n}'}]
    for d in months_back(5, 15):
        n += 1
        txns.append({'id': f'n{n}', 'account': 'cc', 'date': d.isoformat(), 'amount': -1599, 'payee': 'netflix'})
    import_export(export(txns))
    db.session.get(Account, 'chk').kind = 'checking'
    db.session.get(Account, 'cc').kind = 'credit'
    db.session.commit()
    accounts, card_bills = cashflow.forecast(60)
    f = accounts[0]
    names = [e['name'] for e in f['events']]
    assert 'Rent' in names and 'Employer' in names and 'Chase Visa payment' in names
    card = [e for e in f['events'] if e['kind'] == 'card']
    assert card[0]['amount'] == -40000 and card[0]['estimate'] is None  # the balance today
    assert all(e['amount'] == -35000 and e['estimate'] for e in card[1:])  # then the usual payment
    assert f['events'][-1]['balance'] == f['end'] == f['start'] + sum(e['amount'] for e in f['events'])
    assert any(b['name'] == 'Netflix' for b in card_bills)


def test_cash_ahead_page(client):
    from conftest import setup_admin
    setup_admin(client)
    import_export(export())
    db.session.get(Account, 'chk').kind = 'checking'
    db.session.commit()
    page = client.get('/upcoming?days=30').data.decode()
    assert 'Cash ahead' in page and 'Chase Checking' in page and 'No regular bills' in page


# --- Claude for receipt items ------------------------------------------------------------

def _wegmans_order():
    import_export(export([{'id': 'w1', 'account': 'cc', 'date': TODAY.isoformat(), 'amount': -3000,
                           'category': 'c-groc', 'imported_payee': 'WEGMANS #23'}]))
    receipts.import_receipts({'source': 'wegmans', 'receipts': [{
        'id': 'r1', 'date': TODAY.isoformat(), 'total': 30.0,
        'items': [{'name': 'Bananas', 'price': 5.0, 'department': 'Groceries'},
                  {'name': 'Prison City Mass Riot', 'price': 15.0, 'department': 'Uncategorized'},
                  {'name': 'Blue Buffalo Wilderness', 'price': 10.0}]}]})
    assert receipts.match_all() == 1
    return ReceiptOrder.query.one()


def test_unrecognized_items_go_to_claude_once(claude):
    order = _wegmans_order()
    assert [i.source for i in order.items] == ['dept', 'charge', 'charge']  # no Other category here
    assert len(receipts.unrecognized_items()) == 2
    client = claude(fake_response(json.dumps({'items': [
        {'i': 1, 'c': 3, 'reason': 'beer'}, {'i': 2, 'c': 0, 'reason': 'not sure'}]})))
    assert receipts.ask_claude() == 1
    prompt = client.calls[0]['messages'][0]['content']
    assert 'Prison City Mass Riot' in prompt and 'WEGMANS #23' not in prompt  # no bank details sent
    beer, dog = order.items[1], order.items[2]
    cats = dict(__import__('app.categorize', fromlist=['_categories'])._categories())
    assert cats[beer.category_id] == 'Living: Alcohol' and beer.source == 'claude' and beer.reason == 'beer'
    assert dog.source == 'asked' and dog.category_id == 'c-groc'  # kept the guess
    assert receipts.unrecognized_items() == []  # not asked again
    # re-suggesting (e.g. the department table changed) keeps Claude's pick
    receipts.suggest(order)
    assert beer.category_id == 'c-alc'


def test_upload_lets_claude_sort_then_auto_approves(client, claude):
    from conftest import setup_admin
    setup_admin(client)
    import_export(export([{'id': 'w1', 'account': 'cc', 'date': TODAY.isoformat(), 'amount': -2000,
                           'category': 'c-groc', 'imported_payee': 'WEGMANS #23'}]))
    claude(fake_response(json.dumps({'items': [{'i': 1, 'c': 3, 'reason': 'beer'}]})))
    body = json.dumps({'source': 'wegmans', 'bookmark': receipts.WEGMANS_BOOKMARK_VERSION, 'receipts': [{
        'id': 'r1', 'date': TODAY.isoformat(), 'total': 20.0,
        'items': [{'name': 'Mass Riot', 'price': 20.0, 'department': 'Uncategorized'}]}]}).encode()
    page = client.post('/review/import', data={'file': (io.BytesIO(body), 'w.json')},
                       content_type='multipart/form-data', follow_redirects=True).data.decode()
    assert 'Claude is sorting 1 item' in page
    order = ReceiptOrder.query.one()
    assert order.items[0].category_id == 'c-alc' and order.status == 'queued'


# --- receipt photos -----------------------------------------------------------------

PHOTO = {'readable': True, 'store': "Joe's Hardware", 'date': TODAY.isoformat(), 'total': 23.50, 'tax': 1.50,
         'items': [{'name': 'Dog leash', 'price': 15.0, 'quantity': 1, 'c': 1},
                   {'name': 'Coupon', 'price': -2.0, 'quantity': 1, 'c': 0},
                   {'name': 'Tape measure', 'price': 9.0, 'quantity': 1, 'c': 0}],
         'note': ''}


def test_receipt_photo_is_read_and_matched(client, claude):
    from conftest import setup_admin
    setup_admin(client)
    import_export(export([{'id': 'h1', 'account': 'cc', 'date': (TODAY + timedelta(days=0)).isoformat(),
                           'amount': -2350, 'imported_payee': 'SQ *JOES HDWE'}]))
    fake = claude(fake_response(json.dumps(PHOTO)))
    page = client.post('/review/photo', data={'photos': (io.BytesIO(b'\xff\xd8jpeg'), 'r.jpg', 'image/jpeg')},
                       content_type='multipart/form-data', follow_redirects=True).data.decode()
    assert 'Read 2 items from Joe' in page and 'It matches a card charge' in page
    sent = fake.calls[0]['messages'][0]['content']
    assert sent[0]['type'] == 'image' and sent[0]['source']['media_type'] == 'image/jpeg'
    order = ReceiptOrder.query.one()
    assert order.store == 'photo' and order.transaction_id == 'h1' and order.total == 2350
    assert [(i.name, i.price) for i in order.items] == [('Dog leash', 1300), ('Tape measure', 900)]
    assert order.items[0].category_id == 'c-dogfood' and order.items[0].source == 'claude'
    assert "Joe&#39;s Hardware" in page
    # the same photo again is refused
    claude(fake_response(json.dumps(PHOTO)))
    page = client.post('/review/photo', data={'photos': (io.BytesIO(b'\xff\xd8jpeg'), 'r.jpg', 'image/jpeg')},
                       content_type='multipart/form-data', follow_redirects=True).data.decode()
    assert 'read already' in page


def test_receipt_photo_rejects_other_files(app, claude):
    with pytest.raises(receipts.ReceiptError):
        receipts.read_photo([(b'x', 'application/pdf')])
    claude(fake_response(json.dumps(dict(PHOTO, readable=False, note='blurry'))))
    with pytest.raises(receipts.ReceiptError, match='blurry'):
        receipts.read_photo([(b'\xff\xd8', 'image/jpeg')])


# --- tags and year-end ------------------------------------------------------------

def _year():
    y = TODAY.year
    return [
        {'id': 't1', 'account': 'cc', 'date': f'{y}-01-05', 'amount': -20000, 'category': 'c-give',
         'imported_payee': 'RED CROSS', 'notes': 'annual gift #tax'},
        {'id': 't2', 'account': 'cc', 'date': f'{y}-02-05', 'amount': -15000, 'category': 'c-doc',
         'imported_payee': 'DR SMITH'},
        {'id': 't3', 'account': 'cc', 'date': f'{y}-02-06', 'amount': -30000, 'category': 'c-vet',
         'imported_payee': 'VCA ANIMAL', 'notes': '#Dogs'},
        {'id': 'p', 'account': 'cc', 'date': f'{y}-03-01', 'amount': -9000, 'notes': 'trip #vacation',
         'subtransactions': [
             {'id': 's1', 'amount': -5000, 'category': 'c-groc'},
             {'id': 's2', 'amount': -4000, 'category': 'c-dogfood', 'notes': 'kibble #dogs'}]},
        {'id': 'h1', 'account': 'hsa', 'date': f'{y}-01-15', 'amount': 50000},
        {'id': 'h2', 'account': 'hsa', 'date': f'{y}-02-15', 'amount': 50000},
    ]


def test_tags_and_year_end(app):
    import_export(export(_year()))
    db.session.get(Account, 'hsa').kind = 'hsa'
    db.session.commit()
    y = TODAY.year
    totals = {r['tag']: r for r in reports.tag_totals(date(y, 1, 1), date(y, 12, 31))}
    assert totals['dogs']['spent'] == 34000 and totals['dogs']['count'] == 2  # case-insensitive, split part
    assert totals['vacation']['spent'] == 9000  # tag on the split's parent counts for both parts
    assert totals['tax']['spent'] == 20000
    txns, by_cat = reports.tag_detail('Dogs', date(y, 1, 1), date(y, 12, 31))
    assert len(txns) == 2 and dict(by_cat) == {'Dogs: Vet': 30000, 'Dogs: Food': 4000}

    d = reports.year_end(y)
    assert d['sections']['charity']['total'] == 20000
    assert d['sections']['medical']['total'] == 15000  # the vet isn't medical
    assert d['contributions'][0]['total'] == 100000 and d['contributions'][0]['count'] == 2
    csv = reports.year_end_csv(d)
    assert 'Charitable giving' in csv and '200.00' in csv
    # your own choice replaces the guess by name
    reports.set_yearend_categories({'charity': [], 'medical': ['c-doc', 'c-vet']})
    assert reports.year_end(y)['sections']['medical']['total'] == 45000


def test_reports_pages(client):
    from conftest import setup_admin
    setup_admin(client)
    import_export(export(_year()))
    y = TODAY.year
    page = client.get(f'/reports/year-end?year={y}').data.decode()
    assert 'Year-end summary' in page and 'Charitable giving' in page and 'Which categories count' in page
    assert client.get(f'/reports/year-end.csv?year={y}').mimetype == 'text/csv'
    assert '#tax' in client.get('/reports/tags').data.decode()
    assert 'Red Cross' in client.get('/reports/tags/tax').data.decode() or 'RED CROSS' in \
        client.get('/reports/tags/tax').data.decode()
    resp = client.post('/reports/year-end/categories', data={'year': y, 'medical': ['c-doc']},
                       follow_redirects=True)
    assert 'Saved which categories count' in resp.data.decode()


# --- backups ----------------------------------------------------------------------

def test_backup_round_trip(app, tmp_path):
    db_file = tmp_path / 'live.db'
    import sqlite3
    con = sqlite3.connect(db_file)
    con.execute('create table t (x)')
    con.execute("insert into t values ('hello')")
    con.commit()
    con.close()
    data_dir = tmp_path / 'data'
    (data_dir / 'keys').mkdir(parents=True)
    (data_dir / 'keys' / 'master.key').write_bytes(b'k' * 44)
    out = tmp_path / 'backups'
    out.mkdir()
    app.config['DATA_PATH'] = str(data_dir)
    app.config['SQLALCHEMY_DATABASE_URI'] = f'sqlite:///{db_file}'
    with pytest.raises(backup.BackupError, match='passphrase'):
        backup.run()
    with pytest.raises(backup.BackupError, match='12 characters'):
        backup.set_passphrase('short')
    backup.set_passphrase('correct horse battery')
    set_setting('backup_dir', str(data_dir / 'keys'))
    assert "inside the app's own data" in backup.folder_problem(str(data_dir / 'keys'))
    set_setting('backup_dir', str(out))
    set_setting('backup_keep', '2')
    set_setting('backup_enabled', '1')
    paths = []
    for i in range(3):
        with mock.patch('app.backup.datetime') as dt:
            from datetime import datetime as real
            dt.now.return_value = real(2026, 11, 1 + i, 3, 0, 0)
            dt.fromisoformat = real.fromisoformat
            paths.append(backup.run())
    assert sorted(os.listdir(out)) == [os.path.basename(p) for p in paths[1:]]  # pruned to 2
    raw = open(paths[-1], 'rb').read()
    assert raw.startswith(backup.MAGIC) and b'hello' not in raw
    with pytest.raises(backup.BackupError, match='Wrong passphrase'):
        backup.decrypt_file(paths[-1], 'not the passphrase')
    target = tmp_path / 'restored'
    backup.restore(paths[-1], 'correct horse battery', str(target))
    con = sqlite3.connect(target / 'finance.db')
    assert con.execute('select x from t').fetchone() == ('hello',)
    con.close()
    assert (target / 'keys' / 'master.key').read_bytes() == b'k' * 44
    with pytest.raises(backup.BackupError, match='already has'):
        backup.restore(paths[-1], 'correct horse battery', str(target))


def test_backup_alert_and_settings_page(client, tmp_path):
    from conftest import setup_admin
    from app import watchdog
    setup_admin(client)
    set_setting('backup_enabled', '1')
    set_setting('backup_last_error', '2026-11-01 03:00: /backups does not exist')
    db.session.commit()
    assert backup.stale_days() == float('inf')
    import_export(export())
    flags = [f for f in watchdog.run(notify=False) if f.kind == 'backup']
    assert len(flags) == 1 and 'never worked' in flags[0].title
    page = client.get('/settings/backups').data.decode()
    assert 'Backups outside appdata' in page and 'does not exist' in page
    resp = client.post('/settings/backups', data={'action': 'save', 'backup_dir': str(tmp_path),
                                                  'backup_enabled': 'on', 'passphrase': 'correct horse battery',
                                                  'confirm': 'correct horse battery'}, follow_redirects=True)
    assert 'Saved.' in resp.data.decode() and backup.config()['has_key']
