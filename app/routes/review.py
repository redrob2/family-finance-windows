"""Review: order emails matched to charges, with a category per item.
Nothing reaches Actual until someone clicks Approve."""
from datetime import date, timedelta

from flask import Blueprint, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from .. import ai, categorize, receipts
from ..extensions import db
from ..models import Category, CategoryGroup, CategorySuggestion, ReceiptOrder, Transaction, utcnow
from ..security import admin_required, audit

bp = Blueprint('review', __name__, url_prefix='/review')


def _category_choices():
    groups = {g.id: g.name for g in CategoryGroup.query.all()}
    cats = Category.query.filter_by(hidden=False).all()
    cats.sort(key=lambda c: (c.is_income, groups.get(c.group_id, ''), c.name))
    return [(c.id, f'{groups.get(c.group_id, "")}: {c.name}' if c.group_id in groups else c.name) for c in cats]


@bp.route('/')
@login_required
def index():
    matched = (ReceiptOrder.query.filter(ReceiptOrder.status == 'new', ReceiptOrder.transaction_id.isnot(None))
               .order_by(ReceiptOrder.order_date.desc()).all())
    # Items still without a category get another try: new categories in Actual
    # (or better matching) can fill them. Choices are only saved on approve, so
    # an empty one here was never picked by anyone.
    for o in matched:
        receipts.suggest(o, only_empty=True)
    db.session.commit()
    unmatched = (ReceiptOrder.query.filter(ReceiptOrder.status == 'new', ReceiptOrder.transaction_id.is_(None))
                 .order_by(ReceiptOrder.order_date.desc()).limit(50).all())
    working = ReceiptOrder.query.filter_by(status='queued').all()
    done = (ReceiptOrder.query.filter(ReceiptOrder.status.in_(('applied', 'failed', 'ignored')))
            .order_by(ReceiptOrder.decided_at.desc()).limit(20).all())
    txns = {t.id: t for t in Transaction.query.filter(
        Transaction.id.in_([o.transaction_id for o in matched + working + done if o.transaction_id]))}
    cands = {o.id: receipts.candidates(o) for o in unmatched}
    categorize.refresh()
    suggestions = (CategorySuggestion.query.filter(CategorySuggestion.status.in_(('new', 'failed')))
                   .order_by(CategorySuggestion.id).all())
    sug_working = CategorySuggestion.query.filter_by(status='queued').count()
    sug_done = (CategorySuggestion.query.filter(CategorySuggestion.status.in_(('applied', 'dismissed')))
                .order_by(CategorySuggestion.decided_at.desc()).limit(10).all())
    sug_txns = {t.id: t for t in Transaction.query.filter(Transaction.id.in_(
        [s.transaction_id for s in suggestions + sug_done]))}
    suggestions.sort(key=lambda s: {'high': 0, 'medium': 1, 'low': 2}.get(s.confidence, 3))
    from ..models import Category as _C
    valid_cats = {c.id for c in _C.query.filter_by(hidden=False)}
    return render_template('review/index.html', matched=matched, unmatched=unmatched, working=working,
                           done=done, txns=txns, cands=cands, categories=_category_choices(),
                           cat_names=dict(_category_choices()), connected=receipts.mail_config()['enabled'],
                           suggestions=suggestions, sug_txns=sug_txns, sug_working=sug_working,
                           sug_done=sug_done, can_suggest=ai.available('categorize'),
                           waiting=len(categorize.candidates()) if ai.available('categorize') else 0,
                           store_labels={k: v[0] for k, v in receipts.STORES.items()},
                           merchant_counts=categorize.merchant_counts(suggestions),
                           transfers={s.id for s in suggestions if s.transaction_id in sug_txns
                                      and categorize.looks_like_transfer(sug_txns[s.transaction_id], s)},
                           scopes=_recheck_scopes(), today=date.today(),
                           stale=len(receipts.stale_orders()), stale_days=receipts.STALE_DAYS,
                           email_auto=receipts.email_auto_approve_on(),
                           email_ready={o.id for o in matched if o.store not in receipts.IMPORT_SOURCES
                                        and o.store != 'photo' and receipts.email_order_ready(o, valid_cats)},
                           older=categorize.older_by_year() if ai.available('categorize') else [],
                           older_limit=categorize.OLDER_LIMIT,
                           recheck_from=date.today() - timedelta(days=90))


