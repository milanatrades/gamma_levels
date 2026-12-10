"""Gamma levels robot.

Downloads the delayed option chains of NDX and SPX from CBOE, computes
Call wall, Gamma 0 and Put wall, and writes them to levels.json.
Runs in GitHub Actions on a schedule (see .github/workflows/levels.yml).

Same formulas as the "Гамма-уровни NDX" calculator:
  GEX of a strike = gamma x open interest x 100 x spot^2 x 0.01, calls +, puts -
  Call wall = strike above spot (within 10%) with the largest call open interest
              (cw_g: the largest call GEX instead)
  Put wall  = strike below spot (within 10%) with the largest put open interest
              (pw_g: the largest put GEX instead)
  Gamma 0   = price where the total gamma of all options changes sign,
              gamma recomputed with Black-Scholes and each option's IV
Intraday sets (key "sets" of each index), expirations picked automatically:
  0dte = the nearest expiration that has not expired yet (today until 16:00 NY,
         then the next one)
  week = every expiration up to the Friday of that week
  For these sets the walls are the largest call / put GEX within +-5% of spot,
  Gamma 0 is computed from these options only, and "ladder" lists the strikes
  with the largest net GEX within +-3% of spot (strike, net GEX in $bn).
  The top-level cw / g0 / pw stay as before (all expirations).
Expected move (keys "em" and "em_iv" of each index), in index points:
  em    = price of the at-the-money straddle of the nearest expiration
          (call + put at the strike closest to spot, mid of bid/ask): the move
          the market pays for until that expiration
  em_iv = spot x IV of those two options / sqrt(252): the same for one full day
History (key "history" -> index -> New York date): snapshots of that day that
are never rewritten, so a chart can show each past day with its own levels:
  am   = the first run of the day (before London)
  pm   = the first run after the index traded past 09:30 New York
  last = the latest run of the day (updated until the day ends)
Version 2 (block "v2" of each index, the old keys stay as they were):
  For intraday trading, built on the nearest expiration (0DTE):
  prof   = strikes within +-2% of spot, grouped by the strike step (NDX 25, SPX 5):
           [strike, net GEX by open interest $bn, net GEX by today's volume $bn,
            call OI, put OI, call volume, put volume, net charm $mn of delta per day]
  cw / pw       = the strongest call / put GEX within +-2% (by open interest)
  cw_v / pw_v   = the same by today's volume (where today's new positions are)
  g0            = Gamma 0 of 0DTE options only
  mp            = max pain of the 0DTE expiration
  opex          = "quarterly" / "monthly" / null for the 0DTE expiration day
  warn          = list of reasons when a value looks wrong (the app then marks it)
Version 3 (added to "v2", nothing removed):
  prof rows get two more numbers at the end: call GEX and put GEX by open interest ($bn, both positive)
  prof_all = the same profile over all expirations (+-2%)
  mag      = the expiration magnet: the strike with the largest positive net GEX (open interest)
             within +-1% of spot
  hi / lo / pc = the index high, low and previous close of the day (for the history checks)
  age      = how many minutes old the Cboe file was when fetched (their CDN can lag for hours)
  history snapshots "m14" (first run 14:00-14:30 New York: the magnet to check at the close)
  and "c1530" (first run 15:25-15:45: the price before the last 30 minutes)
History: "open" = the first run between 09:35 and 10:30 New York (expected move and
levels at the open); the 0DTE profiles of the open and of the last run are kept in
profiles.json for 60 days.
Only the Python standard library is used.
"""
import json
import math
import re
import sys
import time
import urllib.request
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

URL = "https://cdn.cboe.com/api/global/delayed_quotes/options/_{}.json"
INDEXES = ["NDX", "SPX"]
OUT = "levels.json"
PROF_OUT = "profiles.json"
PROF_DAYS = 60
NEAR_BAND = 0.02                   # v2: intraday profile and walls within +-2% of spot
STEP = {"NDX": 25, "SPX": 5}       # v2: profile grouped by this strike step
NY = ZoneInfo("America/New_York")
R, Q = 0.04, 0.008                 # rate and dividend yield for Black-Scholes
YEAR_MS = 365 * 24 * 3600 * 1000
SQ2PI = math.sqrt(2 * math.pi)
SYM = re.compile(r"(\d{6})([CP])(\d{8})$")
WALL_BAND = 0.10                   # walls are searched within +-10% of spot
GRID_LO, GRID_HI, GRID_N = 0.85, 1.15, 150
HISTORY_DAYS = 400                 # how many days of snapshots to keep
INTRA_BAND = 0.05                  # intraday walls: within +-5% of spot
LADDER_BAND, LADDER_N = 0.03, 6    # intraday ladder: top strikes within +-3%


def cboe_age_min(raw):
    """Minutes since the timestamp Cboe put in the file (None when unreadable)."""
    try:
        ts = datetime.strptime(raw["timestamp"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - ts).total_seconds() / 60
    except Exception:
        return None


def fetch(index):
    """The Cboe file of an index. Their CDN sometimes keeps serving one old copy for hours,
    so the plain address and a cache-busting one are both asked, and the fresher answer wins."""
    headers = {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
        "Accept": "application/json,text/plain,*/*",
        "Referer": "https://www.cboe.com/",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
    }
    base = URL.format(index)
    got, last = [], None
    for url in (base, base + "?_=" + str(int(time.time()))):
        for attempt in range(3):
            try:
                with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60) as r:
                    got.append(json.loads(r.read().decode("utf-8")))
                break
            except Exception as e:  # network hiccup: wait and retry
                last = e
                time.sleep(5 * (attempt + 1))
    if not got:
        raise RuntimeError(f"CBOE {index}: {last}")
    got.sort(key=lambda raw: cboe_age_min(raw) if cboe_age_min(raw) is not None else 1e9)
    return got[0]


def expiry_ms(yymmdd):
    y, m, d = 2000 + int(yymmdd[:2]), int(yymmdd[2:4]), int(yymmdd[4:6])
    return datetime(y, m, d, 21, 0, tzinfo=timezone.utc).timestamp() * 1000   # 16:00 New York


def bs_gamma(s, k, t, iv):
    if not (iv > 0 and t > 0 and s > 0 and k > 0):
        return 0.0
    st = iv * math.sqrt(t)
    d1 = (math.log(s / k) + (R - Q + iv * iv / 2) * t) / st
    return math.exp(-Q * t) * math.exp(-d1 * d1 / 2) / SQ2PI / (s * st)


