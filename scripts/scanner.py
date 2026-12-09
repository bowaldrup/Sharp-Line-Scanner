"""Pull odds snapshots from The Odds API and append them to the line history.

History lives in data/history/<sport>.json (kept between runs by the GitHub
Actions cache, not committed). Only changes are stored, so each book/outcome
keeps a compact series of [timestamp, point, price].
"""
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HIST_DIR = os.path.join(ROOT, "data", "history")
STATE_PATH = os.path.join(HIST_DIR, "_state.json")
API = "https://api.the-odds-api.com/v4"
MAIN_MARKETS = ["h2h", "spreads", "totals"]
MAX_SERIES = 300


class OutOfCredits(Exception):
    pass


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s):
    return int(datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp())


def load(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, separators=(",", ":"))
    os.replace(tmp, path)


class OddsApi:
    def __init__(self, key):
        self.key = key
        self.remaining = None
        self.used = None
        self.spent = 0

    def get(self, path, params):
        q = dict(params)
        q["apiKey"] = self.key
        url = f"{API}{path}?{urllib.parse.urlencode(q)}"
        req = urllib.request.Request(url, headers={"User-Agent": "sharp-line-scanner/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                h = r.headers
                if h.get("x-requests-remaining") is not None:
                    self.remaining = float(h.get("x-requests-remaining"))
                    self.used = float(h.get("x-requests-used") or 0)
                self.spent += float(h.get("x-requests-last") or 0)
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="ignore")[:300]
            print(f"  HTTP {e.code} on {path}: {body}")
            if e.code == 401:
                sys.exit("Odds API key rejected (401). Check the ODDS_API_KEY secret.")
            if e.code == 429:
                print("  Rate limited or out of credits; stopping this run.")
                raise OutOfCredits
            return None
        except (urllib.error.URLError, TimeoutError) as e:
            print(f"  Network error on {path}: {e}")
            return None


def ingest(hist, events, ts, sport_key, kind):
    """Merge one API response into the history. kind is 'main' or 'props'."""
    for ev in events or []:
        e = hist["events"].setdefault(ev["id"], {"lines": {}})
        e.update(sport=sport_key, home=ev.get("home_team"), away=ev.get("away_team"),
                 start=ev.get("commence_time"))
        returned = set()  # (book, market) pairs present in this response
        for bk in ev.get("bookmakers", []):
            b = bk["key"]
            for m in bk.get("markets", []):
                mk = m["key"]
                returned.add((b, mk))
                for o in m.get("outcomes", []):
                    key = f"{mk}|{o.get('name')}|{o.get('description') or ''}"
                    rec = e["lines"].setdefault(key, {}).setdefault(b, {"s": []})
                    pt, pr = o.get("point"), o.get("price")
                    s = rec["s"]
                    if not s or s[-1][1] != pt or s[-1][2] != pr:
                        s.append([ts, pt, pr])
                        if len(s) > MAX_SERIES:
                            del s[1:len(s) - MAX_SERIES + 1]  # keep the opener
                    rec["seen"] = ts
                    rec.pop("pulled", None)
        if kind == "props":
            prev = e.get("last_props")
            if prev:
                for key, books in e["lines"].items():
                    mk = key.split("|", 1)[0]
                    if mk in MAIN_MARKETS:
                        continue
                    for b, rec in books.items():
                        # Book still offers this market for the game but dropped this player line.
                        if rec.get("seen") == prev and (b, mk) in returned and "pulled" not in rec:
                            rec["pulled"] = ts
            e["last_props"] = ts
        else:
            e["last_main"] = ts


def prune(hist, now):
    for eid in list(hist["events"]):
        start = hist["events"][eid].get("start")
        if not start or parse_iso(start) < now - 3 * 3600:
            del hist["events"][eid]


def main():
    cfg = load(os.path.join(ROOT, "config.json"), {})
    key = os.environ.get("ODDS_API_KEY", "").strip()
    state = load(STATE_PATH, {"last_main": {}, "last_props": {}})
    if not key:
        print("ODDS_API_KEY is not set; skipping fetch. Add it under Settings > Secrets > Actions.")
        save(STATE_PATH, state)
        return
    api = OddsApi(key)
    now = int(time.time())
    books = ",".join(cfg["sharp_books"] + cfg["rec_books"])
    window = {"commenceTimeFrom": iso(now), "commenceTimeTo": iso(now + cfg["lookahead_hours"] * 3600)}

    try:
        for sp in cfg["sports"]:
            sk = sp["key"]
            path = os.path.join(HIST_DIR, f"{sk}.json")
            hist = load(path, {"events": {}})
            prune(hist, now)
            # Event list is free; it tells us whether the sport has games soon.
            events = api.get(f"/sports/{sk}/events", window)
            if not events:
                save(path, hist)
                continue
            print(f"{sp['label']}: {len(events)} upcoming games")
            low_all = api.remaining is not None and api.remaining < cfg["stop_all_below_credits"]
            if low_all:
                print("  Credits below stop_all_below_credits; skipping.")
                save(path, hist)
                continue

            if now - state["last_main"].get(sk, 0) >= cfg["main_interval_min"] * 60 - 90:
                data = api.get(f"/sports/{sk}/odds", dict(window, bookmakers=books,
                               markets=",".join(MAIN_MARKETS), oddsFormat="american"))
                if data is not None:
                    ingest(hist, data, now, sk, "main")
                    state["last_main"][sk] = now
                    print(f"  game lines saved ({len(data)} games)")

            props = sp.get("props") or []
            low_props = api.remaining is not None and api.remaining < cfg["stop_props_below_credits"]
            if props and not low_props and now - state["last_props"].get(sk, 0) >= cfg["props_interval_min"] * 60 - 90:
                soon = [ev for ev in events
                        if parse_iso(ev["commence_time"]) - now <= cfg["props_lookahead_hours"] * 3600]
                soon = soon[: cfg["max_prop_games_per_sport"]]
                for ev in soon:
                    d = api.get(f"/sports/{sk}/events/{ev['id']}/odds",
                                {"bookmakers": books, "markets": ",".join(props), "oddsFormat": "american"})
                    if d:
                        ingest(hist, [d], now, sk, "props")
                state["last_props"][sk] = now
                print(f"  props saved for {len(soon)} games")
            save(path, hist)
    except OutOfCredits:
        pass

    state["credits_remaining"] = api.remaining
    state["credits_used_total"] = api.used
    state["credits_spent_last_run"] = api.spent
    state["last_run"] = now
    save(STATE_PATH, state)

    # log today's signals and grade finished games (scores cost 2 credits per sport, at most hourly)
    import signals
    import tracker
    try:
        tracker.run(signals.main()["picks"], api)
    except OutOfCredits:
        pass
    state["credits_remaining"] = api.remaining
    state["credits_spent_last_run"] = api.spent
    save(STATE_PATH, state)
    print(f"Credits spent this run: {api.spent:g}; remaining: {api.remaining}")


if __name__ == "__main__":
    main()
