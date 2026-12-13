"""Weekly folder import of Wegmans receipt files."""
import json
import os
import time
from datetime import date, datetime, timedelta
from unittest import mock

import pytest

from app import receipt_inbox as inbox
from app import receipts
from app.actual_sync import import_export
from app.crypto import set_setting
from app.extensions import db
from app.models import ReceiptOrder, utcnow
from test_phase3 import base_export

TODAY = date.today()


def receipt_file(rid='r1', total=20.0, days=21):
    return {'source': 'wegmans', 'days': days, 'receipts': [
        {'id': rid, 'date': TODAY.isoformat(), 'total': total,
         'items': [{'name': 'Apples', 'price': total, 'department': 'Groceries'}]}]}


def drop(folder, name, data, age=120):
    path = os.path.join(folder, name)
    with open(path, 'w', encoding='utf-8') as f:
        f.write(data if isinstance(data, str) else json.dumps(data))
    then = time.time() - age
    os.utime(path, (then, then))
    return path


@pytest.fixture
def folder(app, tmp_path):
    import_export(base_export([{'id': 'w1', 'account': 'cc', 'date': TODAY.isoformat(), 'amount': -2000,
                                'category': 'c-groc', 'imported_payee': 'WEGMANS #23'}]))
    set_setting('wegmans_inbox_dir', str(tmp_path))
    set_setting('wegmans_inbox_on', '1')
    db.session.commit()
    return str(tmp_path)


@pytest.fixture
def mail():
    with mock.patch('app.receipt_inbox._email') as send:
        yield send


def test_imports_approves_and_deletes(folder, mail):
    path = drop(folder, 'a.json', receipt_file())
    result = inbox.run()
    assert result['status'] == 'ok' and '1 new receipt' in result['message'] and '1 approved' in result['message']
    assert not os.path.exists(path) and not mail.called
    order = ReceiptOrder.query.one()
    assert order.transaction_id == 'w1' and order.status == 'queued' and order.decided_by_id is None


def test_overlapping_files_import_once(folder, mail):
    drop(folder, 'week1.json', receipt_file())
    inbox.run()
    drop(folder, 'week2.json', receipt_file())
    result = inbox.run()
    assert '0 new receipt' in result['message'] and '1 already here' in result['message']
    assert ReceiptOrder.query.count() == 1 and not os.listdir(folder)


def test_no_files_sends_an_email(folder, mail):
    result = inbox.run()
    assert result['status'] == 'none'
    subject, body = mail.call_args[0]
    assert 'no receipt files' in subject and folder in body


def test_bad_file_is_kept_and_reported(folder, mail):
    drop(folder, 'broken.json', 'not json')
    drop(folder, 'other.json', {'source': 'something else', 'receipts': []})
    good = drop(folder, 'good.json', receipt_file())
    result = inbox.run()
    assert result['status'] == 'error' and 'broken.json' in result['message']
    assert not os.path.exists(good) and ReceiptOrder.query.count() == 1
    assert len(os.listdir(os.path.join(folder, 'failed'))) == 2
    assert 'needs a look' in mail.call_args[0][0] and 'other.json' in mail.call_args[0][1]


def test_short_or_empty_files_are_flagged(folder, mail):
    drop(folder, 'short.json', receipt_file(days=7))
    drop(folder, 'empty.json', {'source': 'wegmans', 'days': 21, 'receipts': []})
    result = inbox.run()
    assert result['status'] == 'ok' and 'only covers 7 days' in result['message'] and 'had no receipts' in result['message']
    assert mail.called


def test_a_file_still_being_written_waits(folder, mail):
    path = drop(folder, 'new.json', receipt_file(), age=0)
    result = inbox.run()
    assert result['status'] == 'waiting' and os.path.exists(path) and not mail.called
    assert inbox.due()  # tries again at the next sync


def test_missing_folder_sends_an_email(app, mail, tmp_path):
    set_setting('wegmans_inbox_dir', str(tmp_path / 'nope'))
    assert inbox.run()['status'] == 'error'
    assert 'failed' in mail.call_args[0][0]


def test_weekly_schedule(app, tmp_path):
    monday_nine = datetime(2026, 11, 9, 9, 0)
    with mock.patch('app.receipt_inbox.datetime') as dt:
        dt.now.return_value = monday_nine
        dt.fromisoformat = datetime.fromisoformat
        inbox.save_config(True, str(tmp_path), 0, 8)
    db.session.commit()
    assert not inbox.due(monday_nine)                                   # turned on after the slot: nothing yet
    assert not inbox.due(monday_nine + timedelta(days=6))
    next_monday = datetime(2026, 11, 16, 8, 30)
    assert inbox.due(next_monday)
    set_setting('wegmans_inbox_ran_at', next_monday.isoformat())
    assert not inbox.due(next_monday + timedelta(hours=4))              # once a week, not every sync
    set_setting('wegmans_inbox_on', '0')
    assert not inbox.due(datetime(2026, 12, 1, 9))