def bs_parts(s, k, t, iv):
    st = iv * math.sqrt(t)
    d1 = (math.log(s / k) + (R - Q + iv * iv / 2) * t) / st
    return d1, d1 - st, st


def norm_cdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def bs_charm(s, k, t, iv, call):
    """Change of delta per day (Black-Scholes with dividend yield)."""
    if not (iv > 0 and t > 0 and s > 0 and k > 0):
        return 0.0
    d1, d2, st = bs_parts(s, k, t, iv)
    pdf = math.exp(-d1 * d1 / 2) / SQ2PI
    eq = math.exp(-Q * t)
    common = eq * pdf * (2 * (R - Q) * t - d2 * st) / (2 * t * st)
    c = Q * eq * norm_cdf(d1) - common
    if not call:
        c -= Q * eq
    return c / 365.0


def parse_ts(ts):
    s = str(ts).strip().replace(" ", "T")
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)          # CBOE timestamps are UTC
    return dt.timestamp() * 1000


def parse_ny(ts):
    """last_trade_time of the index: New York time when it carries no zone."""
    s = str(ts).strip().replace(" ", "T")
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=NY)
    return dt.timestamp() * 1000


def fnum(v):
    try:
        x = float(v)
        return round(x, 2) if x > 0 else None
    except (TypeError, ValueError):
        return None


def compute(raw, index="NDX"):
    d = raw.get("data", raw)
    spot = float(d.get("current_price") or d.get("close") or 0)
    if spot <= 0:
        raise RuntimeError("no index price in the file")
    now = parse_ts(raw.get("timestamp")) if raw.get("timestamp") else time.time() * 1000
    # when the index price was set: outside the session it is the last close, not the time of the download
    spot_ts = None
    try:
        if d.get("last_trade_time"):
            spot_ts = int(parse_ny(d["last_trade_time"]))
            if spot_ts > now + 3600e3:      # a bad zone guess would put it in the future
                spot_ts = None
    except Exception:
        spot_ts = None
    opts = []
    for x in d.get("options", []):
        m = SYM.search(str(x.get("option", "")))
        if not m:
            continue
        ex = expiry_ms(m.group(1))
        oi = float(x.get("open_interest") or 0)
        if ex < now - 3600e3 or (oi <= 0 and not float(x.get("volume") or 0)):
            continue
        opts.append({
            "ex": ex,
            "k": int(m.group(3)) / 1000, "c": m.group(2) == "C", "oi": oi,
            "g": float(x.get("gamma") or 0), "iv": max(float(x.get("iv") or 0), 0.0),
            "t": max((ex - now) / YEAR_MS, 1 / 8760),
            "bid": float(x.get("bid") or 0), "ask": float(x.get("ask") or 0),
            "theo": float(x.get("theo") or 0),
            "vol": float(x.get("volume") or 0),
        })
    if not opts:
        raise RuntimeError("no options with open interest")

    mult = 100 * spot * spot * 0.01
    by_k = {}
    for o in opts:
        g = o["g"] if o["g"] > 0 else bs_gamma(spot, o["k"], o["t"], o["iv"])
        v = g * o["oi"] * mult
        e = by_k.setdefault(o["k"], {"c": 0.0, "p": 0.0, "co": 0.0, "po": 0.0})
        if o["c"]:
            e["c"] += v; e["co"] += o["oi"]
        else:
            e["p"] -= v; e["po"] += o["oi"]

    def walls(use_oi):
        cw = pw = None; cmax = pmax = 0.0
        for k in sorted(by_k):
            if abs(k - spot) / spot > WALL_BAND:
                continue
            e = by_k[k]
            cv = e["co"] if use_oi else e["c"]
            pv = e["po"] if use_oi else -e["p"]
            if k >= spot and cv > cmax:
                cmax, cw = cv, k
            if k <= spot and pv > pmax:
                pmax, pw = pv, k
        return cw, pw

    cw, pw = walls(True)
    cw_g, pw_g = walls(False)

    with_iv = [o for o in opts if o["iv"] > 0]
    prof = []
    for i in range(GRID_N + 1):
        x = spot * (GRID_LO + (GRID_HI - GRID_LO) * i / GRID_N)
        tot = 0.0
        for o in with_iv:
            g = bs_gamma(x, o["k"], o["t"], o["iv"]) * o["oi"] * 100 * x * x * 0.01
            tot += g if o["c"] else -g
        prof.append((x, tot))
    g0, best = None, float("inf")
    for (a, ya), (b, yb) in zip(prof, prof[1:]):
        if (ya <= 0 < yb) or (ya >= 0 > yb):
            x = a + (b - a) * (0 - ya) / (yb - ya)
            if abs(x - spot) < best:
                best, g0 = abs(x - spot), x

    asof_ny = datetime.fromtimestamp(now / 1000, NY)
    num = lambda v: None if v is None else (int(v) if float(v).is_integer() else round(v, 2))
    res = {
        "spot": round(spot, 2), "spot_ts": spot_ts, "asof": int(now), "date": asof_ny.strftime("%Y-%m-%d"),
        "cw": num(cw), "g0": None if g0 is None else round(g0), "pw": num(pw),
        "cw_g": num(cw_g), "pw_g": num(pw_g), "n": len(opts),
        "hi": fnum(d.get("high")), "lo": fnum(d.get("low")), "pc": fnum(d.get("prev_day_close")),
        "age": None if cboe_age_min(raw) is None else round(cboe_age_min(raw)),   # minutes the Cboe file was old when fetched
        "sets": intraday_sets(opts, spot, now),
        **expected_move(opts, spot, now),
    }
    try:
        res["v2"] = v2_block(opts, spot, now, index, res)
    except Exception as e:  # the old keys must survive whatever happens here
        res["v2"] = {"warn": ["v2 failed: " + str(e)[:120]]}
    return res


def third_friday(y, m):
    d = datetime(y, m, 15, tzinfo=NY).date()
    return d.fromordinal(d.toordinal() + (4 - d.weekday()) % 7)


