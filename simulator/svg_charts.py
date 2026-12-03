"""Pure geometry helpers for server-rendered SVG charts (no I/O, no DB).

Each function returns plain dicts/lists that a template draws as SVG. Keeping
the maths here makes it unit-testable and keeps the chart code free of
external JavaScript libraries.
"""
import math
from decimal import Decimal

PALETTE = ["#4062c4", "#cc4a28", "#f2a03a", "#46962f", "#8e1b8e", "#4399c4", "#9a9a8e"]
W, H = 560, 240
LEFT, RIGHT, TOP, BOTTOM = 56, 14, 14, 36


def _f(v):
    return float(v) if v is not None else 0.0


def nice_ticks(lo, hi, n=4):
    """Rounded axis ticks covering [lo, hi]."""
    lo, hi = _f(lo), _f(hi)
    if hi == lo:
        hi = lo + 1.0
    raw = (hi - lo) / n
    mag = 10 ** math.floor(math.log10(raw))
    step = mag * 10
    for m in (1, 2, 2.5, 5, 10):
        if raw <= m * mag:
            step = m * mag
            break
    start = math.floor(lo / step) * step
    ticks, v = [], start
    while v <= hi + step * 0.999:
        ticks.append(round(v, 10))
        if v >= hi:
            break
        v += step
    if len(ticks) < 2:
        ticks.append(ticks[0] + step)
    return ticks, step


def fmt(v, step=1.0):
    """Short label for an axis value."""
    if abs(v) >= 1000:
        return f"{v:,.0f}"
    if step >= 1:
        return f"{v:.0f}"
    return f"{v:.2f}"


def _scale(tmin, tmax, top, bottom):
    span = (tmax - tmin) or 1.0
    return lambda v: top + (bottom - top) * (tmax - v) / span


def columns(items):
    """Vertical bar chart. items: [{"label", "value"}]. Bars may be negative."""
    if not items:
        return None
    vals = [_f(i["value"]) for i in items]
    ticks, step = nice_ticks(min(0.0, min(vals)), max(0.0, max(vals)))
    y = _scale(ticks[0], ticks[-1], TOP, H - BOTTOM)
    slot = (W - LEFT - RIGHT) / len(items)
    bw = min(slot * 0.6, 70)
    zero = y(0.0)
    bars = []
    for i, it in enumerate(items):
        v = _f(it["value"])
        yy = y(v)
        cx = LEFT + slot * i + slot / 2
        bars.append({
            "label": it["label"], "x": round(cx - bw / 2, 1), "w": round(bw, 1),
            "y": round(min(yy, zero), 1), "h": round(max(abs(zero - yy), 1.0), 1),
            "cx": round(cx, 1), "positive": v >= 0, "value": f"{v:,.2f}",
            "color": it.get("color"),
        })
    return {"w": W, "h": H, "left": LEFT, "right": W - RIGHT, "zero": round(zero, 1),
            "label_y": H - 12,
            "ticks": [{"y": round(y(t), 1), "label": fmt(t, step)} for t in ticks],
            "bars": bars}


def donut(items, r=70):
    """Donut chart. items: [{"label", "value"}] with value > 0."""
    items = [i for i in items if _f(i["value"]) > 0]
    total = sum(_f(i["value"]) for i in items)
    if not items or total <= 0:
        return None
    circ = 2 * math.pi * r
    offset, slices = 0.0, []
    for idx, it in enumerate(items):
        frac = _f(it["value"]) / total
        slices.append({
            "label": it["label"], "value": f"{_f(it['value']):g}",
            "pct": round(frac * 100, 1), "dash": round(circ * frac, 2),
            "gap": round(circ - circ * frac, 2), "offset": round(-offset, 2),
            "color": it.get("color") or PALETTE[idx % len(PALETTE)],
        })
        offset += circ * frac
    return {"r": r, "circ": round(circ, 2), "slices": slices, "total": f"{total:g}"}


def _smooth(pts):
    """Catmull-Rom -> cubic bezier path through pts [(x, y)]."""
    d = f"M{pts[0][0]:.1f},{pts[0][1]:.1f}"
    for i in range(len(pts) - 1):
        p0 = pts[i - 1] if i else pts[i]
        p1, p2 = pts[i], pts[i + 1]
        p3 = pts[i + 2] if i + 2 < len(pts) else p2
        c1 = (p1[0] + (p2[0] - p0[0]) / 6, p1[1] + (p2[1] - p0[1]) / 6)
        c2 = (p2[0] - (p3[0] - p1[0]) / 6, p2[1] - (p3[1] - p1[1]) / 6)
        d += f" C{c1[0]:.1f},{c1[1]:.1f} {c2[0]:.1f},{c2[1]:.1f} {p2[0]:.1f},{p2[1]:.1f}"
    return d


def gauge(pct, r=56):
    """270-degree gauge. pct 0-100 -> dash lengths for track and value arcs."""
    pct = max(0.0, min(100.0, _f(pct)))
    circ = 2 * math.pi * r
    arc = circ * 0.75
    return {"r": r, "circ": round(circ, 1), "track": round(arc, 1),
            "value": round(arc * pct / 100, 1), "pct": round(pct, 1)}


