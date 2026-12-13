from flask import Blueprint, abort, redirect, render_template, request, url_for
from flask_login import login_required

from .. import charts, finance
from ..actual_sync import is_configured
from ..extensions import db
from ..filters import month_label, short_month
from ..models import SEVERITIES, Category, CategoryGroup, Flag, SyncRun

bp = Blueprint('main', __name__)


@bp.route('/healthz')
def healthz():
    return 'ok'


@bp.route('/')
@login_required
def dashboard():
    last_run = SyncRun.query.order_by(SyncRun.id.desc()).first()
    if not is_configured():
        return render_template('main/welcome.html')
    s = finance.summary()
    history = finance.net_worth_history(24)
    flow = finance.monthly_cash_flow(12)
    groups, covered = finance.spending_by_group()
    nw_chart = charts.line_chart([(month_label(p['month']), p['value']) for p in history],
                                 'Net worth by month')
    flow_chart = charts.paired_bars(
        [(short_month(m['month']), m) for m in flow], 'Income and spending by month',
        [('income', 'Income', 's1'), ('spending', 'Spending', 's2')], w=440)
    flags = Flag.query.filter_by(status='open').all()
    flags.sort(key=lambda f: (-SEVERITIES.get(f.severity, 1), -f.id))
    from flask_login import current_user
    from .. import spending as sp
    pinned = []
    for i, pin in enumerate(sp.pins(current_user)):
        params = _spending_args(pin)
        per, _, data, chart, base = _spending_view(params, compact=True)
        pinned.append({'index': i, 'title': pin.get('title') or 'Spending', 'view': params['view'], 'per': per,
                       'd': data, 'chart': chart, 'who': params['who'],
                       'url': url_for('main.spending', **{k: v for k, v in params.items() if v})})
    return render_template('main/dashboard.html', s=s, history=history, flow=flow, flags=flags, covered=covered,
                           pinned=pinned,
                           groups=groups, nw_chart=nw_chart, flow_chart=flow_chart,
                           last_run=last_run)


@bp.route('/spending/group')
@login_required
def spending_group():
    """Categories in one group (from the dashboard's Spending by group)."""
    name = request.args.get('name', '')
    if name == 'Uncategorized':
        return redirect(url_for('main.spending_category', category_id='none'))
    group = CategoryGroup.query.filter_by(name=name, is_income=False).first()
    if group is None:
        abort(404)
    rows, covered, months = finance.group_breakdown(group.id)
    for r in rows:
        r['spark'] = charts.sparkbars(r['trend'], f'{r["name"]}, last 12 months')
    return render_template('main/spending_group.html', group=group, rows=rows, covered=covered, months=months)


@bp.route('/spending/category/<category_id>')
@login_required
def spending_category(category_id):
    """Months, merchants and receipt items for one category ('none' = uncategorized)."""
    category = None
    if category_id != 'none':
        category = db.get_or_404(Category, category_id)
        if category.is_income:
            abort(404)
    d = finance.category_detail(category_id)
    chart = None
    if d['monthly']:
        chart = charts.paired_bars(
            [(short_month(m), {'spent': v or 0}) for m, v in zip(d['months'], d['monthly']['trend'])
             if v is not None],
            'Spending by month', [('spent', 'Spent', 's1')])
    for m in d['merchants']:
        m['spark'] = charts.sparkbars(m['trend'], f'{m["name"]}, last 12 months')
    return render_template('main/spending_category.html', category=category, d=d, chart=chart)


def _year_arg():
    from datetime import date
    try:
        return min(max(int(request.args.get('year', date.today().year)), 2000), date.today().year)
    except ValueError:
        return date.today().year


@bp.route('/reports/tags')
@login_required
def tags():
    """Totals for #tags written in Actual's notes."""
    from datetime import date
    from .. import reports
    year = request.args.get('year', 'all')
    if year == 'all':
        start, end = date(2000, 1, 1), date.today()
    else:
        y = _year_arg()
        start, end, year = date(y, 1, 1), date(y, 12, 31), str(y)
    rows = reports.tag_totals(start, end)
    years = list(range(date.today().year, finance.data_start().year - 1, -1)) if finance.data_start() else []
    return render_template('main/tags.html', rows=rows, year=year, years=years)


