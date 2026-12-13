"""History check (whole-history transfers and duplicates) and Claude for older purchases."""
import json

from app import categorize, history_check
from app.actual_sync import import_export
from app.extensions import db
from app.models import Account, CategorySuggestion
from test_ai import claude, fake_response  # noqa: F401 - fixture


def export(txns):
    return {
        'accounts': [{'id': 'chk', 'name': 'Chase Checking', 'offbudget': False, 'closed': False, 'balance': 100000},
                     {'id': 'amex', 'name': 'Amex Blue Cash', 'offbudget': False, 'closed': False, 'balance': -5000}],
        'categoryGroups': [{'id': 'g1', 'name': 'Living'}],
        'categories': [{'id': 'c-groc', 'name': 'Groceries', 'group_id': 'g1'},
                       {'id': 'c-fun', 'name': 'Fun', 'group_id': 'g1'}],
        'payees': [{'id': 'kroger', 'name': 'Kroger'}, {'id': 'cafe', 'name': 'Cafe'}],
        'transactions': txns,
    }


HISTORY = [
    # a card payment that isn't linked: out of checking, into the card a day later
    {'id': 'p-out', 'account': 'chk', 'date': '2024-03-05', 'amount': -50000, 'imported_payee': 'AMEX EPAYMENT ACH PMT'},
    {'id': 'p-in', 'account': 'amex', 'date': '2024-03-06', 'amount': 50000, 'imported_payee': 'PAYMENT THANK YOU'},
    # a payment whose other side isn't in Actual, filed as spending
    {'id': 'lone', 'account': 'chk', 'date': '2024-04-10', 'amount': -30000, 'imported_payee': 'CHASE CARD AUTOPAY',
     'category': 'c-fun'},
    # a properly linked transfer: fine
    {'id': 'l1', 'account': 'chk', 'date': '2024-05-02', 'amount': -20000, 'transfer_id': 'l2',
     'imported_payee': 'ONLINE TRANSFER'},
    {'id': 'l2', 'account': 'amex', 'date': '2024-05-02', 'amount': 20000, 'transfer_id': 'l1'},
    # an import overlap: the same purchase twice
    {'id': 'd1', 'account': 'amex', 'date': '2024-06-01', 'amount': -8423, 'payee': 'kroger', 'category': 'c-groc'},
    {'id': 'd2', 'account': 'amex', 'date': '2024-06-01', 'amount': -8423, 'payee': 'kroger', 'category': 'c-groc'},
    # two small coffees on different days: not duplicates
    {'id': 'k1', 'account': 'amex', 'date': '2024-06-02', 'amount': -350, 'payee': 'cafe', 'category': 'c-fun'},
    {'id': 'k2', 'account': 'amex', 'date': '2024-06-03', 'amount': -350, 'payee': 'cafe', 'category': 'c-fun'},
    # older purchases with no category
    {'id': 'u1', 'account': 'amex', 'date': '2024-07-01', 'amount': -2599, 'imported_payee': 'TST* JOES PIZZA'},
    {'id': 'u2', 'account': 'amex', 'date': '2025-02-01', 'amount': -4500, 'imported_payee': 'WEGMANS #23'},
]


def test_history_check_finds_what_alerts_dont(app):
    import_export(export(HISTORY))
    r = history_check.report()
    assert [(o.id, i.id) for o, i in r['pairs']] == [('p-out', 'p-in')]
    assert [t.id for t in r['lone']] == ['lone']
    assert [(a.id, b.id) for a, b in r['duplicates']] == [('d1', 'd2')]
    assert r['pair_years'] == [(2024, [1, 50000])]


def test_history_check_page(client):
    from conftest import setup_admin
    setup_admin(client)
    import_export(export(HISTORY))
    page = client.get('/reports/history-check').data.decode()
    assert 'History check' in page and "Transfers that aren't linked" in page
    assert 'AMEX EPAYMENT' in page and 'CHASE CARD AUTOPAY' in page and 'Possible duplicates' in page
    assert '/transactions?ids=p-out%2Cp-in' in page or '/transactions?ids=p-out,p-in' in page


def test_older_purchases_by_year_and_estimate(app):
    import_export(export(HISTORY))
    years = categorize.older_by_year()
    assert [(y, n) for y, n, _ in years] == [(2025, 1), (2024, 2)]  # u2; u1 and the uncategorized payment out
    assert 0 < years[0][2] < 50  # cents, rough


def test_suggest_older_purchases(app, claude):  # noqa: F811
    import_export(export(HISTORY))
    client = claude(fake_response(json.dumps({'suggestions': [
        {'t': 1, 'c': 2, 'confidence': 'high', 'reason': 'Wegmans is a grocery store'},
        {'t': 2, 'c': 1, 'confidence': 'medium', 'reason': 'pizza place'},
        {'t': 3, 'c': 0, 'confidence': 'low', 'reason': 'Transfer: card payment'}]})))
    from datetime import date
    asked, made, over = categorize.suggest_older(date(2024, 1, 1), date(2025, 12, 31))
    assert (asked, over) == (3, 0) and made == 3
    sugs = {s.transaction_id: s for s in CategorySuggestion.query}
    assert sugs['u2'].category_id == 'c-groc' and sugs['p-out'].category_id is None
    assert 'TST* JOES PIZZA' in client.calls[0]['messages'][0]['content']
    assert categorize.older_by_year() == []  # all asked; not asked again
    assert db.session.get(Account, 'amex') is not None


def test_review_page_offers_older_purchases(client):
    from conftest import setup_admin
    from app.crypto import set_setting
    setup_admin(client)
    import_export(export(HISTORY))
    set_setting('ai_enabled', '1')
    set_setting('anthropic_key', 'sk-ant-test', secret=True)
    db.session.commit()
    page = client.get('/review/').data.decode()
    assert 'Older purchases without a category' in page and '<strong>2024</strong>:' in page
    assert 'value="2024-01-01"' in page
