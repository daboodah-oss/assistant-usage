#!/usr/bin/env python3
"""Build the unified assistant-usage dashboard.

Reads data/*/usage.csv (see docs/DATA_CONTRACT.md) and writes a self-contained
index.html: one card per assistant plus a combined "% of own limit" trendline.
Lanes with no data yet render a "waiting for first sample" placeholder.
"""
import csv
import html
import json
import os
from datetime import datetime, timezone, timedelta, date
from zoneinfo import ZoneInfo

HOME = os.path.expanduser("~")
# Repo root = parent of the site/ directory this script lives in.
# (Must be repo-relative: on GitHub runners $HOME is not the repo.)
BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(BASE, "data")
OUT = os.path.join(BASE, "index.html")

LANES = [
    ("muse", "Muse", "#5aa2ff"),
    ("claude", "Claude", "#e8935a"),
    ("grok", "Grok", "#6fd08c"),
]

# Estimated allowance ratio vs each platform's free tier, where known.
# Muse: Power ~= 5x the Free weekly allowance (both figures are estimates --
# the API exposes only % of allowance, never token counts).
FREE_EQUIV_RATIO = {"muse": 5.0}
LOCAL_TZ = "America/Indiana/Indianapolis"


# Subscription renewal anchors: (a known renewal date, period). None of
# the three usage feeds reports a billing date, so these are configured
# from Jeff's records and rolled forward by build.py -- the card always
# shows the NEXT renewal. Muse Power: monthly on the 10th (purchased
# 2026-10-10; Jeff confirmed monthly-on-the-10th 2026-12-11). Claude
# Pro: annual, renews Mar 16 ($200/yr). Grok Ultra: monthly on the 15th
# (purchased 2026-11-14, first renewal 2026-12-15).
RENEWALS = {
    "muse": (date(2026, 10, 10), "monthly"),
    "claude": (date(2026, 3, 16), "annual"),
    "grok": (date(2026, 12, 15), "monthly"),
}


def _add_months(d, months):
    y = d.year + (d.month - 1 + months) // 12
    m = (d.month - 1 + months) % 12 + 1
    mdays = [31, 29 if (y % 4 == 0 and (y % 100 != 0 or y % 400 == 0)) else 28,
             31, 30, 31, 30, 31, 31, 30, 31, 30, 31][m - 1]
    return date(y, m, min(d.day, mdays))


def next_renewal(lane, today):
    """Next renewal date for a lane on/after today, or None."""
    cfg = RENEWALS.get(lane)
    if not cfg:
        return None
    d, period = cfg
    step = 1 if period == "monthly" else 12
    while d < today:
        d = _add_months(d, step)
    return d


def load_lane(lane):
    path = os.path.join(DATA, lane, "usage.csv")
    rows = []
    if not os.path.exists(path):
        return rows
    with open(path, newline="") as f:
        for r in csv.DictReader(f):
            try:
                ts = datetime.fromisoformat(r["timestamp_utc"])
            except Exception:
                continue
            try:
                pct = float(r["usage_pct"]) if r.get("usage_pct") else None
            except Exception:
                pct = None
            rows.append({
                "ts": ts,
                "pct": pct,
                "plan": r.get("plan", ""),
                "reset_iso": r.get("reset_iso", ""),
                "window": r.get("window") or "weekly",
            })
    rows.sort(key=lambda r: r["ts"])
    return rows


def linreg_slope_pct_per_hour(pts):
    """Slope of least-squares fit over headline points, in % per hour."""
    n = len(pts)
    if n < 2:
        return 0.0
    t0 = pts[0]["ts"]
    xs = [(p["ts"] - t0).total_seconds() / 3600.0 for p in pts]
    ys = [p["pct"] for p in pts]
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx == 0:
        return 0.0
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    return sxy / sxx


