"""Claude features, with the Anthropic client replaced by a fake (no network)."""
import json
from datetime import date
from types import SimpleNamespace
from unittest import mock

import anthropic
import httpx2
import pytest

from app import ai
from app.actual_sync import import_export
from app.crypto import set_setting
from app.extensions import db
from app.models import AiCall, AiNote, AiReport, Flag

TODAY = date(2026, 11, 15)


def fake_response(text, stop_reason='end_turn', input_tokens=1000, output_tokens=200):
    return SimpleNamespace(
        content=[SimpleNamespace(type='thinking', thinking=''), SimpleNamespace(type='text', text=text)],
        stop_reason=stop_reason,
        usage=SimpleNamespace(input_tokens=input_tokens, output_tokens=output_tokens,
                              cache_creation_input_tokens=0, cache_read_input_tokens=0))


class FakeClient:
    def __init__(self, responses):
        self.calls = []
        self.responses = list(responses)
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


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


def _data():
    import_export({
        'accounts': [{'id': 'chk-9876', 'name': 'Chase Checking ...9876', 'offbudget': False, 'closed': False,
                      'balance': 512345},
                     {'id': 'cc', 'name': 'Sapphire Visa 4421', 'offbudget': False, 'closed': False, 'balance': -80000}],
        'categoryGroups': [{'id': 'g1', 'name': 'Food'}, {'id': 'gi', 'name': 'Income', 'is_income': True}],
        'categories': [{'id': 'c1', 'name': 'Groceries', 'group_id': 'g1'},
                       {'id': 'ci', 'name': 'Paycheck', 'group_id': 'gi', 'is_income': True}],
        'payees': [{'id': 'p1', 'name': 'Kroger'}],
        'transactions': [
            {'id': 't1', 'account': 'cc', 'date': '2026-10-05', 'amount': -12345, 'payee': 'p1', 'category': 'c1',
             'imported_payee': 'KROGER #123 CINCINNATI'},
            {'id': 't2', 'account': 'chk-9876', 'date': '2026-10-01', 'amount': 400000, 'category': 'ci'},
            {'id': 't3', 'account': 'cc', 'date': '2026-11-02', 'amount': -2999,
             'imported_payee': 'SQ *JOES COFFEE 8812'},
        ]})
    db.session.commit()


def test_context_leaves_out_account_names_and_numbers(app):
    _data()
    text = json.dumps(ai.build_context(TODAY, merchants=True))
    for secret in ('9876', '4421', 'Chase Checking', 'Sapphire'):
        assert secret not in text
    assert 'Kroger' in text and 'Checking' in text  # merchants and account *types* are fine
    without = json.dumps(ai.build_context(TODAY, merchants=False))
    assert 'Kroger' not in without and 'Food: Groceries' in without
    ctx = ai.build_context(TODAY, merchants=True)
    assert ctx['net_worth']['total'] % 100 == 0  # rounded to $100


def test_call_records_cost_and_sends_fallbacks(claude):
    client = claude(fake_response('Hello'))
    assert ai.call('ask', 'sys', 'question', effort='low') == 'Hello'
    req = client.calls[0]
    assert req['model'] == 'claude-opus-5-5' and req['fallbacks'] == 'default'
    assert req['betas'] == ['server-side-fallback-2026-07-01']
    assert req['output_config'] == {'effort': 'low'}
    assert 'temperature' not in req and 'thinking' not in req
    row = AiCall.query.one()
    assert row.ok and row.input_tokens == 1000 and row.output_tokens == 200
    assert round(row.cost_cents, 4) == round((1000 * 4 + 200 * 20) / 1e6 * 100, 4)


def test_refusal_and_errors_are_readable(claude):
    claude(fake_response('', stop_reason='refusal'))
    with pytest.raises(ai.AIError, match='declined'):
        ai.call('ask', 'sys', 'q')
    request = httpx2.Request('POST', 'https://api.anthropic.com/v1/messages')
    claude(anthropic.AuthenticationError('bad key', response=httpx2.Response(401, request=request), body=None))
    with pytest.raises(ai.AIError, match='refused the API key'):
        ai.call('ask', 'sys', 'q')
    assert AiCall.query.filter_by(ok=False).count() == 1


