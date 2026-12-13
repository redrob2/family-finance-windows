"""Claude: monthly report, questions about your money, and explanations.

What Claude sees is a summary built here (build_context), never raw data:
totals by month and category, account *types* (no names or numbers),
balances rounded to $100, plan and investment figures, and - only if the
"include merchant names" option is on - merchant names with totals.

Every call is recorded (feature, tokens, estimated cost; not the content)
and calls stop for the month once the spending cap is reached.
"""
import json
from collections import defaultdict
from datetime import date, timedelta

import anthropic
from flask import current_app

from .crypto import get_setting
from .extensions import db
from .finance import budget_account
from .models import (Account, AiCall, AiNote, AiQuestion, AiReport, Category, CategoryGroup,
                     Flag, Transaction, utcnow)

MODEL = 'claude-opus-5-5'
PRICE_PER_MTOK = {'input': 4.00, 'output': 20.00}  # USD, claude-opus-5-5
DEFAULT_CAP_DOLLARS = 10.0
FALLBACK_BETA = 'server-side-fallback-2026-07-01'


class AIError(Exception):
    pass


# --- settings ---------------------------------------------------------------------

def config():
    return {
        'enabled': get_setting('ai_enabled') == '1',
        'key': get_setting('anthropic_key') or '',
        'report': get_setting('ai_report', '1') == '1',
        'ask': get_setting('ai_ask', '1') == '1',
        'explain': get_setting('ai_explain', '1') == '1',
        'categorize': get_setting('ai_categorize', '1') == '1',
        'autofill': get_setting('ai_autofill', '1') == '1',
        'merchants': get_setting('ai_merchants', '1') == '1',
        'report_email': get_setting('ai_report_email', '1') == '1',
        'report_ha': get_setting('ai_report_ha', '1') == '1',
        'cap': float(get_setting('ai_cap') or DEFAULT_CAP_DOLLARS),
    }


def available(feature):
    cfg = config()
    return cfg['enabled'] and bool(cfg['key']) and cfg.get(feature, False)


def month_spend_cents(today=None):
    today = today or date.today()
    start = today.replace(day=1)
    total = (db.session.query(db.func.sum(AiCall.cost_cents))
             .filter(AiCall.at >= start).scalar())
    return total or 0.0


# --- the call -----------------------------------------------------------------------

def _client(key):
    return anthropic.Anthropic(api_key=key, max_retries=2, timeout=180.0)


WEB_SEARCH_TOOL = {'type': 'web_search_20260209', 'name': 'web_search', 'max_uses': 3}
WEB_SEARCH_DOLLARS = 0.01   # $10 per 1,000 searches
MAX_CONTINUATIONS = 3