def current_cycle_points(weekly):
    """Points in the lane's current (latest) cycle only.

    Uses the same reset bucketing as cycle_history: each row takes its
    own reset, or inherits the previous row's when the source omitted
    it, and rows are bucketed by the reset's ET calendar date (some
    lanes report the reset with per-sample jitter). Burn rate is fit
    over this cycle alone -- fitting over all history mixes in every
    past reset, which flattens the slope to ~zero and leaves the
    "100% in" ETA permanently blank. (Jeff, 2026-12-09.)
    """
    et = ZoneInfo(LOCAL_TZ)
    last_reset = None
    buckets = {}
    order = []
    for r in weekly:
        if r["reset_iso"]:
            try:
                last_reset = datetime.fromisoformat(r["reset_iso"])
            except Exception:
                pass
        if last_reset is None:
            continue
        key = last_reset.astimezone(et).date()
        if key not in buckets:
            buckets[key] = []
            order.append(key)
        buckets[key].append(r)
    if not order:
        return weekly
    return buckets[order[-1]]


def cycle_history(weekly, window_hours, now):
    """Per-cycle stats for a lane's headline (weekly) rows, newest first.

    Rows are grouped by reset_iso; a row whose source omitted the reset
    inherits the previous row's cycle (rows are chronological). The cycle
    whose reset is still ahead is the current one.
    """
    et = ZoneInfo(LOCAL_TZ)
    # Bucket by the reset's ET calendar date, not the raw reset string:
    # some lanes report the reset with per-sample jitter (fractional
    # seconds), which would otherwise shatter one cycle into hundreds of
    # one-sample groups. Weekly cycles are 7 days apart, so a date bucket
    # is unambiguous. The bucket's canonical reset is its latest reading.
    groups = {}
    last_reset = None
    for r in weekly:
        if r["reset_iso"]:
            try:
                last_reset = datetime.fromisoformat(r["reset_iso"])
            except Exception:
                pass
        if last_reset is None:
            continue
        bkey = last_reset.astimezone(et).date()
        g = groups.setdefault(bkey, {"reset": last_reset, "pts": []})
        if last_reset > g["reset"]:
            g["reset"] = last_reset
        g["pts"].append(r)
    out = []
    for bkey in sorted(groups):
        reset = groups[bkey]["reset"]
        pts = groups[bkey]["pts"]
        start = reset - timedelta(hours=window_hours)
        out.append({
            "start": start.astimezone(et).strftime("%b %d"),
            "end": reset.astimezone(et).strftime("%b %d"),
            "final_pct": pts[-1]["pct"],
            "peak_pct": max(p["pct"] for p in pts),
            "burn_per_hour": round(linreg_slope_pct_per_hour(pts), 3),
            "samples": len(pts),
            "current": reset > now,
        })
    out.reverse()
    return out