def _recheck_scopes():
    """('', 'All categories'), then each group ('g:<id>') followed by its categories."""
    out = [('', 'All categories')]
    cats = Category.query.filter_by(hidden=False, is_income=False).all()
    for g in sorted(CategoryGroup.query.filter_by(is_income=False, hidden=False).all(), key=lambda g: g.name):
        mine = sorted((c for c in cats if c.group_id == g.id), key=lambda c: c.name)
        if mine:
            out.append((f'g:{g.id}', f'{g.name} (whole group)'))
            out += [(c.id, f'  {g.name}: {c.name}') for c in mine]
    return out


@bp.route('/import', methods=['POST'])
@login_required
def import_file():
    """A receipts file saved by the store bookmark (see /review/wegmans)."""
    import json
    f = request.files.get('file')
    if not f or not f.filename:
        flash('Choose the receipts file first.', 'error')
        return redirect(url_for('review.wegmans'))
    try:
        data = json.loads(f.read(4 * 1024 * 1024 + 1).decode('utf-8'))
        new, old = receipts.import_receipts(data)
    except (ValueError, UnicodeDecodeError):
        flash("That file isn't a receipts file from the bookmark.", 'error')
        return redirect(url_for('review.wegmans'))
    except receipts.ReceiptError as e:
        flash(str(e), 'error')
        return redirect(url_for('review.wegmans'))
    matched = receipts.match_all()
    from .. import ai
    unknown = len(receipts.unrecognized_items()) if ai.available('categorize') else 0
    if unknown:
        # Claude looks at the items first (can take a minute), then exact matches are approved
        audit('receipts_import', f'{new} new, {old} already imported, {matched} matched, '
                                 f'{unknown} items for Claude')
        db.session.commit()
        approved = receipts.finish_import_in_background(current_user.id)
    else:
        approved = receipts.auto_approve(current_user) if receipts.auto_approve_on() else 0
        audit('receipts_import', f'{new} new, {old} already imported, {matched} matched, {approved} auto-approved')
        db.session.commit()
        if approved:
            receipts.apply_in_background()
    claude_note = ''
    if unknown and approved is None:
        claude_note = (f' Claude is sorting {unknown} item{"s" if unknown != 1 else ""} the app didn' + "'" + 't recognize'
                       + ('; receipts that match exactly are approved and written to Actual when it' + "'" + 's done'
                          if receipts.auto_approve_on() else '')
                       + '. Give it a minute, then reload Review.')
    dates = sorted(str(r.get('date'))[:10] for r in data['receipts'] if isinstance(r, dict) and r.get('date'))
    span = ''
    try:
        first, last = date.fromisoformat(dates[0]), date.fromisoformat(dates[-1])
        span = f' (the file covers {first:%b %d} – {last:%b %d, %Y})'
    except (IndexError, ValueError):
        pass
    if data.get('source') == 'wegmans' and (data.get('bookmark') or 0) < receipts.WEGMANS_BOOKMARK_VERSION:
        flash('This file came from an older copy of the Wegmans bookmark, which can stop after the first '
              'page of receipts. Replace it: delete "Save Wegmans receipts" from your bookmarks bar, drag '
              'the new one from Review → Import Wegmans receipts, and run it again.', 'error')
    elif data.get('ended'):
        span += f' The bookmark read {data.get("pages")} page(s) of the list and stopped because {str(data["ended"])[:80]}.'
    flash(f'{new} new receipt{"s" if new != 1 else ""} imported'
          + (f', {old} already here' if old else '') + span
          + f'; {matched} matched to a card charge.'
          + claude_note
          + (f' {approved} matched exactly with every item categorized, so they were approved and are being '
             'written to Actual now; anything else is waiting on Review.' if approved else ''), 'ok')
    return redirect(url_for('review.index'))


