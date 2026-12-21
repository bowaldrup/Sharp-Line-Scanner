#!/usr/bin/env python3
"""Edgar Weather - PAPER ONLY. Python 3.9+, no packages to install.

Watches Polymarket US daily temperature markets and free airport weather reports.
A day's high cannot go back down, so once the official station has reported 58F,
every bucket topping out below 58 is dead and "58 or above" has already happened.
The bot looks for prices that have not caught up, then logs a pretend $10 trade at
the real order book price, after a delay and after fees.

It cannot place an order: there is no login, key or order code in this file.

  python3 weather_bot.py check     one look at live markets and weather, then exit
  python3 weather_bot.py run       run the bot and dashboard
  python3 weather_bot.py install   run 24/7 as a service (use sudo)
  python3 weather_bot.py export    write signals.csv
"""
import csv, hmac, html, json, math, os, re, secrets, sqlite3, subprocess, sys, threading, time
import urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# ---- settings -------------------------------------------------------------
STAKE = 10.00          # pretend dollars per trade
MIN_NET_EDGE = 0.02    # needed profit per $1 contract after fees, if right
FILL_DELAY = 5         # seconds between seeing a price and the pretend fill
MIN_FEE = 0.0695       # fee coefficient floor; the market's own is used if higher
WEATHER_EVERY = 60
MARKETS_EVERY = 600
SETTLE_EVERY = 900
GOAL_SIGNALS, GOAL_FILLS = 200, 50
# Strategy 2: post our own bid and wait for a seller. Makers pay no fee.
BID = 0.92             # price of the pretend bid; needs 92% wins to break even
LATE_HOUR = 17         # "late" bids only from 5 PM local standard time
LATE_GAP = 2           # ...and only on buckets starting 2+ degrees above the high so far
BID_EVERY = 60
PORT = int(os.environ.get("WX_PORT", "8791"))
PM = os.environ.get("WX_PM", "https://gateway.polymarket.us")
WX = os.environ.get("WX_METAR", "https://aviationweather.gov")
HOME = os.environ.get("WX_HOME", os.path.join(os.path.dirname(os.path.abspath(__file__)), "weather_data"))

# Climate reports run midnight to midnight STANDARD time all year (no daylight saving).
# A station missing here is skipped, never guessed.
STD_OFFSET = {
    "KNYC": -5, "KLGA": -5, "KJFK": -5, "KEWR": -5, "KBOS": -5, "KPHL": -5, "KDCA": -5,
    "KIAD": -5, "KBWI": -5, "KATL": -5, "KMIA": -5, "KMCO": -5, "KTPA": -5, "KJAX": -5,
    "KCLT": -5, "KRDU": -5, "KDTW": -5, "KCLE": -5, "KPIT": -5, "KCMH": -5, "KIND": -5,
    "KMDW": -6, "KORD": -6, "KAUS": -6, "KDFW": -6, "KDAL": -6, "KHOU": -6, "KIAH": -6,
    "KSAT": -6, "KMSP": -6, "KMSY": -6, "KOKC": -6, "KSTL": -6, "KMCI": -6, "KBNA": -6,
    "KMEM": -6, "KMKE": -6, "KDEN": -7, "KPHX": -7, "KSLC": -7, "KABQ": -7,
    "KLAX": -8, "KSFO": -8, "KSEA": -8, "KLAS": -8, "KPDX": -8, "KSAN": -8, "KSAC": -8,
}
# Expected station per market code. A mismatch means the rules changed: skip it.
EXPECTED = {"nyc": "KNYC", "mia": "KMIA", "mdw": "KMDW", "lax": "KLAX", "sfo": "KSFO",
            "sea": "KSEA", "atl": "KATL"}

UTC = timezone.utc
STATUS = {"started": time.time(), "weather": 0, "markets": 0, "errors": [], "skipped": {}, "live": []}
LOCK = threading.RLock()


def now():
    return datetime.now(UTC)


def note_error(where, e):
    msg = "%s %s: %s" % (now().strftime("%m-%d %H:%MZ"), where, str(e)[:160])
    print(msg, flush=True)
    STATUS["errors"] = ([msg] + STATUS["errors"])[:8]


def fetch(url, tries=3):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "edgar-weather-paper/1.0", "Accept": "*/*"})
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.read().decode("utf-8", "replace")
        except Exception:
            if i == tries - 1:
                raise
            time.sleep(2 * (i + 1))


def fetch_json(url):
    return json.loads(fetch(url))


# ---- weather --------------------------------------------------------------
def c_to_f(c):
    return int(math.floor(c * 9 / 5 + 32 + 0.5))


def signed(s):
    return (-1 if s[0] == "1" else 1) * int(s[1:]) / 10


