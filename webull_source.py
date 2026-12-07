"""
Webull OpenAPI option-chain source for gex_post.py (SPX, SPY, QQQ).

Auth: WEBULL_APP_KEY / WEBULL_APP_SECRET (+ optional WEBULL_REGION, default "us").
Webull also uses a 2FA-verified access token. The SDK stores it in WEBULL_TOKEN_DIR (default "conf");
the first run must be approved once in the Webull app (see GEX_POSTS.md), later runs reuse the token.

Returns the same structures as the Cboe path: (spot, [ {expiry, strike, type, gamma, oi, iv}, ... ]).
"""
import os
import re
import statistics
import time
from datetime import date, timedelta

CATEGORY_OPTION = "US_OPTION"
OCC = re.compile(r"^(?P<root>[A-Z]{1,6})(?P<ymd>\d{6})(?P<cp>[CP])(?P<k>\d{8})$")

# Per symbol: how contracts are queried, and how coarse far-dated strikes are kept (to limit API calls).
SOURCE_CFG = {
    "SPX": {"roots": ["SPX", "SPXW"], "underlying": "SPX", "category": None, "far_step": 25, "guess_from": "SPY", "guess_mult": 10},
    "SPY": {"roots": [None], "underlying": "SPY", "category": "US_ETF", "far_step": 5},
    "QQQ": {"roots": [None], "underlying": "QQQ", "category": "US_ETF", "far_step": 5},
}
NEAR_BAND = 0.035   # full strike resolution for the nearest expiry
FAR_BAND = 0.055    # coarse strikes for later expiries
ZDTE_BAND = 0.03    # same-day (0DTE) chain: every strike within +/-3% of spot
YE_BAND = 0.08      # the last (year-end) expiry: full strikes out to +/-8% (e.g. the 715 QQQ / 775 SPY call nodes)
PAUSE = 0.5        # seconds between API calls


class WebullError(RuntimeError):
    pass


class WebullPermissionError(WebullError):
    """Market-data subscription missing for this OpenAPI app (MARKET_DATA_NOT_SUBSCRIBED)."""


def make_client(token_wait=None):
    """Create a Webull DataClient. token_wait = seconds to wait for 2FA approval in the app."""
    from webull.core.client import ApiClient
    from webull.data.data_client import DataClient

    # Strip whitespace: secrets pasted into GitHub often carry a trailing newline, which breaks HTTP headers.
    key = (os.environ.get("WEBULL_APP_KEY") or "").strip()
    secret = (os.environ.get("WEBULL_APP_SECRET") or "").strip()
    if not key or not secret:
        raise WebullError("WEBULL_APP_KEY / WEBULL_APP_SECRET are not set")
    wait = int(token_wait if token_wait is not None else os.environ.get("WEBULL_TOKEN_WAIT", "20"))
    api = ApiClient(key, secret, os.environ.get("WEBULL_REGION", "us"),
                    token_check_duration_seconds=max(wait, 1), token_check_interval_seconds=5)
    api.set_token_dir(os.environ.get("WEBULL_TOKEN_DIR", "conf"))
    return DataClient(api)  # initialises / verifies the 2FA token


# --------------------------------------------------------------------- helpers
def _items(payload):
    """Pull the record list (and next-page key) out of a response body, whatever its wrapper."""
    if isinstance(payload, list):
        return payload, None
    if isinstance(payload, dict):
        for k in ("data", "items", "list", "contracts", "result", "options", "snapshots"):
            v = payload.get(k)
            if isinstance(v, list):
                return v, payload.get("pagination_key") or payload.get("next_pagination_key")
        if isinstance(payload.get("data"), dict):
            return _items(payload["data"])
    return [], None


def _call(fn, *args, **kwargs):
    last = None
    for attempt in range(4):
        try:
            res = fn(*args, **kwargs)
            if res.status_code == 200:
                time.sleep(PAUSE)
                return res.json()
            last = f"HTTP {res.status_code}: {str(getattr(res, 'text', ''))[:200]}"
        except Exception as exc:  # noqa: BLE001
            code = getattr(exc, "error_code", None)
            msg = getattr(exc, "error_msg", None) or str(exc)
            if code == "MARKET_DATA_NOT_SUBSCRIBED":   # retrying cannot help
                raise WebullPermissionError(f"{code}: {msg}") from exc
            last = f"{code}: {msg}" if code else repr(exc)
        time.sleep(1.5 * (attempt + 1) if '429' not in str(last) and 'TOO_MANY' not in str(last) else 6 * (attempt + 1))
    raise WebullError(f"Webull call failed: {last}")


