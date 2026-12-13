"""Small SVG charts drawn on the server, so pages need no outside scripts.

Colors are CSS variables (static/css/app.css) so light and dark mode each get
their own validated steps. Every mark carries data-tip for the hover tooltip
(static/js/app.js) and each chart has a table view next to it.
"""
from markupsafe import Markup, escape

from .filters import money_short, money

W, H = 720, 240
PAD_L, PAD_R, PAD_T, PAD_B = 64, 16, 16, 28


def _nice_ticks(lo, hi, count=4):
    if hi == lo:
        hi = lo + 100
    span = hi - lo
    raw = span / count
    mag = 10 ** (len(str(int(abs(raw)))) - 1) if raw >= 1 else 1
    step = min((m * mag for m in (1, 2, 2.5, 5, 10) if m * mag >= raw), default=raw)
    start = (lo // step) * step
    ticks = []
    v = start
    while v <= hi + step * 0.001:
        ticks.append(v)
        v += step
    if ticks[-1] < hi:
        ticks.append(ticks[-1] + step)
    return ticks


def _frame(ticks, y, w=W, label_fmt=money_short):
    parts = []
    for t in ticks:
        yy = y(t)
        cls = 'viz-zero' if t == 0 else 'viz-grid'
        parts.append(f'<line class="{cls}" x1="{PAD_L}" x2="{w - PAD_R}" y1="{yy:.1f}" y2="{yy:.1f}"/>')
        parts.append(f'<text class="viz-tick" x="{PAD_L - 8}" y="{yy + 4:.1f}" text-anchor="end">'
                     f'{escape(label_fmt(t))}</text>')
    return parts


def _svg(parts, label, w=W):
    return Markup(f'<svg class="viz" viewBox="0 0 {w} {H}" role="img" aria-label="{escape(label)}">'
                  + ''.join(parts) + '</svg>')


def line_chart(points, label, w=W):
    """points: [(x_label, value_cents)] - one series, e.g. net worth."""
    if len(points) < 2:
        return Markup('<p class="muted">Not enough history yet.</p>')
    values = [v for _, v in points]
    ticks = _nice_ticks(min(min(values), 0) if min(values) < 0 else min(values), max(values))
    lo, hi = ticks[0], ticks[-1]
    plot_w, plot_h = w - PAD_L - PAD_R, H - PAD_T - PAD_B

    def x(i):
        return PAD_L + plot_w * i / (len(points) - 1)

    def y(v):
        return PAD_T + plot_h * (1 - (v - lo) / (hi - lo))

    parts = _frame(ticks, y, w)
    path = ' '.join(f'{"M" if i == 0 else "L"}{x(i):.1f},{y(v):.1f}' for i, (_, v) in enumerate(points))
    area = path + f' L{x(len(points) - 1):.1f},{y(lo):.1f} L{x(0):.1f},{y(lo):.1f} Z'
    parts.append(f'<path class="viz-area s1" d="{area}"/>')
    parts.append(f'<path class="viz-line s1" d="{path}"/>')
    step = max(1, len(points) // 6)
    for i, (lab, v) in enumerate(points):
        if i % step == 0 or i == len(points) - 1:
            parts.append(f'<text class="viz-tick" x="{x(i):.1f}" y="{H - 8}" text-anchor="middle">{escape(lab)}</text>')
        # Wide invisible hit targets, one per point
        half = plot_w / (len(points) - 1) / 2
        parts.append(f'<rect class="viz-hit" x="{x(i) - half:.1f}" y="{PAD_T}" width="{half * 2:.1f}" '
                     f'height="{plot_h}" data-tip="{escape(lab)}: {escape(money(v))}" '
                     f'data-x="{x(i):.1f}" data-y="{y(v):.1f}"/>')
    last_x, last_y = x(len(points) - 1), y(values[-1])
    parts.append(f'<circle class="viz-dot s1" cx="{last_x:.1f}" cy="{last_y:.1f}" r="4"/>')
    parts.append(f'<circle class="viz-cursor s1" r="4" cx="{last_x:.1f}" cy="{last_y:.1f}"/>')
    return _svg(parts, label, w)


def paired_bars(rows, label, series, w=W):
    """rows: [(x_label, {key: cents})]; series: [(key, name, css class)] - e.g.
    income vs spending per month. Grouped bars from one zero baseline."""
    if not rows:
        return Markup('<p class="muted">No data yet.</p>')
    values = [r[1][k] for r in rows for k, _, _ in series]
    ticks = _nice_ticks(min(0, min(values)), max(max(values), 0))
    lo, hi = ticks[0], ticks[-1]
    plot_w, plot_h = w - PAD_L - PAD_R, H - PAD_T - PAD_B

    def y(v):
        return PAD_T + plot_h * (1 - (v - lo) / (hi - lo))

    parts = _frame(ticks, y, w)
    band = plot_w / len(rows)
    bar = min(18, (band - 10) / len(series) - 2)
    group_w = bar * len(series) + 2 * (len(series) - 1)
    for i, (lab, vals) in enumerate(rows):
        gx = PAD_L + band * i + (band - group_w) / 2
        tip = ' · '.join(f'{name} {money(vals[k])}' for k, name, _ in series)
        for j, (k, _, cls) in enumerate(series):
            v = vals[k]
            bx = gx + j * (bar + 2)
            top, bottom = (y(v), y(0)) if v >= 0 else (y(0), y(v))
            h = max(bottom - top, 0.5)
            r = min(4, h, bar / 2)
            if v >= 0:  # rounded at the data end, square at the baseline
                d = (f'M{bx:.1f},{bottom:.1f} V{top + r:.1f} Q{bx:.1f},{top:.1f} {bx + r:.1f},{top:.1f} '
                     f'H{bx + bar - r:.1f} Q{bx + bar:.1f},{top:.1f} {bx + bar:.1f},{top + r:.1f} V{bottom:.1f} Z')
            else:
                d = (f'M{bx:.1f},{top:.1f} V{bottom - r:.1f} Q{bx:.1f},{bottom:.1f} {bx + r:.1f},{bottom:.1f} '
                     f'H{bx + bar - r:.1f} Q{bx + bar:.1f},{bottom:.1f} {bx + bar:.1f},{bottom - r:.1f} V{top:.1f} Z')
            parts.append(f'<path class="viz-bar {cls}" d="{d}"/>')
        parts.append(f'<rect class="viz-hit" x="{PAD_L + band * i:.1f}" y="{PAD_T}" width="{band:.1f}" '
                     f'height="{plot_h}" data-tip="{escape(lab)}: {escape(tip)}"/>')
        if len(rows) <= 12 or i % 2 == 0:
            parts.append(f'<text class="viz-tick" x="{PAD_L + band * (i + .5):.1f}" y="{H - 8}" '
                         f'text-anchor="middle">{escape(lab)}</text>')
    return _svg(parts, label, w)


def band_chart(bands, label, marker=None, w=W):
    """A range over time: bands are [{'age', 'p10', 'p50', 'p90'}] in cents.
    The shaded area is the middle 80% of outcomes, the line the median.
    `marker` is the index to mark (e.g. the retirement year)."""
    if len(bands) < 2:
        return Markup('<p class="muted">Not enough years to chart.</p>')
    ticks = _nice_ticks(0, max(b['p90'] for b in bands))
    lo, hi = ticks[0], ticks[-1]
    plot_w, plot_h = w - PAD_L - PAD_R, H - PAD_T - PAD_B

    def x(i):
        return PAD_L + plot_w * i / (len(bands) - 1)

    def y(v):
        return PAD_T + plot_h * (1 - (v - lo) / (hi - lo))

    parts = _frame(ticks, y, w)
    top = ' '.join(f'{"M" if i == 0 else "L"}{x(i):.1f},{y(b["p90"]):.1f}' for i, b in enumerate(bands))
    bottom = ' '.join(f'L{x(i):.1f},{y(b["p10"]):.1f}' for i, b in reversed(list(enumerate(bands))))
    parts.append(f'<path class="viz-band s1" d="{top} {bottom} Z"/>')
    median = ' '.join(f'{"M" if i == 0 else "L"}{x(i):.1f},{y(b["p50"]):.1f}' for i, b in enumerate(bands))
    parts.append(f'<path class="viz-line s1" d="{median}"/>')
    if marker is not None and 0 < marker < len(bands):
        mx = x(marker)
        parts.append(f'<line class="viz-marker" x1="{mx:.1f}" x2="{mx:.1f}" y1="{PAD_T}" y2="{PAD_T + plot_h}"/>')
        parts.append(f'<text class="viz-tick viz-marker-label" x="{mx + 4:.1f}" y="{PAD_T + 10}">retire</text>')
    step = max(1, len(bands) // 8)
    half = plot_w / (len(bands) - 1) / 2
    for i, b in enumerate(bands):
        if i % step == 0 or i == len(bands) - 1:
            parts.append(f'<text class="viz-tick" x="{x(i):.1f}" y="{H - 8}" text-anchor="middle">{b["age"]}</text>')
        tip = (f'Age {b["age"]}: typical {money(b["p50"], False)} '
               f'(bad luck {money(b["p10"], False)}, good luck {money(b["p90"], False)})')
        parts.append(f'<rect class="viz-hit" x="{x(i) - half:.1f}" y="{PAD_T}" width="{half * 2:.1f}" '
                     f'height="{plot_h}" data-tip="{escape(tip)}" data-x="{x(i):.1f}" data-y="{y(b["p50"]):.1f}"/>')
    parts.append(f'<circle class="viz-cursor s1" r="4" cx="{x(0):.1f}" cy="{y(bands[0]["p50"]):.1f}"/>')
    return _svg(parts, label, w)


def sparkbars(values, label, w=120, h=28):
    """A tiny bar per month (None = before the history starts), for a table
    row. The last bar (this month, still filling up) is drawn lighter."""
    known = [v for v in values if v is not None]
    if not known or max(known) <= 0:
        return Markup('')
    top = max(known)
    band = w / len(values)
    bar = max(2.0, band - 2)
    parts = []
    for i, v in enumerate(values):
        if v is None or v <= 0:
            continue
        bh = max(1.0, (h - 2) * v / top)
        cls = 'viz-bar s1 spark-now' if i == len(values) - 1 else 'viz-bar s1'
        parts.append(f'<rect class="{cls}" x="{i * band + (band - bar) / 2:.1f}" y="{h - bh:.1f}" '
                     f'width="{bar:.1f}" height="{bh:.1f}" rx="1"/>')
    return Markup(f'<svg class="spark" viewBox="0 0 {w} {h}" width="{w}" height="{h}" role="img" '
                  f'aria-label="{escape(label)}">' + ''.join(parts) + '</svg>')


# --- spending explorer ----------------------------------------------------------
# Series carry a css class: s1..s7 for named things (fixed per thing, see
# app/spending.py) and "other" for everything folded together.

def _link(s, tip):
    """data-tip, plus data-href when the piece opens something (Other doesn't)."""
    href = f' data-href="{escape(s["url"])}"' if s.get('url') else ''
    return f'data-tip="{escape(tip)}"{href}'


def _rounded_top(bx, top, bottom, bar, r):
    r = min(r, bar / 2, max(bottom - top, 0))
    return (f'M{bx:.1f},{bottom:.1f} V{top + r:.1f} Q{bx:.1f},{top:.1f} {bx + r:.1f},{top:.1f} '
            f'H{bx + bar - r:.1f} Q{bx + bar:.1f},{top:.1f} {bx + bar:.1f},{top + r:.1f} V{bottom:.1f} Z')


def stacked_bars(labels, series, label, w=W):
    """One bar per month, split by series (largest named first from the
    baseline, Other on top). A 2px surface gap separates the parts; only the
    top of each bar is rounded. Months with refunds larger than spending
    draw nothing below zero (the table has the exact figures)."""
    if not labels or not series:
        return Markup('<p class="muted">Nothing to chart.</p>')
    n = len(labels)
    tops = [sum(max(s['monthly'][i], 0) for s in series) for i in range(n)]
    ticks = _nice_ticks(0, max(max(tops), 1))
    hi = ticks[-1]
    plot_w, plot_h = w - PAD_L - PAD_R, H - PAD_T - PAD_B

    def y(v):
        return PAD_T + plot_h * (1 - v / hi)

    parts = _frame(ticks, y, w)
    band = plot_w / n
    bar = max(3.0, min(36.0, band - 6))
    for i, lab in enumerate(labels):
        bx = PAD_L + band * i + (band - bar) / 2
        base = 0
        drawn = [s for s in series if s['monthly'][i] > 0]
        # The month's hover area goes under the bars, so each part can be clicked
        tip = f'{lab}: {money(sum(s["monthly"][i] for s in series), False)}'
        biggest = sorted(drawn, key=lambda s: -s['monthly'][i])[:4]
        if biggest:
            tip += ' · ' + ', '.join(f'{s["name"]} {money(s["monthly"][i], False)}' for s in biggest)
        parts.append(f'<rect class="viz-hit" x="{PAD_L + band * i:.1f}" y="{PAD_T}" width="{band:.1f}" '
                     f'height="{plot_h}" data-tip="{escape(tip)}"/>')
        for j, s in enumerate(drawn):
            v = s['monthly'][i]
            bottom, top = y(base), y(base + v)
            base += v
            if j > 0:
                bottom -= 2  # surface gap below this part
            if bottom - top < 0.75:
                continue
            attrs = _link(s, f'{s["name"]}, {lab}: {money(v, False)}' + (' (click to open)' if s.get('url') else ''))
            if j == len(drawn) - 1:
                parts.append(f'<path class="viz-bar {s["cls"]}" d="{_rounded_top(bx, top, bottom, bar, 4)}" {attrs}/>')
            else:
                parts.append(f'<rect class="viz-bar {s["cls"]}" x="{bx:.1f}" y="{top:.1f}" width="{bar:.1f}" '
                             f'height="{bottom - top:.1f}" {attrs}/>')
        every = 1 if n <= 12 else (2 if n <= 24 else max(3, n // 8))
        if i % every == 0 or i == n - 1:
            parts.append(f'<text class="viz-tick" x="{PAD_L + band * (i + .5):.1f}" y="{H - 8}" '
                         f'text-anchor="middle">{escape(lab)}</text>')
    return _svg(parts, label, w)


def multi_lines(labels, series, label, w=W):
    """One 2px line per series by month. With 4 or fewer, each line's name is
    written at its end; the legend above always names them all."""
    if len(labels) < 2 or not series:
        return Markup('<p class="muted">Pick a period of at least two months to see trends.</p>')
    n = len(labels)
    values = [v for s in series for v in s['monthly']]
    ticks = _nice_ticks(min(0, min(values)), max(max(values), 1))
    lo, hi = ticks[0], ticks[-1]
    label_room = 96 if len(series) <= 4 else 0
    plot_w, plot_h = w - PAD_L - PAD_R - label_room, H - PAD_T - PAD_B

    def x(i):
        return PAD_L + plot_w * i / (n - 1)

    def y(v):
        return PAD_T + plot_h * (1 - (v - lo) / (hi - lo))

    parts = _frame(ticks, y, w)
    ends, clickable = [], []
    for s in series:
        path = ' '.join(f'{"M" if i == 0 else "L"}{x(i):.1f},{y(v):.1f}' for i, v in enumerate(s['monthly']))
        parts.append(f'<path class="viz-line {s["cls"]}" d="{path}"/>')
        ex, ey = x(n - 1), y(s['monthly'][-1])
        tip = f'{s["name"]}: {money(s["total"], False)} in all' + (' (click to open)' if s.get('url') else '')
        clickable.append(f'<path class="viz-line-hit" d="{path}" {_link(s, tip)}/>')
        clickable.append(f'<circle class="viz-dot {s["cls"]}" cx="{ex:.1f}" cy="{ey:.1f}" r="4" {_link(s, tip)}/>')
        ends.append([ey, s['name']])
    if label_room:
        ends.sort()
        for k in range(1, len(ends)):  # keep end labels from overlapping
            ends[k][0] = max(ends[k][0], ends[k - 1][0] + 13)
        for ey, name in ends:
            parts.append(f'<text class="viz-tick viz-end-label" x="{x(n - 1) + 8:.1f}" y="{ey + 4:.1f}">'
                         f'{escape(name[:14])}</text>')
    half = plot_w / (n - 1) / 2
    every = 1 if n <= 12 else (2 if n <= 24 else max(3, n // 8))
    for i, lab in enumerate(labels):
        if i % every == 0 or i == n - 1:
            parts.append(f'<text class="viz-tick" x="{x(i):.1f}" y="{H - 8}" text-anchor="middle">{escape(lab)}</text>')
        top = sorted(series, key=lambda s: -s['monthly'][i])[:5]
        tip = f'{lab}: ' + ', '.join(f'{s["name"]} {money(s["monthly"][i], False)}' for s in top)
        parts.append(f'<rect class="viz-hit" x="{x(i) - half:.1f}" y="{PAD_T}" width="{half * 2:.1f}" '
                     f'height="{plot_h}" data-tip="{escape(tip)}"/>')
    parts += clickable  # on top of the month areas, so a line can be clicked
    return _svg(parts, label, w)


def donut(series, label, center, size=240):
    """Share of a whole for a handful of parts (see spending.donut_series).
    Each slice carries its own tooltip; a 2px surface gap separates them."""
    import math
    total = sum(s['total'] for s in series if s['total'] > 0)
    if total <= 0:
        return Markup('<p class="muted">Nothing to chart.</p>')
    cx = cy = size / 2
    r_out, r_in = size / 2 - 4, size / 2 - 40
    parts, angle = [], -math.pi / 2
    for s in series:
        if s['total'] <= 0:
            continue
        frac = s['total'] / total
        a2 = angle + 2 * math.pi * frac
        tip = f'{s["name"]}: {money(s["total"], False)} ({frac:.0%})' + (' (click to open)' if s.get('url') else '')
        if frac >= 0.9999:
            parts.append(f'<circle class="viz-slice {s["cls"]}" cx="{cx}" cy="{cy}" r="{(r_out + r_in) / 2:.1f}" '
                         f'stroke-width="{r_out - r_in:.1f}" fill="none" {_link(s, tip)}/>')
        else:
            large = 1 if a2 - angle > math.pi else 0
            p = [(cx + r_out * math.cos(angle), cy + r_out * math.sin(angle)),
                 (cx + r_out * math.cos(a2), cy + r_out * math.sin(a2)),
                 (cx + r_in * math.cos(a2), cy + r_in * math.sin(a2)),
                 (cx + r_in * math.cos(angle), cy + r_in * math.sin(angle))]
            d = (f'M{p[0][0]:.2f},{p[0][1]:.2f} A{r_out},{r_out} 0 {large} 1 {p[1][0]:.2f},{p[1][1]:.2f} '
                 f'L{p[2][0]:.2f},{p[2][1]:.2f} A{r_in},{r_in} 0 {large} 0 {p[3][0]:.2f},{p[3][1]:.2f} Z')
            parts.append(f'<path class="viz-slice {s["cls"]}" d="{d}" {_link(s, tip)}/>')
        angle = a2
    parts.append(f'<text class="viz-center" x="{cx}" y="{cy - 2}" text-anchor="middle">{escape(center)}</text>')
    parts.append(f'<text class="viz-tick" x="{cx}" y="{cy + 16}" text-anchor="middle">total</text>')
    return Markup(f'<svg class="viz viz-donut" viewBox="0 0 {size} {size}" role="img" aria-label="{escape(label)}">'
                  + ''.join(parts) + '</svg>')
