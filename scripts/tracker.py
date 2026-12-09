"""Log every signal the page shows and grade it once the game is final.

- Each pick is logged the first time it appears, at the best price shown then
  (1 unit risked). Later sightings only add tags and raise the max score.
- Game lines are graded from The Odds API scores endpoint (2 credits per sport).
- Player props are graded from ESPN box scores (free). A prop whose stat can't
  be found (player sat, stat not in the box score) is marked void.
The record lives in data/history/tracker.json (Actions cache). If the cache is
ever lost, it is restored from the copy published on the GitHub Pages site.
"""
import json
import os
import re
import time
import urllib.request
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PATH = os.path.join(ROOT, "data", "history", "tracker.json")
STATE = os.path.join(ROOT, "data", "history", "_state.json")
KEEP_DAYS = 120

ESPN = {"basketball_nba": "basketball/nba", "americanfootball_nfl": "football/nfl",
        "icehockey_nhl": "hockey/nhl", "baseball_mlb": "baseball/mlb"}
PROP_STATS = {
    "player_points": ["points", "pts"],
    "player_rebounds": ["rebounds", "reb"],
    "player_assists": ["assists", "ast"],
    "player_threes": ["threepointfieldgoalsmade-threepointfieldgoalsattempted", "3pt", "threepointfieldgoalsmade"],
    "player_pass_yds": ["passing.passingyards", "passingyards", "passing.yds"],
    "player_rush_yds": ["rushing.rushingyards", "rushingyards", "rushing.yds"],
    "player_reception_yds": ["receiving.receivingyards", "receivingyards", "receiving.yds"],
    "player_receptions": ["receiving.receptions", "receptions", "receiving.rec"],
    "player_shots_on_goal": ["shotstotal", "shots", "sog"],
    "pitcher_strikeouts": ["pitching.strikeouts", "pitching.k", "pitching.so"],
    "batter_hits": ["batting.hits", "batting.h"],
}


def load(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".tmp", "w") as f:
        json.dump(obj, f, separators=(",", ":"))
    os.replace(path + ".tmp", path)


def http_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": "sharp-line-scanner/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read())
    except Exception as e:  # noqa: BLE001 - any failure just means "try next run"
        print(f"  fetch failed {url.split('?')[0]}: {e}")
        return None


def parse_iso(s):
    return int(datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp())


def norm(name):
    name = re.sub(r"[^a-z ]", "", (name or "").lower().replace("-", " "))
    return " ".join(w for w in name.split() if w not in {"jr", "sr", "ii", "iii", "iv"})


def decimal(price):
    return 1 + (price / 100 if price > 0 else 100 / -price)


def load_tracker():
    t = load(PATH, None)
    if t is not None:
        return t
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if "/" in repo:
        owner, name = repo.split("/", 1)
        site = http_json(f"https://{owner.lower()}.github.io/{name}/data/signals.json?t={int(time.time())}")
        picks = ((site or {}).get("tracker") or {}).get("picks")
        if isinstance(picks, list):
            print(f"  tracker restored from the live site ({len(picks)} picks)")
            return {"picks": {p["id"]: p for p in picks}, "last_scores": {}}
    return {"picks": {}, "last_scores": {}}


def log_signals(t, picks, now):
    for p in picks:
        pid = p["id"]
        rec = t["picks"].get(pid)
        if rec is None:
            b = p.get("best") or {}
            if b.get("price") is None:
                continue
            rec = t["picks"][pid] = {
                "id": pid, "sport": p["sport"], "league": p["league"], "event": p["event"],
                "home": p["home"], "away": p["away"], "start": p["start"], "mk": p["mk"],
                "desc": p["desc"], "outcome": p["outcome"], "pick": p["pick"], "market": p["market"],
                "prop": p["prop"], "point": b.get("point"), "price": b["price"], "book": b.get("book"),
                "logged": now, "score": p["score"], "max_score": p["score"], "tags": list(p["tags"]),
                "result": None,
            }
            rec["pick"] = p.get("pick_logged") or p["pick"]  # shows the number actually logged
        else:
            rec["max_score"] = max(rec["max_score"], p["score"])
            for tg in p["tags"]:
                if tg not in rec["tags"]:
                    rec["tags"].append(tg)


def settle(rec, won, push=False, final=""):
    rec["final"] = final
    if push:
        rec["result"], rec["units"] = "P", 0.0
    elif won:
        rec["result"], rec["units"] = "W", round(decimal(rec["price"]) - 1, 3)
    else:
        rec["result"], rec["units"] = "L", -1.0


def grade_line(rec, game):
    sc = {s["name"]: float(s["score"]) for s in game.get("scores") or [] if s.get("score") not in (None, "")}
    home, away = game["home_team"], game["away_team"]
    if home not in sc or away not in sc:
        return
    hs, as_ = sc[home], sc[away]
    final = f"{away} {as_:g} – {home} {hs:g}"
    mk, out, pt = rec["mk"], rec["outcome"], rec["point"]
    if mk == "totals":
        diff = hs + as_ - pt
        if out == "Under":
            diff = -diff
        settle(rec, diff > 0, diff == 0, final)
    elif mk == "spreads":
        mine, theirs = (hs, as_) if out == home else (as_, hs)
        diff = mine + pt - theirs
        settle(rec, diff > 0, diff == 0, final)
    elif mk == "h2h":
        if out == "Draw":
            settle(rec, hs == as_, False, final)
        elif hs == as_:
            settle(rec, False, True, final)  # tie with no draw option: push
        else:
            settle(rec, (out == home) == (hs > as_), False, final)