def _f(x, default=0.0):
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


# --------------------------------------------------------------------- expiries
def candidate_expiries(today, horizon, exclude_today, sessions_fn):
    """Nearest 2 sessions + Fridays + each month's last session, through the horizon."""
    start = today + timedelta(days=1) if exclude_today else today
    sessions = [d for d in sessions_fn(start, horizon)]
    if not sessions:
        return []
    sset = set(sessions)
    out = set(sessions[:2])
    d = start
    while d <= horizon:
        if d.weekday() == 4:                       # Friday (or the session before a Friday holiday)
            if d in sset:
                out.add(d)
            else:
                prior = [s for s in sessions if s < d]
                if prior and (d - prior[-1]).days <= 2:
                    out.add(prior[-1])
        d += timedelta(days=1)
    by_month = {}
    for s in sessions:
        by_month[(s.year, s.month)] = s
    out.update(by_month.values())
    return sorted(out)


# ------------------------------------------------------------------ chain pulls
def _list_contracts(dc, cfg, exp, lo, hi):
    """All contracts for one exact expiry in [lo, hi] (handles both SPX roots and pagination)."""
    found = {}
    for root in cfg["roots"]:
        key = None
        for _ in range(30):
            for retry in range(3):   # an empty first page is often a throttled/blank reply, not a real empty chain
                kw = dict(category=CATEGORY_OPTION, underlying_symbols=cfg["underlying"], root_symbol=root,
                          start_date=exp.isoformat(), strike_price_gte=lo, strike_price_lte=hi, pagination_key=key)
                try:   # Webull ignores start_date alone for SPX (returns other expiries): pin end_date too
                    body = _call(dc.instrument.list_option_contracts, end_date=exp.isoformat(), **kw)
                except TypeError:
                    body = _call(dc.instrument.list_option_contracts, **kw)
                items, nkey = _items(body)
                if items or key or retry == 2:
                    break
                print(f"  {cfg['underlying']} {root} {exp}: empty listing, retrying")
                time.sleep(8)
            key = nkey
            for it in items:
                sym = it.get("symbol", "")
                m = OCC.match(sym)
                if not m:
                    continue
                if it.get("expiration_date") and it["expiration_date"][:10] != exp.isoformat():
                    continue
                found[sym] = (int(m.group("k")) / 1000.0, m.group("cp"))
            if not key:
                break
    return found  # symbol -> (strike, 'C'/'P')


def _snapshots(dc, symbols):
    out = {}
    syms = list(symbols)
    for i in range(0, len(syms), 20):
        body = _call(dc.option_market_data.get_option_snapshot, ",".join(syms[i:i + 20]), CATEGORY_OPTION)
        items, _ = _items(body)
        for it in items:
            if it.get("symbol"):
                out[it["symbol"]] = it
    return out


def _stock_price(dc, symbol, category):
    body = _call(dc.market_data.get_snapshot, symbol, category)
    items, _ = _items(body)
    if not items:
        raise WebullError(f"no snapshot for {symbol}")
    it = items[0]
    return _f(it.get("price")) or _f(it.get("close"))


def _mid(sn):
    """Mid of a snapshot's quote. A zero bid with a live ask (typical for far-OTM 0DTE options) still counts."""
    if not sn:
        return None
    bid, ask = _f(sn.get("bid")), _f(sn.get("ask"))
    if ask > 0 and bid >= 0 and ask >= bid:
        return (bid + ask) / 2
    return None


def _parity_spot(dc, cfg, near_exp, guess):
    """Index spot from put-call parity at the nearest expiry: S ~= K + C_mid - P_mid."""
    contracts = _list_contracts(dc, cfg, near_exp, guess * 0.97, guess * 1.03)
    strikes = sorted({k for k, _ in contracts.values()}, key=lambda k: abs(k - guess))[:6]
    wanted = {s for s, (k, _) in contracts.items() if k in strikes}
    snaps = _snapshots(dc, wanted)
    by = {}
    for s, (k, cp) in contracts.items():
        m = _mid(snaps.get(s))
        if m is not None:
            by.setdefault(k, {})[cp] = m
    est = [k + v["C"] - v["P"] for k, v in by.items() if "C" in v and "P" in v]
    if not est:
        raise WebullError("could not derive index spot from put-call parity")
    return statistics.median(est)


