"""Claude pages: ask a question, monthly reports, explanations."""
import json
from datetime import date

from flask import Blueprint, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from .. import ai, presets
from ..extensions import db
from ..models import AiNote, AiQuestion, AiReport
from ..security import audit

bp = Blueprint('ai', __name__, url_prefix='/ai')


def _safe_back(default):
    back = request.form.get('back') or ''
    return back if back.startswith('/') and not back.startswith('//') else default


@bp.route('/', methods=['GET', 'POST'])
@login_required
def ask():
    answer = None
    if request.method == 'POST':
        question = (request.form.get('question') or '').strip()
        if not ai.available('ask'):
            flash('Asking Claude is turned off (Settings → Claude).', 'error')
        elif not question:
            flash('Type a question first.', 'error')
        elif len(question) > 2000:
            flash('Please keep the question under 2,000 characters.', 'error')
        else:
            try:
                answer = ai.ask(question, current_user._get_current_object())
                audit('claude_question', question[:200])
                db.session.commit()
            except ai.AIError as e:
                flash(str(e), 'error')
    recent = AiQuestion.query.filter(AiQuestion.answer.isnot(None)).order_by(AiQuestion.id.desc()).limit(15).all()
    return render_template('ai/ask.html', answer=answer, recent=recent, enabled=ai.available('ask'),
                           examples=presets.EXAMPLE_QUESTIONS)


@bp.route('/reports', methods=['GET', 'POST'])
@login_required
def reports():
    if request.method == 'POST':
        action = request.form.get('action')
        if action == 'generate':
            try:
                month = date.fromisoformat((request.form.get('month') or '') + '-01')
            except ValueError:
                month = None
            try:
                row = ai.generate_report(month, user=current_user._get_current_object())
                audit('claude_report', row.month)
                db.session.commit()
                flash(f'Report for {row.month} written.', 'success')
                return redirect(url_for('ai.reports', month=row.month))
            except ai.AIError as e:
                flash(str(e), 'error')
        elif action == 'send':
            row = AiReport.query.filter_by(month=request.form.get('month')).first()
            if row and ai.send_report(row):
                audit('claude_report_sent', row.month)
                db.session.commit()
                flash('Sent.', 'success')
            else:
                flash('Not sent: turn on Home Assistant or email alerts first (Settings → Alerts).', 'error')
        return redirect(url_for('ai.reports'))
    rows = AiReport.query.order_by(AiReport.month.desc()).all()
    chosen = request.args.get('month')
    current = next((r for r in rows if r.month == chosen), rows[0] if rows else None)
    from .. import finance
    last_month = finance.add_months(date.today().replace(day=1), -1).strftime('%Y-%m')
    return render_template('ai/reports.html', rows=rows, current=current,
                           data=json.loads(current.data) if current else None,
                           enabled=ai.available('report'), last_month=last_month)


@bp.route('/explain', methods=['POST'])
@login_required
def explain():
    subject = request.form.get('subject') or ''
    back = _safe_back(url_for('alerts.index'))
    if not ai.available('explain'):
        flash('Explanations are turned off (Settings → Claude).', 'error')
        return redirect(back)
    if not (subject.startswith('flag:') or subject.startswith('txn:')):
        return redirect(back)
    try:
        ai.explain(subject, current_user._get_current_object())
        audit('claude_explain', subject)
        db.session.commit()
    except (ai.AIError, ValueError) as e:
        flash(str(e), 'error')
    return redirect(back)


def notes_for(subjects):
    """Saved explanations for these subjects, for templates."""
    if not subjects:
        return {}
    return {n.subject: n.text for n in AiNote.query.filter(AiNote.subject.in_(list(subjects)))}