def call(feature, system, user_content, user=None, effort='medium', schema=None, max_tokens=16000,
         web_search=False, with_sources=False):
    """One request to Claude. Returns the text (or parsed JSON when `schema`
    is given); with `with_sources`, a (text, [(title, url)]) pair from any web
    searches. Raises AIError with a message fit to show."""
    cfg = config()
    if not cfg['enabled'] or not cfg['key']:
        raise AIError('Claude is not set up (Settings → Claude).')
    if month_spend_cents() >= cfg['cap'] * 100:
        raise AIError(f"This month's Claude spending cap (${cfg['cap']:.2f}) has been reached. "
                      'Raise it in Settings → Claude, or wait until next month.')
    parts = [system] if isinstance(system, str) else list(system)
    output_config = {'effort': effort}
    if schema:
        output_config['format'] = {'type': 'json_schema', 'schema': schema}
    record = AiCall(feature=feature, model=MODEL, user_id=user.id if user is not None else None,
                    input_tokens=0, output_tokens=0, cost_cents=0.0)
    messages = [{'role': 'user', 'content': user_content}]
    extra = {'tools': [WEB_SEARCH_TOOL]} if web_search else {}
    content = []
    try:
        for _ in range(MAX_CONTINUATIONS + 1):
            response = _client(cfg['key']).beta.messages.create(
                model=MODEL,
                max_tokens=max_tokens,
                # If a request is declined by the safety filter, the API retries it
                # on Anthropic's recommended fallback model instead of failing
                betas=[FALLBACK_BETA],
                fallbacks='default',
                # Stable instructions first, then the snapshot; the last block is cached so
                # follow-up questions within a few minutes reuse it at a tenth of the cost
                system=[{'type': 'text', 'text': part, **({'cache_control': {'type': 'ephemeral'}}
                                                           if i == len(parts) - 1 else {})}
                        for i, part in enumerate(parts)],
                output_config=output_config,
                messages=messages,
                **extra,
            )
            _add_usage(record, response.usage)
            content += list(response.content)
            if response.stop_reason != 'pause_turn':
                break
            # A long web search paused the turn: send it back and the server resumes
            messages = [messages[0], {'role': 'assistant', 'content': response.content}]
    except anthropic.AuthenticationError:
        _fail(record, 'invalid API key')
        raise AIError('Anthropic refused the API key. Check it in Settings → Claude.')
    except anthropic.PermissionDeniedError:
        _fail(record, 'permission denied')
        raise AIError("The API key doesn't have access to this model.")
    except anthropic.RateLimitError:
        _fail(record, 'rate limited')
        raise AIError('Claude is busy right now (rate limit). Try again in a minute.')
    except anthropic.BadRequestError as e:
        _fail(record, f'bad request: {e.message}'[:300])
        current_app.logger.warning('Claude request rejected: %s', e.message)
        raise AIError('Claude rejected the request. Details are in the container log.')
    except anthropic.APIStatusError as e:
        _fail(record, f'API error {e.status_code}')
        raise AIError(f'Claude had a problem ({e.status_code}). Try again later.')
    except anthropic.APIConnectionError:
        _fail(record, 'connection error')
        raise AIError("Couldn't reach Anthropic. Check the server's internet connection.")
    db.session.add(record)
    db.session.commit()

    if response.stop_reason == 'refusal':
        raise AIError("Claude declined to answer that. Try rephrasing the question.")
    text = ''.join(b.text for b in content if b.type == 'text').strip()
    if response.stop_reason == 'max_tokens' and schema:
        raise AIError('The answer was cut off. Try again.')
    if schema:
        try:
            text = json.loads(text)
        except ValueError:
            raise AIError('Claude returned something unreadable. Try again.')
    if with_sources:
        return text, _sources(content)
    return text


def _sources(content, limit=4):
    """(title, url) for pages Claude cited from its web searches."""
    seen, out = set(), []
    for b in content:
        for c in (getattr(b, 'citations', None) or []):
            url = getattr(c, 'url', None)
            if url and url not in seen and url.startswith('https://'):
                seen.add(url)
                out.append((getattr(c, 'title', None) or url, url))
    return out[:limit]


def _add_usage(record, usage):
    record.input_tokens += (usage.input_tokens or 0) + (getattr(usage, 'cache_creation_input_tokens', 0) or 0)         + (getattr(usage, 'cache_read_input_tokens', 0) or 0)
    record.output_tokens += usage.output_tokens or 0
    record.cost_cents += _cost_cents(usage)
    searches = getattr(getattr(usage, 'server_tool_use', None), 'web_search_requests', 0) or 0
    record.cost_cents += searches * WEB_SEARCH_DOLLARS * 100


def _cost_cents(usage):
    p_in, p_out = PRICE_PER_MTOK['input'], PRICE_PER_MTOK['output']
    fresh = usage.input_tokens or 0
    write = getattr(usage, 'cache_creation_input_tokens', 0) or 0
    read = getattr(usage, 'cache_read_input_tokens', 0) or 0
    dollars = (fresh * p_in + write * p_in * 1.25 + read * p_in * 0.1 + (usage.output_tokens or 0) * p_out) / 1e6
    return dollars * 100


def _fail(record, error):
    record.ok, record.error = False, error[:300]
    db.session.add(record)
    db.session.commit()


# --- what Claude gets to see ----------------------------------------------------------

def _r(cents, step=1000):
    """Round cents to whole dollars (or $10 / $100 steps)."""
    if cents is None:
        return None
    dollars = cents / 100
    return int(round(dollars / (step / 100)) * (step / 100)) if step > 100 else round(dollars)


