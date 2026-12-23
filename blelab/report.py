"""Self-contained HTML report (inline SVG + a little JS; no external files or CDNs)."""
from __future__ import annotations

import datetime as dt
import html
import json
import math
import statistics

from . import __version__
from .analysis import LADDER_MAX, SETTLE_READS, pct

E = html.escape

CSS = """
.viz-root{color-scheme:light;--surface-1:#ffffff;--page:#f9f9f9;--text-primary:#191919;--text-secondary:#666666;
 --grid:#e7e7e7;--axis:#c2c2c2;--border:rgba(11,11,11,0.10);--band:#f4f4f4;--ontime:#c9c9c9;
 --k1:#84b9f3;--k2:#2370cd;--k3:#0e3d7e;--rssi:#00b894;--critical:#dc3c3d;--serious:#f18a59;--warning:#fbb315;
 --range:#257de0;--limit:#ececec;--s1:#257de0;--s2:#f47230;--s3:#00b894;--avg:#666666}
@media (prefers-color-scheme: dark){:root:where(:not([data-theme="light"])) .viz-root{color-scheme:dark;
 --surface-1:#191919;--page:#0b0b0b;--text-primary:#efefef;--text-secondary:#9c9c9c;--grid:#303030;--axis:#474747;
 --border:rgba(255,255,255,0.10);--band:#222222;--ontime:#4a4a4a;--k1:#1757ac;--k2:#257de0;--k3:#6aabf1;
 --rssi:#00a888;--range:#338ced;--limit:#2a2a2a;--s1:#338ced;--s2:#e76624;--s3:#00a888;--avg:#9c9c9c}}
:root[data-theme="dark"] .viz-root{color-scheme:dark;--surface-1:#191919;--page:#0b0b0b;--text-primary:#efefef;
 --text-secondary:#9c9c9c;--grid:#303030;--axis:#474747;--border:rgba(255,255,255,0.10);--band:#222222;
 --ontime:#4a4a4a;--k1:#1757ac;--k2:#257de0;--k3:#6aabf1;--rssi:#00a888;--range:#338ced;--limit:#2a2a2a;
 --s1:#338ced;--s2:#e76624;--s3:#00a888;--avg:#9c9c9c}
*{box-sizing:border-box}
body.viz-root{margin:0;background:var(--page);font-family:system-ui,-apple-system,"Segoe UI",sans-serif;color:var(--text-primary)}
.wrap{max-width:1120px;margin:0 auto;padding:24px 20px 60px}
h1{font-size:22px;margin:0 0 4px}h2{font-size:16px;margin:0 0 4px}
.sub{color:var(--text-secondary);font-size:13px;margin:0 0 12px}
.card{background:var(--surface-1);border:1px solid var(--border);border-radius:10px;padding:16px 18px;margin:14px 0}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px;margin:14px 0}
.tile{background:var(--surface-1);border:1px solid var(--border);border-radius:10px;padding:12px 14px}
.tile .l{font-size:12px;color:var(--text-secondary)}.tile .v{font-size:24px;font-weight:600;margin-top:4px}
.tile .d{font-size:12px;color:var(--text-secondary);margin-top:2px}
table{border-collapse:collapse;width:100%;font-size:13px}
th{font-weight:600;text-align:left;color:var(--text-secondary);border-bottom:1px solid var(--axis);padding:6px 8px;white-space:nowrap}
td{padding:6px 8px;border-bottom:1px solid var(--grid);font-variant-numeric:tabular-nums;vertical-align:top}
td.n,th.n{text-align:right;white-space:nowrap}
.meta{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:4px 24px;font-size:13px}
.meta div span{color:var(--text-secondary)}
.legend{display:flex;flex-wrap:wrap;gap:14px;font-size:12px;color:var(--text-secondary);margin:6px 0 2px}
.legend i{display:inline-block;width:10px;height:10px;border-radius:50%;margin-right:5px;vertical-align:-1px}
.legend i.line{width:14px;height:2px;border-radius:1px;vertical-align:3px}
svg{display:block;width:100%;height:auto;overflow:visible}
svg.sw{display:inline-block;width:14px;height:14px;vertical-align:-2px;margin-right:5px}
svg text{font-family:system-ui,-apple-system,"Segoe UI",sans-serif}
.tick{font-size:11px;fill:var(--text-secondary)}
.slabel{font-size:11px;fill:var(--text-secondary)}
.note{font-size:12px;color:var(--text-secondary);line-height:1.5}
.cell{text-align:center;font-variant-numeric:tabular-nums}
.limit{outline:2px solid var(--critical);outline-offset:-2px}
#tip{position:fixed;pointer-events:none;z-index:10;background:var(--surface-1);color:var(--text-primary);
 border:1px solid var(--border);border-radius:8px;padding:8px 10px;font-size:12px;box-shadow:0 4px 14px rgba(0,0,0,.12);
 display:none;max-width:320px}
#tip b{display:block;font-size:13px;margin-bottom:2px}#tip div{color:var(--text-secondary)}
.alert{border-left:4px solid var(--critical);padding:12px 16px}
.alert h2{display:flex;gap:8px;align-items:center}.alert .ico{color:var(--critical);font-size:18px;line-height:1}
.alert p{margin:4px 0;font-size:13px;line-height:1.5}
.tw{overflow-x:auto;max-width:100%}
.chip{display:inline-block;padding:1px 6px;border-radius:6px;background:var(--band);font-size:12px}
"""

JS = r"""
(function(){
 const tip=document.getElementById('tip');
 function show(e,lines){tip.replaceChildren();lines.forEach((t,i)=>{const el=document.createElement(i?'div':'b');el.textContent=t;tip.appendChild(el);});
  tip.style.display='block';const w=tip.offsetWidth,h=tip.offsetHeight;let x=e.clientX+14,y=e.clientY+14;
  if(x+w>innerWidth-8)x=e.clientX-w-14;if(y+h>innerHeight-8)y=e.clientY-h-14;tip.style.left=x+'px';tip.style.top=y+'px';}
 function hide(){tip.style.display='none';}
 document.querySelectorAll('[data-tip]').forEach(el=>{
  el.addEventListener('pointermove',e=>show(e,el.dataset.tip.split('\n')));el.addEventListener('pointerleave',hide);
  el.addEventListener('focus',e=>{const r=el.getBoundingClientRect();show({clientX:r.right,clientY:r.top},el.dataset.tip.split('\n'));});
  el.addEventListener('blur',hide);});
 const data=JSON.parse(document.getElementById('tl-data').textContent);
 document.querySelectorAll('svg[data-panel]').forEach(svg=>{
  const pts=data[svg.dataset.panel];if(!pts||!pts.length)return;
  const cross=svg.querySelector('.cross'),dot=svg.querySelector('.hdot');
  svg.addEventListener('pointermove',e=>{const p=svg.createSVGPoint();p.x=e.clientX;p.y=e.clientY;
   const q=p.matrixTransform(svg.getScreenCTM().inverse());let lo=0,hi=pts.length-1;
   while(hi-lo>1){const m=(lo+hi)>>1;if(pts[m][0]<q.x)lo=m;else hi=m;}
   const k=Math.abs(pts[lo][0]-q.x)<=Math.abs(pts[hi][0]-q.x)?lo:hi;const pt=pts[k];
   if(Math.abs(pt[0]-q.x)>25){hide();cross.style.display='none';dot.style.display='none';return;}
   cross.setAttribute('x1',pt[0]);cross.setAttribute('x2',pt[0]);cross.style.display='';
   dot.setAttribute('cx',pt[0]);dot.setAttribute('cy',pt[1]);dot.style.display='';show(e,pt[2].split('\n'));});
  svg.addEventListener('pointerleave',()=>{hide();cross.style.display='none';dot.style.display='none';});});
})();
"""


