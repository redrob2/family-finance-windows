"""Template formatting for cents, percentages and dates."""
from datetime import date, datetime, timezone


def money(cents, decimals=True):
    if cents is None:
        return '—'
    sign = '-' if cents < 0 else ''
    dollars = abs(cents) / 100
    return f'{sign}${dollars:,.2f}' if decimals else f'{sign}${dollars:,.0f}'


def money_short(cents):
    """Axis labels: $950, $12.5k, $1.2M."""
    if cents is None:
        return ''
    sign = '-' if cents < 0 else ''
    d = abs(cents) / 100
    if d >= 1_000_000:
        return f'{sign}${d / 1_000_000:.1f}M'.replace('.0M', 'M')
    if d >= 1_000:
        return f'{sign}${d / 1_000:.1f}k'.replace('.0k', 'k')
    return f'{sign}${d:,.0f}'


def pct(value, decimals=0):
    if value is None:
        return '—'
    return f'{value * 100:.{decimals}f}%'


def fee_pct(value):
    """Expense ratios: 0.015 -> '0.015%', 0.04 -> '0.04%', 0.85 -> '0.85%'."""
    if value is None:
        return '?'
    text = f'{value:.3f}'.rstrip('0')
    if len(text.split('.')[1]) < 2:
        text = f'{value:.2f}'
    return f'{text}%'


def month_label(d):
    return d.strftime('%b %Y') if isinstance(d, (date, datetime)) else str(d)


def short_month(d):
    return d.strftime('%b') if d.month != 1 else d.strftime("%b '%y")


def local_time(dt):
    """Stored times are UTC; show them in the container's time zone (TZ)."""
    if dt is None:
        return 'never'
    return dt.replace(tzinfo=timezone.utc).astimezone().strftime('%b %d, %Y %I:%M %p').replace(' 0', ' ')


def register_filters(app):
    app.jinja_env.filters.update(money=money, money_short=money_short, pct=pct,
                                 month_label=month_label, short_month=short_month, fee_pct=fee_pct,
                                 local_time=local_time)

    @app.context_processor
    def _globals():
        from flask_login import current_user
        count = to_review = 0
        if current_user and current_user.is_authenticated:
            from .models import Flag, ReceiptOrder
            count = Flag.query.filter_by(status='open').count()
            from .models import CategorySuggestion
            to_review = ReceiptOrder.query.filter(ReceiptOrder.status == 'new',
                                                  ReceiptOrder.transaction_id.isnot(None)).count()
            to_review += CategorySuggestion.query.filter_by(status='new').count()
        return {'app_name': app.config['APP_NAME'], 'desktop': app.config['DESKTOP_APP'], 'open_alerts': count, 'to_review': to_review}