def test_spending_cap_stops_calls(claude):
    set_setting('ai_cap', '0.01')
    db.session.add(AiCall(feature='ask', cost_cents=2.0))
    db.session.commit()
    client = claude(fake_response('never'))
    with pytest.raises(ai.AIError, match='cap'):
        ai.call('ask', 'sys', 'q')
    assert client.calls == []


def test_report_is_structured_and_stored(claude):
    _data()
    report = {'headline': 'A steady October.', 'summary': 'Income $4,000, spending $123.',
              'highlights': [{'title': 'Saved most of it', 'detail': '97% savings rate.'}],
              'watch': [], 'next_steps': [{'title': 'Move cash', 'detail': 'To high-yield savings.'}]}
    client = claude(fake_response(json.dumps(report)))
    row = ai.generate_report(date(2026, 10, 1), TODAY)
    assert row.month == '2026-10' and json.loads(row.data)['headline'] == 'A steady October.'
    req = client.calls[0]
    assert req['output_config']['format']['type'] == 'json_schema'
    # Snapshot travels in the cached system block, not the user turn
    assert 'Household snapshot' in req['system'][-1]['text'] and 'cache_control' in req['system'][-1]
    text = ai.report_text(row)
    assert 'Next steps:' in text and 'Move cash' in text
    assert 'Move cash' not in ai.report_text(row, details=False)


def test_monthly_report_runs_once(claude):
    _data()
    body = json.dumps({'headline': 'h', 'summary': 's', 'highlights': [], 'watch': [], 'next_steps': []})
    claude(fake_response(body))
    with mock.patch('app.ai.send_report') as send:
        assert ai.run_monthly(TODAY).month == '2026-10'
        assert send.called
        assert ai.run_monthly(TODAY) is None  # already written


def test_ask_includes_recent_questions(claude, app):
    from app.models import User
    _data()
    user = User(username='jordan', display_name='Jordan', password_hash='x')
    db.session.add(user)
    db.session.commit()
    client = claude(fake_response('About $123 on groceries.'), fake_response('Mostly Kroger.'))
    first = ai.ask('How much on groceries?', user, TODAY)
    assert first.answer == 'About $123 on groceries.'
    ai.ask('Where?', user, TODAY)
    second_prompt = client.calls[1]['messages'][0]['content']
    assert 'How much on groceries?' in second_prompt and 'About $123' in second_prompt


def test_explain_is_cached(claude):
    _data()
    flag = Flag(kind='unusual', fingerprint='u1', title='Kroger: $123 is more than usual', transaction_id='t1')
    db.session.add(flag)
    db.session.commit()
    client = claude(fake_response('Probably a big grocery run.'))
    assert ai.explain(f'flag:{flag.id}') == 'Probably a big grocery run.'
    assert ai.explain(f'flag:{flag.id}') == 'Probably a big grocery run.'  # second time from the cache
    assert len(client.calls) == 1
    sent = client.calls[0]['messages'][0]['content']
    assert 'KROGER #123' in sent and 'Sapphire' not in sent
    assert client.calls[0]['output_config'] == {'effort': 'low'}
    assert AiNote.query.count() == 1


def test_pages(client, claude):
    from conftest import setup_admin
    setup_admin(client)
    _data()
    assert client.get('/settings/claude').status_code == 200
    claude(fake_response('Groceries were $123.'))
    page = client.post('/ai/', data={'question': 'How much on groceries?'}).data.decode()
    assert 'Groceries were $123.' in page
    assert client.get('/ai/reports').status_code == 200
    claude(fake_response('A card payment processor charge from a coffee shop.'))
    client.post('/ai/explain', data={'subject': 'txn:t3', 'back': '/transactions'})
    assert 'coffee shop' in client.get('/transactions').data.decode()
    # Only same-site redirects
    resp = client.post('/ai/explain', data={'subject': 'txn:t3', 'back': '//evil.example'})
    assert 'evil' not in resp.headers['Location']