def _nice_ticks(lo, hi, n=5):
    span = hi - lo
    if span <= 0:
        return [lo]
    raw = span / n
    mag = 10 ** math.floor(math.log10(raw))
    step = min((m * mag for m in (1, 2, 2.5, 5, 10) if m * mag >= raw), default=raw)
    start = math.ceil(lo / step) * step
    out, v = [], start
    while v <= hi + 1e-9:
        out.append(round(v, 6))
        v += step
    return out


def _fmt_s(s):
    if s is None:
        return "-"
    s = float(s)
    if s < 60:
        return f"{s:.1f} s"
    m, sec = divmod(int(round(s)), 60)
    if m < 60:
        return f"{m} min {sec:02d} s"
    h, m = divmod(m, 60)
    return f"{h} h {m:02d} min"


def _k_class(k):
    return "k3" if k >= 3 else f"k{k}"


# ------------------------------------------------------------------ timeline
def timeline_svg(stages, limit_note):
    W, L, R = 1000, 58, 14
    pw = W - L - R
    gap = 6
    durs = [max(s.duration_s, 1.0) for s in stages]
    avail = pw - gap * (len(stages) - 1)
    widths = [max(24.0, avail * d / sum(durs)) for d in durs]
    scale = avail / sum(widths)
    widths = [w * scale for w in widths]
    x0s, x = [], L
    for w in widths:
        x0s.append(x)
        x += w + gap

    def xmap(si, t):
        s = stages[si]
        t0 = s.rows[0].t
        for r in s.rows:
            if r.event == "stage_start":
                t0 = r.t
                break
        return x0s[si] + max(0.0, min(1.0, (t - t0) / max(s.duration_s, 1e-6))) * widths[si]

    # ---- gather points
    lat_pts, fails, drops, notes, rssi_pts, sdrops = [], [], [], [], [], []
    all_lats = []
    for si, s in enumerate(stages):
        for r in s.rows:
            if r.event == "probe" and r.lat is not None:
                lat_pts.append((si, r))
                all_lats.append(r.lat)
            elif r.event in ("probe_timeout", "probe_error"):
                fails.append((si, r))
            elif r.event == "adv" and r.rssi is not None:
                rssi_pts.append((si, r))
            elif r.event == "note":
                notes.append((si, r))
        for d in s.drops:
            drops.append((si, d))
        for d in s.setup:
            sdrops.append((si, d))

    # ---- latency panel
    H1, T1, B1 = 250, 26, 214
    ymax = 200.0
    if all_lats:
        ymax = max(200.0, min(max(all_lats) * 1.1, pct(all_lats, 99.7) * 3))
    ticks = _nice_ticks(0, ymax)
    ymax = max(ticks[-1], ymax)

    def ly(v):
        return B1 - min(v, ymax) / ymax * (B1 - T1)

    out = [f'<svg viewBox="0 0 {W} {H1}" data-panel="lat" role="img" aria-label="Read latency over time by stage">']
    out.append(_bands(stages, x0s, widths, T1, B1, top_labels=True))
    for v in ticks:
        out.append(f'<line x1="{L}" x2="{W - R}" y1="{ly(v):.1f}" y2="{ly(v):.1f}" stroke="var(--grid)" stroke-width="1"/>'
                   f'<text class="tick" x="{L - 6}" y="{ly(v) + 4:.1f}" text-anchor="end">{v:g}</text>')
    out.append(f'<text class="tick" transform="translate(14,{(T1 + B1) / 2}) rotate(-90)" text-anchor="middle">read latency (ms)</text>')
    out.append(f'<line x1="{L}" x2="{W - R}" y1="{B1}" y2="{B1}" stroke="var(--axis)" stroke-width="1"/>')

    hover = []
    bulk = [(si, r) for si, r in lat_pts if r.k == 0]
    hot = [(si, r) for si, r in lat_pts if r.k >= 1]
    if len(bulk) > 6000:  # keep min & max per pixel column
        cols = {}
        for si, r in bulk:
            c = int(xmap(si, r.t))
            lo, hi = cols.get(c, (None, None))
            if lo is None or r.lat < lo[1].lat:
                lo = (si, r)
            if hi is None or r.lat > hi[1].lat:
                hi = (si, r)
            cols[c] = (lo, hi)
        bulk = [p for pair in cols.values() for p in pair]
    for si, r in bulk:
        px, py = xmap(si, r.t), ly(r.lat)
        out.append(f'<circle cx="{px:.1f}" cy="{py:.1f}" r="2" fill="var(--ontime)"/>')
        hover.append([round(px, 1), round(py, 1), f"{r.lat:.0f} ms\n{r.ts:%H:%M:%S}  on time\n{stages[si].label}"])
    for si, r in hot:
        px, py = xmap(si, r.t), ly(r.lat)
        clipped = r.lat > ymax
        cls = _k_class(r.k)
        if clipped:
            out.append(f'<path d="M{px - 5:.1f},{T1 + 6} L{px + 5:.1f},{T1 + 6} L{px:.1f},{T1 - 2} Z" fill="var(--{cls})"/>')
        else:
            out.append(f'<circle cx="{px:.1f}" cy="{py:.1f}" r="4" fill="var(--{cls})" stroke="var(--surface-1)" stroke-width="2"/>')
        hover.append([round(px, 1), round(py if not clipped else T1, 1),
                      f"{r.lat:.0f} ms\n{r.ts:%H:%M:%S}  ~{r.k} extra connection event{'s' if r.k > 1 else ''}\n{stages[si].label}"])
    for si, r in fails:
        px = xmap(si, r.t)
        out.append(f'<text x="{px:.1f}" y="{T1 + 4}" text-anchor="middle" font-size="12" fill="var(--serious)">✕</text>')
        hover.append([round(px, 1), T1, f"Failed read\n{r.ts:%H:%M:%S}  {r.event.replace('_', ' ')}\n{stages[si].label}"])
    for si, d in drops:
        r = d["row"]
        px = xmap(si, r.t)
        out.append(f'<line x1="{px:.1f}" x2="{px:.1f}" y1="{T1}" y2="{B1}" stroke="var(--critical)" stroke-width="2"/>'
                   f'<text x="{px + 3:.1f}" y="{B1 - 4}" font-size="11" fill="var(--text-primary)">▼ drop</text>')
        hover.append([round(px, 1), B1 - 8, f"Link drop ({d['kind']})\n{r.ts:%H:%M:%S}  after {_fmt_s(d['session_s'])} connected\n{stages[si].label}"])
    for si, d in sdrops:
        r = d["row"]
        px = xmap(si, r.t)
        out.append(f'<line x1="{px:.1f}" x2="{px:.1f}" y1="{B1 - 46}" y2="{B1}" stroke="var(--serious)" stroke-width="2"/>')
        hover.append([round(px, 1), B1 - 23, f"Setup drop\n{r.ts:%H:%M:%S}  dropped {d['session_s']:.2f} s after connecting, before any read\n{stages[si].label}"])
    for si, r in notes:
        px = xmap(si, r.t)
        out.append(f'<path d="M{px:.1f},{B1 + 2} l-4,7 h8 z" fill="var(--text-secondary)"/>')
        hover.append([round(px, 1), B1, f"Note\n{r.ts:%H:%M:%S}  {r.detail}"])
    out.append(f'<line class="cross" x1="0" x2="0" y1="{T1}" y2="{B1}" stroke="var(--text-secondary)" stroke-width="1" style="display:none"/>'
               f'<circle class="hdot" r="6" fill="none" stroke="var(--text-primary)" stroke-width="2" style="display:none"/>')
    out.append("</svg>")
    hover.sort(key=lambda p: p[0])

    legend = ('<div class="legend"><span><i style="background:var(--ontime)"></i>on time</span>'
              '<span><i style="background:var(--k1)"></i>1 extra event</span>'
              '<span><i style="background:var(--k2)"></i>2 extra events</span>'
              '<span><i style="background:var(--k3)"></i>3+ extra events</span>'
              '<span>✕ failed read</span><span><i class="line" style="background:var(--critical)"></i>▼ link drop</span>'
              + ('<span><i class="line" style="background:var(--serious)"></i>setup drop (short line)</span>' if sdrops else '')
              + '<span>▲ note</span></div>')

    # ---- rssi panel
    H2, T2, B2 = 170, 12, 144
    rvals = [r.rssi for _, r in rssi_pts]
    rlo = min(-100.0, (min(rvals) - 3) if rvals else -100.0)
    rhi = max(-40.0, (max(rvals) + 3) if rvals else -40.0)

    def ry(v):
        return B2 - (v - rlo) / (rhi - rlo) * (B2 - T2)

    out2 = [f'<svg viewBox="0 0 {W} {H2}" data-panel="rssi" role="img" aria-label="Advert RSSI over time by stage">']
    out2.append(_bands(stages, x0s, widths, T2, B2, top_labels=False))
    out2.append(f'<rect x="{L}" y="{ry(-90):.1f}" width="{pw}" height="{ry(-95) - ry(-90):.1f}" fill="var(--limit)"/>'
                f'<text class="tick" x="{W - R - 4}" y="{ry(-95) - 3:.1f}" text-anchor="end">typical receiver limit -90 to -95 dBm</text>')
    for v in _nice_ticks(rlo, rhi, 4):
        out2.append(f'<line x1="{L}" x2="{W - R}" y1="{ry(v):.1f}" y2="{ry(v):.1f}" stroke="var(--grid)" stroke-width="1"/>'
                    f'<text class="tick" x="{L - 6}" y="{ry(v) + 4:.1f}" text-anchor="end">{v:g}</text>')
    out2.append(f'<text class="tick" transform="translate(14,{(T2 + B2) / 2}) rotate(-90)" text-anchor="middle">RSSI (dBm)</text>')
    hover2 = []
    pts = rssi_pts
    if len(pts) > 6000:
        cols = {}
        for si, r in pts:
            c = int(xmap(si, r.t))
            cols.setdefault(c, []).append((si, r))
        pts = [p for g in cols.values() for p in (min(g, key=lambda q: q[1].rssi), max(g, key=lambda q: q[1].rssi))]
    for si, r in pts:
        px, py = xmap(si, r.t), ry(r.rssi)
        out2.append(f'<circle cx="{px:.1f}" cy="{py:.1f}" r="2.5" fill="var(--rssi)"/>')
        hover2.append([round(px, 1), round(py, 1), f"{r.rssi:.0f} dBm\n{r.ts:%H:%M:%S}  advert\n{stages[si].label}"])
    if not pts:
        out2.append(f'<text class="tick" x="{L + pw / 2}" y="{(T2 + B2) / 2}" text-anchor="middle">'
                    'No adverts logged (the device does not advertise while connected)</text>')
    out2.append(f'<line class="cross" x1="0" x2="0" y1="{T2}" y2="{B2}" stroke="var(--text-secondary)" stroke-width="1" style="display:none"/>'
                f'<circle class="hdot" r="6" fill="none" stroke="var(--text-primary)" stroke-width="2" style="display:none"/>')
    out2.append("</svg>")
    hover2.sort(key=lambda p: p[0])
    data = json.dumps({"lat": hover, "rssi": hover2}).replace("</", "<\\/")
    return "\n".join(out), legend, "\n".join(out2), data