@bp.route('/reports/tags/<tag>')
@login_required
def tag(tag):
    from datetime import date
    from .. import reports
    txns, by_cat = reports.tag_detail(tag, date(2000, 1, 1), date.today())
    return render_template('main/tag.html', tag=tag.lower(), txns=txns, by_cat=by_cat,
                           total=sum(v for _, v in by_cat))


@bp.route('/reports/year-end')
@login_required
def year_end():
    from datetime import date
    from .. import reports
    year = _year_arg()
    data = reports.year_end(year)
    chosen = reports.yearend_categories()
    groups = {g.id: g.name for g in CategoryGroup.query.all()}
    cats = sorted(((c.id, f'{groups[c.group_id]}: {c.name}' if c.group_id in groups else c.name)
                   for c in Category.query.filter_by(is_income=False, hidden=False)), key=lambda c: c[1].lower())
    start = finance.data_start()
    years = list(range(date.today().year, (start.year if start else date.today().year) - 1, -1))
    from ..planner import load_profile
    return render_template('main/year_end.html', tax_state=load_profile()['household'].get('tax_state'), d=data, year=year, years=years, cats=cats, chosen=chosen,
                           kinds=reports.KINDS)


@bp.route('/reports/year-end.csv')
@login_required
def year_end_csv():
    from flask import Response
    from .. import reports
    year = _year_arg()
    return Response(reports.year_end_csv(reports.year_end(year)), mimetype='text/csv',
                    headers={'Content-Disposition': f'attachment; filename=year-end-{year}.csv'})


@bp.route('/reports/year-end/categories', methods=['POST'])
@login_required
def year_end_categories():
    from .. import reports
    from ..security import audit
    valid = {c.id for c in Category.query.all()}
    mapping = {k: [c for c in request.form.getlist(k) if c in valid] for k in reports.KINDS}
    reports.set_yearend_categories(mapping)
    audit('yearend_categories', ', '.join(f'{k}: {len(v)}' for k, v in mapping.items()))
    db.session.commit()
    from flask import flash
    flash('Saved which categories count.', 'ok')
    return redirect(url_for('main.year_end', year=request.form.get('year')))


@bp.route('/reports/history-check')
@login_required
def history_check():
    """Unlinked transfers, one-sided payments and possible duplicates over all history."""
    from .. import history_check as hc
    return render_template('main/history_check.html', r=hc.report())


# --- spending explorer ----------------------------------------------------------

def _spending_args(args):
    """Clean the explorer's query parameters (also used for pinned charts)."""
    from .. import spending as sp
    view = args.get('view') if args.get('view') in dict(sp.VIEWS) else 'share'
    key = args.get('period') if args.get('period') in dict(sp.PERIODS) else '12'
    who = args.get('who') or ''
    if who and who not in dict(sp.owners()):
        who = ''
    return {'view': view, 'period': key, 'start': args.get('start') or '', 'end': args.get('end') or '',
            'group': args.get('group') or '', 'category': args.get('category') or '', 'who': who}


def _spending_view(params, compact=False):
    """(period, level, data, chart) for these parameters."""
    from .. import spending as sp
    per = sp.period(params['period'], params['start'], params['end'])
    lv = sp.level(params['group'], params['category'])
    data = sp.explore(per, lv, params['who'])
    base = {k: v for k, v in params.items() if k not in ('group', 'category') and v}
    if per.key == 'custom':
        base.update(start=per.start.isoformat(), end=per.end.isoformat())
    for r in data['rows']:
        if r['link'] is not None:
            r['url'] = url_for('main.spending', **base, **r['link'])
        elif lv.kind == 'merchants':
            r['url'] = url_for('data.transactions', q=r['key'], start=per.start.isoformat(), end=per.end.isoformat(),
                               category=lv.category if lv.category == 'none' else lv.category.id)
        else:
            r['url'] = None
    urls = {r['key']: r['url'] for r in data['rows']}
    for s in data['series']:
        s['url'] = urls.get(s.get('key'))  # Other has none
    long = len(per.months) > 12 or per.months[0].year != per.months[-1].year
    labels = [m.strftime("%b '%y" if long else '%b') for m in per.months]
    what = {'groups': 'category group', 'categories': 'category', 'merchants': 'merchant'}[lv.kind]
    view = params['view']
    chart = None
    if view == 'stacked':
        chart = charts.stacked_bars(labels, data['series'], f'Spending by month and {what}')
    elif view == 'lines':
        chart = charts.multi_lines(labels, data['series'], f'Spending by month, one line per {what}')
    elif view == 'donut':
        data['donut'] = sp.donut_series(data['series'])
        from ..filters import money
        chart = charts.donut(data['donut'], f'Share of spending by {what}', money(data['grand'], False),
                             size=200 if compact else 240)
    base['_crumb_root'] = url_for('main.spending', **{k: v for k, v in base.items() if not k.startswith('_')})
    return per, lv, data, chart, base