@bp.route('/photo', methods=['POST'])
@login_required
def photo():
    """Photos of one paper receipt, read by Claude."""
    files = [f for f in request.files.getlist('photos') if f and f.filename][:receipts.PHOTO_MAX_FILES]
    if not files:
        flash('Choose a photo of the receipt first.', 'error')
        return redirect(url_for('review.index') + '#photo')
    images = []
    for f in files:
        data = f.read(receipts.PHOTO_MAX_BYTES + 1)
        images.append((data, (f.mimetype or '').lower()))
    try:
        order, matched = receipts.read_photo(images, current_user)
    except receipts.ReceiptError as e:
        flash(str(e), 'error')
        return redirect(url_for('review.index') + '#photo')
    except ai.AIError as e:
        flash(f"Claude couldn't read it: {e}", 'error')
        return redirect(url_for('review.index') + '#photo')
    audit('receipt_photo', f'{order.subject or "store"} {order.total} on {order.order_date}, '
                           f'{"matched" if matched else "not matched"}')
    db.session.commit()
    flash(f'Read {len(order.items)} item{"s" if len(order.items) != 1 else ""} from {order.subject or "the receipt"} '
          f'({order.order_date:%b %d}, total ${order.total / 100:,.2f}). '
          + ('It matches a card charge: check the categories below and approve.' if matched else
             "No card charge with that total yet: it'll be matched when the charge comes in, or link it by hand."),
          'ok')
    return redirect(url_for('review.index') + f'#order-{order.id}')


@bp.route('/wegmans')
@login_required
def wegmans():
    from ..models import ReceiptOrder as R
    last = R.query.filter(R.store == 'wegmans').order_by(R.order_date.desc()).first()
    from .. import receipt_inbox as inbox
    cfg = inbox.config()
    mail = inbox.mail_settings()
    return render_template('review/wegmans.html', bookmarklet=receipts.wegmans_bookmarklet(), last=last,
                           inbox=cfg, inbox_days=inbox.DAYS, inbox_problem=inbox.folder_problem(cfg['dir']),
                           inbox_mail={k: mail[k] for k in ('host', 'sender', 'to')},
                           inbox_next=inbox.next_run() if cfg['enabled'] else None,
                           bookmark_version=receipts.WEGMANS_BOOKMARK_VERSION, auto=receipts.auto_approve_on(),
                           departments=receipts.department_rows(), categories=_category_choices(),
                           cat_names=dict(_category_choices()))


@bp.route('/skip-stale', methods=['POST'])
@login_required
def skip_stale():
    """Skip every order that still has no charge 60 days on."""
    orders = receipts.stale_orders()
    for o in orders:
        o.status, o.result = 'ignored', f'Skipped: no matching charge after {receipts.STALE_DAYS} days.'
        o.decided_by_id, o.decided_at = current_user.id, utcnow()
    audit('receipts_skip_stale', f'{len(orders)} skipped')
    db.session.commit()
    flash(f'Skipped {len(orders)} order{"s" if len(orders) != 1 else ""} with no charge after '
          f'{receipts.STALE_DAYS} days. Each can be reopened under Recently handled.', 'success')
    return redirect(url_for('review.index'))


@bp.route('/email-auto', methods=['POST'])
@login_required
def email_auto():
    from ..crypto import set_setting
    on = request.form.get('auto') == 'on'
    set_setting('email_auto_approve', '1' if on else '0')
    audit('email_auto_approve', 'on' if on else 'off')
    n = 0
    if on:
        n = receipts.auto_approve_emails(current_user)
    db.session.commit()
    if n:
        receipts.apply_in_background()
    flash(('Emailed orders that match exactly will be approved automatically.'
           + (f' {n} waiting now passed the checks and are being written to Actual.' if n else ''))
          if on else 'Emailed orders will wait for you on Review.', 'success')
    return redirect(url_for('review.index'))


@bp.route('/wegmans/inbox', methods=['POST'])
@login_required
@admin_required
def wegmans_inbox():
    """Settings for the weekly folder import, or run it now."""
    from .. import receipt_inbox as inbox
    if request.form.get('action') == 'run':
        result = inbox.run()
        flash(result['message'], {'ok': 'success', 'waiting': 'info'}.get(result['status'], 'error'))
        return redirect(url_for('review.wegmans') + '#inbox')
    inbox.save_config(request.form.get('enabled') == 'on', request.form.get('folder'),
                      request.form.get('day', type=int) or 0, request.form.get('hour', type=int) or 0,
                      request.form.get('email', ''))
    audit('wegmans_inbox_settings', request.form.get('folder', '')[:100])
    db.session.commit()
    flash('Saved.', 'success')
    return redirect(url_for('review.wegmans') + '#inbox')


