"""Watchdog alerts and the recurring-charges overview."""
from flask import Blueprint, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from ..extensions import db
from ..models import Flag, Suppression, utcnow
from ..recurring import account_names, find_series
from ..security import audit
from ..watchdog import CHECKS

bp = Blueprint('alerts', __name__)

VIEWS = {
    'open': ('To look at', lambda q: q.filter(Flag.status == 'open')),
    'problem': ('Following up', lambda q: q.filter(Flag.status == 'problem')),
    'done': ('Resolved', lambda q: q.filter(Flag.status.in_(('ok', 'expected')))),
}


@bp.route('/alerts')
@login_required
def index():
    view = request.args.get('show', 'open')
    if view not in VIEWS:
        view = 'open'
    q = VIEWS[view][1](Flag.query)
    order = Flag.resolved_at.desc() if view == 'done' else Flag.created_at.desc()
    flags = q.order_by(order, Flag.id.desc()).limit(300).all()
    if view != 'done':
        flags.sort(key=lambda f: (-f.severity_rank, -(f.id or 0)))
    counts = {k: v[1](Flag.query).count() for k, v in VIEWS.items()}
    from .. import ai
    from .ai import notes_for
    return render_template('alerts/index.html', flags=flags, view=view, views=VIEWS,
                           counts=counts, checks=CHECKS, can_explain=ai.available('explain'),
                           notes=notes_for(f'flag:{f.id}' for f in flags))


@bp.route('/alerts/<int:flag_id>', methods=['POST'])
@login_required
def resolve(flag_id):
    flag = db.get_or_404(Flag, flag_id)
    action = request.form.get('action')
    note = (request.form.get('note') or '').strip()[:1000]
    if action in ('ok', 'expected', 'problem'):
        flag.status = action
        flag.resolved_by_id = current_user.id
        flag.resolved_at = utcnow()
        if note:
            flag.note = note
        if action == 'expected' and flag.payee_key:
            exists = Suppression.query.filter_by(kind=flag.kind, payee_key=flag.payee_key).first()
            if not exists:
                db.session.add(Suppression(kind=flag.kind, payee_key=flag.payee_key,
                                           label=flag.title[:200], created_by_id=current_user.id))
            # Close other open flags of the same kind for the same payee
            for other in Flag.query.filter_by(kind=flag.kind, payee_key=flag.payee_key, status='open'):
                other.status, other.resolved_by_id, other.resolved_at = 'expected', current_user.id, utcnow()
    elif action == 'reopen':
        flag.status, flag.resolved_by_id, flag.resolved_at = 'open', None, None
    audit('alert_' + (action or 'unknown'), flag.title[:200])
    db.session.commit()
    return redirect(request.form.get('back') or url_for('alerts.index'))


@bp.route('/alerts/all-ok', methods=['POST'])
@login_required
def all_ok():
    """Mark every open info-level alert as looked at."""
    n = 0
    for flag in Flag.query.filter_by(status='open', severity='info'):
        flag.status, flag.resolved_by_id, flag.resolved_at = 'ok', current_user.id, utcnow()
        n += 1
    audit('alerts_cleared', f'{n} info alerts')
    db.session.commit()
    flash(f'Marked {n} informational alerts as seen.', 'success')
    return redirect(url_for('alerts.index'))


@bp.route('/recurring')
@login_required
def recurring():
    series = find_series()
    bills = [s for s in series if not s.is_income]
    income = [s for s in series if s.is_income]
    return render_template(
        'alerts/recurring.html', bills=bills, income=income, accounts=account_names(),
        monthly=sum(s.monthly_cost for s in bills), yearly=sum(s.yearly_cost for s in bills),
        monthly_income=sum(s.monthly_cost for s in income))


@bp.route('/upcoming')
@login_required
def upcoming():
    """Cash ahead: regular bills, paychecks and card payments against checking."""
    from ..cashflow import forecast
    from ..watchdog import dollars_setting
    try:
        days = min(max(int(request.args.get('days', 60)), 7), 120)
    except ValueError:
        days = 60
    accounts, card_bills = forecast(days)
    return render_template('alerts/upcoming.html', accounts=accounts, card_bills=card_bills, days=days,
                           threshold=dollars_setting('watch_low_balance'))