def _bands(stages, x0s, widths, top, bottom, top_labels):
    out = []
    for i, s in enumerate(stages):
        fill = "var(--band)" if i % 2 == 0 else "var(--surface-1)"
        out.append(f'<rect x="{x0s[i]:.1f}" y="{top}" width="{widths[i]:.1f}" height="{bottom - top}" fill="{fill}"/>')
        if top_labels:
            maxc = int((widths[i] - 8) / 6.2)
            text = s.label if len(s.label) <= maxc else (s.label[:maxc - 1] + "…" if maxc >= 4 else "")
            if text:
                out.append(f'<text class="slabel" x="{x0s[i] + 4:.1f}" y="{top - 8}">{E(text)}</text>')
    return "\n".join(out)


# ----------------------------------------------------------------- RSSI range
def rssi_range_svg(stages):
    rs = [s for s in stages if len(s.adv) >= 3]
    if not rs:
        return ""
    W, L, R, rowh = 1000, 250, 20, 30
    H = 40 + rowh * len(rs)
    lo = min(-100.0, min(min(s.adv) for s in rs) - 2)
    hi = max(-50.0, max(max(s.adv) for s in rs) + 2)

    def x(v):
        return L + (v - lo) / (hi - lo) * (W - L - R)

    out = [f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="RSSI spread by stage">']
    out.append(f'<rect x="{x(-95):.1f}" y="10" width="{x(-90) - x(-95):.1f}" height="{H - 34}" fill="var(--limit)"/>')
    for v in _nice_ticks(lo, hi, 6):
        out.append(f'<line x1="{x(v):.1f}" x2="{x(v):.1f}" y1="10" y2="{H - 24}" stroke="var(--grid)"/>'
                   f'<text class="tick" x="{x(v):.1f}" y="{H - 8}" text-anchor="middle">{v:g}</text>')
    for i, s in enumerate(rs):
        cy = 26 + i * rowh
        p10, p50, p90, mn = pct(s.adv, 10), statistics.median(s.adv), pct(s.adv, 90), min(s.adv)
        tipt = (f"median {p50:.0f} dBm\np10 {p10:.0f}, p90 {p90:.0f}, weakest {mn:.0f} dBm\n"
                f"{len(s.adv)} adverts\n{s.label}")
        out.append(f'<text class="slabel" x="{L - 10}" y="{cy + 4}" text-anchor="end">{E(s.label[:38])}</text>')
        out.append(f'<g tabindex="0" data-tip="{E(tipt)}">'
                   f'<rect x="{x(lo):.1f}" y="{cy - 12}" width="{W - L - R:.1f}" height="24" fill="transparent"/>'
                   f'<rect x="{x(p10):.1f}" y="{cy - 4}" width="{max(2, x(p90) - x(p10)):.1f}" height="8" rx="4" fill="var(--range)" opacity="0.35"/>'
                   f'<line x1="{x(p50):.1f}" x2="{x(p50):.1f}" y1="{cy - 9}" y2="{cy + 9}" stroke="var(--range)" stroke-width="3" stroke-linecap="round"/>'
                   f'<circle cx="{x(mn):.1f}" cy="{cy}" r="4" fill="var(--surface-1)" stroke="var(--range)" stroke-width="2"/></g>')
    out.append(f'<text class="tick" x="{(L + W - R) / 2}" y="{H + 8}" text-anchor="middle">advert RSSI (dBm)</text>')
    out.append("</svg>")
    legend = ('<div class="legend"><span><i class="line" style="background:var(--range);opacity:.5;height:8px;border-radius:4px"></i>p10 to p90</span>'
              '<span><i class="line" style="background:var(--range);width:3px;height:12px"></i>median</span>'
              '<span><i style="border:2px solid var(--range);background:transparent"></i>weakest</span>'
              '<span><i style="background:var(--limit);border-radius:2px"></i>typical receiver limit</span></div>')
    return legend + "\n".join(out)


# ------------------------------------------------------------- cycle scatter
def cycle_svg(stages):
    pts = [(s, c) for s in stages for c in s.cycles if c["rssi_median"] is not None and c["reads"] > 0]
    if not pts:
        return ""
    W, H, L, R, T, B = 1000, 300, 58, 16, 16, 260
    xs = [c["rssi_median"] for _, c in pts]
    ys = [100 * c["delayed"] / c["reads"] for _, c in pts]
    xlo, xhi = min(xs) - 3, max(xs) + 3
    yhi = max(10.0, max(ys) * 1.15)
    yt = _nice_ticks(0, yhi)
    yhi = max(yhi, yt[-1])

    def X(v):
        return L + (v - xlo) / (xhi - xlo) * (W - L - R)

    def Y(v):
        return B - v / yhi * (B - T)

    out = [f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="Per-cycle delayed reads against RSSI">']
    for v in yt:
        out.append(f'<line x1="{L}" x2="{W - R}" y1="{Y(v):.1f}" y2="{Y(v):.1f}" stroke="var(--grid)"/>'
                   f'<text class="tick" x="{L - 6}" y="{Y(v) + 4:.1f}" text-anchor="end">{v:g}</text>')
    for v in _nice_ticks(xlo, xhi, 6):
        out.append(f'<text class="tick" x="{X(v):.1f}" y="{B + 18}" text-anchor="middle">{v:g}</text>')
    out.append(f'<line x1="{L}" x2="{W - R}" y1="{B}" y2="{B}" stroke="var(--axis)"/>')
    out.append(f'<text class="tick" x="{(L + W - R) / 2}" y="{H - 4}" text-anchor="middle">median advert RSSI before connecting (dBm)</text>'
               f'<text class="tick" transform="translate(14,{(T + B) / 2}) rotate(-90)" text-anchor="middle">delayed reads (%)</text>')
    for (s, c), xv, yv in zip(pts, xs, ys):
        tipt = (f"{yv:.1f}% delayed\nRSSI {xv:.0f} dBm, worst ~{c['worst_k']} extra events\n"
                f"cycle {c['n']}, {c['reads']} reads{', DROPPED' if c['dropped'] else ''}\n{s.label}")
        out.append(f'<g tabindex="0" data-tip="{E(tipt)}"><circle cx="{X(xv):.1f}" cy="{Y(yv):.1f}" r="12" fill="transparent"/>'
                   f'<circle cx="{X(xv):.1f}" cy="{Y(yv):.1f}" r="4.5" fill="var(--range)" stroke="var(--surface-1)" stroke-width="2"/>'
                   + (f'<circle cx="{X(xv):.1f}" cy="{Y(yv):.1f}" r="8" fill="none" stroke="var(--critical)" stroke-width="2"/>' if c["dropped"] else "")
                   + "</g>")
    out.append("</svg>")
    return "\n".join(out)


# -------------------------------------------------------------------- tables
def _pctf(v):
    return "-" if v is None else f"{v:.1f}%"


def stage_table(stages):
    h = ['<table><thead><tr><th>Stage</th><th>Type</th><th class="n">Setup</th><th class="n">Duration</th><th class="n">Reads</th>'
         '<th class="n">Delayed</th><th class="n">2+ events</th><th class="n">Worst stall</th><th class="n">Failed reads</th>'
         '<th class="n">Drops</th><th class="n">Connects</th><th class="n">Link up</th><th class="n">RSSI median</th><th class="n">RSSI p10</th>'
         '<th class="n">Weakest</th></tr></thead><tbody>']
    for s in stages:
        worst = (f"~{s.worst.k} ev ({s.worst.lat:.0f} ms)" if s.worst else "-")
        dr = str(len(s.drops)) + (f" (+{s.setup_drops} setup)" if s.setup_drops else "")
        con = f"{s.connects}/{s.attempts}" if s.attempts else "-"
        rm = f"{statistics.median(s.adv):.0f}" if s.adv else "-"
        r10 = f"{pct(s.adv, 10):.0f}" if len(s.adv) >= 3 else "-"
        rmin = f"{min(s.adv):.0f}" if s.adv else "-"
        labs = " ".join(f'<span class="chip">{E(str(k))}={E(str(v))}</span>' for k, v in s.labels.items())
        h.append(f'<tr><td>{E(s.label)}<br>{labs}</td><td>{E(s.type)}</td>'
                 f'<td class="n">{"-" if s.setup_s is None else _fmt_s(s.setup_s)}</td><td class="n">{_fmt_s(s.test_s)}</td>'
                 f'<td class="n">{s.reads}</td><td class="n">{_pctf(s.delayed_pct)}</td><td class="n">{_pctf(s.multi_pct)}</td>'
                 f'<td class="n">{worst}</td><td class="n">{s.failed}</td><td class="n">{dr}</td><td class="n">{con}</td><td class="n">{_pctf(s.up_pct)}</td>'
                 f'<td class="n">{rm}</td><td class="n">{r10}</td><td class="n">{rmin}</td></tr>')
    h.append("</tbody></table>")
    return "".join(h)


def ladder_table(stages):
    rows = [s for s in stages if s.reads]
    if not rows:
        return ""
    limit = next((s.limit_events for s in rows if s.limit_events), None)
    lim_col = min(LADDER_MAX, math.ceil(limit)) if limit else None
    allv = [1000 * s.ladder.get(k, 0) / s.reads for s in rows for k in range(1, LADDER_MAX + 1)]
    vmax = max(allv) if allv and max(allv) > 0 else 1
    ramp = ["#cce3fd", "#9dc8f7", "#6aabf1", "#338ced", "#2370cd", "#1757ac", "#0e3d7e"]
    head = "".join(f'<th class="n{" limit" if k == lim_col else ""}">{k}{"+" if k == LADDER_MAX else ""}</th>'
                   for k in range(1, LADDER_MAX + 1))
    h = [f'<table><thead><tr><th>Stage</th><th class="n">Reads</th>{head}</tr></thead><tbody>']
    for s in rows:
        cells = []
        for k in range(1, LADDER_MAX + 1):
            v = 1000 * s.ladder.get(k, 0) / s.reads
            n = s.ladder.get(k, 0)
            if n == 0:
                cells.append('<td class="cell">·</td>')
                continue
            idx = min(len(ramp) - 1, int(math.sqrt(v / vmax) * (len(ramp) - 1) + 0.5))
            ink = "#ffffff" if idx >= 3 else "#0b0b0b"
            cells.append(f'<td class="cell" style="background:{ramp[idx]};color:{ink}" tabindex="0" '
                         f'data-tip="{v:.1f} per 1000 reads&#10;{n} read(s) needed {k}{"+" if k == LADDER_MAX else ""} extra event{"" if k == 1 else "s"}&#10;{E(s.label)}">{v:.1f}</td>')
        h.append(f'<tr><td>{E(s.label)}</td><td class="n">{s.reads}</td>{"".join(cells)}</tr>')
    h.append("</tbody></table>")
    note = ""
    if limit:
        note = (f'<p class="note">The outlined column is the supervision-timeout limit: about {limit:.0f} missed '
                f'connection events in a row drop the link. Reads that come close to it are near-misses.</p>')
    return "".join(h) + note


def _rng(v, f="{:.2f}", unit=" s"):
    v = [x for x in v if x is not None]
    if not v:
        return None
    lo, hi = min(v), max(v)
    return (f.format(lo) if abs(hi - lo) < 1e-9 else f"{f.format(lo)}-{f.format(hi)}") + unit


def setup_summary(s):
    """One line describing a stage's setup drops."""
    life = [d["session_s"] for d in s.setup]
    parts = []
    n = len(s.setup)
    if n > 1:
        parts.append(f"{n} connections dropped {_rng(life)} after connecting"
                     f" ({s.setup[0]['row'].ts:%H:%M:%S}-{s.setup[-1]['row'].ts:%H:%M:%S})")
    else:
        parts.append(f"dropped {_rng(life)} after connecting")
    if s.grid_ms and life:
        ev = [x * 1000 / s.grid_ms for x in life if x is not None]
        if ev:
            parts.append(f"about {_rng(ev, '{:.0f}', '')} connection events")
    rv = [d["readvertise_s"] for d in s.setup]
    if any(x is not None for x in rv):
        parts.append(f"re-advertised after {_rng(rv, '{:.1f}')} ({sum(x is not None for x in rv)} measured)")
    if not s.reads:
        parts.append("no read ever succeeded")
    return "; ".join(parts)


def events_table(stages):
    items = []
    for s in stages:
        for d in s.drops:
            r = d["row"]
            extra = []
            if d["silent_s"] is not None:
                extra.append(f"silent {d['silent_s']:.2f} s before")
            if d["readvertise_s"] is not None:
                extra.append(f"re-advertised after {d['readvertise_s']:.1f} s")
            if d["down_s"] is not None:
                extra.append(f"down {d['down_s']:.1f} s")
            if d["rssi"] is not None:
                extra.append(f"RSSI after {d['rssi']:.0f} dBm")
            if d["adv_while_connected"]:
                extra.append("device advertised before the laptop noticed")
            items.append((r.ts, "Link drop", f"{d['kind']} after {_fmt_s(d['session_s'])}; " + "; ".join(extra), s.label))
        if s.setup:
            items.append((s.setup[0]["row"].ts, "Setup drops" if len(s.setup) > 1 else "Setup drop",
                          setup_summary(s), s.label))
        for r in s.rows:
            if r.event == "alert":
                items.append((r.ts, "Long stall", r.detail, s.label))
            elif r.event == "connect_fail":
                items.append((r.ts, "Connect failed", r.detail, s.label))
            elif r.event == "note":
                items.append((r.ts, "Note", r.detail, s.label))
            elif r.event == "host_stall":
                items.append((r.ts, "Laptop paused", r.detail, s.label))
            elif r.event == "data_stall":
                items.append((r.ts, "Data stall", r.detail, s.label))
            elif r.event in ("setup_error", "scan_error", "probe_warning"):
                items.append((r.ts, r.event.replace("_", " ").capitalize(), r.detail, s.label))
    if not items:
        return '<p class="note">No drops, long stalls, notes or errors.</p>'
    items.sort(key=lambda i: i[0])
    h = ['<table><thead><tr><th>Time</th><th>Event</th><th>Detail</th><th>Stage</th></tr></thead><tbody>']
    for ts, kind, det, lab in items[:400]:
        h.append(f'<tr><td>{ts:%H:%M:%S}</td><td>{E(kind)}</td><td>{E(det)}</td><td>{E(lab)}</td></tr>')
    h.append("</tbody></table>")
    if len(items) > 400:
        h.append(f'<p class="note">{len(items) - 400} more events in the CSV.</p>')
    return "".join(h)


def cycles_table(stages):
    cs = [(s, c) for s in stages for c in s.cycles]
    if not cs:
        return ""
    h = ['<table><thead><tr><th>Stage</th><th class="n">Cycle</th><th class="n">Adverts</th><th class="n">RSSI median</th>'
         '<th class="n">Connect time</th><th class="n">Reads</th><th class="n">Delayed</th><th class="n">Worst</th><th>Result</th></tr></thead><tbody>']
    for s, c in cs:
        dp = f"{100 * c['delayed'] / c['reads']:.1f}%" if c["reads"] else "-"
        rm = "-" if c["rssi_median"] is None else f"{c['rssi_median']:.0f}"
        ct = "-" if c["connect_s"] is None else f"{c['connect_s']:.2f} s"
        res = "dropped" if c["dropped"] else c["result"]
        h.append(f'<tr><td>{E(s.label)}</td><td class="n">{c["n"]}</td><td class="n">{c["adverts"]}</td>'
                 f'<td class="n">{rm}</td><td class="n">{ct}</td><td class="n">{c["reads"]}</td>'
                 f'<td class="n">{dp}</td><td class="n">{c["worst_k"] or "-"}</td><td>{E(res)}</td></tr>')
    h.append("</tbody></table>")
    return "".join(h)



# ---------------------------------------------------------- compare by label
_SHAPES = ("circle", "triangle", "square")
_ORD = ["#84b9f3", "#519ced", "#257de0", "#1b64be", "#0f4a96", "#0e3d7e"]


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _marker(shape, x, y, fill, stroke_w=2, hollow=False, r=7.0):
    f = "var(--surface-1)" if hollow else fill
    st = f'stroke="{fill if hollow else "var(--surface-1)"}" stroke-width="{stroke_w}"'
    if shape == "triangle":
        h = r * 1.25
        return f'<path d="M{x:.1f},{y - h:.1f} L{x + h:.1f},{y + h * 0.8:.1f} L{x - h:.1f},{y + h * 0.8:.1f} Z" fill="{f}" {st}/>'
    if shape == "square":
        return f'<rect x="{x - r:.1f}" y="{y - r:.1f}" width="{2 * r:.1f}" height="{2 * r:.1f}" rx="1.5" fill="{f}" {st}/>'
    if shape == "diamond":
        return f'<path d="M{x:.1f},{y - r - 2:.1f} L{x + r + 2:.1f},{y:.1f} L{x:.1f},{y + r + 2:.1f} L{x - r - 2:.1f},{y:.1f} Z" fill="none" stroke="{fill}" stroke-width="2"/>'
    return f'<circle cx="{x:.1f}" cy="{y:.1f}" r="{r:.1f}" fill="{f}" {st}/>'


def _legend_swatch(shape, fill):
    return f'<svg class="sw" viewBox="0 0 14 14" aria-hidden="true">{_marker(shape, 7, 7.5, fill, r=4.5)}</svg>'


def compare_groups(stages):
    """{key: OrderedDict(value -> [stages])} for label keys with 2+ values."""
    import collections as _c
    keys = []
    for s in stages:
        for k in s.labels:
            if k not in keys:
                keys.append(k)
    out = _c.OrderedDict()
    for k in keys:
        g = _c.OrderedDict()
        for s in stages:
            if k in s.labels:
                g.setdefault(str(s.labels[k]), []).append(s)
        if len(g) >= 2:
            nums = [_num(v) for v in g]
            if all(n is not None for n in nums):   # numeric labels: sort ascending
                g = _c.OrderedDict(sorted(g.items(), key=lambda kv: _num(kv[0])))
            out[k] = g
    return out


def _styles(groups):
    vals = list(groups)
    numeric = all(_num(v) is not None for v in vals)
    st = {}
    if numeric and len(vals) > 3:
        for i, v in enumerate(vals):
            st[v] = ("circle", _ORD[round(i * (len(_ORD) - 1) / (len(vals) - 1))])
    else:
        for i, v in enumerate(vals[:3]):
            st[v] = (_SHAPES[i], f"var(--s{i + 1})")
    return st


def _up_pct(ss):
    cs = [s for s in ss if s.type == "continuous" and s.test_s]
    return 100 * sum(s.up_s for s in cs) / sum(s.test_s for s in cs) if cs else None


def compare_block(key, groups):
    st = _styles(groups)
    rows = []
    for v, ss in groups.items():
        reads = sum(s.reads for s in ss)
        rows.append({
            "value": v, "stages": ss, "reads": reads,
            "delayed": 100 * sum(s.delayed for s in ss) / reads if reads else None,
            "multi": 100 * sum(s.multi for s in ss) / reads if reads else None,
            "range": ([s.delayed_pct for s in ss if s.reads] or [None]),
            "worst": max((s.worst for s in ss if s.worst), key=lambda r: (r.k, r.lat), default=None),
            "drops": sum(len(s.drops) for s in ss),
            "setup": sum(s.setup_drops for s in ss),
            "up": _up_pct(ss),
            "adv": [a for s in ss for a in s.adv],
            "dur": sum(s.test_s for s in ss),
        })

    # ---- scatter: one point per stage with reads, plus pooled average per value
    pts = [(v, s) for v, ss in groups.items() for s in ss if s.reads and v in st]
    svg = ""
    if pts:
        W, H, L, R, T, B = 1000, 340, 64, 24, 18, 290
        xs = [s.delayed_pct for _, s in pts] + [r["delayed"] for r in rows if r["delayed"] is not None]
        ys = [s.multi_pct for _, s in pts] + [r["multi"] for r in rows if r["multi"] is not None]
        xt = _nice_ticks(max(0.0, min(xs) - 5), max(xs) + 5, 6)
        yt = _nice_ticks(0, max(max(ys) * 1.2, 2.0), 5)
        x0, x1, y1 = xt[0], xt[-1], yt[-1]

        def X(v):
            return L + (v - x0) / (x1 - x0) * (W - L - R)

        def Y(v):
            return B - v / y1 * (B - T)

        o = [f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="Delayed reads against reads needing 2+ extra events, by {E(key)}">']
        for v in yt:
            o.append(f'<line x1="{L}" x2="{W - R}" y1="{Y(v):.1f}" y2="{Y(v):.1f}" stroke="var(--grid)"/>'
                     f'<text class="tick" x="{L - 6}" y="{Y(v) + 4:.1f}" text-anchor="end">{v:g}%</text>')
        for v in xt:
            o.append(f'<text class="tick" x="{X(v):.1f}" y="{B + 18}" text-anchor="middle">{v:g}%</text>')
        o.append(f'<line x1="{L}" x2="{W - R}" y1="{B}" y2="{B}" stroke="var(--axis)"/>'
                 f'<text class="tick" x="{(L + W - R) / 2}" y="{H - 4}" text-anchor="middle">delayed reads (%)</text>'
                 f'<text class="tick" transform="translate(16,{(T + B) / 2}) rotate(-90)" text-anchor="middle">needed 2+ extra events (%)</text>')
        for v, s in pts:
            shape, fill = st[v]
            tipt = (f"{s.delayed_pct:.1f}% delayed, {s.multi_pct:.1f}% needed 2+ events\n"
                    f"{key}={v}, {s.reads} reads, {len(s.drops)} drop(s)\n{s.label}")
            o.append(f'<g tabindex="0" data-tip="{E(tipt)}"><circle cx="{X(s.delayed_pct):.1f}" cy="{Y(s.multi_pct):.1f}" r="13" fill="transparent"/>'
                     f'{_marker(shape, X(s.delayed_pct), Y(s.multi_pct), fill)}</g>')
        for r in rows:
            if r["delayed"] is None or r["value"] not in st:
                continue
            fill = st[r["value"]][1]
            cx, cy = X(r["delayed"]), Y(r["multi"])
            tipt = (f"{r['delayed']:.1f}% delayed, {r['multi']:.1f}% needed 2+ events (pooled)\n"
                    f"{key}={r['value']}: {len(r['stages'])} stage(s), {r['reads']} reads")
            anchor, dx = ("end", -12) if cx > (L + W - R) / 2 else ("start", 12)
            o.append(f'<g tabindex="0" data-tip="{E(tipt)}"><circle cx="{cx:.1f}" cy="{cy:.1f}" r="13" fill="transparent"/>'
                     f'{_marker("diamond", cx, cy, fill)}'
                     f'<text x="{cx + dx:.1f}" y="{cy + 4:.1f}" font-size="12" fill="var(--text-primary)" text-anchor="{anchor}">'
                     f'{E(r["value"])} average</text></g>')
        o.append("</svg>")
        svg = "\n".join(o)

    legend = '<div class="legend">' + "".join(
        f'<span>{_legend_swatch(st[v][0], st[v][1])}{E(key)} = {E(v)}</span>' for v in groups
        if v in st and any(x == v for x, _ in pts)) + \
        f'<span>{_legend_swatch("diamond", "var(--avg)")}pooled average</span></div>'
    if not svg:
        legend = ""
    more = ""
    noreads = [r["value"] for r in rows if not r["reads"]]
    if noreads and pts:
        more += (f'<p class="note">Not on the chart: {", ".join(E(key) + " = " + E(v) for v in noreads)} '
                 f'(no successful reads to measure; see Link up and Drops in the table).</p>')
    if len(st) < len(groups):
        more += (f'<p class="note">{len(groups) - len(st)} more value(s) of {E(key)} are in the table only '
                f'(the chart shows at most 3 unordered groups).</p>')

    # ---- table
    t = ['<table><thead><tr><th>' + E(key) + '</th><th class="n">Stages</th><th class="n">Time</th><th class="n">Reads</th>'
         '<th class="n">Delayed (pooled)</th><th class="n">Range across stages</th><th class="n">2+ events</th>'
         '<th class="n">Worst stall</th><th class="n">Drops</th><th class="n">Link up</th><th class="n">RSSI median</th><th class="n">RSSI p10</th></tr></thead><tbody>']
    for r in rows:
        rng = [x for x in r["range"] if x is not None]
        rng_s = (f"{min(rng):.1f}-{max(rng):.1f}%" if len(rng) > 1 else ("-" if not rng else f"{rng[0]:.1f}%"))
        w = r["worst"]
        sw = _legend_swatch(*st[r["value"]]) if r["value"] in st else ""
        ws = f"~{w.k} ev ({w.lat:.0f} ms)" if w else "-"
        rmed = f"{statistics.median(r['adv']):.0f}" if r["adv"] else "-"
        rp10 = f"{pct(r['adv'], 10):.0f}" if len(r["adv"]) >= 3 else "-"
        dr_s = str(r["drops"]) + (f" (+{r['setup']} setup)" if r["setup"] else "")
        t.append(f'<tr><td>{sw}{E(r["value"])}</td><td class="n">{len(r["stages"])}</td><td class="n">{_fmt_s(r["dur"])}</td>'
                 f'<td class="n">{r["reads"]}</td><td class="n">{_pctf(r["delayed"])}</td><td class="n">{rng_s}</td>'
                 f'<td class="n">{_pctf(r["multi"])}</td><td class="n">{ws}</td>'
                 f'<td class="n">{dr_s}</td><td class="n">{_pctf(r["up"])}</td>'
                 f'<td class="n">{rmed}</td><td class="n">{rp10}</td></tr>')
    t.append("</tbody></table>")
    return (f'<h3 style="font-size:14px;margin:14px 0 2px">By {E(key)}</h3>{legend}{svg}{more}' + "".join(t))


def compare_section(stages):
    groups = compare_groups(stages)
    if not groups:
        return ""
    blocks = [compare_block(k, g) for k, g in list(groups.items())[:4]]
    return ('<div class="card"><h2>Compare by label</h2><p class="sub">Stages grouped by their labels from the plan '
            '(or <code>--set</code> for CSV logs). One point per stage, so the spread between stages stays visible; '
            'the diamond is the pooled average of all reads in that group. Stages differ by more than counting noise, '
            'so judge a difference by whether the groups separate, not by the averages alone.</p>'
            + "".join(blocks) + '</div>')


# ---------------------------------------------------------------------- page
def sniffer_section(sniff):
    from .verdict import AIR_TEXT
    if not sniff:
        return ""
    head = '<div class="card"><h2>Over the air (sniffer)</h2>'
    if sniff.get("error"):
        return f'{head}<p class="note">{E(sniff["error"])}</p></div>'
    rows = "".join(
        f"<tr><td>{r['n']}</td><td>{E(r['time'])}</td><td>{E(r['result'])}</td><td>{E(AIR_TEXT[r['air']])}</td>"
        f"<td>{r['laptop_packets']}</td><td>{r['device_packets']}</td><td>{r['unanswered_tail']}</td></tr>"
        for r in sniff["attempts"])
    table = ("<table><thead><tr><th>#</th><th>Time</th><th>Laptop result</th><th>Seen by the sniffer</th>"
             "<th>Laptop packets</th><th>Device packets</th><th>Laptop packets after last reply</th></tr></thead>"
             f"<tbody>{rows}</tbody></table>") if rows else ""
    return (f'{head}<p class="sub">Independent recording by the nRF sniffer, which also heard '
            f'{sniff["adverts"]} intact adverts and scan packets for this device.</p>{table}'
            '<p class="note">The sniffer misses some packets and some whole connections, so "not captured" is not '
            'evidence of a fault, and "no reply heard" means the sniffer heard none: the device may have replied too '
            'weakly. If one attempt contained several tries, the last captured try is shown.</p></div>')


def build(ds, stages) -> str:
    meta = ds.meta or {}
    reads = sum(s.reads for s in stages)
    delayed = sum(s.delayed for s in stages)
    drops = sum(len(s.drops) for s in stages)
    setup = sum(s.setup_drops for s in stages)
    up = _up_pct(stages)
    allworst = [s.worst for s in stages if s.worst]
    worst = max(allworst, key=lambda r: (r.k, r.lat)) if allworst else None
    adv = [v for s in stages for v in s.adv]
    mon = sum(s.test_s for s in stages)
    waited = sum(s.setup_s or 0.0 for s in stages)
    limit = next((s.limit_events for s in stages if s.limit_events), None)
    grid = next((s.grid_ms for s in stages if s.grid_ms), None)
    cp_rows = [r for r in ds.rows if r.event == "conn_params" and "interval=" in r.detail]
    pref_rows = [r for r in ds.rows if r.event == "preferred_params"]
    info_rows = [r for r in ds.rows if r.event == "device_info"]

    tiles = [
        ("Monitored", _fmt_s(mon), f"{len(stages)} stage(s)" + (f", after {_fmt_s(waited)} of setup" if waited else "")),
        ("Link drops", str(drops) + (f" + {setup}" if setup else ""),
         f"{drops} while in use, {setup} during connection setup" if setup else "none during connection setup"),
        ("Link up", _pctf(up), "of continuous monitoring time") if up is not None else None,
        ("Delayed reads", _pctf(100 * delayed / reads if reads else None), f"of {reads} reads"),
        ("Worst stall", f"~{worst.k} extra events" if worst else "-",
         (f"{worst.lat:.0f} ms" + (f"; limit ~{limit:.0f} events" if limit else "")) if worst else ""),
        ("Advert RSSI median", f"{statistics.median(adv):.0f} dBm" if adv else "-",
         f"weakest {min(adv):.0f} dBm" if adv else "no adverts logged"),
    ]
    tiles = [t for t in tiles if t]
    tiles_h = "".join(f'<div class="tile"><div class="l">{E(l)}</div><div class="v">{E(v)}</div>'
                      f'<div class="d">{E(d)}</div></div>' for l, v, d in tiles)

    m = []
    if meta:
        m.append(("Session", meta.get("session")))
        m.append(("Plan", f"{meta.get('plan_name', '')} - {meta.get('description', '')}".strip(" -")))
        m.append(("Operator", meta.get("operator")))
        m.append(("Started / ended", f"{meta.get('started', '')} / {meta.get('ended') or 'not finished'}"
                  + ("" if meta.get("completed") else " (stopped early)")))
        h_ = meta.get("host", {})
        m.append(("Computer", f"{h_.get('computer', '')}, {h_.get('os', '')}"))
        m.append(("Software", f"blelab {h_.get('blelab', '')}, bleak {h_.get('bleak', '')}, Python {h_.get('python', '')}"))
        for a in h_.get("bluetooth_adapters", [])[:3]:
            m.append(("Bluetooth adapter", f"{a.get('DeviceName', '')} (driver {a.get('DriverVersion', '')})"))
        tgt = meta.get("target", {})
        m.append(("Target", tgt.get("name") or tgt.get("address")))
    else:
        m.append(("Source", ", ".join(__import__("os").path.basename(x) for x in ds.sources)))
    if info_rows:
        m.append(("Device", info_rows[0].detail))
    if pref_rows:
        m.append(("Device asks for", pref_rows[0].detail.replace(" (what the device asks for)", "")))
    if cp_rows:
        m.append(("Link parameters", cp_rows[-1].detail.replace(" (actual, reported by Windows)", "")
                  + (f" = {limit:.0f} events to drop" if limit else "")))
    if grid:
        m.append(("Response grid", f"{grid:.1f} ms"))
    meta_h = "".join(f"<div><span>{E(k)}:</span> {E(str(v))}</div>" for k, v in m if v)

    tl, tl_legend, tl2, tl_data = timeline_svg(stages, limit)
    rr = rssi_range_svg(stages)
    cyc = cycle_svg(stages)
    coarse = ('<p class="note">Note: at least one log was made with tool 1.0 on Windows, which measured latency in '
              '~15.6 ms steps. Delayed-read counts still hold; absolute latencies are approximate.</p>') if ds.coarse_t else ""
    gen = dt.datetime.now().astimezone().isoformat(timespec="seconds")

    bad = [st_ for st_ in stages if st_.unusable or st_.setup_drops >= 3]
    banner = ""
    if bad:
        lines = "".join(f'<p><b>{E(b.label)}</b>: {"link unusable. " if b.unusable else ""}{E(setup_summary(b))}.</p>' for b in bad)
        banner = ('<div class="card alert" role="alert"><h2><span class="ico" aria-hidden="true">&#9888;</span>'
                  'Connections failing during setup</h2>' + lines +
                  '<p class="note">Each connection opened, then dropped before the monitor could use it. RF is an unlikely '
                  'cause if the advert RSSI is normal. Usual causes: the device has lost its pairing (bond) or rejects '
                  'security, or it resets or stops responding as soon as the link is used (power, clock or firmware fault). '
                  'A disconnect reason code (HCI capture or a phone app) separates these. These drops are counted '
                  'separately from drops while in use.</p></div>')

    sections = [
        f'<div class="tiles">{tiles_h}</div>',
        f'<div class="card"><h2>Stages</h2><p class="sub">One row per stage. Delayed = a read needed at least one extra '
        f'connection event; 2+ events = at least two. Setup = finding the device and connecting, before the timer started; Duration and Link up leave it out.</p>{stage_table(stages)}</div>',
        f'<div class="card"><h2>Timeline</h2><p class="sub">Each read of the probe characteristic (top) and each advert heard '
        f'(bottom), stage by stage. Gaps between stages are removed. Hover for details.</p>{tl_legend}{tl}{tl2}{coarse}</div>',
        f'<div class="card"><h2>Near-miss ladder</h2><p class="sub">Reads per 1000 that needed 1, 2, 3 ... extra connection '
        f'events. Each step right is a longer silence on the link; the ladder shows how close the link came to dropping.</p>'
        f'{ladder_table(stages)}</div>',
    ]
    cmp_h = compare_section(stages)
    if cmp_h:
        sections.insert(2, cmp_h)
    if rr:
        sections.append(f'<div class="card"><h2>Signal margin by stage</h2><p class="sub">Advert RSSI as received by this '
                        f'computer. p10 is the weak end of normal fading; the gap between it and the receiver limit is the '
                        f'margin.</p>{rr}</div>')
    if cyc or cycles_table(stages):
        sections.append(f'<div class="card"><h2>Connect/disconnect cycles</h2><p class="sub">One point per cycle: RSSI '
                        f'heard before connecting against the share of delayed reads in that connection. Ringed points '
                        f'dropped.</p>{cyc}{cycles_table(stages)}</div>')
    air = sniffer_section(meta.get("sniffer"))
    if air:
        sections.insert(1, air)
    sections.append(f'<div class="card"><h2>Events</h2>{events_table(stages)}</div>')
    sections.append(
        '<div class="card"><h2>Method and limitations</h2><p class="note">'
        'Probe: a read of one characteristic, normally once a second. A read response can only arrive at a connection '
        'event, so completions sit on a fixed time grid (the connection interval x (peripheral latency + 1)). For each '
        'read, the on-time slot is the first grid slot at least the shortest observed latency after the read started; '
        'every slot beyond it is one extra connection event: a link-layer retry, a delay on the computer side, or '
        f'the device answering late. Where the grid or high-resolution timing is unavailable (older logs), each read '
        f'is compared with the median of the 7 around it instead. The first {SETTLE_READS} reads after each connect '
        f'are excluded. Simulated with injected retries, detection recall was 0.92 and precision 1.00. '
        'Drop types: degraded = failed reads, or 6+ of the last 10 reads delayed or 3+ needing 2+ events, before the link went silent (points to RF); abrupt = normal right '
        'up to the drop (reset, power or deliberate disconnect); setup = dropped within 2 s of connecting, before the first '
        'read (lost pairing or security rejection, or the device resetting or stopping as soon as the link is used). '
        'Setup drops are counted separately; Link up is the share of continuous-monitoring time with a connection open. '
        'RSSI comes from adverts only (Windows reports none on a live connection), on the 3 advertising channels, as '
        'received by this computer; the computer hears only a fraction of adverts. Laptop view only: which side lost '
        'packets and the disconnect reason need a sniffer or HCI capture. Run-to-run variation is larger than counting '
        'noise; compare conditions with the device in a fixed position and alternate them.</p></div>')

    body = "".join(sections).replace("<table>", '<div class="tw"><table>').replace("</table>", "</table></div>")
    title = f"BLE link report - {ds.title}"
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{E(title)}</title><style>{CSS}</style></head>
<body class="viz-root"><div class="wrap">
<h1>{E(title)}</h1><p class="sub">Generated {E(gen)} by blelab {__version__}</p>
<div class="card meta">{meta_h}</div>
{banner}{body}
</div><div id="tip" role="tooltip"></div>
<script type="application/json" id="tl-data">{tl_data}</script>
<script>{JS}</script></body></html>"""
