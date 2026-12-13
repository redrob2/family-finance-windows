"""Accounts and transactions as copied from Actual."""
from datetime import date

from flask import Blueprint, flash, redirect, render_template, request, url_for
from flask_login import login_required

from .. import finance
from ..extensions import db
from ..models import ACCOUNT_GROUPS, ACCOUNT_KINDS, Account, Category, Transaction
from ..security import audit

bp = Blueprint('data', __name__)

PAGE_SIZE = 100


@bp.route('/accounts', methods=['GET', 'POST'])
@login_required
def accounts():
    if request.method == 'POST':
        changed = 0
        for acct in Account.query.filter_by(removed=False).all():
            kind = request.form.get(f'kind_{acct.id}')
            owner = (request.form.get(f'owner_{acct.id}') or '').strip()[:40] or 'joint'
            include = request.form.get(f'include_{acct.id}') == 'on'
            if kind in ACCOUNT_KINDS and (kind != acct.kind or not acct.kind_confirmed):
                acct.kind, acct.kind_confirmed = kind, True
                changed += 1
            if owner != acct.owner or include != acct.include_in_net_worth:
                acct.owner, acct.include_in_net_worth = owner, include
                changed += 1
        audit('accounts_updated', f'{changed} changes')
        db.session.commit()
        flash('Accounts saved.', 'success')
        return redirect(url_for('data.accounts'))
    accts = Account.query.filter_by(removed=False).order_by(Account.closed, Account.name).all()
    return render_template('data/accounts.html', accounts=accts, kinds=finance.kind_choices(),
                           groups=ACCOUNT_GROUPS, sheet=finance.balance_sheet())


@bp.route('/transactions')
@login_required
def transactions():
    q = (request.args.get('q') or '').strip()
    account = request.args.get('account') or ''
    category = request.args.get('category') or ''
    page = max(request.args.get('page', 1, type=int), 1)
    start = _date_arg('start')
    end = _date_arg('end')

    query = Transaction.query.filter(Transaction.is_parent.is_(False))
    ids = [i for i in (request.args.get('ids') or '').split(',') if i][:50]
    if ids:
        query = query.filter(Transaction.id.in_(ids))
    if q:
        like = f'%{q}%'
        query = query.filter(db.or_(Transaction.payee_name.ilike(like),
                                    Transaction.imported_payee.ilike(like),
                                    Transaction.notes.ilike(like)))
    if account:
        query = query.filter(Transaction.account_id == account)
    if category == 'none':
        query = query.filter(Transaction.category_id.is_(None), Transaction.transfer_id.is_(None))
    elif category:
        query = query.filter(Transaction.category_id == category)
    if start:
        query = query.filter(Transaction.date >= start)
    if end:
        query = query.filter(Transaction.date <= end)
    total = query.count()
    rows = (query.order_by(Transaction.date.desc(), Transaction.id)
            .offset((page - 1) * PAGE_SIZE).limit(PAGE_SIZE).all())
    from .. import ai
    from .ai import notes_for
    return render_template(
        'data/transactions.html', rows=rows, total=total, page=page,
        can_explain=ai.available('explain'), notes=notes_for(f'txn:{t.id}' for t in rows),
        pages=max((total + PAGE_SIZE - 1) // PAGE_SIZE, 1),
        accounts=Account.query.filter_by(removed=False).order_by(Account.name).all(),
        categories=Category.query.order_by(Category.name).all(),
        args=request.args)


def _date_arg(name):
    try:
        return date.fromisoformat(request.args.get(name, ''))
    except ValueError:
        return None