def parse_metar(line, ref=None):
    """One raw report -> dict, or None if it has no usable precise temperature."""
    ref = ref or now()
    m = re.match(r"^(METAR|SPECI)\s+(COR\s+)?([A-Z]{4})\s+(\d{2})(\d{2})(\d{2})Z\s+(.*)$", line.strip())
    if not m:
        return None
    kind, cor, st, dd, hh, mi, rest = m.groups()
    t = None
    for back in range(0, 4):      # the report gives only the day of month
        d = (ref + timedelta(days=1 - back)).date()
        if d.day == int(dd):
            t = datetime(d.year, d.month, d.day, int(hh), int(mi), tzinfo=UTC)
            break
    if t is None or t > ref + timedelta(minutes=20):
        return None
    rmk = rest.split(" RMK ", 1)[1] if " RMK " in rest else ""
    o = {"station": st, "time": t, "kind": kind, "cor": bool(cor) or " COR " in " " + rest + " ",
         "f": None, "max6": None, "min6": None, "max24": None, "min24": None, "raw": line.strip()}
    x = re.search(r"(?:^|\s)T([01]\d{3})(?:[01]\d{3})?(?=\s|$)", rmk)
    if x:
        o["f"] = c_to_f(signed(x.group(1)))
    x = re.search(r"(?:^|\s)1([01]\d{3})(?=\s|$)", rmk)
    if x:
        o["max6"] = c_to_f(signed(x.group(1)))
    x = re.search(r"(?:^|\s)2([01]\d{3})(?=\s|$)", rmk)
    if x:
        o["min6"] = c_to_f(signed(x.group(1)))
    x = re.search(r"(?:^|\s)4([01]\d{3})([01]\d{3})(?=\s|$)", rmk)
    if x:
        o["max24"], o["min24"] = c_to_f(signed(x.group(1))), c_to_f(signed(x.group(2)))
    return o


def day_window(station, day):
    off = timezone(timedelta(hours=STD_OFFSET[station]))
    start = datetime(day.year, day.month, day.day, tzinfo=off)
    return start, start + timedelta(days=1)


def day_extremes(obs, station, day):
    """What the official high and low can no longer be, from reports so far.

    hi: the high is at least this.  lo: the low is at most this.
    final: True once the station's own midnight-to-midnight summary is in."""
    start, end = day_window(station, day)
    by_time = {}
    for o in obs:
        if o["station"] == station:
            k = (o["time"], o["kind"])
            if k not in by_time or o["cor"]:
                by_time[k] = o
    rows = sorted(by_time.values(), key=lambda o: o["time"])
    inday = [o for o in rows if start <= o["time"] < end and o["f"] is not None]
    out = {"hi": None, "hi_raw": "", "hi_time": None, "lo": None, "lo_raw": "", "lo_time": None,
           "final": False, "count": len(inday), "latest": inday[-1] if inday else None}

    def raise_hi(v, o):
        if out["hi"] is None or v > out["hi"]:
            out.update(hi=v, hi_raw=o["raw"], hi_time=o["time"])

    def drop_lo(v, o):
        if out["lo"] is None or v < out["lo"]:
            out.update(lo=v, lo_raw=o["raw"], lo_time=o["time"])

    for i, o in enumerate(inday):
        near = [p["f"] for p in inday[max(0, i - 1):i] + inday[i + 1:i + 2]]
        # A lone reading 10+ degrees off its neighbours is treated as a bad sensor.
        if not near or min(abs(o["f"] - n) for n in near) < 10:
            raise_hi(o["f"], o)
            drop_lo(o["f"], o)
    for o in rows:
        nominal = (o["time"] + timedelta(minutes=15)).replace(minute=0, second=0, microsecond=0)
        if nominal - timedelta(hours=6) >= start and nominal <= end:
            if o["max6"] is not None:
                raise_hi(o["max6"], o)
            if o["min6"] is not None:
                drop_lo(o["min6"], o)
        if o["max24"] is not None and nominal == end.astimezone(UTC):
            out.update(hi=o["max24"], hi_raw=o["raw"], hi_time=o["time"],
                       lo=o["min24"], lo_raw=o["raw"], lo_time=o["time"], final=True)
    return out


def get_obs(stations):
    q = urllib.parse.urlencode({"ids": ",".join(sorted(stations)), "format": "raw", "hours": 36})
    return [o for o in (parse_metar(x) for x in fetch(WX + "/api/data/metar?" + q).splitlines()) if o]