def test_disabled_means_no_calls(client, app):
    from conftest import setup_admin
    setup_admin(client)
    with mock.patch('app.ai._client') as make:
        page = client.post('/ai/', data={'question': 'hi'}, follow_redirects=True).data.decode()
        assert not make.called
    assert "Claude isn" in page


# --- category suggestions ------------------------------------------------------

def _uncategorized():
    _data()  # t3: SQ *JOES COFFEE (uncategorized), t1: Kroger -> Groceries (an example)
    from app.models import Transaction
    db.session.add(Transaction(id='t4', account_id='cc', date=TODAY.replace(day=10), amount=-8800,
                               imported_payee='SHELL OIL 57444'))
    db.session.commit()


def test_suggestions_are_made_and_stay_private(claude, app):
    from app import categorize
    from app.models import CategorySuggestion
    _uncategorized()
    # Category 1 is "Food: Groceries" (the only spending category); transaction order is newest first
    client = claude(fake_response(json.dumps({'suggestions': [
        {'t': 1, 'c': 0, 'confidence': 'low', 'reason': 'Gas station; no matching category'},
        {'t': 2, 'c': 1, 'confidence': 'medium', 'reason': 'Square payment at a coffee shop'},
    ]})))
    assert categorize.suggest(today=TODAY) == 2
    sent = client.calls[0]['messages'][0]['content']
    assert 'SQ *JOES COFFEE 8812' in sent and 'Kroger -> Food: Groceries' in sent
    assert 'Sapphire' not in sent and '4421' not in sent  # account names never sent
    assert client.calls[0]['output_config']['format']['type'] == 'json_schema'
    coffee = CategorySuggestion.query.filter_by(transaction_id='t3').one()
    assert coffee.category_id == 'c1' and coffee.confidence == 'medium'
    shell = CategorySuggestion.query.filter_by(transaction_id='t4').one()
    assert shell.category_id is None and shell.confidence == 'low'
    assert categorize.candidates(TODAY) == []  # nothing asked twice


def test_approved_suggestions_are_written_to_actual(claude, app):
    from app import categorize, receipts
    from app.models import CategorySuggestion, Transaction, User
    _uncategorized()
    user = User(username='jordan', display_name='Jordan', password_hash='x')
    db.session.add(user)
    db.session.add(CategorySuggestion(transaction_id='t3', category_id='c1', confidence='high'))
    db.session.commit()
    sug = CategorySuggestion.query.one()
    assert categorize.decide([sug.id], 'approve', user) == 1
    fake = {'results': [{'id': 't3', 'ok': True, 'message': 'updated'}]}
    with mock.patch('app.actual_sync.run_helper', return_value=fake) as helper, \
            mock.patch('app.actual_sync.run_sync'):
        receipts.apply_queued()
    change = helper.call_args.kwargs['extra']['changes'][0]
    assert change == {'id': 't3', 'account': 'cc', 'date': '2026-11-02', 'expectAmount': -2999,
                      'expectCategory': None, 'category': 'c1'}
    assert db.session.get(CategorySuggestion, sug.id).status == 'applied'
    # Categorized in Actual meanwhile -> drops off the list
    db.session.add(CategorySuggestion(transaction_id='t4', category_id='c1'))
    db.session.get(Transaction, 't4').category_id = 'c1'
    db.session.commit()
    categorize.refresh()
    assert CategorySuggestion.query.filter_by(transaction_id='t4').one().status == 'resolved'