def espn_players(game_json):
    """name -> {stat key: value} from an ESPN summary box score."""
    out = {}
    for team in (game_json.get("boxscore") or {}).get("players") or []:
        for grp in team.get("statistics") or []:
            g = (grp.get("name") or grp.get("type") or "").lower()
            keys = [k.lower() for k in grp.get("keys") or []]
            labels = [k.lower() for k in grp.get("labels") or grp.get("names") or []]
            for a in grp.get("athletes") or []:
                stats = a.get("stats") or []
                if not stats:
                    continue
                d = out.setdefault(norm((a.get("athlete") or {}).get("displayName")), {})
                for i, v in enumerate(stats):
                    m = re.match(r"-?\d+(\.\d+)?", str(v))
                    if not m:
                        continue
                    val = float(m.group())
                    for k in ([keys[i]] if i < len(keys) else []) + ([labels[i]] if i < len(labels) else []):
                        d.setdefault(k, val)
                        if g:
                            d.setdefault(f"{g}.{k}", val)
    return out


class EspnCache:
    def __init__(self):
        self.boards, self.games = {}, {}

    def find(self, sport, rec):
        path = ESPN.get(sport)
        if not path:
            return None
        start = datetime.strptime(rec["start"], "%Y-%m-%dT%H:%M:%SZ")
        want = {norm(rec["home"]), norm(rec["away"])}
        for d in (start - timedelta(hours=8), start):
            day = d.strftime("%Y%m%d")
            if (path, day) not in self.boards:
                self.boards[(path, day)] = http_json(
                    f"https://site.api.espn.com/apis/site/v2/sports/{path}/scoreboard?dates={day}") or {}
            for ev in self.boards[(path, day)].get("events") or []:
                comp = (ev.get("competitions") or [{}])[0]
                names = {norm((c.get("team") or {}).get("displayName")) for c in comp.get("competitors") or []}
                if names == want:
                    if not (ev.get("status") or {}).get("type", {}).get("completed"):
                        return None
                    if ev["id"] not in self.games:
                        g = http_json(f"https://site.api.espn.com/apis/site/v2/sports/{path}/summary?event={ev['id']}")
                        self.games[ev["id"]] = espn_players(g or {})
                    return self.games[ev["id"]]
        return None


def grade_prop(rec, players):
    stats = players.get(norm(rec["desc"]))
    val = None
    if stats:
        for k in PROP_STATS.get(rec["mk"], []):
            if k in stats:
                val = stats[k]
                break
        if val is None and rec["mk"] == "player_points" and ("goals" in stats or "g" in stats):
            val = stats.get("goals", stats.get("g", 0)) + stats.get("assists", stats.get("a", 0))
    if val is None or rec["point"] is None:
        rec["result"], rec["units"], rec["final"] = "V", 0.0, "stat not found / did not play"
        return
    diff = val - rec["point"] if rec["outcome"] == "Over" else rec["point"] - val
    settle(rec, diff > 0, diff == 0, f"{rec['desc']}: {val:g}")


def grade(t, api, now):
    pending = [r for r in t["picks"].values() if r["result"] is None]
    if not pending:
        return
    # game lines: Odds API scores, at most once an hour per sport
    sports = {r["sport"] for r in pending if not r["prop"] and parse_iso(r["start"]) < now - 3 * 3600}
    for sk in sports:
        if api is None or now - t["last_scores"].get(sk, 0) < 3600:
            continue
        games = api.get(f"/sports/{sk}/scores", {"daysFrom": 3})
        t["last_scores"][sk] = now
        if not games:
            continue
        byid = {g["id"]: g for g in games if g.get("completed")}
        for r in pending:
            eid = r["id"].split("|", 1)[0]
            if r["sport"] == sk and not r["prop"] and eid in byid:
                grade_line(r, byid[eid])
    # props: ESPN box scores
    espn = EspnCache()
    for r in pending:
        if r["prop"] and r["result"] is None and parse_iso(r["start"]) < now - 4 * 3600:
            players = espn.find(r["sport"], r)
            if players is not None:
                grade_prop(r, players)
    # give up on anything still open after 4 days
    for r in pending:
        if r["result"] is None and parse_iso(r["start"]) < now - 4 * 86400:
            r["result"], r["units"], r["final"] = "V", 0.0, "no final score found"


def run(signal_picks, api):
    now = int(time.time())
    t = load_tracker()
    log_signals(t, signal_picks, now)
    grade(t, api, now)
    cutoff = now - KEEP_DAYS * 86400
    t["picks"] = {k: v for k, v in t["picks"].items() if v["logged"] >= cutoff}
    save(PATH, t)
    done = sum(1 for r in t["picks"].values() if r["result"] in ("W", "L", "P"))
    print(f"Tracker: {len(t['picks'])} picks logged, {done} graded")


def public_copy():
    """Tracker data for the web page (embedded in signals.json)."""
    t = load(PATH, {"picks": {}})
    picks = sorted(t["picks"].values(), key=lambda r: -r["logged"])
    return {"picks": picks}
