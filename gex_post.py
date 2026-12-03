#!/usr/bin/env python3
"""
Post SPY / QQQ dealer-gamma (GEX) levels to Discord three times per trading day.

Slots (America/New_York wall-clock times, fired by cron-job.org -> workflow_dispatch):
  open90   11:00 ET  (08:00 PT)  90 minutes after the open   0DTE chain (SPX, SPY, QQQ)
  midday   13:30 ET  (10:30 PT)  midday                      0DTE chain (SPX, SPY, QQQ)
  spx_late 15:30 ET  (12:30 PT)  power hour                  0DTE chain, SPX only
  close    16:30 ET  (13:30 PT)  after the close             year-end map (expiries through 12/31)

Data: Cboe delayed-quote option chains (free, no key). Vendor gamma + open interest.
GEX per strike = gamma * OI * 100 * spot^2 * 0.01 (dollars per 1% move), calls +, puts -
(dealer-sign convention: dealers long customer-sold calls, short customer-bought puts).

Requires: DISCORD_WEBHOOK_URL (unless --dry-run).
Usage:
  python gex_post.py --slot open90
  python gex_post.py --slot close --dry-run
  python gex_post.py --slot midday --dry-run --fixture DIR --now 2026-12-03T13:30   # offline test
"""
import argparse
import json
import math
import os
import re
import sys
import time
from collections import defaultdict
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import requests

try:
    import exchange_calendars as xcals
    _cal = xcals.get_calendar("XNYS")
except Exception:  # pragma: no cover - fallback when the library is unavailable
    _cal = None

ET = ZoneInfo("America/New_York")
SYMBOLS = ["SPX", "SPY", "QQQ"]
# Cboe feed key, option roots to keep, and strike prefix. SPX (index) lives under "_SPX" and lists
# both the monthly "SPX" root and the daily/weekly "SPXW" root; cash-settled, so no "$" on strikes.
CONFIG = {
    "SPX": {"key": "_SPX", "roots": {"SPX", "SPXW"}, "prefix": ""},
    "SPY": {"key": "SPY", "roots": {"SPY"}, "prefix": "$"},
    "QQQ": {"key": "QQQ", "roots": {"QQQ"}, "prefix": "$"},
}
SLOTS = {
    "open90": "11:00 ET / 8:00 PT — 90 min after open",
    "midday": "1:30 ET / 10:30 PT — midday",
    "close": "4:30 ET / 1:30 PT — after close",
    "spx_late": "3:30 ET / 12:30 PT — power hour",
}
# Slots that post a subset of symbols (default is all of SYMBOLS).
SLOT_SYMBOLS = {"spx_late": ["SPX"]}
# Slots built from only today's (0DTE) expiry. The rest (close) show the year-end multi-expiry map.
ZERO_DTE_SLOTS = {"open90", "midday", "spx_late"}
STRIKE_BAND = 0.08       # keep strikes within +/-8% of spot
LADDER_BAND = 0.035      # ladder shows nodes within +/-3.5% of spot
LADDER_BAND_0DTE = 0.015  # tighter ladder for the same-day (0DTE) chain
RATE = 0.045             # only used for the Black-Scholes fallback
MAX_CHARS = 1900         # Discord cap is 2000 incl. fences

ESC = "\u001b"
R, B = f"{ESC}[0m", f"{ESC}[1m"
CY, YL, RD, GR, GY = (f"{ESC}[36m", f"{ESC}[33m", f"{ESC}[31m", f"{ESC}[32m", f"{ESC}[37m")

OCC = re.compile(r"^(?P<root>[A-Z]{1,6})(?P<ymd>\d{6})(?P<cp>[CP])(?P<k>\d{8})$")


# ------------------------------------------------------------------ calendar
def is_trading_day(d: date) -> bool:
    if _cal is not None:
        return bool(_cal.is_session(str(d)))
    return d.weekday() < 5