def test_review_page_suggestions(client, claude):
    from conftest import setup_admin
    from app.models import CategorySuggestion
    setup_admin(client)
    _uncategorized()
    db.session.add(CategorySuggestion(transaction_id='t3', category_id='c1', confidence='high',
                                      reason='Coffee shop'))
    db.session.commit()
    page = client.get('/review/').data.decode()
    assert 'Category suggestions' in page and 'Re-check categories' in page and 'SQ *JOES COFFEE' in page and 'Coffee shop' in page
    sug = CategorySuggestion.query.one()
    client.post('/review/categories', data={'action': 'approve', 'sug': str(sug.id), f'cat_s{sug.id}': 'c1'})
    assert db.session.get(CategorySuggestion, sug.id).status == 'queued'


def test_category_suggestions_off(app):
    from app import categorize
    set_setting('ai_enabled', '1')
    set_setting('anthropic_key', 'k', secret=True)
    set_setting('ai_categorize', '0')
    db.session.commit()
    with mock.patch('app.ai._client') as make:
        assert categorize.run_after_sync() == 0
        assert not make.called


# --- re-checking categorized purchases --------------------------------------------

def _recheck_data():
    """Chewy bought twice under Food: Groceries, before a Dogs category existed."""
    _data()
    from app.models import Category, CategoryGroup, Transaction
    db.session.add_all([
        CategoryGroup(id='g2', name='Dogs'), Category(id='c2', name='Pet supplies', group_id='g2'),
        Transaction(id='t5', account_id='cc', date=date(2026, 10, 20), amount=-6400, category_id='c1',
                    imported_payee='CHEWY.COM'),
        Transaction(id='t6', account_id='cc', date=date(2026, 9, 15), amount=-5900, category_id='c1',
                    imported_payee='CHEWY.COM'),
        Transaction(id='t7', account_id='cc', date=date(2026, 10, 25), amount=-8000, category_id='c1',
                    payee_id='p1', payee_name='Kroger', imported_payee='KROGER #123'),
    ])
    db.session.commit()


def test_recheck_suggests_only_changes(claude, app):
    from app import categorize
    from app.models import CategorySuggestion, Transaction
    _recheck_data()
    # Categories: 1 = Dogs: Pet supplies, 2 = Food: Groceries. Newest first: t7, t5, t1, t6
    client = claude(fake_response(json.dumps({'suggestions': [
        {'t': 1, 'c': 2, 'confidence': 'high', 'reason': 'Grocery store'},
        {'t': 2, 'c': 1, 'confidence': 'high', 'reason': 'Online pet store'},
        {'t': 3, 'c': 2, 'confidence': 'high', 'reason': 'Grocery store'},
        {'t': 4, 'c': 1, 'confidence': 'medium', 'reason': 'Online pet store'},
    ]})))
    assert categorize.recheck(date(2026, 9, 1), date(2026, 11, 2)) == (4, 2, 0)
    sent = client.calls[0]['messages'][0]['content']
    assert 'current category' in sent and 'CHEWY.COM' in sent and 'Sapphire' not in sent
    assert 'more specific categor' in str(client.calls[0]['system'])
    chewy = CategorySuggestion.query.filter_by(transaction_id='t5').one()
    assert (chewy.kind, chewy.from_category_id, chewy.category_id) == ('recheck', 'c1', 'c2')
    assert CategorySuggestion.query.count() == 2
    # Purchases already on the list aren't asked about again
    assert {t.id for t in categorize.recheck_candidates(date(2026, 9, 1), date(2026, 11, 2))} == {'t1', 't7'}
    # Only the Dogs group: nothing there yet
    assert categorize.recheck_candidates(date(2026, 9, 1), date(2026, 11, 2), 'g:g2') == []
    # Changed in Actual meanwhile -> drops off
    db.session.get(Transaction, 't6').category_id = 'c2'
    db.session.commit()
    categorize.refresh()
    assert CategorySuggestion.query.filter_by(transaction_id='t6').one().status == 'resolved'
    assert CategorySuggestion.query.filter_by(transaction_id='t5').one().status == 'new'


