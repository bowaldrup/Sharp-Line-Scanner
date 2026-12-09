"""Build fake line history that should trigger every signal, then run signals.py.

Usage: python tests/make_demo.py   (writes into data/history; delete it afterwards)
"""
import json
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import scanner  # noqa: E402

now = int(time.time())
start = scanner.iso(now + 5 * 3600)
SHARP = ["pinnacle", "betonlineag", "lowvig"]
REC = ["draftkings", "fanduel", "betmgm", "williamhill_us", "espnbet"]


def event(eid, home, away, books):
    return {"id": eid, "home_team": home, "away_team": away, "commence_time": start, "bookmakers": books}


def book(key, markets):
    return {"key": key, "markets": [{"key": k, "outcomes": v} for k, v in markets.items()]}


def nba_snapshot(step):
    """step 0..3, 30 minutes apart. Story: sharp money on Hornets +6.5 -> +5.5 (steam, Pinnacle first),
    total drops 231 -> 229 (RLM* on Under), FanDuel lags on spread (STALE)."""
    out = []
    for b in SHARP + REC:
        if step < 2:
            spread = 6.5
        elif step == 2:
            spread = 5.5 if b in SHARP else 6.5
        else:
            spread = 5.5 if b != "fanduel" else 6.5
        total = 231 if step < 2 else 229
        out.append(book(b, {
            "spreads": [{"name": "Charlotte Hornets", "point": spread, "price": -110},
                        {"name": "Boston Celtics", "point": -spread, "price": -110}],
            "totals": [{"name": "Over", "point": total, "price": -110},
                       {"name": "Under", "point": total, "price": -110}],
            "h2h": [{"name": "Charlotte Hornets", "price": 210 if step < 2 else 185},
                    {"name": "Boston Celtics", "price": -250 if step < 2 else -220}],
        }))
    return [event("ev1", "Boston Celtics", "Charlotte Hornets", out)]


def nba_props(step):
    out = []
    for b in REC + ["pinnacle"]:
        pts = 27.5 if step < 2 else 25.5
        outcomes = [{"name": "Over", "description": "Jayson Tatum", "point": pts, "price": -115},
                    {"name": "Under", "description": "Jayson Tatum", "point": pts, "price": -105}]
        if step < 3:  # Jaylen Brown pulled everywhere at step 3
            outcomes += [{"name": "Over", "description": "Jaylen Brown", "point": 22.5, "price": -110},
                         {"name": "Under", "description": "Jaylen Brown", "point": 22.5, "price": -110}]
        out.append(book(b, {"player_points": outcomes}))
    return event("ev1", "Boston Celtics", "Charlotte Hornets", out)


hist = {"events": {}}
for step in range(4):
    ts = now - (3 - step) * 1800
    scanner.ingest(hist, nba_snapshot(step), ts, "basketball_nba", "main")
    scanner.ingest(hist, [nba_props(step)], ts, "basketball_nba", "props")
scanner.save(os.path.join(scanner.HIST_DIR, "basketball_nba.json"), hist)
scanner.save(scanner.STATE_PATH, {"last_run": now, "credits_remaining": 18450, "credits_spent_last_run": 43})
print("demo history written")