def _chain_spot(dc, cfg, exps):
    """Spot with no stock-quote subscription: put-call parity on a coarse strike sample, then refined."""
    last_err = None
    for e in exps[:4]:
        try:
            contracts = _list_contracts(dc, cfg, e, None, None)
            strikes = sorted({k for k, _ in contracts.values()})
            if len(strikes) < 6:
                last_err = WebullError(f"{e}: only {len(strikes)} strikes listed ({len(contracts)} contracts)")
                print(f"  spot probe {e}: {last_err}")
                continue
            pick = {strikes[int(i * (len(strikes) - 1) / 9)] for i in range(10)}
            snaps = _snapshots(dc, [s for s, (k, _) in contracts.items() if k in pick])
            mids = {}
            for sym, (k, cp) in contracts.items():
                m = _mid(snaps.get(sym))
                if m is not None:
                    mids.setdefault(k, {})[cp] = m
            pairs = [(abs(v["C"] - v["P"]), k + v["C"] - v["P"]) for k, v in mids.items() if "C" in v and "P" in v]
            print(f"  spot probe {e}: {len(strikes)} strikes ({strikes[0]:g}-{strikes[-1]:g}), "
                  f"{len(snaps)} snapshots, {len(pairs)} call/put pairs")
            if not pairs:
                last_err = WebullError(f"{e}: no strike with two-sided quotes in the sample")
                continue
            rough = statistics.median(est for _, est in sorted(pairs)[:3])
            return _parity_spot(dc, cfg, e, rough)
        except WebullPermissionError:
            raise
        except WebullError as exc:
            last_err = exc
            print(f"  spot probe {e}: {exc}")
    raise last_err or WebullError("could not derive spot from the option chain")


def get_chain(dc, symbol, today, horizon, exclude_today, sessions_fn, only_today=False):
    cfg = SOURCE_CFG[symbol]
    exps = [today] if only_today else candidate_expiries(today, horizon, exclude_today, sessions_fn)
    if not exps:
        raise WebullError("no expiries in range")
    # spot: stock quote when the app is subscribed to it, otherwise derived from the option chain
    spot = None
    try:
        if cfg["category"]:
            spot = _stock_price(dc, symbol, cfg["category"])
        else:
            guess = _stock_price(dc, cfg["guess_from"], "US_ETF") * cfg["guess_mult"]
    except WebullPermissionError as exc:
        print(f"{symbol}: no stock-quote permission ({exc}); deriving spot from the option chain")
        # a 0DTE chain has few two-sided quotes late in the day: also probe the next expiries
        probe = list(exps) if not only_today else list(exps) + candidate_expiries(today, horizon, True, sessions_fn)[:3]
        spot = _chain_spot(dc, cfg, probe)
    if spot is None:
        spot, last_err = None, None
        for e in exps[:4]:                       # first expiry with usable two-sided quotes
            try:
                spot = _parity_spot(dc, cfg, e, guess)
                break
            except WebullError as exc:
                last_err = exc
        if spot is None:
            raise last_err
    out = []
    near_done = False   # the first expiry with contracts, and the last (year-end) one, get full strikes
    for exp in exps:
        is_last = exp == exps[-1]
        coarse = near_done and not is_last
        band = ZDTE_BAND if only_today else (YE_BAND if is_last else (FAR_BAND if near_done else NEAR_BAND))
        found = _list_contracts(dc, cfg, exp, spot * (1 - band), spot * (1 + band))
        if coarse:
            step = cfg["far_step"]
            found = {s: v for s, v in found.items() if abs(v[0] / step - round(v[0] / step)) < 1e-9}
        if not found:
            continue
        near_done = True
        snaps = _snapshots(dc, found)
        for sym, (k, cp) in found.items():
            sn = snaps.get(sym)
            if not sn:
                continue
            out.append({"expiry": exp, "strike": k, "type": cp, "gamma": _f(sn.get("gamma")),
                        "oi": _f(sn.get("open_interest")), "iv": _f(sn.get("imp_vol"))})
    if not out:
        raise WebullError(f"no {'0DTE ' if only_today else ''}option data returned for {symbol} (expiry {exps[0]})")
    return spot, out