# ---- markets --------------------------------------------------------------
def parse_bucket(title):
    """Title -> (low, high), both inclusive. None means open-ended."""
    s = title.replace("\u00b0", " ").replace("F", " ").replace("\u2013", "-").strip().lower()
    n = r"(-?\d+)"
    for pat, fn in (
        (n + r"\s*or (?:below|lower|less)", lambda m: (None, int(m[1]))),
        (n + r"\s*or (?:above|higher|more)", lambda m: (int(m[1]), None)),
        (n + r"\s*(?:to|-)\s*" + n, lambda m: (int(m[1]), int(m[2]))),
        (n, lambda m: (int(m[1]), int(m[1]))),
    ):
        m = re.fullmatch(pat, s)
        if m:
            return fn(m)
    return None


def slug_agrees(slug, lo, hi):
    """The market id also carries its numbers; both must tell the same story."""
    tail = slug.rsplit("-", 1)[-1]
    m = re.fullmatch(r"(?:gte(\d+))?(?:lt(\d+))?f", tail)
    if not m:
        return False
    g, l = (int(x) if x else None for x in m.groups())
    if lo is None:
        return g is None and l == hi + 1
    if hi is None:
        return g == lo and l is None
    return g == lo and l in (hi, hi + 1)


def parse_event(ev):
    """Event -> (dict, None) or (None, reason skipped). Non-temperature events -> (None, None)."""
    m = re.fullmatch(r"temp-([a-z]+?)(high|low)-(\d{4}-\d{2}-\d{2})", ev.get("slug", ""))
    if not m:
        return None, None
    city, side, day = m.group(1), m.group(2), datetime.strptime(m.group(3), "%Y-%m-%d").date()
    out = {"slug": ev["slug"], "title": ev.get("title", ""), "side": side, "day": day, "markets": []}
    for mk in ev.get("markets") or []:
        desc = mk.get("description") or ""
        if "climatological report" not in desc.lower():
            return None, "settles on something other than the NWS climate report"
        st = set(re.findall(r"\bK[A-Z]{3}\b", desc))
        if not st and city in EXPECTED and "central park" in desc.lower():
            st = {"KNYC"}
        if len(st) != 1:
            return None, "no single station named in the rules"
        st = st.pop()
        if st not in STD_OFFSET:
            return None, "station %s not set up" % st
        if EXPECTED.get(city, st) != st:
            return None, "station changed to %s" % st
        if out.setdefault("station", st) != st:
            return None, "markets disagree on the station"
        b = parse_bucket(mk.get("title") or "")
        if not b or not slug_agrees(mk["slug"], *b):
            return None, "could not read bucket '%s'" % mk.get("title")
        out["markets"].append({"slug": mk["slug"], "title": mk["title"], "lo": b[0], "hi": b[1],
                               "fee": max(MIN_FEE, float(mk.get("feeCoefficient") or 0)),
                               "closed": bool(mk.get("closed"))})
    return (out, None) if out["markets"] else (None, "no markets listed")


def get_events():
    found, skipped, offset = {}, {}, 0
    while offset < 2000:
        q = urllib.parse.urlencode({"categories": "climate", "active": "true", "closed": "false",
                                    "limit": 50, "offset": offset})
        evs = fetch_json(PM + "/v1/events?" + q).get("events") or []
        for e in evs:
            p, why = parse_event(e)
            if p:
                found[p["slug"]] = p
            elif why:
                skipped[e["slug"]] = why
        if len(evs) < 50:
            break
        offset += 50
    return found, skipped


def decide(mk, side, x):
    """'YES', 'NO' or None: has the weather already settled this bucket?"""
    lo, hi = mk["lo"], mk["hi"]
    v = x["hi"] if side == "high" else x["lo"]
    if v is None:
        return None
    if x["final"]:
        return "YES" if (lo is None or v >= lo) and (hi is None or v <= hi) else "NO"
    if side == "high":
        if hi is not None and v > hi:
            return "NO"
        if hi is None and v >= lo:
            return "YES"
    else:
        if lo is not None and v < lo:
            return "NO"
        if lo is None and v <= hi:
            return "YES"
    return None


def asks_for(book, side):
    """(price, size) you could buy at, cheapest first. Buying NO hits the YES bids."""
    d = book.get("marketData") or {}
    if d.get("state") not in (None, "MARKET_STATE_OPEN"):
        return []
    src = d.get("offers") if side == "YES" else d.get("bids")
    rows = []
    for r in src or []:
        p, q = float(r["px"]["value"]), float(r["qty"])
        p = p if side == "YES" else 1 - p
        if q > 0 and 0 < p < 1:
            rows.append((round(p, 4), q))
    return sorted(rows)


def fee(coef, qty, p):
    return coef * qty * p * (1 - p)


def paper_fill(asks, coef, stake=STAKE):
    """Take only levels that still leave the minimum profit after fees."""
    qty = cost = fees = 0.0
    for p, size in asks:
        if 1 - p - fee(coef, 1, p) < MIN_NET_EDGE:
            break
        take = min(size, (stake - cost) / p)
        if take <= 0.005:
            break
        qty, cost, fees = qty + take, cost + take * p, fees + fee(coef, take, p)
    return (round(qty, 4), round(cost, 4), round(fees, 4)) if qty else None