def test_approve_takes_same_merchant_along(app):
    from app import categorize, receipts
    from app.models import CategorySuggestion, User
    _recheck_data()
    user = User(username='jordan', display_name='Jordan', password_hash='x')
    db.session.add(user)
    sug = CategorySuggestion(transaction_id='t5', kind='recheck', from_category_id='c1', category_id='c2',
                             confidence='high')
    db.session.add(sug)
    db.session.commit()
    assert categorize.merchant_counts([sug]) == {sug.id: 1}  # t6; Kroger isn't the same merchant
    assert categorize.decide([sug.id], 'approve', user, merchant={sug.id}) == 2
    other = CategorySuggestion.query.filter_by(transaction_id='t6').one()
    assert (other.kind, other.status, other.category_id) == ('merchant', 'queued', 'c2')
    fake = {'results': [{'id': 't5', 'ok': True, 'message': 'updated'}, {'id': 't6', 'ok': True, 'message': 'updated'}]}
    with mock.patch('app.actual_sync.run_helper', return_value=fake) as helper, mock.patch('app.actual_sync.run_sync'):
        receipts.apply_queued()
    changes = {c['id']: c for c in helper.call_args.kwargs['extra']['changes']}
    assert changes['t6']['expectCategory'] == 'c1' and changes['t6']['category'] == 'c2'


def test_ask_again(claude, app):
    from app import categorize
    from app.models import CategorySuggestion
    _uncategorized()
    sug = CategorySuggestion(transaction_id='t4', category_id=None, confidence='low', status='dismissed')
    db.session.add(sug)
    db.session.commit()
    client = claude(fake_response(json.dumps({'suggestions': [
        {'t': 1, 'c': 1, 'confidence': 'low', 'reason': 'Could be a snack at the gas station'}]})))
    assert categorize.ask_again([sug.id]) == 1
    assert 'earlier suggestion' in client.calls[0]['messages'][0]['content']
    sug = db.session.get(CategorySuggestion, sug.id)
    assert (sug.status, sug.category_id, sug.kind) == ('new', 'c1', 'uncategorized')


def test_recheck_from_review_page(client, claude):
    from conftest import setup_admin
    from app.models import CategorySuggestion
    setup_admin(client)
    _recheck_data()
    claude(fake_response(json.dumps({'suggestions': [{'t': 1, 'c': 1, 'confidence': 'high', 'reason': 'Pet store'}]})))
    resp = client.post('/review/categories', data={'action': 'recheck', 'start': '2026-10-15', 'end': '2026-10-21',
                                                   'scope': 'c1'}, follow_redirects=True)
    page = resp.data.decode()
    assert 'Claude re-checked 1 purchase and would change 1.' in page
    assert 'CHEWY.COM' in page and 'Pet store' in page and 'also 1 other purchase from this merchant' in page
    assert CategorySuggestion.query.one().transaction_id == 't5'


# --- ✨ suggestions on the planning form ----------------------------------------------

def test_autofill_parse():
    from app import autofill
    r = autofill.parse('Based on your Kroger and dining totals.\nVALUE: 64,500\nCONFIDENCE: medium')
    assert r == {'value': '64500', 'explanation': 'Based on your Kroger and dining totals.',
                 'confidence': 'medium', 'sources': []}
    assert autofill.parse('x\nVALUE: 6.5\nCONFIDENCE: HIGH')['value'] == '6.5'
    with pytest.raises(autofill.AutofillError):
        autofill.parse('I am not sure.')
    assert autofill.field_key('p1_ss_monthly') == ('ss_monthly', 1)
    assert autofill.supported('l_k401') and autofill.supported('p0_pre65_health')
    assert not autofill.supported('p0_name') and not autofill.supported('csrf_token')