@bp.route('/spending')
@login_required
def spending():
    from flask_login import current_user
    from .. import spending as sp
    params = _spending_args(request.args)
    per, lv, data, chart, base = _spending_view(params)
    crumbs = [('All spending', base['_crumb_root'])]
    for name, extra in lv.crumbs:
        crumbs.append((name, url_for('main.spending', **{k: v for k, v in base.items() if not k.startswith('_')},
                                     **extra) if extra else None))
    links = {k: v for k, v in params.items() if v and k not in ('view', 'period', 'start', 'end')}
    return render_template('main/spending.html', p=params, per=per, lv=lv, d=data, chart=chart, crumbs=crumbs,
                           periods=sp.PERIODS, views=sp.VIEWS, owners=sp.owners(), links=links,
                           can_pin=len(sp.pins(current_user)) < sp.MAX_PINS, max_pins=sp.MAX_PINS,
                           default_title=' · '.join([n for n, _ in crumbs[1:]] or ['All spending']))


@bp.route('/spending/pin', methods=['POST'])
@login_required
def spending_pin():
    from flask import flash
    from flask_login import current_user
    from .. import spending as sp
    params = _spending_args(request.form)
    if sp.pin(current_user, params, request.form.get('title')):
        db.session.commit()
        flash('Pinned to the dashboard.', 'success')
    else:
        flash(f'The dashboard holds {sp.MAX_PINS} charts. Unpin one first.', 'error')
    return redirect(url_for('main.spending', **{k: v for k, v in params.items() if v}))


@bp.route('/spending/unpin/<int:index>', methods=['POST'])
@login_required
def spending_unpin(index):
    from flask_login import current_user
    from .. import spending as sp
    sp.unpin(current_user, index)
    db.session.commit()
    return redirect(url_for('main.dashboard'))


# --- installable app (Android: Chrome menu -> Install app) -----------------------

SW_JS = """// Makes the app installable. Nothing is stored on the phone: every request
// goes to the server, and with no connection a page shows a short notice.
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', (event) => event.waitUntil(self.clients.claim()));
self.addEventListener('fetch', (event) => {
  if (event.request.mode !== 'navigate') return;
  event.respondWith(fetch(event.request).catch(() => new Response(
    '<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">' +
    '<title>Offline</title><body style="font:16px system-ui,sans-serif;background:#121211;color:#f0efec;' +
    'display:grid;place-items:center;min-height:100vh;margin:0;text-align:center;padding:16px">' +
    '<div><h1 style="font-size:1.3rem">Can\'t reach Family Finance</h1>' +
    '<p>It only answers on your home network or Tailscale. Connect, then pull down to reload.</p></div>',
    {headers: {'Content-Type': 'text/html; charset=utf-8'}})));
});
"""


@bp.route('/manifest.webmanifest')
def manifest():
    """Public (the browser fetches it without your sign-in); holds no data."""
    from flask import current_app, jsonify
    name = current_app.config['APP_NAME']
    resp = jsonify({
        'id': '/', 'name': name, 'short_name': 'Finance', 'start_url': '/', 'scope': '/',
        'display': 'standalone', 'background_color': '#121211', 'theme_color': '#1a1a19',
        'description': 'Household finances on top of Actual Budget',
        'icons': [{'src': url_for('static', filename='icons/icon-192.png'), 'sizes': '192x192', 'type': 'image/png'},
                  {'src': url_for('static', filename='icons/icon-512.png'), 'sizes': '512x512', 'type': 'image/png'},
                  {'src': url_for('static', filename='icons/icon.svg'), 'sizes': 'any', 'type': 'image/svg+xml'}],
    })
    resp.mimetype = 'application/manifest+json'
    return resp


@bp.route('/sw.js')
def sw():
    from flask import Response
    return Response(SW_JS, mimetype='text/javascript')