# ---- storage --------------------------------------------------------------
COLS = ["market", "event", "day", "station", "event_title", "bucket", "bet", "seen_at", "report_time",
        "report", "reading", "final", "first_ask", "first_size", "best_ask", "fill_at", "qty", "cost",
        "fees", "missed", "result", "pnl", "fee_coef"]


BID_COLS = ["market", "event", "station", "event_title", "bucket", "bet", "kind", "price", "size", "posted_at",
            "reading", "status", "last_shares", "qty", "cost", "filled_at", "result", "pnl"]


def bid_summary(c):
    rows = [dict(r) for r in c.execute("SELECT * FROM bids WHERE status != 'would take' ORDER BY id DESC")]
    out = {"rows": rows}
    for kind in ("settled", "late"):
        k = [r for r in rows if r["kind"] == kind]
        f = [r for r in k if r["qty"]]
        fd = [r for r in f if r["pnl"] is not None]
        out[kind] = {"posted": len(k), "filled": len(f), "done": len(fd),
                     "wins": sum(r["result"] == "won" for r in fd), "pnl": sum(r["pnl"] for r in fd),
                     "right": sum(r["result"] == "won" for r in k if r["result"]),
                     "graded": sum(1 for r in k if r["result"])}
    out["pnl"] = out["settled"]["pnl"] + out["late"]["pnl"]
    return out


def db():
    os.makedirs(HOME, exist_ok=True)
    c = sqlite3.connect(os.path.join(HOME, "weather.db"), timeout=30)
    c.row_factory = sqlite3.Row
    c.execute("CREATE TABLE IF NOT EXISTS signals (id INTEGER PRIMARY KEY, %s, UNIQUE(market))" % ", ".join(COLS))
    c.execute("CREATE TABLE IF NOT EXISTS bids (id INTEGER PRIMARY KEY, %s, UNIQUE(market))" % ", ".join(BID_COLS))
    return c


def look_at_price(c, row):
    """Check the real book for one signal, and pretend to buy if the price survives the delay."""
    book_url = PM + "/v1/markets/%s/book" % urllib.parse.quote(row["market"])
    asks = asks_for(fetch_json(book_url), row["bet"])
    if row["first_ask"] is None and row["missed"] is None:
        c.execute("UPDATE signals SET first_ask=?, first_size=?, missed=? WHERE id=?",
                  (asks[0][0] if asks else None, asks[0][1] if asks else None,
                   None if asks else "nobody selling", row["id"]))
    if asks:
        c.execute("UPDATE signals SET best_ask=MIN(COALESCE(best_ask, 1), ?) WHERE id=?", (asks[0][0], row["id"]))
    c.commit()
    if not paper_fill(asks, row["fee_coef"]):
        if asks:
            c.execute("UPDATE signals SET missed='price too high' WHERE id=? AND missed IS NOT 'gone before fill'", (row["id"],))
            c.commit()
        return
    time.sleep(FILL_DELAY)
    f = paper_fill(asks_for(fetch_json(book_url), row["bet"]), row["fee_coef"])
    if f:
        c.execute("UPDATE signals SET fill_at=?, qty=?, cost=?, fees=?, missed=NULL WHERE id=?",
                  (now().isoformat(), f[0], f[1], f[2], row["id"]))
    else:
        c.execute("UPDATE signals SET missed='gone before fill' WHERE id=?", (row["id"],))
    c.commit()


def late_bet(mk, ev, x):
    """Not settled yet but very likely: late in the day, bucket well above today's high."""
    if ev["side"] != "high" or x["hi"] is None or x["final"] or mk["lo"] is None:
        return None
    local = now().astimezone(timezone(timedelta(hours=STD_OFFSET[ev["station"]])))
    if local.date() != ev["day"] or local.hour < LATE_HOUR:
        return None
    return "NO" if mk["lo"] >= x["hi"] + LATE_GAP else None


def post_bids(c, ev, x):
    for mk in ev["markets"]:
        if mk["closed"]:
            continue
        settled, late = decide(mk, ev["side"], x), late_bet(mk, ev, x)
        for r in c.execute("SELECT * FROM bids WHERE market=? AND status='resting'", (mk["slug"],)).fetchall():
            if r["bet"] not in (settled, late):    # the weather turned: pull the bid
                c.execute("UPDATE bids SET status='pulled' WHERE id=?", (r["id"],))
        bet, kind = (settled, "settled") if settled else (late, "late") if late else (None, None)
        if bet:
            k = "hi" if ev["side"] == "high" else "lo"
            c.execute("INSERT OR IGNORE INTO bids (market,event,station,event_title,bucket,bet,kind,price,size,"
                      "posted_at,reading,status) VALUES (?,?,?,?,?,?,?,?,?,?,?,'new')",
                      (mk["slug"], ev["slug"], ev["station"], ev["title"], mk["title"], bet, kind, BID,
                       round(STAKE / BID, 4), now().isoformat(), x[k]))
    c.commit()