def session_close_et(d: date) -> datetime:
    """Actual close for the session (handles early closes like 12/24)."""
    if _cal is not None:
        return _cal.session_close(str(d)).to_pydatetime().astimezone(ET)
    return datetime(d.year, d.month, d.day, 16, 0, tzinfo=ET)


def sessions_in_range(start: date, end: date):
    """Trading sessions (as dates) from start through end, inclusive."""
    if _cal is not None:
        try:
            return [ts.date() for ts in _cal.sessions_in_range(str(start), str(end))]
        except Exception:  # noqa: BLE001 - range outside the calendar's bounds
            pass
    out, d = [], start
    while d <= end:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def horizon_date(today: date) -> date:
    override = os.environ.get("GEX_HORIZON")
    if override:
        return date.fromisoformat(override)
    ye = date(today.year, 12, 31)
    return ye if today <= date(today.year, 12, 15) else date(today.year + 1, 12, 31)


# ---------------------------------------------------------------------- data
def bs_gamma(spot, strike, t_years, iv, r=RATE):
    if iv <= 0 or t_years <= 0 or spot <= 0 or strike <= 0:
        return 0.0
    d1 = (math.log(spot / strike) + (r + 0.5 * iv * iv) * t_years) / (iv * math.sqrt(t_years))
    return math.exp(-0.5 * d1 * d1) / math.sqrt(2 * math.pi) / (spot * iv * math.sqrt(t_years))


def fetch_cboe(symbol, fixture_dir=None):
    """Return (spot, [contract dicts]) from Cboe delayed quotes (or a local fixture)."""
    if fixture_dir:
        with open(os.path.join(fixture_dir, f"{symbol}.json")) as fh:
            payload = json.load(fh)
    else:
        url = f"https://cdn.cboe.com/api/global/delayed_quotes/options/{CONFIG[symbol]['key']}.json"
        last_err = None
        for attempt in range(3):
            try:
                resp = requests.get(url, timeout=30, headers={"User-Agent": "Mozilla/5.0"})
                resp.raise_for_status()
                payload = resp.json()
                break
            except Exception as exc:  # noqa: BLE001
                last_err = exc
                time.sleep(2 * (attempt + 1))
        else:
            raise RuntimeError(f"Cboe fetch failed for {symbol}: {last_err}")
    data = payload["data"]
    spot = float(data.get("current_price") or data.get("close") or data["prev_day_close"])
    out = []
    for o in data["options"]:
        m = OCC.match(o.get("option", ""))
        if not m or m.group("root") not in CONFIG[symbol]["roots"]:
            continue
        ymd = m.group("ymd")
        out.append({
            "expiry": date(2000 + int(ymd[:2]), int(ymd[2:4]), int(ymd[4:])),
            "strike": int(m.group("k")) / 1000.0,
            "type": m.group("cp"),
            "gamma": float(o.get("gamma") or 0),
            "oi": float(o.get("open_interest") or 0),
            "iv": float(o.get("iv") or 0),
        })
    return spot, out