def build_context(today=None, merchants=None):
    """A privacy-reduced snapshot of the household's finances, as JSON-able dict."""
    from . import finance, household, investments, planner
    from .recurring import find_series
    today = today or date.today()
    if merchants is None:
        merchants = config()['merchants']
    s = finance.summary(today)
    sheet = s['sheet']
    ctx = {'today': today.isoformat(), 'history_starts': s['data_start'].isoformat() if s['data_start'] else None,
           'full_months_of_history': s['history_months']}

    ctx['net_worth'] = {'total': _r(sheet['net_worth'], 10000),
                        'by_type': {g: _r(v, 10000) for g, v in sheet['group_totals'].items()}}
    ctx['accounts'] = sorted(a.kind_label for a in Account.query.filter_by(removed=False, closed=False))
    ctx['cash_flow_by_month'] = [{'month': m['month'].strftime('%Y-%m'), 'income': _r(m['income']),
                                  'spending': _r(m['spending']), 'partial_month': m['partial']}
                                 for m in finance.monthly_cash_flow(12, today)]
    ctx['typical_monthly_spending'] = _r(s['avg_monthly_spending'])
    ctx['savings_rate_3mo'] = round(s['savings_rate'], 3) if s['savings_rate'] is not None else None
    ctx['emergency_fund_months'] = round(s['emergency_months'], 1) if s['emergency_months'] else None

    # Spending by category for the last 6 months
    start = finance.add_months(today.replace(day=1), -5)
    groups = {g.id: g.name for g in CategoryGroup.query.all()}
    cats = {c.id: (c.name, groups.get(c.group_id, ''), c.is_income) for c in Category.query.all()}
    by_cat = defaultdict(lambda: defaultdict(int))
    by_payee = defaultdict(int)
    q = (Transaction.query.join(Account, Account.id == Transaction.account_id)
         .filter(budget_account(), Transaction.is_parent.is_(False),
                 Transaction.transfer_id.is_(None), Transaction.starting_balance.is_(False),
                 Transaction.date >= start, Transaction.date <= today))
    for t in q:
        name, group, is_income = cats.get(t.category_id, ('Uncategorized', '', t.amount > 0))
        if is_income:
            continue
        by_cat[f'{group}: {name}' if group else name][t.date.strftime('%Y-%m')] -= t.amount
        if t.date >= today - timedelta(days=92):
            by_payee[t.payee_name or t.imported_payee or 'Unknown'] -= t.amount
    ctx['spending_by_category_by_month'] = {c: {m: _r(v) for m, v in sorted(months.items())}
                                            for c, months in sorted(by_cat.items())}
    if merchants:
        top = sorted(by_payee.items(), key=lambda kv: -kv[1])[:30]
        ctx['top_merchants_last_3_months'] = {p: _r(v) for p, v in top}
        ctx['recurring_charges'] = [
            {'payee': x.name, 'how_often': x.cadence, 'amount': _r(x.last_amount if x.fixed else x.typical),
             'per_year': _r(x.yearly_cost), 'fixed_price': x.fixed, 'income': x.is_income}
            for x in find_series()]
    else:
        ctx['recurring_charges_total_per_year'] = _r(sum(x.yearly_cost for x in find_series() if not x.is_income))

    flags = Flag.query.filter_by(status='open').order_by(Flag.created_at.desc()).limit(20).all()
    ctx['open_alerts'] = [f.title if merchants else f.kind for f in flags]

    pf = investments.build()
    if pf.positions:
        ctx['investments'] = {
            'total': _r(pf.total, 10000),
            'mix_percent': {k: round(v * 100 / pf.total) for k, v in pf.by_class.items()} if pf.total else {},
            'target_mix_percent': investments.get_target(),
            'average_fund_fee_percent': round(pf.weighted_er, 3) if pf.weighted_er is not None else None,
            'findings': [f['title'] for f in investments.findings(pf, investments.get_target())],
        }

    prof = planner.load_profile()
    people = planner.active_people(prof, today)
    if people:
        ctx['household'] = {
            'people': [{'name': p['name'] or 'Person', 'age': p['age'], 'retire_age': p['retire_age'],
                        'part_time': ({'from_age': p['pt_age'], 'days_per_week': p['pt_days']}
                                      if p.get('pt_age') else None)} for p in people],
            'pets': [{'kind': d['kind'], 'age': d['age'], 'size': d['size'], 'senior': d['senior']}
                     for d in household.summary(prof['household'].get('members') or [])['pets']],
            'planned_retirement_spending': prof['household'].get('spending'),
        }
        if planner.is_ready(prof):
            try:
                _, result = planner.run(prof, today, runs=600)
                ctx['retirement_plan'] = {'chance_money_lasts': round(result['success'], 2),
                                          'typical_balance_at_retirement': _r(result['at_retirement']['p50'] * 100, 10000)}
            except Exception:  # noqa: BLE001 - the plan is optional context
                pass
    return ctx