def check_bids(c):
    """A pretend bid fills only when the exchange shows new trades at a price
    worse than ours for the other side, so our cheaper order would have gone first."""
    for r in c.execute("SELECT * FROM bids WHERE status IN ('new','resting')").fetchall():
        try:
            d = fetch_json(PM + "/v1/markets/%s/book" % urllib.parse.quote(r["market"])).get("marketData") or {}
        except Exception as e:
            note_error("bid " + r["market"], e)
            continue
        if d.get("state") not in (None, "MARKET_STATE_OPEN"):
            c.execute("UPDATE bids SET status='closed' WHERE id=?", (r["id"],))
            continue
        st = d.get("stats") or {}
        shares = float(st.get("sharesTraded") or 0)
        if r["status"] == "new":
            # If someone already sells at our price or better, it's a take, not a bid: strategy 1 covers it.
            asks = asks_for({"marketData": d}, r["bet"])
            status = "would take" if asks and asks[0][0] <= r["price"] else "resting"
            c.execute("UPDATE bids SET status=?, last_shares=? WHERE id=?", (status, shares, r["id"]))
            continue
        px = float((st.get("lastTradePx") or {}).get("value") or "nan")
        new = shares - (r["last_shares"] or 0)
        through = px > 1 - r["price"] + 1e-9 if r["bet"] == "NO" else px < r["price"] - 1e-9
        qty = r["qty"] or 0
        if new > 0 and through:
            qty = min(r["size"], qty + new)
            c.execute("UPDATE bids SET qty=?, cost=?, filled_at=COALESCE(filled_at,?) WHERE id=?",
                      (round(qty, 4), round(qty * r["price"], 4), now().isoformat(), r["id"]))
        if qty >= r["size"] - 0.005:
            c.execute("UPDATE bids SET status='filled' WHERE id=?", (r["id"],))
        c.execute("UPDATE bids SET last_shares=? WHERE id=?", (shares, r["id"]))
    c.commit()


def scan(c, events, obs):
    live = []
    for ev in events.values():
        start, end = day_window(ev["station"], ev["day"])
        if now() < start or now() > end + timedelta(hours=12):
            continue
        x = day_extremes(obs, ev["station"], ev["day"])
        live.append({"title": ev["title"], "station": ev["station"], "side": ev["side"],
                     "value": x["hi"] if ev["side"] == "high" else x["lo"],
                     "latest": x["latest"]["f"] if x["latest"] else None, "final": x["final"]})
        for mk in ev["markets"]:
            bet = None if mk["closed"] else decide(mk, ev["side"], x)
            if not bet:
                continue
            k = "hi" if ev["side"] == "high" else "lo"
            cur = c.execute("INSERT OR IGNORE INTO signals (market,event,day,station,event_title,bucket,bet,seen_at,"
                            "report_time,report,reading,final,fee_coef) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (mk["slug"], ev["slug"], str(ev["day"]), ev["station"], ev["title"], mk["title"], bet,
                             now().isoformat(), x[k + "_time"].isoformat(), x[k + "_raw"], x[k],
                             int(x["final"]), mk["fee"]))
            if cur.rowcount:
                print("SIGNAL %s: %s %s (%s reported %s)" % (ev["title"], bet, mk["title"], ev["station"], x[k]), flush=True)
        c.commit()
        post_bids(c, ev, x)
    STATUS["live"] = live


def settle(c):
    """Grade every signal with Polymarket's own result, never with our own weather reading."""
    todo = c.execute("SELECT event FROM signals WHERE result IS NULL UNION "
                     "SELECT event FROM bids WHERE result IS NULL").fetchall()
    for (slug,) in todo:
        try:
            ev = fetch_json(PM + "/v1/events/slug/" + urllib.parse.quote(slug))
            ev = ev.get("event") or ev
            for mk in ev.get("markets") or []:
                if mk.get("status") != "MARKET_STATUS_RESOLVED":
                    continue
                p = mk.get("outcomePrices")
                p = [float(v) for v in (json.loads(p) if isinstance(p, str) else p or [])]
                if sorted(p) != [0.0, 1.0]:
                    continue
                winner = "YES" if p[0] == 1 else "NO"
                r = c.execute("SELECT * FROM signals WHERE market=? AND result IS NULL", (mk["slug"],)).fetchone()
                if r:
                    won = r["bet"] == winner
                    pnl = None if r["qty"] is None else round((r["qty"] if won else 0) - r["cost"] - r["fees"], 4)
                    c.execute("UPDATE signals SET result=?, pnl=? WHERE id=?", ("won" if won else "lost", pnl, r["id"]))
                for b in c.execute("SELECT * FROM bids WHERE market=? AND result IS NULL", (mk["slug"],)).fetchall():
                    won = b["bet"] == winner
                    pnl = round((b["qty"] if won else 0) - b["cost"], 4) if b["qty"] else None
                    c.execute("UPDATE bids SET result=?, pnl=? WHERE id=?", ("won" if won else "lost", pnl, b["id"]))
            c.commit()
        except Exception as e:
            note_error("settling " + slug, e)