def test_autofill_uses_web_search_for_yearly_facts(claude):
    from app import autofill
    from app.models import User
    _data()
    user = User(username='jordan', display_name='Jordan', password_hash='x')
    db.session.add(user)
    db.session.commit()
    cited = SimpleNamespace(type='text', text='The IRS limit for 2027 is $25,000. ',
                            citations=[SimpleNamespace(url='https://www.irs.gov/x', title='IRS limits')])
    paused = SimpleNamespace(content=[SimpleNamespace(type='server_tool_use')], stop_reason='pause_turn',
                             usage=SimpleNamespace(input_tokens=500, output_tokens=50,
                                                   server_tool_use=SimpleNamespace(web_search_requests=1)))
    done = SimpleNamespace(content=[cited, SimpleNamespace(type='text', text='\nVALUE: 25000\nCONFIDENCE: high')],
                           stop_reason='end_turn',
                           usage=SimpleNamespace(input_tokens=800, output_tokens=60))
    client = claude(paused, done)
    r = autofill.suggest('l_k401', {'l_k401': '24500', 'p0_name': 'Jordan'}, user)
    assert r['value'] == '25000' and r['confidence'] == 'high'
    assert r['sources'] == [{'title': 'IRS limits', 'url': 'https://www.irs.gov/x'}]
    assert client.calls[0]['tools'][0]['type'] == 'web_search_20260209'
    # The paused turn is sent back so the server can resume it
    assert client.calls[1]['messages'][1]['role'] == 'assistant'
    row = AiCall.query.one()
    assert row.input_tokens == 1300 and row.cost_cents > 1.0  # tokens + one search ($0.01)
    # Fields about the household don't search the web
    claude(fake_response('From your spending.\nVALUE: 60000\nCONFIDENCE: medium'))
    autofill.suggest('spending', {}, user)
    assert 'tools' not in ai._client('k').calls[0]


def test_autofill_endpoint(client, claude):
    from conftest import setup_admin
    setup_admin(client)
    _data()
    claude(fake_response('About $2,300 from the SSA formula; check ssa.gov.\nVALUE: 2300\nCONFIDENCE: low'))
    resp = client.post('/plan/autofill', json={'field': 'p1_ss_monthly',
                                               'values': {'p1_name': 'Alex', 'p1_salary': '90000'}})
    assert resp.status_code == 200 and resp.json['value'] == '2300'
    sent = ai._client('k').calls[0]['messages'][0]['content']
    assert 'Alex' in sent and 'Social Security' in sent
    assert client.post('/plan/autofill', json={'field': 'p0_name'}).status_code == 400
    page = client.get('/plan/profile').data.decode()
    assert 'data-ai-fields="p0_retire_age' in page
    set_setting('ai_autofill', '0')
    db.session.commit()
    assert client.post('/plan/autofill', json={'field': 'spending'}).status_code == 400
    assert 'data-ai-fields=""' in client.get('/plan/profile').data.decode()


def test_transfers_get_no_category_and_drop_off(claude, client):
    from conftest import setup_admin
    from app import categorize
    from app.models import CategorySuggestion, Transaction
    setup_admin(client)
    _data()
    db.session.add(Transaction(id='t8', account_id='chk-9876', date=date(2026, 10, 20), amount=-15000,
                               imported_payee='Transfer to Sav Xxxxx4321 10/20'))
    db.session.commit()
    claude(fake_response(json.dumps({'suggestions': [
        {'t': 1, 'c': 1, 'confidence': 'high', 'reason': 'Coffee shop'},
        {'t': 2, 'c': 1, 'confidence': 'high', 'reason': 'Transfer: to the household savings account'}]})))
    assert categorize.suggest(today=TODAY) == 2
    xfer = CategorySuggestion.query.filter_by(transaction_id='t8').one()
    assert xfer.category_id is None and xfer.confidence == 'low'
    # a suggestion pointing at a category that's gone from Actual
    db.session.get(CategorySuggestion, CategorySuggestion.query.filter_by(transaction_id='t3').one().id).category_id = 'gone'
    db.session.commit()
    page = client.get('/review/').data.decode()
    assert 'set the payee to the other account' in page and 'no longer in Actual' in page
    # made a transfer in Actual -> off the list
    db.session.get(Transaction, 't8').transfer_id = 'sav-side'
    db.session.commit()
    categorize.refresh()
    assert db.session.get(CategorySuggestion, xfer.id).status == 'resolved'