# ------------------------------------------------------------------- compute
def compute(spot, contracts, today, exclude_today=False, only_expiry=None):
    """Aggregate GEX by strike/expiry. Returns a dict of levels. only_expiry = a single (0DTE) expiry."""
    hz = horizon_date(today)
    first_ok = today + timedelta(days=1) if exclude_today else today
    if only_expiry:
        rows = [c for c in contracts
                if c["expiry"] == only_expiry and abs(c["strike"] / spot - 1) <= STRIKE_BAND]
    else:
        rows = [c for c in contracts
                if first_ok <= c["expiry"] <= hz and abs(c["strike"] / spot - 1) <= STRIKE_BAND]
    if not rows:
        raise RuntimeError("no contracts in range")
    f = 100 * spot ** 2 * 0.01
    now_et = datetime.now(ET)
    by_exp = defaultdict(lambda: defaultdict(float))   # expiry -> strike -> net
    callg, putg = defaultdict(float), defaultdict(float)
    coi, poi = defaultdict(float), defaultdict(float)
    for c in rows:
        g = c["gamma"]
        if not g and c["iv"] > 0:  # Black-Scholes fallback
            exp_dt = datetime(c["expiry"].year, c["expiry"].month, c["expiry"].day, 16, 0, tzinfo=ET)
            t = max((exp_dt - now_et).total_seconds() / (365 * 86400), 0.5 / 365)
            g = bs_gamma(spot, c["strike"], t, c["iv"])
        x = g * c["oi"] * f
        k = c["strike"]
        if c["type"] == "C":
            by_exp[c["expiry"]][k] += x; callg[k] += x; coi[k] += c["oi"]
        else:
            by_exp[c["expiry"]][k] -= x; putg[k] += x; poi[k] += c["oi"]
    expiries = sorted(by_exp)
    net = defaultdict(float)
    for e in expiries:
        for k, v in by_exp[e].items():
            net[k] += v
    strikes = sorted(net)
    above = [k for k in strikes if k >= spot]
    below = [k for k in strikes if k <= spot]
    call_wall = max(above, key=lambda k: callg[k]) if above else None
    put_wall = max(below, key=lambda k: putg[k]) if below else None
    king = max(strikes, key=lambda k: abs(net[k]))
    # cumulative-from-below flip: first strike where the running net turns positive after being negative
    cum, seen_neg, flip = 0.0, False, None
    for k in strikes:
        cum += net[k]
        seen_neg = seen_neg or cum < 0
        if seen_neg and cum > 0 and flip is None:
            flip = k
    nearest = expiries[0]
    ex_nearest = sum(v for e in expiries[1:] for v in by_exp[e].values())
    near_total = sum(by_exp[nearest].values())
    n_near = by_exp[nearest]
    n_calls = [k for k in n_near if k >= spot]
    near_cw = max(n_calls, key=lambda k: n_near[k]) if n_calls else None
    n_puts = [k for k in n_near if k <= spot]
    near_pw = min(n_puts, key=lambda k: n_near[k]) if n_puts else None
    return {
        "net": dict(net), "call_wall": call_wall, "put_wall": put_wall, "king": king, "flip": flip,
        # gross gamma at the walls: the walls are picked by call/put gamma alone, while the ladder shows net
        "call_wall_g": callg[call_wall] if call_wall is not None else 0.0,
        "put_wall_g": putg[put_wall] if put_wall is not None else 0.0,
        "total": sum(net.values()), "ex_nearest": ex_nearest,
        "above": sum(v for k, v in net.items() if k >= spot),
        "below": sum(v for k, v in net.items() if k < spot),
        "nearest": nearest, "near_total": near_total, "near_cw": near_cw, "near_pw": near_pw,
        "n_expiries": len(expiries), "horizon": hz, "contracts": len(rows), "zero_dte": bool(only_expiry),
        "call_oi_top": max(coi, key=coi.get) if coi else None,
    }


# -------------------------------------------------------------------- render
def fk(k, prefix="$"):
    return f"{prefix}{k:.0f}" if abs(k - round(k)) < 1e-9 else f"{prefix}{k:g}"


def fm(v, unit="M"):
    return f"{v / 1e6:+,.0f}{unit}" if abs(v) < 1e9 else f"{v / 1e9:+.2f}B"