def summary(c):
    rows = [dict(r) for r in c.execute("SELECT * FROM signals ORDER BY id DESC")]
    done = [r for r in rows if r["result"]]
    fills = [r for r in rows if r["qty"] is not None]
    fd = [r for r in fills if r["result"]]
    wins = sum(r["result"] == "won" for r in fd)
    qty = sum(r["qty"] for r in fd)
    need = sum(r["cost"] + r["fees"] for r in fd) / qty if qty else None
    n, low = len(fd), None
    if n:                                   # 95% Wilson lower bound on the win rate
        p, z = wins / n, 1.96
        low = (p + z * z / (2 * n) - z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))) / (1 + z * z / n)
    pnl = sum(r["pnl"] for r in fd)
    if len(rows) < GOAL_SIGNALS or n < GOAL_FILLS:
        verdict = "Still testing."
    elif pnl <= 0:
        verdict = "Failed. It loses money after costs."
    elif low <= need:
        verdict = "Ahead, but not proven. The win rate could still be luck at these prices."
    else:
        verdict = "Passed the paper test. Profit holds up after costs."
    return {"signals": len(rows), "graded": len(done), "right": sum(r["result"] == "won" for r in done),
            "fills": len(fills), "filled_done": n, "wins": wins, "pnl": pnl, "need": need, "low": low,
            "verdict": verdict, "rows": rows}


# ---- dashboard ------------------------------------------------------------
CSS = """
:root{--bg:#f3f6f8;--ink:#14212b;--dim:#5a6b78;--line:#d3dde4;--up:#0b7a55;--down:#b3372b;--sky:#12618f}
@media(prefers-color-scheme:dark){:root{--bg:#0e171e;--ink:#e6eef3;--dim:#93a6b3;--line:#263641;--up:#4fcb9b;--down:#f08a7c;--sky:#73bfe8}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.45 system-ui,sans-serif;font-variant-numeric:tabular-nums}
main{max-width:640px;margin:auto;padding:20px 16px 48px}h1{font-size:20px;margin:0}h2{font-size:17px;margin:32px 0 4px}
p{margin:4px 0}.dim{color:var(--dim);font-size:14px}.pnl{font-size:52px;font-weight:700;line-height:1.1;margin-top:20px}
.up{color:var(--up)}.down{color:var(--down)}.bar{height:8px;background:var(--line);border-radius:4px;margin:14px 0 6px;overflow:hidden}
.bar i{display:block;height:100%;background:var(--sky)}.row{display:flex;justify-content:space-between;gap:16px;padding:11px 0;border-bottom:1px solid var(--line)}
.row>div:last-child{text-align:right;white-space:nowrap}b{font-weight:600}.err{overflow-wrap:anywhere}
"""