@bp.route('/wegmans/auto', methods=['POST'])
@login_required
def wegmans_auto():
    from ..crypto import set_setting
    on = request.form.get('auto') == 'on'
    set_setting('wegmans_auto_approve', '1' if on else '0')
    audit('wegmans_auto_approve', 'on' if on else 'off')
    db.session.commit()
    flash('Exact matches will be approved automatically.' if on else 'Every receipt will wait on Review.', 'ok')
    return redirect(url_for('review.wegmans'))


@bp.route('/wegmans/departments', methods=['POST'])
@login_required
def wegmans_departments():
    """Save the department -> category table, then refresh waiting receipts."""
    valid = {c for c, _ in _category_choices()}
    mapping = {}
    for i in range(200):
        name = (request.form.get(f'dname_{i}') or '').strip()
        if not name:
            break
        cat = request.form.get(f'dcat_{i}') or ''
        if cat in valid:
            mapping[name[:80]] = cat
    receipts.set_department_map(mapping)
    n = receipts.resuggest_waiting()
    audit('wegmans_departments', f'{len(mapping)} set')
    db.session.commit()
    flash('Departments saved' + (f'; {n} waiting receipt{"s" if n != 1 else ""} updated on Review.' if n else '.'), 'ok')
    return redirect(url_for('review.wegmans') + '#departments')


@bp.route('/<int:order_id>', methods=['POST'])
@login_required
def decide(order_id):
    order = db.get_or_404(ReceiptOrder, order_id)
    action = request.form.get('action')
    if order.status not in ('new', 'failed') and action != 'reopen':
        flash('That order was already handled.', 'info')
        return redirect(url_for('review.index'))
    if action == 'approve':
        if not order.transaction_id:
            flash('Link the order to a charge first.', 'error')
            return redirect(url_for('review.index'))
        valid = {c for c, _ in _category_choices()}
        for item in order.items:
            item.included = request.form.get(f'inc_{item.id}') == 'on'
            cat = request.form.get(f'cat_{item.id}')
            if cat in valid:
                item.category_id = cat
        order.status, order.result = 'queued', 'Waiting to be written to Actual…'
        order.decided_by_id, order.decided_at = current_user.id, utcnow()
        audit('receipt_approved', f'{order.store} {order.order_ref or ""} → {order.transaction_id}')
        db.session.commit()
        receipts.apply_in_background()
        flash('Approved. Writing to Actual now; refresh in a minute.', 'success')
    elif action == 'link':
        txn_id = request.form.get('transaction_id')
        if txn_id and txn_id in {t.id for t in receipts.candidates(order, 10, 45)}:
            order.transaction_id, order.match_kind = txn_id, 'manual'
            receipts.suggest(order)
            audit('receipt_linked', f'{order.store} {order.order_ref or ""} → {txn_id}')
            db.session.commit()
        else:
            flash('Pick one of the listed charges.', 'error')
    elif action == 'unlink':
        order.transaction_id, order.match_kind = None, None
        db.session.commit()
    elif action == 'ignore':
        order.status, order.decided_by_id, order.decided_at = 'ignored', current_user.id, utcnow()
        order.result = 'Skipped.'
        db.session.commit()
    elif action == 'reopen':
        order.status, order.result = 'new', None
        db.session.commit()
    return redirect(url_for('review.index') + f'#order-{order.id}')