BASE_SYSTEM = """You help a two-person household understand their own finances. You are given a
snapshot of their numbers as JSON (amounts are US dollars, rounded; account names
and numbers are deliberately left out). Today's date and how much history exists
are in the snapshot.

Ground every statement in the snapshot. If the snapshot doesn't contain what's
needed, say what's missing rather than guessing. Short history (a few months)
makes averages and trends less reliable: say so when it matters.

You may explain general financial concepts and trade-offs, but you are not their
financial advisor: don't tell them which specific securities to buy or sell. For
decisions with big consequences, suggest a fee-only fiduciary advisor or a tax
professional.

Write plainly and briefly for a non-expert. No jargon without a short explanation."""


def _snapshot_block(ctx):
    return 'Household snapshot:\n' + json.dumps(ctx, separators=(',', ':'), default=str)


# --- features ---------------------------------------------------------------------------

_ITEM = {'type': 'object',
         'properties': {'title': {'type': 'string'}, 'detail': {'type': 'string'}},
         'required': ['title', 'detail'], 'additionalProperties': False}
REPORT_SCHEMA = {
    'type': 'object',
    'properties': {
        'headline': {'type': 'string', 'description': 'One sentence: how the month went'},
        'summary': {'type': 'string', 'description': 'Two or three sentences with the key numbers'},
        'highlights': {'type': 'array', 'items': _ITEM,
                       'description': 'What went well or changed notably (2-4)'},
        'watch': {'type': 'array', 'items': _ITEM,
                  'description': 'Things worth attention: overspending, alerts, risks (0-4)'},
        'next_steps': {'type': 'array', 'items': _ITEM,
                       'description': 'Two or three concrete, doable actions for next month'},
    },
    'required': ['headline', 'summary', 'highlights', 'watch', 'next_steps'],
    'additionalProperties': False,
}


def generate_report(month=None, today=None, user=None):
    """Write (or rewrite) the report for `month` (a date in that month; default last month)."""
    from . import finance
    today = today or date.today()
    month = (month or finance.add_months(today.replace(day=1), -1)).replace(day=1)
    ctx = build_context(today)
    prompt = (f'Write the monthly report for {month:%B %Y}. Compare it with the months before it in '
              'the snapshot. Cover income, spending and the savings rate, the biggest category '
              'changes and why they likely happened, the open alerts that matter, investments and '
              'the retirement plan if present, and the dogs\' costs if relevant. Finish with two or '
              'three concrete next steps.')
    data = call('report', [BASE_SYSTEM, _snapshot_block(ctx)], prompt, user=user,
                effort='medium', schema=REPORT_SCHEMA)
    key = month.strftime('%Y-%m')
    row = AiReport.query.filter_by(month=key).first() or AiReport(month=key)
    row.data = json.dumps(data)
    row.created_at = utcnow()
    db.session.add(row)
    db.session.commit()
    return row


def report_text(report, details=True):
    """Plain-text version for email and phone notifications."""
    d = json.loads(report.data)
    lines = [d['headline'], '', d['summary']]
    if details:
        for title, key in (('Highlights', 'highlights'), ('Worth watching', 'watch'), ('Next steps', 'next_steps')):
            if d.get(key):
                lines += ['', title + ':'] + [f'• {i["title"]}: {i["detail"]}' for i in d[key]]
    return '\n'.join(lines)


def monthly_report_due(today=None):
    """After the 1st of a month: last month's report, if not written yet."""
    from . import finance
    if not available('report'):
        return None
    today = today or date.today()
    month = finance.add_months(today.replace(day=1), -1)
    if AiReport.query.filter_by(month=month.strftime('%Y-%m')).first():
        return None
    return month