def v2_block(opts, spot, now, index, res):
    """Intraday 0DTE profile, near walls (by OI and by volume), 0DTE Gamma 0, max pain, OPEX, checks."""
    alive = sorted({o["ex"] for o in opts if o["ex"] > now})
    if not alive:
        return {"warn": ["no live expiration"]}
    ex = alive[0]
    sub = [o for o in opts if o["ex"] == ex]
    step = STEP.get(index, 5)
    mult = 100 * spot * spot * 0.01

    def build(options):
        rows = {}
        for o in options:
            if abs(o["k"] - spot) / spot > NEAR_BAND:
                continue
            g = o["g"] if o["g"] > 0 else bs_gamma(spot, o["k"], o["t"], o["iv"])
            ch = bs_charm(spot, o["k"], o["t"], o["iv"], o["c"]) if o["iv"] > 0 else 0.0
            sg = 1 if o["c"] else -1
            b = round(o["k"] / step) * step
            r = rows.setdefault(b, [b, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0])   # last two: call / put GEX (OI)
            r[1] += sg * g * o["oi"] * mult
            r[2] += sg * g * o["vol"] * mult
            if o["c"]:
                r[3] += o["oi"]; r[5] += o["vol"]; r[8] += g * o["oi"] * mult
            else:
                r[4] += o["oi"]; r[6] += o["vol"]; r[9] += g * o["oi"] * mult
            r[7] += sg * ch * o["oi"] * 100 * spot
        return [rows[k] for k in sorted(rows)]
    prof = build(sub)
    prof_all = build(opts)

    def wall(idx, above):
        cand = [(r[idx], r[0]) for r in prof if (r[0] >= spot if above else r[0] <= spot) and r[idx] > 0]
        return max(cand)[1] if cand else None
    # walls: by OI the call / put GEX of each strike; by volume the net GEX by volume (calls +, puts -)
    cw, pw = wall(8, True), wall(9, False)
    vol_c = [(r[2], r[0]) for r in prof if r[0] >= spot and r[2] > 0]
    vol_p = [(-r[2], r[0]) for r in prof if r[0] <= spot and r[2] < 0]
    cw_v = max(vol_c)[1] if vol_c else None
    pw_v = max(vol_p)[1] if vol_p else None

    # the magnet: the strongest positive net GEX within +-1% of spot
    mg = [(r[1], r[0]) for r in prof if abs(r[0] - spot) / spot <= 0.01 and r[1] > 0]
    mag = max(mg)[1] if mg else None

    # max pain of this expiration: the price where the options' total payout is the smallest
    ks = sorted({o["k"] for o in sub if o["oi"] > 0})
    mp, best = None, float("inf")
    for K in ks:
        if abs(K - spot) / spot > 0.05:
            continue
        pay = sum(o["oi"] * (max(0.0, K - o["k"]) if o["c"] else max(0.0, o["k"] - K)) for o in sub)
        if pay < best:
            best, mp = pay, K

    d = ny_date(ex)
    tf = third_friday(d.year, d.month)
    opex = ("quarterly" if d.month in (3, 6, 9, 12) else "monthly") if d == tf else None

    warn = []
    g0 = (res.get("sets") or {}).get("0dte", {}).get("g0")
    if g0 and abs(g0 - spot) / spot > 0.08:
        warn.append("gamma 0 far from price")
    em = res.get("em")
    hrs = (ex - now) / 3600e3
    if em and hrs > 5 and not (0.001 * spot <= em <= 0.05 * spot):
        warn.append("expected move out of range")
    if len(sub) < 100:
        warn.append("few options in the 0DTE expiration")
    if hrs < 6.5 and not any(o["vol"] for o in sub):
        warn.append("no volume in the data")
    num = lambda v: None if v is None else (int(v) if float(v).is_integer() else round(v, 2))

    # v3.2: the same picture for longer horizons — this week, this month (to the monthly OPEX), all expirations
    def group(options, last):
        gp = build(options)
        def gwall(idx, above):
            cand = [(r[idx], r[0]) for r in gp if (r[0] >= spot if above else r[0] <= spot) and r[idx] > 0]
            return max(cand)[1] if cand else None
        vc = [(r[2], r[0]) for r in gp if r[0] >= spot and r[2] > 0]
        vp = [(-r[2], r[0]) for r in gp if r[0] <= spot and r[2] < 0]
        gks = sorted({o["k"] for o in options if o["oi"] > 0})
        gmp, gb = None, float("inf")
        for K in gks:
            if abs(K - spot) / spot > 0.05:
                continue
            pay = sum(o["oi"] * (max(0.0, K - o["k"]) if o["c"] else max(0.0, o["k"] - K)) for o in options)
            if pay < gb:
                gb, gmp = pay, K
        return {"exp_last": ny_date(last).isoformat() if last else None, "n": len(options),
                "cw": num(gwall(8, True)), "pw": num(gwall(9, False)),
                "cw_v": num(max(vc)[1] if vc else None), "pw_v": num(max(vp)[1] if vp else None),
                "mp": num(gmp), "prof": rows_out(gp, num)}
    grp = {}
    try:
        d0 = ny_date(ex)
        fri = d0.fromordinal(d0.toordinal() + (4 - d0.weekday()) % 7)             # this week's Friday
        mo = third_friday(d0.year, d0.month)
        if mo < d0:                                                                # the monthly OPEX has passed: the next one
            y, m = (d0.year + 1, 1) if d0.month == 12 else (d0.year, d0.month + 1)
            mo = third_friday(y, m)
        for key, lim in (("week", fri), ("month", mo)):
            ex_in = [e for e in alive if ny_date(e) <= lim]
            if ex_in:
                keep = set(ex_in)
                grp[key] = group([o for o in opts if o["ex"] in keep], ex_in[-1])
        grp["all"] = group([o for o in opts if o["ex"] > now], alive[-1])
    except Exception as e:                                                         # the 0DTE block must never fail because of these
        warn.append("groups: " + str(e)[:60])
    return {
        "exp": d.isoformat(), "hrs": round(hrs, 2), "step": step,
        "cw": num(cw), "pw": num(pw), "cw_v": num(cw_v), "pw_v": num(pw_v),
        "g0": g0, "mp": num(mp), "opex": opex,
        "mag": num(mag),
        "prof": rows_out(prof, num), "prof_all": rows_out(prof_all, num),
        "grp": grp,
        "warn": warn,
    }