@bp.route('/categories', methods=['POST'])
@login_required
def categories():
    action = request.form.get('action')
    user = current_user._get_current_object()
    if action == 'suggest':
        if not ai.available('categorize'):
            flash('Category suggestions are off (Settings → Claude).', 'error')
        else:
            try:
                n = categorize.suggest(user)
                audit('claude_categorize', f'{n} suggestions')
                db.session.commit()
                flash(f'Claude suggested categories for {n} purchase{"s" if n != 1 else ""}.'
                      if n else 'Nothing uncategorized to suggest for.', 'success')
            except ai.AIError as e:
                flash(str(e), 'error')
        return redirect(url_for('review.index') + '#categories')
    if action == 'older':
        if not ai.available('categorize'):
            flash('Category suggestions are off (Settings → Claude).', 'error')
            return redirect(url_for('review.index') + '#older')
        try:
            start = date.fromisoformat(request.form.get('start') or '')
            end = date.fromisoformat(request.form.get('end') or '')
        except ValueError:
            flash('Pick a start and end date.', 'error')
            return redirect(url_for('review.index') + '#older')
        start, end = min(start, end), min(max(start, end), date.today())
        try:
            asked, made, over = categorize.suggest_older(start, end, user)
        except ai.AIError as e:
            flash(str(e), 'error')
            return redirect(url_for('review.index') + '#older')
        audit('claude_older', f'{start} to {end}: {asked} asked, {made} suggested')
        db.session.commit()
        if not asked:
            flash('No uncategorized purchases in that range (or all are already on this list).', 'info')
        else:
            flash(f'Claude suggested categories for {made} of {asked} older purchase{"s" if asked != 1 else ""}.'
                  + (f' {over} more in that range: approve these, then run it again.' if over else ''), 'success')
        return redirect(url_for('review.index') + '#categories')
    if action == 'recheck':
        if not ai.available('categorize'):
            flash('Category suggestions are off (Settings → Claude).', 'error')
            return redirect(url_for('review.index') + '#recheck')
        try:
            start = date.fromisoformat(request.form.get('start') or '')
            end = date.fromisoformat(request.form.get('end') or '')
        except ValueError:
            flash('Pick a start and end date.', 'error')
            return redirect(url_for('review.index') + '#recheck')
        scope = request.form.get('scope') or ''
        if scope not in {k for k, _ in _recheck_scopes()}:
            scope = ''
        start, end = min(start, end), min(max(start, end), date.today())
        try:
            checked, made, over = categorize.recheck(start, end, scope, user)
        except ai.AIError as e:
            flash(str(e), 'error')
            return redirect(url_for('review.index') + '#recheck')
        audit('claude_recheck', f'{checked} checked, {made} suggested')
        db.session.commit()
        if not checked:
            flash('No categorized purchases in that range (or all are already on this list).', 'info')
        else:
            flash(f'Claude re-checked {checked} purchase{"s" if checked != 1 else ""} and would change {made}.'
                  + (f' {over} older ones were left out: run it again for an earlier range.' if over else ''),
                  'success')
        return redirect(url_for('review.index') + '#categories')
    ids = [int(i) for i in request.form.getlist('sug') if i.isdigit()]
    valid = {c for c, _ in _category_choices()}
    chosen = {}
    for i in ids:
        cat = request.form.get(f'cat_s{i}')
        if cat in valid:
            chosen[i] = cat
    if not ids:
        flash('Tick at least one purchase first.', 'error')
    elif action == 'again':
        if not ai.available('categorize'):
            flash('Category suggestions are off (Settings → Claude).', 'error')
        else:
            try:
                n = categorize.ask_again(ids, user)
                audit('claude_categorize_again', f'{n} purchases')
                db.session.commit()
                flash(f'Claude took another look at {n} purchase{"s" if n != 1 else ""}.', 'success')
            except ai.AIError as e:
                flash(str(e), 'error')
    elif action == 'approve':
        merchant = {int(i) for i in request.form.getlist('merch') if i.isdigit()}
        n = categorize.decide(ids, 'approve', user, chosen, merchant)
        audit('categories_approved', f'{n} purchases')
        db.session.commit()
        receipts.apply_in_background()
        flash(f'Approved {n}. Writing to Actual now; refresh in a minute.', 'success')
    elif action == 'dismiss':
        n = categorize.decide(ids, 'dismiss', user)
        audit('categories_dismissed', f'{n} purchases')
        db.session.commit()
        flash(f'Dismissed {n}.', 'info')
    return redirect(url_for('review.index') + '#categories')