def main():
    now = datetime.now(timezone.utc)
    lanes = {}
    for lane, label, color in LANES:
        rows = [r for r in load_lane(lane) if r["pct"] is not None]
        # Headline series: the lane's weekly window. Claude writes five_hour /
        # seven_day / weekly_<model> windows, so accept seven_day as weekly.
        weekly = [r for r in rows if r["window"] in ("weekly", "seven_day")] or rows
        # Grok: the billing weekly series and the platform grok_bot series
        # measure the same unified pool (true since the Nov 2026 Ultra
        # switch; in the paired data the billing figure is the bot figure
        # truncated to a whole percent). The headline series is therefore
        # the grok_bot series -- it carries the decimal precision -- with
        # pre-grok_bot history spliced in from the billing series. The
        # feed keeps writing both series; this is display only, and the
        # card rounds the precise value to a whole percent for display.
        # (Jeff, 2026-12-09: remove the separate Grok Bot meter.)
        if lane == "grok":
            bot = [r for r in rows if r["window"] == "grok_bot"]
            if bot:
                first_bot = bot[0]["ts"]
                weekly = [r for r in weekly if r["ts"] < first_bot] + bot
        last = weekly[-1] if weekly else None
        reset_in = None
        if last and last["reset_iso"]:
            try:
                rt = datetime.fromisoformat(last["reset_iso"])
                reset_in = (rt - now).total_seconds() / 3600.0
            except Exception:
                pass
        slope = linreg_slope_pct_per_hour(current_cycle_points(weekly))
        # Time bar: fraction of the current window already elapsed. All
        # current lanes run 7-day windows; keyed off the window name so a
        # future lane with a different window simply gets no time bar.
        WINDOW_HOURS = {"weekly": 168.0, "seven_day": 168.0}
        time_pct = time_start = time_reset = None
        win_name = weekly[0]["window"] if weekly else None
        if last and reset_in is not None and win_name in WINDOW_HOURS:
            total_h = WINDOW_HOURS[win_name]
            time_pct = round(min(100.0, max(0.0, (1 - reset_in / total_h) * 100)), 1)
            try:
                rt = datetime.fromisoformat(last["reset_iso"])
                et = ZoneInfo(LOCAL_TZ)
                time_start = (rt - timedelta(hours=total_h)).astimezone(et).strftime("%b %d")
                time_reset = rt.astimezone(et).strftime("%b %d · %I:%M %p")
            except Exception:
                time_pct = time_start = time_reset = None
        last_pct = last["pct"] if last else None
        hit_h = ((100.0 - last_pct) / slope
                 if (last and slope > 0 and last_pct < 100) else None)
        # Forecast gap: hours between the projected run-out and the reset,
        # present only when the pace runs out early (or is already at 100%).
        gap_h = runs_out = None
        if last and reset_in is not None and reset_in > 0 and last_pct is not None:
            if last_pct >= 100:
                gap_h, runs_out = reset_in, "now"
            elif hit_h is not None and hit_h < reset_in:
                gap_h = reset_in - hit_h
                runs_out = (last["ts"] + timedelta(hours=hit_h)).astimezone(
                    ZoneInfo(LOCAL_TZ)).strftime("%b %d · %I:%M %p")
        proj = None
        if last and slope > 0 and last_pct < 100 and last["reset_iso"]:
            try:
                rt = datetime.fromisoformat(last["reset_iso"])
                t0, p0 = last["ts"], last_pct
                t_end, p_end = rt, p0 + slope * ((rt - t0).total_seconds() / 3600.0)
                if p_end > 100:
                    t_end = t0 + timedelta(hours=(100 - p0) / slope)
                    p_end = 100.0
                if t_end > t0:
                    proj = {
                        "from": {"t": t0.isoformat(timespec="seconds"), "pct": round(p0, 2)},
                        "to": {"t": t_end.isoformat(timespec="seconds"),
                               "pct": round(min(p_end, 100), 2)},
                    }
            except Exception:
                pass
        # No extra series: Grok's grok_bot readings ARE the headline series
        # now (see the splice above), so there is no separate Grok Bot
        # meter or chart line. The payload key stays for template stability.
        extra = None
        renew = next_renewal(lane, now.astimezone(ZoneInfo(LOCAL_TZ)).date())
        lanes[lane] = {
            "label": label, "color": color,
            "extra": extra,
            "renewal": renew.strftime("%b %d, %Y") if renew else None,
            "latest": ({
                "pct": last_pct, "plan": last["plan"],
                "reset_iso": last["reset_iso"],
                "reset_in_h": round(reset_in, 1) if reset_in else None,
                "at": last["ts"].isoformat(timespec="seconds"),
                "age_h": round((now - last["ts"]).total_seconds() / 3600.0, 2),
            } if last else None),
            "stats": {
                "burn_per_hour": round(slope, 3),
                "hours_to_100": round(hit_h, 2) if hit_h is not None else None,
                "gap_h": round(gap_h, 2) if gap_h is not None else None,
                "runs_out": runs_out,
                "samples": len(weekly),
                "time_pct": time_pct, "time_start": time_start, "time_reset": time_reset,
                **({"free_equiv": round(last_pct * FREE_EQUIV_RATIO[lane], 1),
                    "free_marker": round(100.0 / FREE_EQUIV_RATIO[lane], 1)}
                   if lane in FREE_EQUIV_RATIO and last_pct is not None else {}),
            },
            "projection": proj,
            "points": [{"t": r["ts"].isoformat(timespec="seconds"), "pct": r["pct"]}
                       for r in weekly],
            "cycles": cycle_history(weekly, WINDOW_HOURS.get(win_name or "", 168.0), now),
        }

    # Default chart window ("Current cycles" preset): from the oldest
    # current-cycle start across lanes through the latest reset, so every
    # lane's current cycle and its projection are in view. All headline
    # windows are 7 days (see WINDOW_HOURS above).
    starts, resets = [], []
    for L in lanes.values():
        if L["latest"] and L["latest"]["reset_iso"]:
            try:
                rt = datetime.fromisoformat(L["latest"]["reset_iso"])
                resets.append(rt)
                starts.append(rt - timedelta(hours=168.0))
            except Exception:
                pass
    chart_window = None
    if starts and resets:
        chart_window = {"from": min(starts).isoformat(timespec="seconds"),
                        "to": max(resets).isoformat(timespec="seconds")}
    payload = {"generated_at": now.isoformat(timespec="seconds"), "lanes": lanes,
               "chart_window": chart_window}
    built = now.astimezone(ZoneInfo(LOCAL_TZ)).strftime("%b %d, %Y %I:%M %p %Z")

    page = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="manifest" href="manifest.webmanifest">