def ago(ts):
    if not ts:
        return "not yet"
    s = int(time.time() - ts)
    return "%ds ago" % s if s < 90 else "%d min ago" % (s // 60) if s < 5400 else "%d h ago" % (s // 3600)


def page():
    c = db()
    s = summary(c)
    b = bid_summary(c)
    c.close()
    e = html.escape

    def row(a, b, c_="", d=""):
        return "<div class=row><div><b>%s</b><div class=dim>%s</div></div><div>%s<div class=dim>%s</div></div></div>" % (a, b, c_, d)

    h = ["<!DOCTYPE html><html lang=en><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
         "<meta http-equiv=refresh content=30><title>Edgar Weather</title><style>", CSS, "</style><main>",
         "<h1>Edgar Weather</h1><p class=dim>Paper only. Weather checked %s, markets %s.</p>" % (ago(STATUS["weather"]), ago(STATUS["markets"])),
         "<div class='pnl %s'>%s$%.2f</div><p class=dim>Pretend profit after fees, %d finished trades</p>"
         % ("up" if s["pnl"] >= 0 else "down", "-" if s["pnl"] < 0 else "", abs(s["pnl"]), s["filled_done"]),
         "<div class=bar><i style='width:%d%%'></i></div><p>%d of %d finished trades. %s</p>"
         % (min(100, 100 * s["filled_done"] // GOAL_FILLS), s["filled_done"], GOAL_FILLS, e(s["verdict"])),
         "<h2>Is it working?</h2>",
         row("Weather calls right", "Graded by Polymarket's result", "%d of %d" % (s["right"], s["graded"])),
         row("Prices it could get", "Signals that led to a pretend trade", "%d of %d" % (s["fills"], s["signals"])),
         row("Trades won", "Wins needed to break even at prices paid", "%d of %d" % (s["wins"], s["filled_done"]),
             "needs %.1f%%" % (100 * s["need"]) if s["need"] else ""),
         "<h2>Strategy 2: posting bids</h2>"
         "<p class=dim>Bids %.0f\u00a2 and waits for a seller. No fees. Needs %.0f%% wins to break even.</p>"
         "<div class='pnl %s' style='font-size:36px;margin-top:8px'>%s$%.2f</div>"
         % (100 * BID, 100 * BID, "up" if b["pnl"] >= 0 else "down", "-" if b["pnl"] < 0 else "", abs(b["pnl"]))]
    for kind, name, note in (("settled", "Already settled", "The weather already decided it"),
                             ("late", "Late-day guesses", "After 5 PM, bucket %d\u00b0+ above the high" % LATE_GAP)):
        k = b[kind]
        h.append(row(name, "%s. Filled %d of %d bids" % (note, k["filled"], k["posted"]),
                     "%d of %d won" % (k["wins"], k["done"]),
                     "%s$%.2f" % ("-" if k["pnl"] < 0 else "+", abs(k["pnl"]))))
    if b["late"]["graded"]:
        h.append("<p class=dim>Late guesses right, filled or not: %d of %d</p>" % (b["late"]["right"], b["late"]["graded"]))
    h.append("<h2>Today's cities</h2>")
    for x in STATUS["live"]:
        h.append(row(e(x["title"]), "%s, now %s" % (x["station"], "%d\u00b0" % x["latest"] if x["latest"] is not None else "no report"),
                     "%d\u00b0" % x["value"] if x["value"] is not None else "-",
                     "final" if x["final"] else "high so far" if x["side"] == "high" else "low so far"))
    if not STATUS["live"]:
        h.append("<p class=dim>No open temperature markets found yet.</p>")
    fills = [r for r in b["rows"] if r["qty"]][:15]
    if fills:
        h.append("<h2>Latest bid fills</h2>")
    for r in fills:
        h.append(row("%s on %s" % ("Yes" if r["bet"] == "YES" else "No", e(r["bucket"])),
                     "%s. %s" % (e(r["event_title"].rstrip("?")), "settled" if r["kind"] == "settled" else "late guess"),
                     "$%.2f" % r["cost"], "open" if r["pnl"] is None else "%s %s$%.2f"
                     % (r["result"], "-" if r["pnl"] < 0 else "+", abs(r["pnl"]))))
    h.append("<h2>Strategy 1 signals</h2>")
    for r in s["rows"][:40]:
        if r["qty"] is not None:
            a = "$%.2f at %.0f\u00a2" % (r["cost"], 100 * r["cost"] / r["qty"])
            b = "open" if r["pnl"] is None else "%s%s$%.2f" % (r["result"] + " ", "-" if r["pnl"] < 0 else "+", abs(r["pnl"]))
        else:
            a, b = "No trade", r["missed"] or "checking"
            if r["best_ask"] is not None:
                b += ", best %.0f\u00a2" % (100 * r["best_ask"])
        h.append(row("%s on %s" % ("Yes" if r["bet"] == "YES" else "No", e(r["bucket"])),
                     "%s. %s read %d\u00b0" % (e(r["event_title"].rstrip("?")), r["station"], r["reading"]), a, e(b)))
    if not s["rows"]:
        h.append("<p class=dim>None yet. They usually start as the day warms up.</p>")
    if STATUS["skipped"] or STATUS["errors"]:
        h.append("<h2>Needs a look</h2>")
        h += ["<p class='dim err'>Skipped %s: %s</p>" % (e(k), e(v)) for k, v in list(STATUS["skipped"].items())[:8]]
        h += ["<p class='dim err'>%s</p>" % e(x) for x in STATUS["errors"]]
    h.append("</main></html>")
    return "".join(h)


def access_key():
    os.makedirs(HOME, exist_ok=True)
    p = os.path.join(HOME, "dashboard_key.txt")
    if not os.path.exists(p):
        with os.fdopen(os.open(p, os.O_WRONLY | os.O_CREAT, 0o600), "w") as f:
            f.write(secrets.token_urlsafe(12))
    with open(p) as f:
        return f.read().strip()


def serve(key):
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            ok = hmac.compare_digest(q.get("key", [""])[0].encode(), key.encode())
            try:
                code, body = (200, page()) if ok else (403, "Open the full dashboard link, including the key.")
            except Exception as e:
                note_error("dashboard", e)
                code, body = 500, "Dashboard error. Refresh in a minute."
            body = body.encode()
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass
    ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()


# ---- commands -------------------------------------------------------------
def run():
    key = access_key()
    threading.Thread(target=serve, args=(key,), daemon=True).start()
    print("PAPER ONLY. Dashboard: http://YOUR-SERVER-IP:%d/?key=%s" % (PORT, key), flush=True)
    c, events = db(), {}
    t_mk = t_wx = t_set = t_bid = 0
    checked = {}
    while True:
        t = time.time()
        try:
            if t - t_mk >= MARKETS_EVERY:
                t_mk = t
                events, STATUS["skipped"] = get_events()
                STATUS["markets"] = time.time()
            if t - t_bid >= BID_EVERY:          # fills first, so a bid pulled after a weather turn still counts its fills
                t_bid = t
                check_bids(c)
            if events and t - t_wx >= WEATHER_EVERY:
                t_wx = t
                scan(c, events, get_obs({e["station"] for e in events.values()}))
                STATUS["weather"] = time.time()
            if t - t_set >= SETTLE_EVERY:
                t_set = t
                settle(c)
        except Exception as e:
            note_error("loop", e)
        # Fresh signals are priced every 10 seconds for 10 minutes, then once a minute.
        for r in c.execute("SELECT * FROM signals WHERE qty IS NULL AND result IS NULL").fetchall():
            age = (now() - datetime.fromisoformat(r["seen_at"])).total_seconds()
            if age > 36 * 3600 or time.time() - checked.get(r["id"], 0) < (10 if age < 600 else 60):
                continue
            checked[r["id"]] = time.time()
            try:
                look_at_price(c, r)
            except Exception as e:
                note_error("price " + r["market"], e)
        time.sleep(2)


def check():
    events, skipped = get_events()
    print("%d temperature events readable, %d skipped" % (len(events), len(skipped)))
    for k, v in skipped.items():
        print("  skipped %s: %s" % (k, v))
    if not events:
        sys.exit("No temperature markets found. Send this output to Claude.")
    obs = get_obs({e["station"] for e in events.values()})
    print("%d weather reports read" % len(obs))
    for ev in events.values():
        start, end = day_window(ev["station"], ev["day"])
        if not start <= now() <= end + timedelta(hours=12):
            continue
        x = day_extremes(obs, ev["station"], ev["day"])
        v = x["hi"] if ev["side"] == "high" else x["lo"]
        print("\n%s  %s so far: %s  (%d reports)" % (ev["title"], ev["station"], v, x["count"]))
        for mk in ev["markets"]:
            d = decide(mk, ev["side"], x)
            a = asks_for(fetch_json(PM + "/v1/markets/%s/book" % mk["slug"]), d) if d else []
            print("   %-14s %s" % (mk["title"], "open" if not d else "%s is settled by the weather, best price %s"
                                   % (d, "%.0fc" % (100 * a[0][0]) if a else "none offered")))
    print("\nCHECK PASSED")


def install():
    if os.name != "posix" or os.geteuid() != 0:
        sys.exit("Run this on the Linux server as: sudo python3 weather_bot.py install")
    user, path = os.environ.get("SUDO_USER", "root"), os.path.abspath(__file__)
    unit = """[Unit]
Description=Edgar Weather (paper only)
After=network-online.target
Wants=network-online.target
[Service]
User=%s
ExecStart="%s" "%s" run
Restart=always
RestartSec=10
MemoryMax=200M
[Install]
WantedBy=multi-user.target
""" % (user, sys.executable, path)
    with open("/etc/systemd/system/edgar-weather.service", "w") as f:
        f.write(unit)
    key = access_key()
    if user != "root":
        subprocess.run(["chown", "-R", user + ":", HOME], check=True)
    subprocess.run(["systemctl", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "enable", "edgar-weather"], check=True)
    subprocess.run(["systemctl", "restart", "edgar-weather"], check=True)
    print("Running. Dashboard: http://YOUR-SERVER-IP:%d/?key=%s" % (PORT, key))


def export():
    with open("signals.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(COLS)
        w.writerows(db().execute("SELECT %s FROM signals ORDER BY id" % ", ".join(COLS)).fetchall())
    print("Wrote signals.csv")


if __name__ == "__main__":
    cmds = {"run": run, "check": check, "install": install, "export": export}
    cmd = cmds.get(sys.argv[1] if len(sys.argv) > 1 else "")
    cmd() if cmd else print(__doc__)