def rows_out(prof, num):
    return [[num(r[0]), round(r[1] / 1e9, 3), round(r[2] / 1e9, 3), int(r[3]), int(r[4]),
             int(r[5]), int(r[6]), round(r[7] / 1e6, 2), round(r[8] / 1e9, 3), round(r[9] / 1e9, 3)] for r in prof]


def expected_move(opts, spot, now):
    """At-the-money straddle of the nearest expiration: {"em", "em_iv", "em_k"} or {}."""
    alive = sorted({o["ex"] for o in opts if o["ex"] > now})
    if not alive:
        return {}
    sub = [o for o in opts if o["ex"] == alive[0]]
    calls = {o["k"]: o for o in sub if o["c"]}
    puts = {o["k"]: o for o in sub if not o["c"]}
    ks = sorted((k for k in calls if k in puts), key=lambda k: abs(k - spot))
    if not ks:
        return {}

    def mid(o):
        if o["bid"] > 0 and o["ask"] >= o["bid"]:
            return (o["bid"] + o["ask"]) / 2
        return o["theo"] if o["theo"] > 0 else None

    k = ks[0]
    c, p = mid(calls[k]), mid(puts[k])
    ivs = [o["iv"] for o in (calls[k], puts[k]) if o["iv"] > 0]
    out = {"em_k": int(k) if float(k).is_integer() else round(k, 2)}
    out["em"] = round(c + p, 1) if c is not None and p is not None else None
    out["em_iv"] = round(spot * (sum(ivs) / len(ivs)) / math.sqrt(252), 1) if ivs else None
    return out


def ny_date(ms):
    return datetime.fromtimestamp(ms / 1000, NY).date()


def level_set(opts, spot):
    """Walls by GEX within INTRA_BAND, walls by OI, Gamma 0 and the ladder for a subset of options."""
    mult = 100 * spot * spot * 0.01
    by_k = {}
    for o in opts:
        g = o["g"] if o["g"] > 0 else bs_gamma(spot, o["k"], o["t"], o["iv"])
        v = g * o["oi"] * mult
        e = by_k.setdefault(o["k"], {"c": 0.0, "p": 0.0, "co": 0.0, "po": 0.0})
        if o["c"]:
            e["c"] += v; e["co"] += o["oi"]
        else:
            e["p"] -= v; e["po"] += o["oi"]

    def best(key, above, sign=1):
        cand = [(sign * by_k[k][key], k) for k in by_k
                if abs(k - spot) / spot <= INTRA_BAND and ((k >= spot) if above else (k <= spot))]
        cand = [c for c in cand if c[0] > 0]
        return max(cand)[1] if cand else None

    with_iv = [o for o in opts if o["iv"] > 0]
    g0, bestd, prev = None, float("inf"), None
    for i in range(GRID_N + 1):
        x = spot * (0.95 + 0.10 * i / GRID_N)
        tot = 0.0
        for o in with_iv:
            g = bs_gamma(x, o["k"], o["t"], o["iv"]) * o["oi"]
            tot += g if o["c"] else -g
        if prev and ((prev[1] <= 0 < tot) or (prev[1] >= 0 > tot)):
            z = prev[0] + (x - prev[0]) * (0 - prev[1]) / (tot - prev[1])
            if abs(z - spot) < bestd:
                bestd, g0 = abs(z - spot), z
        prev = (x, tot)

    ladder = sorted(((k, e["c"] + e["p"]) for k, e in by_k.items() if abs(k - spot) / spot <= LADDER_BAND),
                    key=lambda kv: -abs(kv[1]))[:LADDER_N]
    num = lambda v: None if v is None else (int(v) if float(v).is_integer() else round(v, 2))
    return {
        "cw": num(best("c", True)), "pw": num(best("p", False, -1)),
        "g0": None if g0 is None else round(g0),
        "cw_oi": num(best("co", True)), "pw_oi": num(best("po", False)),
        "ladder": [[num(k), round(v / 1e9, 3)] for k, v in sorted(ladder)],
        "n": len(opts),
    }


def intraday_sets(opts, spot, now):
    alive = sorted({o["ex"] for o in opts if o["ex"] > now})
    if not alive:
        return {}
    first = alive[0]
    d = ny_date(first)
    fri = d.toordinal() + (4 - d.weekday()) % 7          # Friday of that week
    week_exp = [e for e in alive if ny_date(e).toordinal() <= fri]
    out = {}
    for name, exps in (("0dte", [first]), ("week", week_exp)):
        sub = [o for o in opts if o["ex"] in exps]
        if sub:
            r = level_set(sub, spot)
            r["exp"] = ny_date(exps[0]).isoformat()
            r["exp_last"] = ny_date(exps[-1]).isoformat()
            out[name] = r
    return out


def snapshot(r):
    """The part of an index result worth keeping for a past day."""
    keep = ("asof", "spot", "spot_ts", "cw", "g0", "pw", "cw_g", "pw_g", "em", "em_iv", "em_k", "hi", "lo", "pc")
    snap = {k: r.get(k) for k in keep}
    snap["sets"] = {name: {k: v.get(k) for k in ("cw", "g0", "pw", "exp", "exp_last")}
                    for name, v in (r.get("sets") or {}).items()}
    v2 = r.get("v2") or {}
    snap["v2"] = {k: v2.get(k) for k in ("exp", "cw", "pw", "cw_v", "pw_v", "g0", "mp", "opex", "mag") if k in v2}
    return snap


def add_history(out, index, r):
    hist = out.setdefault("history", {}).setdefault(index, {})
    day = r["date"]
    h = hist.setdefault(day, {})
    snap = snapshot(r)
    if "am" not in h:
        h["am"] = snap
    ts = r.get("spot_ts")
    if "pm" not in h and ts:
        t = datetime.fromtimestamp(ts / 1000, NY)
        if t.strftime("%Y-%m-%d") == day and (t.hour, t.minute) >= (9, 30):
            h["pm"] = snap
    # the open: the first run whose data time is 09:35-10:30 New York on that day (never a late wake-up)
    if "open" not in h:
        t = datetime.fromtimestamp(r["asof"] / 1000, NY)
        if t.strftime("%Y-%m-%d") == day and (9, 35) <= (t.hour, t.minute) <= (10, 30):
            h["open"] = snap
    t = datetime.fromtimestamp(r["asof"] / 1000, NY)
    if t.strftime("%Y-%m-%d") == day:
        if "m14" not in h and (14, 0) <= (t.hour, t.minute) <= (14, 30):
            h["m14"] = snap
        if "c1530" not in h and (15, 25) <= (t.hour, t.minute) <= (15, 45):
            h["c1530"] = snap
    h["last"] = snap
    for old in sorted(hist)[:-HISTORY_DAYS]:
        del hist[old]


