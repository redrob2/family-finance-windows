"""Investments: overview, holdings management and target allocation."""
import json
from datetime import date

from flask import (Blueprint, flash, redirect, render_template, request, url_for)
from flask_login import login_required

from .. import funds, investments, positions_csv
from ..crypto import set_setting
from ..extensions import db
from ..models import ASSET_CLASSES, Account, FundInfo, Holding, InvestLink
from ..security import audit

bp = Blueprint('invest', __name__, url_prefix='/investments')

MAX_CSV = 2 * 1024 * 1024


@bp.route('/')
@login_required
def index():
    pf = investments.build()
    target = investments.get_target()
    rows = investments.drift(pf, target)
    plan = investments.rebalance_plan(pf, target) if target else None
    by_account = {}
    for p in pf.positions:
        by_account.setdefault(p.account.id, []).append(p)
    for items in by_account.values():
        items.sort(key=lambda p: -p.value)
    tax_totals = {}
    for p in pf.positions:
        tax_totals[p.tax_type] = tax_totals.get(p.tax_type, 0) + p.value
    return render_template(
        'invest/index.html', pf=pf, target=target, rows=rows, plan=plan,
        findings=investments.findings(pf, target), by_account=by_account,
        tax_totals=tax_totals, classes=ASSET_CLASSES,
        drag=investments.fee_drag(pf.covered, pf.weighted_er) if pf.weighted_er else None,
        unknown=[p for p in pf.positions if not p.known])


@bp.route('/target', methods=['POST'])
@login_required
def target():
    values = {}
    for cls, _ in ASSET_CLASSES:
        raw = (request.form.get(f't_{cls}') or '').strip().rstrip('%')
        if raw:
            try:
                values[cls] = max(0.0, float(raw))
            except ValueError:
                flash(f'"{raw}" is not a number.', 'error')
                return redirect(url_for('invest.index') + '#target')
    total = sum(values.values())
    if values and abs(total - 100) > 0.5:
        flash(f'The target adds up to {total:g}%; it needs to add up to 100%.', 'error')
        return redirect(url_for('invest.index') + '#target')
    set_setting('target_allocation', json.dumps(values) if values else None)
    audit('target_allocation_set', json.dumps(values))
    db.session.commit()
    flash('Target saved.' if values else 'Target cleared.', 'success')
    return redirect(url_for('invest.index') + '#target')


@bp.route('/holdings', methods=['GET', 'POST'])
@login_required
def holdings():
    choose_account = None
    if request.method == 'POST':
        action = request.form.get('action')
        if action == 'link':
            for link in InvestLink.query.all():
                value = request.form.get(f'link_{link.sf_account_id}')
                if value is None:
                    continue
                link.actual_account_id = value or None
                Holding.query.filter_by(sf_account_id=link.sf_account_id).update({'account_id': value or None})
            audit('investment_links_saved')
            flash('Account links saved.', 'success')
        elif action == 'csv':
            acct = db.session.get(Account, request.form.get('account_id') or '')
            upload = request.files.get('file')
            if acct is None or upload is None or not upload.filename:
                flash('Choose an account and a CSV file.', 'error')
            else:
                content = upload.read(MAX_CSV + 1)
                if len(content) > MAX_CSV:
                    flash('That file is too big for a positions export.', 'error')
                    return redirect(url_for('invest.holdings'))
                try:
                    positions, accounts_in_file = positions_csv.parse(
                        content, request.form.get('csv_account') or None)
                except positions_csv.CSVError as e:
                    flash(str(e), 'error')
                    return redirect(url_for('invest.holdings'))
                if not positions and accounts_in_file:
                    choose_account = {'account_id': acct.id, 'choices': accounts_in_file,
                                      'note': 'This file has several accounts. Pick the one that is '
                                              f'{acct.name}, then upload it again.'}
                else:
                    Holding.query.filter(Holding.account_id == acct.id,
                                         Holding.source.in_(('csv', 'manual'))).delete()
                    for p in positions:
                        db.session.add(Holding(account_id=acct.id, source='csv', as_of=date.today(), **p))
                    audit('positions_csv_imported', f'{acct.name}: {len(positions)} positions')
                    flash(f'Imported {len(positions)} positions into {acct.name}.', 'success')
        elif action == 'add':
            acct = db.session.get(Account, request.form.get('account_id') or '')
            value = positions_csv.money(request.form.get('market_value'))
            symbol = (request.form.get('symbol') or '').strip().upper()[:32] or None
            desc = (request.form.get('description') or '').strip()[:300] or None
            if acct is None or value is None or not (symbol or desc):
                flash('Pick an account and enter a symbol or name and a value.', 'error')
            else:
                db.session.add(Holding(account_id=acct.id, source='manual', symbol=symbol, description=desc,
                                       market_value=value, cost_basis=positions_csv.money(request.form.get('cost_basis')),
                                       as_of=date.today()))
                audit('holding_added', f'{acct.name}: {symbol or desc}')
                flash('Added.', 'success')
        elif action == 'delete':
            h = db.session.get(Holding, request.form.get('holding_id', type=int) or 0)
            if h and h.source != 'simplefin':
                audit('holding_removed', h.symbol or h.description)
                db.session.delete(h)
        elif action == 'fund':
            _save_fund()
        db.session.commit()
        if choose_account is None:
            return redirect(url_for('invest.holdings'))

    pf = investments.build()
    invest_accounts = [a for a in Account.query.filter_by(removed=False, closed=False).order_by(Account.name)
                       if a.kind in investments.INVEST_KINDS]
    all_accounts = Account.query.filter_by(removed=False).order_by(Account.name).all()
    rows = Holding.query.order_by(Holding.account_id, Holding.market_value.desc()).all()
    positions = {p.holding.id: p for p in pf.positions}
    seen, to_classify = set(), []
    for p in pf.positions:
        if p.holding.key not in seen and (not p.known or p.info.expense_ratio is None):
            seen.add(p.holding.key)
            to_classify.append(p)
    return render_template('invest/holdings.html', links=InvestLink.query.order_by(InvestLink.sf_name).all(),
                           invest_accounts=invest_accounts, all_accounts=all_accounts, rows=rows,
                           positions=positions, to_classify=to_classify, classes=ASSET_CLASSES,
                           choose_account=choose_account, mix_of=funds.mix_of)


def _save_fund():
    symbol = (request.form.get('symbol') or '').strip().upper()[:32]
    if not symbol:
        return
    fund = db.session.get(FundInfo, symbol) or FundInfo(symbol=symbol)
    fund.name = (request.form.get('name') or '').strip()[:200] or fund.name
    try:
        fund.expense_ratio = float(request.form.get('expense_ratio')) if request.form.get('expense_ratio') else None
    except ValueError:
        flash('The expense ratio should be a percent like 0.04.', 'error')
        return
    kind = request.form.get('kind')
    for cls, _ in ASSET_CLASSES:
        setattr(fund, cls, 0.0)
    fund.single_stock, fund.target_year = False, None
    if kind == 'single_stock':
        fund.us, fund.single_stock = 100.0, True
    elif kind == 'target_date':
        try:
            fund.target_year = int(request.form.get('target_year'))
        except (TypeError, ValueError):
            flash('Enter the target year for a target-date fund.', 'error')
            return
    elif kind in dict(ASSET_CLASSES):
        setattr(fund, kind, 100.0)
    else:
        flash('Choose what the fund holds.', 'error')
        return
    fund.source = 'user'
    db.session.add(fund)
    audit('fund_info_saved', symbol)
    flash(f'Saved {symbol}.', 'success')