def test_receipt_approved_when_its_charge_arrives_later(app):
    """The charge usually posts a day or two after the import."""
    import_export(base_export())
    receipts.import_receipts(receipt_file())
    assert receipts.match_all() == 0
    receipts.approve_and_write()
    assert ReceiptOrder.query.one().status == 'new'
    import_export(base_export([{'id': 'w1', 'account': 'cc', 'date': TODAY.isoformat(), 'amount': -2000,
                                'category': 'c-groc', 'imported_payee': 'WEGMANS #23'}]))
    assert receipts.match_all() == 1
    assert receipts.approve_and_write() == 1
    order = ReceiptOrder.query.one()
    assert order.status == 'queued' and order.decided_at <= utcnow()


def test_settings_card_and_import_now(client, tmp_path):
    from conftest import setup_admin
    setup_admin(client)
    import_export(base_export())
    page = client.post('/review/wegmans/inbox', data={'action': 'save', 'enabled': 'on', 'folder': str(tmp_path),
                                                      'day': '6', 'hour': '7'}, follow_redirects=True).data.decode()
    assert 'Weekly folder import' in page and 'Next import:' in page
    assert inbox.config()['day'] == 6 and inbox.config()['hour'] == 7
    with mock.patch('app.receipt_inbox._email'):
        page = client.post('/review/wegmans/inbox', data={'action': 'run'}, follow_redirects=True).data.decode()
    assert 'No .json files' in page and 'no files' in page


def test_failure_email_goes_through_the_mail_server(folder):
    from app.models import NotificationLog
    with mock.patch('app.notify.send_email') as send:
        inbox.run()  # mail server not set up: nothing to send with, the run is still recorded
        assert not send.called and inbox.config()['last']['status'] == 'none'
        for key, value in (('smtp_host', 'mail.example.test'), ('email_from', 'a@example.test'),
                           ('email_to', 'b@example.test')):
            set_setting(key, value)
        db.session.commit()
        inbox.run()
    assert 'no receipt files' in send.call_args[0][0]
    assert NotificationLog.query.filter_by(channel='email', ok=True).count() == 1


def test_failure_email_uses_the_saved_gmail_app_password(folder):
    set_setting('imap_user', 'orders@example.test')
    set_setting('imap_password', 'app-password', secret=True)
    inbox.save_config(True, folder, 0, 8, 'me@example.test, not-an-address')
    db.session.commit()
    with mock.patch('app.notify.send_email') as send:
        inbox.run()
    cfg = send.call_args[0][2]
    assert (cfg['host'], cfg['port'], cfg['user'], cfg['password']) == ('smtp.gmail.com', 587, 'orders@example.test',
                                                                        'app-password')
    assert cfg['sender'] == 'orders@example.test' and cfg['to'] == ['me@example.test']


def test_failure_email_prefers_the_alert_mail_server_and_adds_the_address(folder):
    set_setting('imap_user', 'orders@example.test')
    set_setting('imap_password', 'app-password', secret=True)
    set_setting('smtp_host', 'mail.example.test')
    set_setting('smtp_user', 'alerts@example.test')
    set_setting('email_to', 'first@example.test')
    set_setting('wegmans_inbox_email', 'me@example.test')
    db.session.commit()
    cfg = inbox.mail_settings()
    assert cfg['host'] == 'mail.example.test' and cfg['user'] == 'alerts@example.test'
    assert cfg['to'] == ['first@example.test', 'me@example.test']


def test_card_shows_where_failures_go_and_never_the_password(client, tmp_path):
    from conftest import setup_admin
    setup_admin(client)
    import_export(base_export())
    set_setting('imap_user', 'orders@example.test')
    set_setting('imap_password', 'app-password-secret', secret=True)
    db.session.commit()
    page = client.post('/review/wegmans/inbox', data={'action': 'save', 'enabled': 'on', 'folder': str(tmp_path), 'day': '0',
                                                      'hour': '8', 'email': 'me@example.test'},
                       follow_redirects=True).data.decode()
    assert 'orders@example.test, me@example.test' in page or 'go to me@example.test' in page
    assert 'sent from orders@example.test through smtp.gmail.com' in page and 'app-password-secret' not in page