def add_profiles(prof, index, r):
    """0DTE profile of the open and of the latest run of each day, for 60 days (profiles.json)."""
    v2 = r.get("v2") or {}
    if not v2.get("prof"):
        return
    keep = {k: v2.get(k) for k in ("exp", "cw", "pw", "cw_v", "pw_v", "g0", "mp", "opex", "mag", "prof")}
    keep["asof"] = r["asof"]; keep["spot"] = r["spot"]
    hist = prof.setdefault(index, {})
    h = hist.setdefault(r["date"], {})
    t = datetime.fromtimestamp(r["asof"] / 1000, NY)
    if "open" not in h and t.strftime("%Y-%m-%d") == r["date"] and (9, 35) <= (t.hour, t.minute) <= (10, 30):
        h["open"] = keep
    h["last"] = keep
    for old in sorted(hist)[:-PROF_DAYS]:
        del hist[old]


def main():
    try:
        with open(OUT, encoding="utf-8") as f:
            out = json.load(f)
    except Exception:
        out = {}
    try:
        with open(PROF_OUT, encoding="utf-8") as f:
            prof = json.load(f)
    except Exception:
        prof = {}
    ok = 0
    for index in INDEXES:
        try:
            out[index] = compute(fetch(index), index)
            add_history(out, index, out[index])
            add_profiles(prof, index, out[index])
            ok += 1
            print(index, out[index])
        except Exception as e:  # keep the previous levels of this index
            print(f"{index}: {e}", file=sys.stderr)
    if not ok:
        sys.exit("no index could be updated")
    out["updated"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
        f.write("\n")
    with open(PROF_OUT, "w", encoding="utf-8") as f:
        json.dump(prof, f, ensure_ascii=False, separators=(",", ":"))
        f.write("\n")


if __name__ == "__main__":
    main()            call OI, put OI, call volume, put volume, net charm $mn of delta per day]
  cw / pw       = the strongest call / put GEX within +-2% (by open interest)
  cw_v / pw_v   = the same by today's volume (where today's new positions are)
  g0            = Gamma 0 of 0DTE options only
  mp            = max pain of the 0DTE expiration
  opex          = "quarterly" / "monthly" / null for the 0DTE expiration day
  warn          = list of reasons when a value looks wrong (the app then marks it)
Version 3 (added to "v2", nothing removed):
  prof rows get two more numbers at the end: call GEX and put GEX by open interest ($bn, both positive)
  prof_all = the same profile over all expirations (+-2%)
  mag      = the expiration magnet: the strike with the largest positive net GEX (open interest)
             within +-1% of spot
  hi / lo / pc = the index high, low and previous close of the day (for the history checks)
  age      = how many minutes old the Cboe file was when fetched (their CDN can lag for hours)
  history snapshots "m14" (first run 14:00-14:30 New York: the magnet to check at the close)
  and "c1530" (first run 15:25-15:45: the price before the last 30 minutes)