def send_report(report):
    """Send by the channels chosen in Settings → Claude."""
    from . import notify
    cfg = config()
    d = json.loads(report.data)
    month = date.fromisoformat(report.month + '-01')
    sent = False
    if cfg['report_ha'] and notify.ha_config()['enabled']:
        try:
            notify.send_ha(f'{month:%B} money report', d['headline'][:240], tag='finance-report')
            notify._log('ha', True, f'{month:%B} report')
            sent = True
        except Exception as e:  # noqa: BLE001 - logged in Settings → Alerts
            notify._log('ha', False, f'{month:%B} report', str(e))
    mail = notify.email_config()
    if cfg['report_email'] and mail['enabled']:
        body = report_text(report, details=mail['details'])
        if not mail['details']:
            body = (f'Your {month:%B} money report is ready.\n\n{d["headline"]}\n\n'
                    'Open the app to read it (home network or VPN).')
        link = notify.app_link('/ai/reports')
        if link:
            body += f'\n\n{link}'
        try:
            notify.send_email(f'{current_app.config["APP_NAME"]}: {month:%B} report', body, mail)
            notify._log('email', True, f'{month:%B} report')
            sent = True
        except Exception as e:  # noqa: BLE001
            notify._log('email', False, f'{month:%B} report', str(e))
    report.sent_at = utcnow() if sent else report.sent_at
    db.session.commit()
    return sent


def run_monthly(today=None):
    """Called after each sync: write and send last month's report once."""
    month = monthly_report_due(today)
    if month is None:
        return None
    report = generate_report(month, today)
    send_report(report)
    return report


def ask(question, user, today=None):
    """Answer a question about the household's money. Recent questions from
    the same person (last hour) are included so follow-ups work."""
    ctx = build_context(today)
    recent = (AiQuestion.query.filter(AiQuestion.user_id == user.id,
                                      AiQuestion.created_at >= utcnow() - timedelta(hours=1),
                                      AiQuestion.answer.isnot(None))
              .order_by(AiQuestion.id.desc()).limit(3).all())[::-1]
    earlier = ''.join(f'\n\nEarlier question: {q.question}\nYour answer: {q.answer}' for q in recent)
    content = (f'{earlier.strip()}\n\nQuestion from {user.display_name}: {question}\n\n'
               'Answer in plain text (no Markdown headings or tables; short paragraphs and simple '
               'dashes for lists are fine). Keep it under 250 words unless the question needs more.')
    row = AiQuestion(user_id=user.id, question=question[:2000])
    db.session.add(row)
    db.session.commit()
    row.answer = call('ask', [BASE_SYSTEM, _snapshot_block(ctx)], content.strip(), user=user, effort='medium')
    db.session.commit()
    return row


def explain(subject, user=None):
    """Explain an alert ('flag:<id>') or a transaction ('txn:<id>'). Cached."""
    existing = AiNote.query.filter_by(subject=subject).first()
    if existing:
        return existing.text
    kind, _, ident = subject.partition(':')
    if kind == 'flag':
        flag = db.session.get(Flag, int(ident))
        if flag is None:
            raise AIError('That alert no longer exists.')
        ids = [i for i in (flag.related_ids or flag.transaction_id or '').split(',') if i]
        txns = Transaction.query.filter(Transaction.id.in_(ids)).all() if ids else []
        about = {'alert': flag.title, 'details': flag.detail, 'severity': flag.severity,
                 'transactions': [_txn_facts(t) for t in txns]}
        ask_for = ('Explain this alert in two or three sentences: what probably happened and '
                   'what, if anything, they should do (e.g. who to call, what to check).')
    elif kind == 'txn':
        t = db.session.get(Transaction, ident)
        if t is None:
            raise AIError('That transaction is no longer in the synced data.')
        about = {'transaction': _txn_facts(t),
                 'same_description_before': [_txn_facts(x) for x in Transaction.query.filter(
                     Transaction.imported_payee == t.imported_payee, Transaction.id != t.id)
                     .order_by(Transaction.date.desc()).limit(5)] if t.imported_payee else []}
        ask_for = ('What is this charge likely to be? Decode the bank description (payment '
                   'processor prefixes like SQ*, TST*, PAYPAL*, store numbers) in two or three '
                   'sentences, and say how sure you are. If it could be fraud, say what to check.')
    else:
        raise AIError('Nothing to explain.')
    text = call('explain', BASE_SYSTEM, json.dumps(about, default=str) + '\n\n' + ask_for,
                user=user, effort='low', max_tokens=4000)
    db.session.add(AiNote(subject=subject, text=text))
    db.session.commit()
    return text


def _txn_facts(t):
    """A transaction as Claude sees it: date, amount, the bank's description,
    the category - not which account it's in."""
    return {'date': t.date.isoformat(), 'amount': round(t.amount / 100, 2),
            'bank_description': t.imported_payee, 'payee': t.payee_name,
            'category': t.category.name if t.category else None,
            'account_type': t.account.kind_label if t.account else None}