def render(symbol, spot, lv, slot, now_et, top_n=5):
    net = lv["net"]
    p = CONFIG[symbol]["prefix"]
    zero_dte = lv.get("zero_dte", False)
    band = LADDER_BAND_0DTE if zero_dte else LADDER_BAND
    if zero_dte:
        top_n = 6
    maxabs = max(abs(v) for v in net.values())
    near = [k for k in net if abs(k / spot - 1) <= band and abs(net[k]) >= 0.03 * maxabs]
    while True:
        pos = sorted([k for k in near if net[k] > 0], key=lambda k: -net[k])[:top_n]
        neg = sorted([k for k in near if net[k] < 0], key=lambda k: net[k])[:top_n]
        picks = set(pos) | set(neg) | {k for k in (lv["call_wall"], lv["put_wall"], lv["king"]) if k is not None}
        ks = sorted(picks, reverse=True)
        title = f"{symbol} 0DTE GAMMA" if zero_dte else f"{symbol} GAMMA"
        sub = (f"{now_et:%a %b %d %H:%M} ET · spot {spot:.2f} · {lv['nearest']:%m/%d} expiry · net GEX $M, dealer est."
               if zero_dte else f"{now_et:%a %b %d %H:%M} ET · spot {spot:.2f} · net GEX $M, dealer est.")
        lines = [f"{B}{CY}🌊 {title} — {SLOTS[slot].split(' — ')[1]}{R}", f"{GY}{sub}{R}", ""]
        placed = False
        for k in ks:
            if not placed and k < spot:
                lines.append(f"{B}{YL}──── SPOT {spot:.2f} ────{R}")
                placed = True
            tag = []
            # The wall is the biggest single-side gamma, not the biggest net, so show that gross figure:
            # a wall can sit on a net-negative strike and the bare label would read as a contradiction.
            if k == lv["call_wall"]: tag.append(f"CALL WALL (calls {lv['call_wall_g'] / 1e6:+,.0f})")
            if k == lv["put_wall"]: tag.append(f"PUT WALL (puts {-lv['put_wall_g'] / 1e6:+,.0f})")
            if k == lv["king"]: tag.append("KING")
            col = GR if net[k] > 0 else RD
            bold = B if tag else ""
            text = f"{fk(k, p):>6} {net[k] / 1e6:+7,.0f}" + (f"  {' / '.join(tag)}" if tag else "")
            lines.append(f"{bold}{col}{text}{R}")
        if not placed:
            lines.append(f"{B}{YL}──── SPOT {spot:.2f} ────{R}")
        if zero_dte:
            lines += ["",
                      f"{GY}Above spot {fm(lv['above'])} / below {fm(lv['below'])}{R}",
                      f"{B}{YL}Net {fm(lv['total'])}{R}"
                      + (f"{GY} · flip {fk(lv['flip'], p)}{R}" if lv["flip"] else f"{GY} · no flip{R}"),
                      f"{GY}{lv['nearest']:%m/%d} expiry only · {lv.get('source', 'Cboe delayed')} · prior-close OI, calls +/puts -, not live flow{R}",
                      f"{GY}Analysis only. Not advice. Do not copy trades.{R}"]
            msg = "```ansi\n" + "\n".join(lines) + "\n```"
            if len(msg) <= MAX_CHARS or top_n <= 2:
                return msg
            top_n -= 1
            continue
        lines += ["",
                  f"{GY}Above spot {fm(lv['above'])} / below {fm(lv['below'])}{R}",
                  f"{B}{YL}Net {fm(lv['total'])} · ex-nearest ({lv['nearest']:%m/%d}) {fm(lv['ex_nearest'])}{R}"
                  + (f"{GY} · flip {fk(lv['flip'], p)}{R}" if lv["flip"] else f"{GY} · no flip{R}"),
                  f"{GY}{lv['nearest']:%m/%d} expiry: net {fm(lv['near_total'])}"
                  + (f" · call {fk(lv['near_cw'], p)}" if lv["near_cw"] else "")
                  + (f" · put {fk(lv['near_pw'], p)}" if lv["near_pw"] else "") + f"{R}",
                  f"{GY}{lv['n_expiries']} expiries through {lv['horizon']:%m/%d} · {lv.get('source', 'Cboe delayed')} · prior-close OI, calls +/puts -, not live flow{R}",
                  f"{GY}Analysis only. Not advice. Do not copy trades.{R}"]
        msg = "```ansi\n" + "\n".join(lines) + "\n```"
        if len(msg) <= MAX_CHARS or top_n <= 2:
            return msg
        top_n -= 1