def area(values, labels=None, baseline=None, w=W):
    """Area/line chart for a series. Returns polyline/area points + axes."""
    vals = [_f(v) for v in values]
    if len(vals) < 2:
        return None
    lo, hi = min(vals), max(vals)
    if baseline is not None:
        lo, hi = min(lo, _f(baseline)), max(hi, _f(baseline))
    ticks, step = nice_ticks(lo, hi)
    y = _scale(ticks[0], ticks[-1], TOP, H - BOTTOM)
    xs = (w - LEFT - RIGHT) / (len(vals) - 1)
    pts = [(LEFT + i * xs, y(v)) for i, v in enumerate(vals)]
    line = " ".join(f"{x:.1f},{yy:.1f}" for x, yy in pts)
    floor_y = y(ticks[0])
    poly = f"{pts[0][0]:.1f},{floor_y:.1f} {line} {pts[-1][0]:.1f},{floor_y:.1f}"
    curve = _smooth(pts)
    ip = max(range(len(vals)), key=lambda i: vals[i])
    # deepest point after the peak (max drawdown trough); same peak if none lower
    it = min(range(ip, len(vals)), key=lambda i: vals[i])
    drop = vals[ip] - vals[it]
    return {"w": w, "h": H, "left": LEFT, "right": w - RIGHT, "line": line, "area": poly,
            "curve": curve,
            "area_curve": f"{curve} L{pts[-1][0]:.1f},{floor_y:.1f} L{pts[0][0]:.1f},{floor_y:.1f} Z",
            "floor_y": round(floor_y, 1),
            "dots": [{"cx": round(x, 1), "cy": round(yy, 1), "up": i == 0 or vals[i] >= vals[i - 1]}
                     for i, (x, yy) in enumerate(pts) if i > 0],
            "peak": {"x": round(pts[ip][0], 1), "y": round(pts[ip][1], 1), "value": f"{vals[ip]:,.2f}"},
            "trough": {"x": round(pts[it][0], 1), "y": round(pts[it][1], 1),
                       "value": f"{vals[it]:,.2f}", "drop": f"{drop:,.2f}"} if drop > 0 else None,
            "zone": {"x": round(pts[ip][0], 1), "w": round(pts[it][0] - pts[ip][0], 1)} if drop > 0 and it > ip else None,
            "baseline_y": round(y(_f(baseline)), 1) if baseline is not None else None,
            "ticks": [{"y": round(y(t), 1), "label": fmt(t, step)} for t in ticks],
            "x_labels": labels or []}


def scatter(points):
    """Duration (hours) vs profit. points: [{"hours", "profit", "symbol"}]."""
    if not points:
        return None
    xs = [_f(p["hours"]) for p in points]
    ys = [_f(p["profit"]) for p in points]
    xt, xstep = nice_ticks(0.0, max(xs) or 1.0)
    yt, ystep = nice_ticks(min(0.0, min(ys)), max(0.0, max(ys)))
    x = lambda v: LEFT + (W - LEFT - RIGHT) * (v - xt[0]) / ((xt[-1] - xt[0]) or 1.0)
    y = _scale(yt[0], yt[-1], TOP, H - BOTTOM)
    syms = sorted({p["symbol"] for p in points})
    color = {s: PALETTE[i % len(PALETTE)] for i, s in enumerate(syms)}
    return {"w": W, "h": H, "left": LEFT, "right": W - RIGHT, "zero": round(y(0.0), 1),
            "top": TOP, "bottom": H - BOTTOM,
            "plot_w": W - LEFT - RIGHT,
            "pos_h": round(max(y(0.0) - TOP, 0.0), 1),
            "neg_h": round(max((H - BOTTOM) - y(0.0), 0.0), 1),
            "x_ticks": [{"x": round(x(t), 1), "label": fmt(t, xstep)} for t in xt],
            "y_ticks": [{"y": round(y(t), 1), "label": fmt(t, ystep)} for t in yt],
            "dots": [{"cx": round(x(_f(p["hours"])), 1), "cy": round(y(_f(p["profit"])), 1),
                      "color": color[p["symbol"]], "title": f"{p['symbol']} {_f(p['profit']):.2f}"}
                     for p in points],
            "legend": [{"label": s, "color": color[s]} for s in syms]}


def bubbles(cells, day_labels, w=W):
    """Hour-of-day x weekday bubble grid. cells: [{"weekday","hour","n","profit"}]."""
    if not cells:
        return None
    hours = sorted({c["hour"] for c in cells})
    days = sorted({c["weekday"] for c in cells})
    colw = (w - LEFT - RIGHT) / len(hours)
    rowh = (H - TOP - BOTTOM) / len(days)
    top_n = max(c["n"] for c in cells)
    maxr = min(colw, rowh) / 2 - 2
    dots = []
    for c in cells:
        cx = LEFT + colw * hours.index(c["hour"]) + colw / 2
        cy = TOP + rowh * days.index(c["weekday"]) + rowh / 2
        dots.append({"cx": round(cx, 1), "cy": round(cy, 1),
                     "r": round(max(maxr * math.sqrt(c["n"] / top_n), 3), 1),
                     "positive": _f(c["profit"]) >= 0,
                     "title": f"{c['n']} · {_f(c['profit']):.2f}"})
    return {"w": w, "h": H, "label_y": H - 12,
            "cols": [{"x": round(LEFT + colw * i + colw / 2, 1), "label": f"{h:02d}"}
                     for i, h in enumerate(hours)],
            "rows": [{"y": round(TOP + rowh * i + rowh / 2 + 4, 1), "label": day_labels[d]}
                     for i, d in enumerate(days)],
            "left": LEFT, "dots": dots}
