"""Auto-approving exact emailed orders, and skipping orders that never got a charge."""
from datetime import date, timedelta

from app import receipts
from app.actual_sync import import_export
from app.crypto import set_setting
from app.extensions import db
from app.models import ReceiptItem, ReceiptOrder
from test_phase3 import base_export

TODAY = date.today()


def order(oid, total, items, tax=0, txn='a1', day=TODAY, store='amazon'):
    o = ReceiptOrder(message_id=f'm{oid}', store=store, order_date=day, total=total, tax=tax or None,
                     items=[ReceiptItem(name=n, price=p) for n, p in items])
    db.session.add(o)
    db.session.flush()
    if txn:
        o.transaction_id, o.match_kind = txn, 'auto'
        receipts.suggest(o)
    db.session.commit()
    return o


def charges(*amounts):
    return base_export([{'id': f'a{i + 1}', 'account': 'cc', 'date': TODAY.isoformat(), 'amount': -a,
                         'category': 'c-shop', 'imported_payee': 'AMZN Mktp US'} for i, a in enumerate(amounts)])


def test_only_sure_exact_orders_go_through(app):
    import_export(charges(2150, 2150, 2150, 1000))
    good = order(1, 2150, [('Bounty Paper Towels 12 rolls', 2000)], tax=150, txn='a1')
    short = order(2, 2150, [('Bounty Paper Towels 12 rolls', 1500)], tax=150, txn='a2')   # an item was missed
    guess = order(3, 2150, [('Gizmo XL-200', 2000)], tax=150, txn='a3')                  # nothing recognized it
    wrong = order(4, 2150, [('Bounty Paper Towels 12 rolls', 2000)], tax=150, txn='a4')  # charge is $10.00
    assert good.items[0].source == 'keyword' and guess.items[0].source == 'charge'

    assert receipts.approve_and_write() == 0                 # off unless you tick it
    assert good.status == 'new'
    set_setting('email_auto_approve', '1')
    db.session.commit()
    assert receipts.approve_and_write() == 1
    assert [o.status for o in (good, short, guess, wrong)] == ['queued', 'new', 'new', 'new']
    assert good.decided_by_id is None and 'automatically' in good.result


def test_wegmans_and_photos_follow_their_own_rules(app):
    import_export(charges(2222))
    set_setting('email_auto_approve', '1')
    set_setting('wegmans_auto_approve', '0')
    db.session.commit()
    o = order(1, 2000, [('Bounty Paper Towels', 2000)], store='wegmans')
    receipts.approve_and_write()
    assert o.status == 'new'


def test_skip_stale_orders(client):
    from conftest import setup_admin
    setup_admin(client)
    import_export(charges())
    old = order(1, 999, [('Old thing', 999)], txn=None, day=TODAY - timedelta(days=70))
    recent = order(2, 888, [('New thing', 888)], txn=None, day=TODAY - timedelta(days=20))
    page = client.get('/review/').data.decode()
    assert 'Skip 1 older than 60 days' in page
    resp = client.post('/review/skip-stale', follow_redirects=True)
    assert 'Skipped 1 order' in resp.data.decode()
    assert db.session.get(ReceiptOrder, old.id).status == 'ignored'
    assert db.session.get(ReceiptOrder, recent.id).status == 'new'


def test_email_auto_switch_on_review(client):
    from conftest import setup_admin
    setup_admin(client)
    import_export(charges(2150))
    set_setting('receipts_enabled', '1')
    db.session.commit()
    o = order(1, 2150, [('Bounty Paper Towels 12 rolls', 2000)], tax=150)
    page = client.get('/review/').data.decode()
    assert 'Emailed orders' in page and '<strong>1</strong> of the orders below would go through now' in page
    resp = client.post('/review/email-auto', data={'auto': 'on'}, follow_redirects=True).data.decode()
    assert '1 waiting now passed the checks' in resp
    assert db.session.get(ReceiptOrder, o.id).status == 'queued'
    client.post('/review/email-auto', data={})
    assert receipts.email_auto_approve_on() is False