# ---------------------------------------------------------------------- main
def post(webhook, content):
    resp = requests.post(webhook, json={"content": content}, timeout=15)
    resp.raise_for_status()
    print(f"Sent ({resp.status_code}, {len(content)} chars)")


def pick_source(args):
    if args.fixture:
        return "cboe"
    if args.source != "auto":
        return args.source
    return "webull" if os.environ.get("WEBULL_APP_KEY") else "cboe"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--slot", choices=list(SLOTS))
    ap.add_argument("--dry-run", action="store_true", help="print instead of posting")
    ap.add_argument("--force", action="store_true", help="ignore trading-day / close checks")
    ap.add_argument("--source", choices=["auto", "webull", "cboe"], default="auto",
                    help="option-chain source (auto = Webull when WEBULL_APP_KEY is set, else Cboe)")
    ap.add_argument("--fixture", help="directory of {SYMBOL}.json Cboe-format files (offline test)")
    ap.add_argument("--now", help="override clock, e.g. 2026-12-03T13:30 (ET)")
    ap.add_argument("--init-token", action="store_true",
                    help="Webull only: create/verify the 2FA token (approve it in the Webull app), then exit")
    args = ap.parse_args()

    if args.init_token:
        import webull_source as wb
        try:
            wb.make_client(token_wait=int(os.environ.get("WEBULL_TOKEN_WAIT", "300")))
        except Exception as exc:  # noqa: BLE001
            print(f"Webull token init FAILED: {exc}", file=sys.stderr)
            sys.exit(1)
        print("Webull token is verified and saved.")
        return
    if not args.slot:
        ap.error("--slot is required")

    now_et = datetime.fromisoformat(args.now).replace(tzinfo=ET) if args.now else datetime.now(ET)
    today = now_et.date()
    if not args.force:
        if not is_trading_day(today):
            print(f"{today} is not a trading day — skipping.")
            return
        close_et = session_close_et(today)
        if args.slot != "close" and now_et >= close_et:
            print(f"Slot '{args.slot}' fires after today's close ({close_et:%H:%M} ET) — skipping.")
            return

    webhook = (os.environ.get("DISCORD_WEBHOOK_URL") or "").strip()
    if not args.dry_run and not webhook:
        print("ERROR: DISCORD_WEBHOOK_URL is not set.", file=sys.stderr)
        sys.exit(1)

    source = pick_source(args)
    print(f"Data source: {source}")
    exclude_today = args.slot == "close"
    zero_dte = args.slot in ZERO_DTE_SLOTS   # same-day expiry only; "close" = year-end map
    dc = None
    if source == "webull":
        import webull_source as wb
        try:
            dc = wb.make_client()
        except Exception as exc:  # noqa: BLE001
            print(f"ERROR: Webull client/token failed: {exc}\n"
                  "If the token expired, run the workflow with init_token=true and approve it in the Webull app.",
                  file=sys.stderr)
            sys.exit(1)

    messages, failures = [], []
    for sym in SLOT_SYMBOLS.get(args.slot, SYMBOLS):
        try:
            if source == "webull":
                spot, contracts = wb.get_chain(dc, sym, today, horizon_date(today), exclude_today, sessions_in_range,
                                               only_today=zero_dte)
            else:
                spot, contracts = fetch_cboe(sym, args.fixture)
            lv = compute(spot, contracts, today, exclude_today=exclude_today, only_expiry=today if zero_dte else None)
            lv["source"] = "Webull" if source == "webull" else "Cboe delayed"
            messages.append(render(sym, spot, lv, args.slot, now_et))
        except Exception as exc:  # noqa: BLE001 - one bad symbol must not block the others
            failures.append(f"{sym}: {exc}")
            print(f"ERROR {sym}: {exc}", file=sys.stderr)

    for i, msg in enumerate(messages):
        if args.dry_run:
            print(msg, f"\n[{len(msg)} chars]\n")
        else:
            post(webhook, msg)
            if i < len(messages) - 1:
                time.sleep(1.5)

    if failures:
        print("Failed symbols: " + "; ".join(failures), file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