History: "open" = the first run between 09:35 and 10:30 New York (expected move and
levels at the open); the 0DTE profiles of the open and of the last run are kept in
profiles.json for 60 days.
Only the Python standard library is used.
"""
import json
import math
import re
import sys
import time
import urllib.request
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

URL = "https://cdn.cboe.com/api/global/delayed_quotes/options/_{}.json"
INDEXES = ["NDX", "SPX"]
OUT = "levels.json"
PROF_OUT = "profiles.json"
PROF_DAYS = 60
NEAR_BAND = 0.02                   # v2: intraday profile and walls within +-2% of spot
STEP = {"NDX": 25, "SPX": 5}       # v2: profile grouped by this strike step
NY = ZoneInfo("America/New_York")
R, Q = 0.04, 0.008                 # rate and dividend yield for Black-Scholes
YEAR_MS = 365 * 24 * 3600 * 1000
SQ2PI = math.sqrt(2 * math.pi)
SYM = re.compile(r"(\d{6})([CP])(\d{8})$")
WALL_BAND = 0.10                   # walls are searched within +-10% of spot
GRID_LO, GRID_HI, GRID_N = 0.85, 1.15, 150
HISTORY_DAYS = 400                 # how many days of snapshots to keep
INTRA_BAND = 0.05                  # intraday walls: within +-5% of spot
LADDER_BAND, LADDER_N = 0.03, 6    # intraday ladder: top strikes within +-3%


def cboe_age_min(raw):
    """Minutes since the timestamp Cboe put in the file (None when unreadable)."""
    try:
        ts = datetime.strptime(raw["timestamp"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - ts).total_seconds() / 60
    except Exception:
        return None


def fetch(index):
    """The Cboe file of an index. Their CDN sometimes keeps serving one old copy for hours,
    so the plain address and a cache-busting one are both asked, and the fresher answer wins."""
    headers = {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
        "Accept": "application/json,text/plain,*/*",
        "Referer": "https://www.cboe.com/",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
    }
    base = URL.format(index)
    got, last = [], None
    for url in (base, base + "?_=" + str(int(time.time()))):
        for attempt in range(3):
            try:
                with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60) as r:
                    got.append(json.loads(r.read().decode("utf-8")))
                break
            except Exception as e:  # network hiccup: wait and retry
                last = e
                time.sleep(5 * (attempt + 1))
    if not got:
        raise RuntimeError(f"CBOE {index}: {last}")
    got.sort(key=lambda raw: cboe_age_min(raw) if cboe_age_min(raw) is not None else 1e9)
    return got[0]


def expiry_ms(yymmdd):
    y, m, d = 2000 + int(yymmdd[:2]), int(yymmdd[2:4]), int(yymmdd[4:6])
    return datetime(y, m, d, 21, 0, tzinfo=timezone.utc).timestamp() * 1000   # 16:00 New York


def bs_gamma(s, k, t, iv):
    if not (iv > 0 and t > 0 and s > 0 and k > 0):
        return 0.0
    st = iv * math.sqrt(t)
    d1 = (math.log(s / k) + (R - Q + iv * iv / 2) * t) / st
    return math.exp(-Q * t) * math.exp(-d1 * d1 / 2) / SQ2PI / (s * st)


def bs_parts(s, k, t, iv):
    st = iv * math.sqrt(t)
    d1 = (math.log(s / k) + (R - Q + iv * iv / 2) * t) / st
    return d1, d1 - st, st


def norm_cdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def bs_charm(s, k, t, iv, call):
    """Change of delta per day (Black-Scholes with dividend yield)."""
    if not (iv > 0 and t > 0 and s > 0 and k > 0):
        return 0.0
    d1, d2, st = bs_parts(s, k, t, iv)
    pdf = math.exp(-d1 * d1 / 2) / SQ2PI
    eq = math.exp(-Q * t)
    common = eq * pdf * (2 * (R - Q) * t - d2 * st) / (2 * t * st)
    c = Q * eq * norm_cdf(d1) - common
    if not call:
        c -= Q * eq
    return c / 365.0


def parse_ts(ts):
    s = str(ts).strip().replace(" ", "T")
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)          # CBOE timestamps are UTC
    return dt.timestamp() * 1000


def parse_ny(ts):
    """last_trade_time of the index: New York time when it carries no zone."""
    s = str(ts).strip().replace(" ", "T")
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=NY)
    return dt.timestamp() * 1000


def fnum(v):
    try:
        x = float(v)
        return round(x, 2) if x > 0 else None
    except (TypeError, ValueError):
        return None


def compute(raw, index="NDX"):
    d = raw.get("data", raw)
    spot = float(d.get("current_price") or d.get("close") or 0)
    if spot <= 0:
        raise RuntimeError("no index price in the file")
    now = parse_ts(raw.get("timestamp")) if raw.get("timestamp") else time.time() * 1000
    # when the index price was set: outside the session it is the last close, not the time of the download
    spot_ts = None
    try:
        if d.get("last_trade_time"):
            spot_ts = int(parse_ny(d["last_trade_time"]))
            if spot_ts > now + 3600e3:      # a bad zone guess would put it in the future
                spot_ts = None
    except Exception:
        spot_ts = None
    opts = []
    for x in d.get("options", []):
        m = SYM.search(str(x.get("option", "")))
        if not m:
            continue
        ex = expiry_ms(m.group(1))
        oi = float(x.get("open_interest") or 0)
        if ex < now - 3600e3 or (oi <= 0 and not float(x.get("volume") or 0)):
            continue
        opts.append({
            "ex": ex,
            "k": int(m.group(3)) / 1000, "c": m.group(2) == "C", "oi": oi,
            "g": float(x.get("gamma") or 0), "iv": max(float(x.get("iv") or 0), 0.0),
            "t": max((ex - now) / YEAR_MS, 1 / 8760),
            "bid": float(x.get("bid") or 0), "ask": float(x.get("ask") or 0),
            "theo": float(x.get("theo") or 0),
            "vol": float(x.get("volume") or 0),
        })
    if not opts:
        raise RuntimeError("no options with open interest")

    mult = 100 * spot * spot * 0.01
    by_k = {}
    for o in opts:
        g = o["g"] if o["g"] > 0 else bs_gamma(spot, o["k"], o["t"], o["iv"])
        v = g * o["oi"] * mult
        e = by_k.setdefault(o["k"], {"c": 0.0, "p": 0.0, "co": 0.0, "po": 0.0})
        if o["c"]:
            e["c"] += v; e["co"] += o["oi"]
        else:
            e["p"] -= v; e["po"] += o["oi"]

    def walls(use_oi):
        cw = pw = None; cmax = pmax = 0.0
        for k in sorted(by_k):
            if abs(k - spot) / spot > WALL_BAND:
                continue
            e = by_k[k]
            cv = e["co"] if use_oi else e["c"]
            pv = e["po"] if use_oi else -e["p"]
            if k >= spot and cv > cmax:
                cmax, cw = cv, k
            if k <= spot and pv > pmax:
                pmax, pw = pv, k
        return cw, pw

    cw, pw = walls(True)
    cw_g, pw_g = walls(False)

    with_iv = [o for o in opts if o["iv"] > 0]
    prof = []
    for i in range(GRID_N + 1):
        x = spot * (GRID_LO + (GRID_HI - GRID_LO) * i / GRID_N)
        tot = 0.0
        for o in with_iv:
            g = bs_gamma(x, o["k"], o["t"], o["iv"]) * o["oi"] * 100 * x * x * 0.01
            tot += g if o["c"] else -g
        prof.append((x, tot))
    g0, best = None, float("inf")
    for (a, ya), (b, yb) in zip(prof, prof[1:]):
        if (ya <= 0 < yb) or (ya >= 0 > yb):
            x = a + (b - a) * (0 - ya) / (yb - ya)
            if abs(x - spot) < best:
                best, g0 = abs(x - spot), x

    asof_ny = datetime.fromtimestamp(now / 1000, NY)
    num = lambda v: None if v is None else (int(v) if float(v).is_integer() else round(v, 2))
    res = {
        "spot": round(spot, 2), "spot_ts": spot_ts, "asof": int(now), "date": asof_ny.strftime("%Y-%m-%d"),
        "cw": num(cw), "g0": None if g0 is None else round(g0), "pw": num(pw),
        "cw_g": num(cw_g), "pw_g": num(pw_g), "n": len(opts),
        "hi": fnum(d.get("high")), "lo": fnum(d.get("low")), "pc": fnum(d.get("prev_day_close")),
        "age": None if cboe_age_min(raw) is None else round(cboe_age_min(raw)),   # minutes the Cboe file was old when fetched
        "sets": intraday_sets(opts, spot, now),
        **expected_move(opts, spot, now),
    }
    try:
        res["v2"] = v2_block(opts, spot, now, index, res)
    except Exception as e:  # the old keys must survive whatever happens here
        res["v2"] = {"warn": ["v2 failed: " + str(e)[:120]]}
    return res


def third_friday(y, m):
    d = datetime(y, m, 15, tzinfo=NY).date()
    return d.fromordinal(d.toordinal() + (4 - d.weekday()) % 7)


def v2_block(opts, spot, now, index, res):
    """Intraday 0DTE profile, near walls (by OI and by volume), 0DTE Gamma 0, max pain, OPEX, checks."""
    alive = sorted({o["ex"] for o in opts if o["ex"] > now})
    if not alive:
        return {"warn": ["no live expiration"]}
    ex = alive[0]
    sub = [o for o in opts if o["ex"] == ex]
    step = STEP.get(index, 5)
    mult = 100 * spot * spot * 0.01

    def build(options):
        rows = {}
        for o in options:
            if abs(o["k"] - spot) / spot > NEAR_BAND:
                continue
            g = o["g"] if o["g"] > 0 else bs_gamma(spot, o["k"], o["t"], o["iv"])
            ch = bs_charm(spot, o["k"], o["t"], o["iv"], o["c"]) if o["iv"] > 0 else 0.0
            sg = 1 if o["c"] else -1
            b = round(o["k"] / step) * step
            r = rows.setdefault(b, [b, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0])   # last two: call / put GEX (OI)
            r[1] += sg * g * o["oi"] * mult
            r[2] += sg * g * o["vol"] * mult
            if o["c"]:
                r[3] += o["oi"]; r[5] += o["vol"]; r[8] += g * o["oi"] * mult
            else:
                r[4] += o["oi"]; r[6] += o["vol"]; r[9] += g * o["oi"] * mult
            r[7] += sg * ch * o["oi"] * 100 * spot
        return [rows[k] for k in sorted(rows)]
    prof = build(sub)
    prof_all = build(opts)

    def wall(idx, above):
        cand = [(r[idx], r[0]) for r in prof if (r[0] >= spot if above else r[0] <= spot) and r[idx] > 0]
        return max(cand)[1] if cand else None
    # walls: by OI the call / put GEX of each strike; by volume the net GEX by volume (calls +, puts -)
    cw, pw = wall(8, True), wall(9, False)
    vol_c = [(r[2], r[0]) for r in prof if r[0] >= spot and r[2] > 0]
    vol_p = [(-r[2], r[0]) for r in prof if r[0] <= spot and r[2] < 0]
    cw_v = max(vol_c)[1] if vol_c else None
    pw_v = max(vol_p)[1] if vol_p else None

    # the magnet: the strongest positive net GEX within +-1% of spot
    mg = [(r[1], r[0]) for r in prof if abs(r[0] - spot) / spot <= 0.01 and r[1] > 0]
    mag = max(mg)[1] if mg else None

    # max pain of this expiration: the price where the options' total payout is the smallest
    ks = sorted({o["k"] for o in sub if o["oi"] > 0})
    mp, best = None, float("inf")
    for K in ks:
        if abs(K - spot) / spot > 0.05:
            continue
        pay = sum(o["oi"] * (max(0.0, K - o["k"]) if o["c"] else max(0.0, o["k"] - K)) for o in sub)
        if pay < best:
            best, mp = pay, K

    d = ny_date(ex)
    tf = third_friday(d.year, d.month)
    opex = ("quarterly" if d.month in (3, 6, 9, 12) else "monthly") if d == tf else None

    warn = []
    g0 = (res.get("sets") or {}).get("0dte", {}).get("g0")
    if g0 and abs(g0 - spot) / spot > 0.08:
        warn.append("gamma 0 far from price")
    em = res.get("em")
    hrs = (ex - now) / 3600e3
    if em and hrs > 5 and not (0.001 * spot <= em <= 0.05 * spot):
        warn.append("expected move out of range")
    if len(sub) < 100:
        warn.append("few options in the 0DTE expiration")
    if hrs < 6.5 and not any(o["vol"] for o in sub):
        warn.append("no volume in the data")
    num = lambda v: None if v is None else (int(v) if float(v).is_integer() else round(v, 2))
    return {
        "exp": d.isoformat(), "hrs": round(hrs, 2), "step": step,
        "cw": num(cw), "pw": num(pw), "cw_v": num(cw_v), "pw_v": num(pw_v),
        "g0": g0, "mp": num(mp), "opex": opex,
        "mag": num(mag),
        "prof": rows_out(prof, num), "prof_all": rows_out(prof_all, num),
        "warn": warn,
    }


def rows_out(prof, num):
    return [[num(r[0]), round(r[1] / 1e9, 3), round(r[2] / 1e9, 3), int(r[3]), int(r[4]),
             int(r[5]), int(r[6]), round(r[7] / 1e6, 2), round(r[8] / 1e9, 3), round(r[9] / 1e9, 3)] for r in prof]


def expected_move(opts, spot, now):
    """At-the-money straddle of the nearest expiration: {"em", "em_iv", "em_k"} or {}."""
    alive = sorted({o["ex"] for o in opts if o["ex"] > now})
    if not alive:
        return {}
    sub = [o for o in opts if o["ex"] == alive[0]]
    calls = {o["k"]: o for o in sub if o["c"]}
    puts = {o["k"]: o for o in sub if not o["c"]}
    ks = sorted((k for k in calls if k in puts), key=lambda k: abs(k - spot))
    if not ks:
        return {}

    def mid(o):
        if o["bid"] > 0 and o["ask"] >= o["bid"]:
            return (o["bid"] + o["ask"]) / 2
        return o["theo"] if o["theo"] > 0 else None

    k = ks[0]
    c, p = mid(calls[k]), mid(puts[k])
    ivs = [o["iv"] for o in (calls[k], puts[k]) if o["iv"] > 0]
    out = {"em_k": int(k) if float(k).is_integer() else round(k, 2)}
    out["em"] = round(c + p, 1) if c is not None and p is not None else None
    out["em_iv"] = round(spot * (sum(ivs) / len(ivs)) / math.sqrt(252), 1) if ivs else None
    return out


def ny_date(ms):
    return datetime.fromtimestamp(ms / 1000, NY).date()


def level_set(opts, spot):
    """Walls by GEX within INTRA_BAND, walls by OI, Gamma 0 and the ladder for a subset of options."""
    mult = 100 * spot * spot * 0.01
    by_k = {}
    for o in opts:
        g = o["g"] if o["g"] > 0 else bs_gamma(spot, o["k"], o["t"], o["iv"])
        v = g * o["oi"] * mult
        e = by_k.setdefault(o["k"], {"c": 0.0, "p": 0.0, "co": 0.0, "po": 0.0})
        if o["c"]:
            e["c"] += v; e["co"] += o["oi"]
        else:
            e["p"] -= v; e["po"] += o["oi"]

    def best(key, above, sign=1):
        cand = [(sign * by_k[k][key], k) for k in by_k
                if abs(k - spot) / spot <= INTRA_BAND and ((k >= spot) if above else (k <= spot))]
        cand = [c for c in cand if c[0] > 0]
        return max(cand)[1] if cand else None

    with_iv = [o for o in opts if o["iv"] > 0]
    g0, bestd, prev = None, float("inf"), None
    for i in range(GRID_N + 1):
        x = spot * (0.95 + 0.10 * i / GRID_N)
        tot = 0.0
        for o in with_iv:
            g = bs_gamma(x, o["k"], o["t"], o["iv"]) * o["oi"]
            tot += g if o["c"] else -g
        if prev and ((prev[1] <= 0 < tot) or (prev[1] >= 0 > tot)):
            z = prev[0] + (x - prev[0]) * (0 - prev[1]) / (tot - prev[1])
            if abs(z - spot) < bestd:
                bestd, g0 = abs(z - spot), z
        prev = (x, tot)

    ladder = sorted(((k, e["c"] + e["p"]) for k, e in by_k.items() if abs(k - spot) / spot <= LADDER_BAND),
                    key=lambda kv: -abs(kv[1]))[:LADDER_N]
    num = lambda v: None if v is None else (int(v) if float(v).is_integer() else round(v, 2))
    return {
        "cw": num(best("c", True)), "pw": num(best("p", False, -1)),
        "g0": None if g0 is None else round(g0),
        "cw_oi": num(best("co", True)), "pw_oi": num(best("po", False)),
        "ladder": [[num(k), round(v / 1e9, 3)] for k, v in sorted(ladder)],
        "n": len(opts),
    }


def intraday_sets(opts, spot, now):
    alive = sorted({o["ex"] for o in opts if o["ex"] > now})
    if not alive:
        return {}
    first = alive[0]
    d = ny_date(first)
    fri = d.toordinal() + (4 - d.weekday()) % 7          # Friday of that week
    week_exp = [e for e in alive if ny_date(e).toordinal() <= fri]
    out = {}
    for name, exps in (("0dte", [first]), ("week", week_exp)):
        sub = [o for o in opts if o["ex"] in exps]
        if sub:
            r = level_set(sub, spot)
            r["exp"] = ny_date(exps[0]).isoformat()
            r["exp_last"] = ny_date(exps[-1]).isoformat()
            out[name] = r
    return out


def snapshot(r):
    """The part of an index result worth keeping for a past day."""
    keep = ("asof", "spot", "spot_ts", "cw", "g0", "pw", "cw_g", "pw_g", "em", "em_iv", "em_k", "hi", "lo", "pc")
    snap = {k: r.get(k) for k in keep}
    snap["sets"] = {name: {k: v.get(k) for k in ("cw", "g0", "pw", "exp", "exp_last")}
                    for name, v in (r.get("sets") or {}).items()}
    v2 = r.get("v2") or {}
    snap["v2"] = {k: v2.get(k) for k in ("exp", "cw", "pw", "cw_v", "pw_v", "g0", "mp", "opex", "mag") if k in v2}
    return snap


def add_history(out, index, r):
    hist = out.setdefault("history", {}).setdefault(index, {})
    day = r["date"]
    h = hist.setdefault(day, {})
    snap = snapshot(r)
    if "am" not in h:
        h["am"] = snap
    ts = r.get("spot_ts")
    if "pm" not in h and ts:
        t = datetime.fromtimestamp(ts / 1000, NY)
        if t.strftime("%Y-%m-%d") == day and (t.hour, t.minute) >= (9, 30):
            h["pm"] = snap
    # the open: the first run whose data time is 09:35-10:30 New York on that day (never a late wake-up)
    if "open" not in h:
        t = datetime.fromtimestamp(r["asof"] / 1000, NY)
        if t.strftime("%Y-%m-%d") == day and (9, 35) <= (t.hour, t.minute) <= (10, 30):
            h["open"] = snap
    t = datetime.fromtimestamp(r["asof"] / 1000, NY)
    if t.strftime("%Y-%m-%d") == day:
        if "m14" not in h and (14, 0) <= (t.hour, t.minute) <= (14, 30):
            h["m14"] = snap
        if "c1530" not in h and (15, 25) <= (t.hour, t.minute) <= (15, 45):
            h["c1530"] = snap
    h["last"] = snap
    for old in sorted(hist)[:-HISTORY_DAYS]:
        del hist[old]


def add_profiles(prof, index, r):
    """0DTE profile of the open and of the latest run of each day, for 60 days (profiles.json)."""
    v2 = r.get("v2") or {}
    if not v2.get("prof"):
        return
    keep = {k: v2.get(k) for k in ("exp", "cw", "pw", "cw_v", "pw_v", "g0", "mp", "opex", "mag", "prof")}
    keep["asof"] = r["asof"]; keep["spot"] = r["spot"]
    hist = prof.setdefault(index, {})
    h = hist.setdefault(r["date"], {})
    t = datetime.fromtimestamp(r["asof"] / 1000, NY)
    if "open" not in h and t.strftime("%Y-%m-%d") == r["date"] and (9, 35) <= (t.hour, t.minute) <= (10, 30):
        h["open"] = keep
    h["last"] = keep
    for old in sorted(hist)[:-PROF_DAYS]:
        del hist[old]


def main():
    try:
        with open(OUT, encoding="utf-8") as f:
            out = json.load(f)
    except Exception:
        out = {}
    try:
        with open(PROF_OUT, encoding="utf-8") as f:
            prof = json.load(f)
    except Exception:
        prof = {}
    ok = 0
    for index in INDEXES:
        try:
            out[index] = compute(fetch(index), index)
            add_history(out, index, out[index])
            add_profiles(prof, index, out[index])
            ok += 1
            print(index, out[index])
        except Exception as e:  # keep the previous levels of this index
            print(f"{index}: {e}", file=sys.stderr)
    if not ok:
        sys.exit("no index could be updated")
    out["updated"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
        f.write("\n")
    with open(PROF_OUT, "w", encoding="utf-8") as f:
        json.dump(prof, f, ensure_ascii=False, separators=(",", ":"))
        f.write("\n")


if __name__ == "__main__":
    main()