<meta name="theme-color" content="#0f1420">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="apple-mobile-web-app-title" content="AI Usage">
<link rel="apple-touch-icon" href="icons/apple-touch-icon.png">
<link rel="icon" type="image/png" sizes="32x32" href="icons/favicon-32.png">
<title>Assistant Usage</title>
<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.7/dist/chart.umd.min.js"></script>
<script src="https://cdn.jsdelivr.net/npm/chartjs-adapter-date-fns@3.0.0/dist/chartjs-adapter-date-fns.bundle.min.js"></script>
<style>
  :root { color-scheme: dark; }
  * { box-sizing: border-box; }
  body { margin:0; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;
         background:#0f1420; color:#e8ecf4; }
  .wrap { max-width:1080px; margin:0 auto; padding:24px 16px 64px; }
  h1 { font-size:1.6rem; margin:0 0 4px; }
  .sub { color:#9aa3b5; font-size:.85rem; margin:0 0 20px; }
  .cards { display:grid; grid-template-columns:repeat(auto-fit,minmax(220px,1fr)); gap:12px; margin-bottom:20px; }
  .card { background:#182032; border:1px solid #26314a; border-radius:12px; padding:14px 16px; }
  .card .k { font-size:.72rem; text-transform:uppercase; letter-spacing:.06em; color:#9aa3b5; margin-bottom:8px; }
  .card .k { display:flex; align-items:center; gap:6px; }
  .stalebadge { margin-left:auto; background:#f26d6d22; color:#f26d6d; border:1px solid #f26d6d66; font-size:.68rem; font-weight:600; padding:2px 8px; border-radius:999px; text-transform:none; letter-spacing:0; white-space:nowrap; }
  .card.stale .toprow, .card.stale .fuelwrap, .card.stale .timelab, .card.stale .extra, .card.stale .renewlab, .card.stale .gaplab { opacity:.45; }
  .extra { margin-top:16px; border-top:1px solid #26314a; padding-top:12px; }
  .extra .k2 { display:flex; align-items:center; gap:6px; font-size:.72rem; text-transform:uppercase; letter-spacing:.06em; color:#9aa3b5; margin-bottom:8px; }
  .extra .k2 .plan { text-transform:none; letter-spacing:0; }
  .extrarow { display:flex; align-items:flex-end; gap:12px; margin-bottom:10px; }
  .extranum { font-size:2rem; font-weight:700; line-height:1; }
  .extranum .pct { font-size:1.1rem; font-weight:700; }
  .extrameta { margin-left:auto; text-align:right; font-size:.78rem; color:#9aa3b5; padding-bottom:2px; }
  .extrameta b { color:#e8ecf4; font-weight:600; }
  .extra.xstale .extrarow, .extra.xstale .fuelbar, .extra.xstale .barlab, .extra.xstale .timebar, .extra.xstale .timelab { opacity:.45; }
  .card .note { font-size:.78rem; color:#9aa3b5; margin-top:4px; }
  .card.pending { opacity:.65; }
  .toprow { display:grid; grid-template-columns:auto 1fr; gap:12px; align-items:stretch; }
  .bignum { font-size:3.2rem; font-weight:700; line-height:1; align-self:end; }
  .bignum .pct { font-size:1.6rem; font-weight:700; }
  .k .plan { text-transform:none; letter-spacing:0; }
  .pills { display:grid; grid-template-columns:1fr 1fr; grid-template-rows:1fr 1fr; gap:6px; }
  .chip { display:flex; align-items:center; white-space:nowrap; overflow:hidden; background:#131b2c; border:1px solid #26314a; border-radius:999px; padding:4px 10px; font-size:.78rem; color:#9aa3b5; }
  .chip b { color:#e8ecf4; font-weight:600; margin:0 .35em; }
  .fuelwrap { position:relative; margin-top:26px; }
  .fuelbar { height:14px; border-radius:7px; overflow:hidden;
             background:linear-gradient(90deg, rgba(111,208,140,.16) 0 70%, rgba(245,177,76,.20) 70% 90%, rgba(242,109,109,.24) 90% 100%); }
  .fuelbar > div { height:100%; border-radius:7px; }
  .freemark { position:absolute; top:-4px; width:2px; height:22px; background:#e8ecf4; opacity:.85; }
  .freemark span { position:absolute; bottom:25px; left:50%; transform:translateX(-50%); font-size:.65rem; letter-spacing:.08em; color:#9aa3b5; text-transform:uppercase; }
  .barlab { display:flex; justify-content:space-between; font-size:.75rem; color:#9aa3b5; margin-top:6px; }
  .barlab b { color:#e8ecf4; }
  .timebar { height:6px; border-radius:3px; background:#1d2740; margin-top:5px; overflow:hidden; }
  .timebar > div { height:100%; border-radius:3px; opacity:.55; }
  .timelab { display:flex; justify-content:space-between; font-size:.68rem; color:#66708a; margin-top:4px; }
  .renewlab { font-size:.68rem; color:#66708a; margin-top:4px; }
  .renewlab b { color:#9aa3b5; font-weight:600; }
  .gaplab { margin-top:8px; padding:6px 10px; border:1px solid #f26d6d66; background:#f26d6d14; border-radius:8px; font-size:.78rem; color:#ffb1b1; }
  .gaplab b { color:#ffd7d7; font-weight:600; }
  .panel { background:#131b2c; border:1px solid #26314a; border-radius:14px; padding:18px; margin-bottom:20px; }
  .panel h2 { font-size:1.05rem; margin:0 0 12px; }
  .chartfilter { display:flex; flex-wrap:wrap; gap:8px; align-items:center; margin-bottom:14px; }
  .fbtn { background:#182032; color:#9aa3b5; border:1px solid #26314a; border-radius:999px; padding:5px 12px; font-size:.8rem; cursor:pointer; font-family:inherit; }
  .fbtn.active { color:#e8ecf4; border-color:#5aa2ff; }
  .chartfilter label { font-size:.8rem; color:#9aa3b5; display:flex; align-items:center; gap:6px; }
  .chartfilter input[type="date"] { background:#182032; color:#e8ecf4; border:1px solid #26314a; border-radius:8px; padding:4px 8px; font-family:inherit; font-size:.8rem; }
  .histlane { margin-bottom:20px; }
  .histlane:last-child { margin-bottom:0; }
  .histlane h3 { font-size:.95rem; margin:0 0 8px; display:flex; align-items:center; gap:6px; }
  .histtable { width:100%; border-collapse:collapse; font-size:.85rem; }
  .histtable th { text-align:left; color:#9aa3b5; font-size:.7rem; text-transform:uppercase; letter-spacing:.06em; padding:4px 8px; border-bottom:1px solid #26314a; }
  .histtable td { padding:5px 8px; border-bottom:1px solid #1d2740; color:#e8ecf4; }
  .histtable .cur { color:#5aa2ff; font-size:.72rem; font-weight:600; text-transform:uppercase; letter-spacing:.05em; white-space:nowrap; }
  .histwrap { overflow-x:auto; }
  .histtable td:first-child { white-space:nowrap; }
  canvas { width:100% !important; height:360px !important; }
  .foot { color:#66708a; font-size:.75rem; margin-top:28px; }
  @media (max-width:640px){
    canvas{ height:280px !important; }
    .histtable { font-size:.78rem; }
    .histtable th, .histtable td { padding:4px 5px; }
    .histtable .cur { font-size:.66rem; }
    .panel { padding:14px 12px; }
  }
  /* Wide screens (>=1200px): full-fill two-zone layout — chart left, lane cards
     in a fixed 400px right rail. Narrower screens keep the stacked layout. */
  @media (min-width:1200px){
    .wrap { max-width:none; padding:24px 28px 64px; display:grid; column-gap:16px;
      grid-template-columns:minmax(0,1fr) 400px;
      grid-template-areas:"head head" "sub sub" "chart cards" "hist hist" "foot foot"; }
    .wrap > h1 { grid-area:head; }
    .wrap > .sub { grid-area:sub; }
    .wrap > .panel { grid-area:chart; margin-bottom:0; }
    .wrap > .history { grid-area:hist; margin-top:20px; margin-bottom:0; }
    .wrap > .cards { grid-area:cards; display:flex; flex-direction:column; margin-bottom:0; }
    .wrap > .cards .card { flex:1; }
    .wrap > .foot { grid-area:foot; }
    canvas { height:540px !important; }
  }
</style>
</head>
<body>
<div class="wrap">
  <h1>Assistant Usage</h1>
  <p class="sub">Subscription usage across Jeff's AI assistants &middot; last updated __BUILT__</p>
  <div class="cards" id="cards"></div>
  <div class="panel">
    <h2>% of own limit — all assistants</h2>
    <div class="chartfilter" id="chartfilter">
      <button type="button" class="fbtn" data-preset="cycles">Current cycles</button>
      <button type="button" class="fbtn" data-preset="d30">30 days</button>
      <button type="button" class="fbtn" data-preset="all">All history</button>
      <label>From <input type="date" id="fFrom"></label>
      <label>To <input type="date" id="fTo"></label>
    </div>
    <canvas id="chart"></canvas>
  </div>
  <div class="panel history">
    <h2>Cycle history</h2>
    <div id="history"></div>
  </div>
  <p class="foot">Each assistant samples its own platform's subscription every ~15 minutes.
  Percentages are % of that platform's own limit, so the lines are comparable as "how hot
  each subscription is running". Burn rate is a least-squares fit over each lane's current
  cycle; dashed lines project it to the reset (capped at 100%). When that pace
  projects running out before the reset, the card shows a forecast gap line:
  how long the dry spell would last and when the run-out would land. The Muse card's
  free-tier equivalence uses the estimated 5x Power/Free allowance ratio, and the
  "Free" tick on its bar marks where one full Free-tier week runs out (20% of the
  Power bar). Grok's single series is the platform (Grok Bot) reading, which
  carries decimal precision; whole-percent displays round it properly. One repo, one lane per assistant:
  <a href="https://github.com/daboodah-oss/assistant-usage" style="color:#5aa2ff">daboodah-oss/assistant-usage</a>.</p>
</div>
<script>
const DATA = __DATA__;
const fmtDur = h => {
  if (h == null || h < 0) return '—';
  if (h < 1) return Math.round(h*60) + ' min';
  if (h < 48) { const hh=Math.floor(h), mm=Math.round((h-hh)*60); return mm? hh+'h '+String(mm).padStart(2,'0')+'m' : hh+'h'; }
  return (h/24).toFixed(1) + ' days';
};
const fmtEta = h => (h == null || h < 0) ? '—' : (h > 99*24 ? '99+ days' : fmtDur(h));
const fmtAge = h => {
  if (h < 1) return Math.round(h*60) + 'm ago';
  if (h < 48) return Math.floor(h) + 'h ago';
  const d = Math.floor(h/24), r = Math.floor(h%24);
  return r ? d + 'd ' + r + 'h ago' : d + 'd ago';
};
function statusColor(pct){ return pct >= 90 ? '#f26d6d' : pct >= 70 ? '#f5b14c' : '#6fd08c'; }
const cards = document.getElementById('cards');
cards.innerHTML = Object.entries(DATA.lanes).map(([lane, L]) => {
  if (!L.latest) return `<div class="card pending"><div class="k">${L.label}</div><div class="bignum">—</div><div class="note">waiting for first sample</div></div>`;
  const s = L.latest, st = L.stats || {};
  const stale = s.age_h != null && s.age_h > 1;
  const badge = stale ? `<span class="stalebadge">STALE · last sample ${fmtAge(s.age_h)}</span>` : '';
  const cls = s.pct >= 90 ? 'color:#f26d6d' : s.pct >= 70 ? 'color:#f5b14c' : '';
  const rem = Math.max(0, 100 - s.pct);
  const plan = s.plan ? (s.plan === s.plan.toLowerCase() ? s.plan.charAt(0).toUpperCase() + s.plan.slice(1) : s.plan) : 'limit';
  const fourth = st.free_equiv != null
    ? `<span class="chip">Free equiv <b>≈${st.free_equiv}%</b></span>`
    : `<span class="chip">Samples <b>${st.samples != null ? st.samples : '—'}</b></span>`;
  const chips = [
    `<span class="chip">Burn <b>${st.burn_per_hour != null ? st.burn_per_hour + '%/h' : '—'}</b></span>`,
    st.hours_to_100 != null
      ? `<span class="chip">100% in <b>${fmtEta(st.hours_to_100)}</b></span>`
      : `<span class="chip">100% in <b>—</b></span>`,
    `<span class="chip">Resets <b>${fmtDur(s.reset_in_h)}</b></span>`,
    fourth
  ].join('');
  const samplesNote = st.free_equiv != null && st.samples != null ? ` · ${st.samples} samples` : '';
  const mark = st.free_marker != null
    ? `<div class="freemark" style="left:${st.free_marker}%" title="One full Free-tier week ends here (${st.free_marker}% of the Power bar)"><span>Free</span></div>` : '';
  // Whole-percent displays always use proper rounding (Math.round),
  // never truncation: a precise 25.8% reading shows as 26%.
  return `<div class="card${stale ? ' stale' : ''}"><div class="k"><span style="color:${L.color}">●</span> ${L.label} <span class="plan">– ${plan}</span>${badge}</div>
    <div class="toprow"><div class="bignum" style="${cls}">${Math.round(s.pct)}<span class="pct">%</span></div><div class="pills">${chips}</div></div>
    <div class="fuelwrap">${mark}<div class="fuelbar"><div style="width:${s.pct}%; background:${statusColor(s.pct)}"></div></div><div class="barlab"><span>0%</span><span><b>${Math.round(rem)}%</b> remaining${samplesNote}</span><span>100%</span></div>${st.time_pct != null ? `<div class="timebar" title="Time elapsed in the current 7-day window"><div style="width:${st.time_pct}%; background:${L.color}"></div></div>` : ''}</div>
    ${st.time_pct != null ? `<div class="timelab"><span>${st.time_start}</span><span>resets ${st.time_reset}</span></div>` : ''}${st.gap_h != null ? `<div class="gaplab">Forecast gap <b>${fmtDur(st.gap_h)} dry</b> — runs out ${st.runs_out === 'now' ? 'now' : st.runs_out}</div>` : ''}${L.renewal ? `<div class="renewlab">Renews <b>${L.renewal}</b></div>` : ''}</div>`;
}).join('');
const histEl = document.getElementById('history');
histEl.innerHTML = Object.entries(DATA.lanes)
  .filter(([lane, L]) => L.cycles && L.cycles.length)
  .map(([lane, L]) => {
    const rows = L.cycles.map(c => {
      const sp = c.start.split(' '), ep = c.end.split(' ');
      const range = sp[0] === ep[0] ? `${sp[0]} ${sp[1]} – ${ep[1]}` : `${c.start} – ${c.end}`;
      return `<tr><td>${range}</td><td>${Math.round(c.final_pct)}%</td><td>${Math.round(c.peak_pct)}%</td><td>${c.burn_per_hour}%/h</td><td>${c.samples}</td><td>${c.current ? '<span class="cur">In progress</span>' : ''}</td></tr>`;
    }).join('');
    return `<div class="histlane"><h3><span style="color:${L.color}">●</span> ${L.label}</h3>
  <div class="histwrap"><table class="histtable"><thead><tr><th>Cycle</th><th>Final</th><th>Peak</th><th>Burn</th><th>Samples</th><th></th></tr></thead>
  <tbody>${rows}</tbody></table></div></div>`;
  }).join('');
const datasets = Object.entries(DATA.lanes)
  .filter(([lane, L]) => L.points.length)
  .map(([lane, L]) => ({
    label: L.label,
    data: L.points.map(p => ({x: new Date(p.t), y: p.pct})),
    borderColor: L.color, backgroundColor: L.color + '22',
    fill: false, tension: .25, pointRadius: 0, borderWidth: 2
  }));
// Dashed projection per lane: current burn rate extended to the reset (or 100%).
Object.entries(DATA.lanes).forEach(([lane, L]) => {
  if (!L.projection) return;
  datasets.push({
    label: L.label + ' projected',
    data: [{x: new Date(L.projection.from.t), y: L.projection.from.pct},
           {x: new Date(L.projection.to.t), y: L.projection.to.pct}],
    borderColor: L.color, borderDash: [6, 4], fill: false,
    tension: 0, pointRadius: 0, borderWidth: 1.5
  });
});
const chart = new Chart(document.getElementById('chart'), {
  type: 'line',
  data: { datasets },
  options: {
    responsive: true, maintainAspectRatio: false,
    plugins: { legend: { labels: { color:'#9aa3b5' } } },
    scales: {
      x: { type: 'time', time: { unit: 'day', tooltipFormat: 'MMM d, h:mm a' },
           ticks: { color:'#9aa3b5' }, grid: { color:'#1d2740' } },
      y: { min: 0, max: 105, ticks: { color:'#9aa3b5', callback: v => v + '%' }, grid: { color:'#1d2740' } }
    }
  }
});
// Chart date filter. Default ("Current cycles"): from the oldest current-
// cycle start across lanes through the latest reset, so every lane's
// current cycle (and its dashed projection) is in view.
const cw = DATA.chart_window;
const fFrom = document.getElementById('fFrom'), fTo = document.getElementById('fTo');
const fbtns = Array.from(document.querySelectorAll('.fbtn'));
const toDateInput = ms => { const d = new Date(ms); return d.getFullYear() + '-' + String(d.getMonth() + 1).padStart(2, '0') + '-' + String(d.getDate()).padStart(2, '0'); };
function applyRange(fromMs, toMs, preset) {
  chart.options.scales.x.min = fromMs != null ? fromMs : undefined;
  chart.options.scales.x.max = toMs != null ? toMs : undefined;
  chart.update();
  fbtns.forEach(b => b.classList.toggle('active', b.dataset.preset === preset));
  if (fromMs != null) fFrom.value = toDateInput(fromMs);
  if (toMs != null) fTo.value = toDateInput(toMs);
}
fbtns.forEach(b => b.addEventListener('click', () => {
  const p = b.dataset.preset;
  if (p === 'cycles' && cw) applyRange(new Date(cw.from).getTime(), new Date(cw.to).getTime(), 'cycles');
  else if (p === 'd30' && cw) applyRange(Date.now() - 30 * 24 * 3600 * 1000, new Date(cw.to).getTime(), 'd30');
  else applyRange(null, cw ? new Date(cw.to).getTime() : null, 'all');
}));
function customRange() {
  const f = fFrom.value ? new Date(fFrom.value + 'T00:00:00').getTime() : null;
  const t = fTo.value ? new Date(fTo.value + 'T23:59:59').getTime() : null;
  chart.options.scales.x.min = f != null ? f : undefined;
  chart.options.scales.x.max = t != null ? t : undefined;
  chart.update();
  fbtns.forEach(b => b.classList.remove('active'));
}
fFrom.addEventListener('change', customRange);
fTo.addEventListener('change', customRange);
if (cw) applyRange(new Date(cw.from).getTime(), new Date(cw.to).getTime(), 'cycles');
</script>
</body>
</html>
"""
    page = page.replace("__BUILT__", built).replace("__DATA__", json.dumps(payload))
    with open(OUT, "w") as f:
        f.write(page)
    total = sum(len(l["points"]) for l in lanes.values())
    print(f"site: wrote {OUT} ({total} points across {len(lanes)} lanes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
