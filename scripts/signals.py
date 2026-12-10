"""Turn the stored line history into scored 'insider move' signals.

Signals
  STEAM       several books move the same line the same way inside a short window
  SHARP FIRST a sharp book (Pinnacle/BetOnline/LowVig) moved before the rec books
  RLM         line moved against the side the public is on (from data/public_splits.json)
  RLM*        proxy RLM when no splits are loaded: public assumed on favorite / over
  $>TIX       money % well above ticket % on a side (from public_splits.json)
  STALE       a rec book still hangs a price/number that beats the sharp book's fair line
  OUTLIER     a prop number at one book is far off the market median
  PROP MOVE   a player prop's number moved a lot since we first saw it
  OFF BOARD   books pulled a player's prop while the game is still pre-game
Trap checks on every steam move (they raise or cut the steam score):
  HELD        the line is still where the steam took it after an hour or more  (+1)
  FADED       the line drifted back toward where it started                     (x0.4)
  SHARP CONFIRM  rec books steamed and a sharp book had moved the same way      (+0.5)
  REC ONLY    only rec books moved and the sharp books did not follow           (x0.5)
  KEY #       a spread moved onto or through a key number (NFL/CFB 3, 7...)     (+1)
  BUYBACK     both sides steamed; this side was hit last                        (+1)
  REVERSED    both sides steamed; this side was steamed back the other way      (x0.5)
Writes data/signals.json for the web page.
"""
import json
import os
import statistics
import time
from collections import defaultdict
from datetime import datetime, timezone

import tracker

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HIST_DIR = os.path.join(ROOT, "data", "history")
OUT = os.path.join(ROOT, "data", "signals.json")
MAIN = {"h2h", "spreads", "totals"}

MARKET_LABEL = {
    "h2h": "Moneyline", "spreads": "Spread", "totals": "Total",
}


def load(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def parse_iso(s):
    return int(datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp())


def market_label(mk):
    if mk in MARKET_LABEL:
        return MARKET_LABEL[mk]
    return mk.replace("player_", "").replace("batter_", "").replace("pitcher_", "Pitcher ").replace("_", " ").title()


def prob(price):
    if price is None:
        return None
    return 100 / (price + 100) if price > 0 else -price / (-price + 100)


def devig_power(probs):
    """Remove the book's margin with the power method: find k so the
    probabilities raised to k add up to 1. Unlike an even split, this puts
    more of the margin on the long shot, which matches how books price."""
    lo, hi = 0.5, 3.0
    for _ in range(60):
        k = (lo + hi) / 2
        if sum(p ** k for p in probs.values()) > 1:
            lo = k
        else:
            hi = k
    k = (lo + hi) / 2
    out = {o: p ** k for o, p in probs.items()}
    tot = sum(out.values())
    return {o: v / tot for o, v in out.items()}


def decimal(price):
    return 1 + (price / 100 if price > 0 else 100 / -price)


def at(series, t):
    r = None
    for x in series:
        if x[0] <= t:
            r = x
        else:
            break
    return r


class Ctx:
    def __init__(self, cfg, sport):
        self.cfg = cfg
        self.sg = cfg["signals"]
        self.sport = sport
        self.sharp = cfg["sharp_books"]
        self.rec = set(cfg["rec_books"])

    def point_unit(self, mk, point):
        if mk == "spreads":
            return self.sport.get("spread_unit", 0.5)
        if mk == "totals":
            return self.sport.get("total_unit", 0.5)
        return max(0.5, 0.04 * abs(point or 0))  # props: ~4% of the line, at least half a point

    def support(self, mk, outcome, a, b):
        """How far the move a -> b goes in favor of this outcome, in units (1 unit = notable)."""
        if a[1] is not None and b[1] is not None and a[1] != b[1]:
            d = b[1] - a[1]
            if mk == "spreads":
                s = -d          # -3 -> -3.5 or +3 -> +2.5: market likes this side more
            elif outcome == "Under":
                s = -d
            else:
                s = d           # Over / prop Over: number going up
            return s / self.point_unit(mk, a[1])
        pa, pb = prob(a[2]), prob(b[2])
        if pa is None or pb is None:
            return 0.0
        return (pb - pa) / self.sg["prob_unit"]


def fmt_pt(mk, p):
    if p is None:
        return ""
    if mk == "spreads":
        return f"{p:+g}"
    return f"{p:g}"


def fmt_px(p):
    return f"{p:+d}" if isinstance(p, int) else f"{p:+g}"


def selection(mk, outcome, desc, point):
    pt = fmt_pt(mk, point)
    if mk == "h2h":
        return f"{outcome} ML"
    if mk in MAIN:
        return f"{outcome} {pt}".strip()
    return f"{desc} {outcome} {pt}".strip()


def opposite(outcomes, name):
    others = [o for o in outcomes if o != name]
    return others[0] if len(others) == 1 else None


def analyze_event(ctx, eid, e, now, splits, picks, pulled_cards):
    sg = ctx.sg
    start = parse_iso(e["start"])
    if start <= now + 300:
        return
    groups = defaultdict(dict)  # (mk, desc) -> outcome -> {book: rec}
    for key, books in e["lines"].items():
        mk, outcome, desc = key.split("|", 2)
        groups[(mk, desc)][outcome] = books

    def pick(mk, desc, outcome):
        k = (eid, mk, desc, outcome)
        if k not in picks:
            picks[k] = {"score": 0.0, "tags": [], "details": []}
        return picks[k]

    def add(p, tag, score, detail):
        if tag not in p["tags"]:
            p["tags"].append(tag)
        p["score"] += score
        p["details"].append(detail)

    for (mk, desc), outs in groups.items():
        is_prop = mk not in MAIN
        latest_seen = max((r.get("seen", 0) for books in outs.values() for r in books.values()), default=0)

        def live(rec):
            return rec.get("seen", 0) >= latest_seen - 5 and "pulled" not in rec and rec["s"]

        # ---------- STEAM ----------
        window = sg["steam_window_min"] * 60
        min_books = sg["steam_min_books_props"] if is_prop else sg["steam_min_books"]
        steam_hits = {}
        for outcome, books in outs.items():
            times = sorted({x[0] for r in books.values() for x in r["s"]
                            if x[0] >= now - sg["lookback_hours"] * 3600})
            best = None
            for t in times:
                movers, against = [], 0
                for b, r in books.items():
                    a, c = at(r["s"], t - window), at(r["s"], t)
                    if not a or not c or c[0] <= t - window:
                        continue
                    u = ctx.support(mk, outcome, a, c)
                    first = next(x[0] for x in r["s"] if x[0] > t - window)
                    if u >= 1:
                        movers.append((b, u, first, a, c))
                    elif u <= -1:
                        against += 1
                if len(movers) >= min_books and against == 0:
                    if not best or len(movers) >= len(best[1]):
                        best = (t, movers)
            if best:
                steam_hits[outcome] = best

        # Two-way market where both sides steamed: the later move is the one that
        # stuck (often sharps "buying back" after moving the line the other way).
        later = None
        if len(steam_hits) == 2:
            later = max(steam_hits, key=lambda o: steam_hits[o][0])

        for outcome, (t, movers) in steam_hits.items():
            books = outs[outcome]
            sharp_t = [m[2] for m in movers if m[0] in ctx.sharp]
            rec_t = [m[2] for m in movers if m[0] in ctx.rec]
            sharp_first = bool(sharp_t) and (not rec_t or min(sharp_t) < min(rec_t))
            ago = (now - t) / 3600
            score = 3 + 0.5 * (len(movers) - min_books) + (1 if sharp_first else 0)
            if ago > 3:
                score *= 0.5
            checks = []  # (tag, detail) shown with the steam
            rec_only = False

            # 1. HELD / FADED: is the line still where the steam took it?
            left = [ctx.support(mk, outcome, m[3], books[m[0]]["s"][-1])
                    for m in movers if live(books[m[0]])]
            hold = statistics.median(left) if left else None
            if hold is not None and hold < sg.get("faded_units", 0.5):
                score *= 0.4
                checks.append(("FADED", f"Trap check: line drifted back ({hold:.1f} units of the move left)"))
            elif hold is not None and ago >= sg.get("hold_min_hours", 1) and hold >= 1:
                score += 1
                checks.append(("HELD", f"Move has held for {ago:.1f}h"))

            # 2. SHARP CONFIRM / REC ONLY: did the sharp books go the same way?
            if not sharp_t:
                su = [ctx.support(mk, outcome, books[sb]["s"][0], books[sb]["s"][-1])
                      for sb in ctx.sharp if sb in books and live(books[sb])]
                if su and max(su) >= 0.5:
                    score += 0.5
                    checks.append(("SHARP CONFIRM", "Sharp book had already moved this way"))
                elif su:
                    score *= 0.5
                    rec_only = True
                    checks.append(("REC ONLY", "Trap check: only rec books moved; sharp books did not follow "
                                               "(often risk balancing, not information)"))

            # 3. KEY #: spread moved onto or through a key number
            a, c = movers[0][3], movers[0][4]
            keys = ctx.sport.get("key_numbers") or []
            if mk == "spreads" and keys and a[1] is not None and c[1] is not None and a[1] != c[1]:
                lo, hi = sorted((abs(a[1]), abs(c[1])))
                crossed = [k for k in keys if lo <= k <= hi]
                if crossed:
                    score += 1
                    checks.append(("KEY #", f"Moved through key number {', '.join(f'{k:g}' for k in crossed)}"))

            # 4. BUYBACK / REVERSED: both sides of the market steamed
            if later:
                if outcome == later and not rec_only:
                    score += 1
                    checks.append(("BUYBACK", "Line was steamed the other way first, then hit back to this side"))
                elif outcome != later:
                    score *= 0.5
                    checks.append(("REVERSED", "Trap check: this move was later steamed back the other way"))

            p = pick(mk, desc, outcome)
            frm = fmt_pt(mk, a[1]) if a[1] != c[1] else fmt_px(a[2])
            to = fmt_pt(mk, c[1]) if a[1] != c[1] else fmt_px(c[2])
            add(p, "STEAM", score,
                f"Steam: {len(movers)} books moved {frm} → {to} within {sg['steam_window_min']} min "
                f"({', '.join(m[0] for m in movers)}), {ago:.1f}h ago")
            if sharp_first:
                add(p, "SHARP FIRST", 0, "Sharp book moved before the rec books")
            for tag, detail in checks:
                add(p, tag, 0, detail)

        # ---------- OPEN -> NOW consensus move ----------
        moves = {}
        for outcome, books in outs.items():
            us = [ctx.support(mk, outcome, r["s"][0], r["s"][-1]) for r in books.values() if live(r)]
            if us:
                moves[outcome] = statistics.median(us)

        if not is_prop and len(outs) == 2:
            # who is the public on?
            pub = None
            sp = [s for s in splits if s.get("market") == mk and
                  any(s.get("event", "").lower() in (e.get(x) or "").lower() for x in ("home", "away"))]
            for s in sp:
                if s.get("bets_pct", 0) >= sg["public_pct_threshold"] and s.get("side") in outs:
                    pub = (s["side"], True, s)
                gap = s.get("money_pct", 0) - s.get("bets_pct", 0)
                if s.get("side") in outs and gap >= sg["money_vs_tickets_gap"]:
                    add(pick(mk, desc, s["side"]), "$>TIX", 2,
                        f"Money {s['money_pct']}% vs tickets {s['bets_pct']}% on {s['side']}")
            if not pub:
                if mk == "totals":
                    fav = "Over" if "Over" in outs else None
                else:
                    opens = {}
                    for o, books in outs.items():
                        firsts = [r["s"][0] for r in books.values() if r["s"]]
                        if mk == "spreads":
                            pts = [f[1] for f in firsts if f[1] is not None]
                            opens[o] = -statistics.median(pts) if pts else None
                        else:
                            ps = [prob(f[2]) for f in firsts if f[2] is not None]
                            opens[o] = statistics.median(ps) if ps else None
                    valid = {o: v for o, v in opens.items() if v is not None}
                    fav = max(valid, key=valid.get) if len(valid) == 2 and len(set(valid.values())) == 2 else None
                if fav:
                    pub = (fav, False, None)
            if pub and pub[0] in moves and moves[pub[0]] <= -sg["rlm_units"]:
                other = opposite(list(outs), pub[0])
                if other:
                    p = pick(mk, desc, other)
                    if pub[1]:
                        add(p, "RLM", 3, f"Reverse line move: {pub[2]['bets_pct']}% of bets on {pub[0]}, "
                                         f"line moved toward {other}")
                    else:
                        add(p, "RLM*", 1.5, f"Line moved off the likely public side ({pub[0]}) toward {other}")

        if is_prop:
            for outcome, u in moves.items():
                if u >= sg["prop_move_units"]:
                    books = outs[outcome]
                    any_r = next(r for r in books.values() if live(r))
                    add(pick(mk, desc, outcome), "PROP MOVE", 2,
                        f"Moved {fmt_pt(mk, any_r['s'][0][1])} → {fmt_pt(mk, any_r['s'][-1][1])} since first seen "
                        f"(median {u:.1f} units across books)")

        # ---------- SHARP vs REC gap ----------
        fair = {}
        ref_name = None
        for sb in ctx.sharp:
            cur = {o: books[sb]["s"][-1] for o, books in outs.items() if sb in books and live(books[sb])}
            if len(cur) == len(outs) and len(cur) >= 2:
                fp = devig_power({o: prob(x[2]) for o, x in cur.items()})
                fair = {o: (cur[o][1], fp[o]) for o in cur}
                ref_name = sb
                break
        for outcome, books in outs.items():
            best_gap = None
            if fair:
                sp_pt, fp = fair[outcome]
                for b, r in books.items():
                    if b not in ctx.rec or not live(r):
                        continue
                    pt, px = r["s"][-1][1], r["s"][-1][2]
                    if px > sg.get("stale_max_odds", 400):
                        continue  # long shots: fair-price error is bigger than the edge
                    if pt == sp_pt:
                        ev = (fp * decimal(px) - 1) * 100
                        if ev >= sg["min_ev_pct"] and (not best_gap or ev > best_gap[0]):
                            best_gap = (ev, f"{b} {fmt_pt(mk, pt)} {fmt_px(px)} is +{ev:.1f}% EV vs {ref_name} fair line")
                    elif pt is not None and sp_pt is not None and px >= -130:
                        u = ctx.support(mk, outcome, [0, pt, px], [0, sp_pt, px])  # >0: rec number is better for bettor
                        if u >= sg["gap_units"]:
                            ev_eq = u * 1.5
                            if not best_gap or ev_eq > best_gap[0]:
                                best_gap = (ev_eq, f"{b} hangs {fmt_pt(mk, pt)} while {ref_name} is {fmt_pt(mk, sp_pt)}")
                if best_gap:
                    add(pick(mk, desc, outcome), "STALE", 1 + min(best_gap[0] / 2, 2), best_gap[1])
            elif is_prop:
                pts = [r["s"][-1][1] for r in books.values() if live(r) and r["s"][-1][1] is not None]
                if len(pts) >= 3:
                    med = statistics.median(pts)
                    for b, r in books.items():
                        if not live(r) or r["s"][-1][1] is None or r["s"][-1][2] < -130:
                            continue
                        u = ctx.support(mk, outcome, [0, r["s"][-1][1], 0], [0, med, 0])
                        if u >= sg["gap_units"] and (not best_gap or u > best_gap[0]):
                            best_gap = (u, f"{b} {fmt_pt(mk, r['s'][-1][1])} vs market median {med:g}")
                    if best_gap:
                        add(pick(mk, desc, outcome), "OUTLIER", 1.5, best_gap[1])

        # ---------- OFF BOARD ----------
        if is_prop:
            pulled_books = {b for books in outs.values() for b, r in books.items()
                            if r.get("pulled") and r["pulled"] >= now - sg["pulled_recent_hours"] * 3600}
            had = {b for books in outs.values() for b in books}
            if pulled_books and (len(pulled_books) >= 2 or pulled_books == had):
                when = max(r["pulled"] for books in outs.values() for r in books.values() if r.get("pulled"))
                pulled_cards[(eid, desc)].append({
                    "market": market_label(mk), "books": sorted(pulled_books), "at": when})

    # attach display info for this event's picks
    for (pe, mk, desc, outcome), p in picks.items():
        if pe != eid or "event" in p:
            continue
        books = groups[(mk, desc)][outcome]
        ls = max((r.get("seen", 0) for bk in groups[(mk, desc)].values() for r in bk.values()), default=0)
        lv = [(b, r["s"][-1]) for b, r in books.items()
              if r["s"] and "pulled" not in r and r.get("seen", 0) >= ls - 5]
        opens = [r["s"][0] for r in books.values() if r["s"]]
        pts = [x[1] for _, x in lv if x[1] is not None]
        cur_pt = statistics.median(pts) if pts else None
        open_pts = [x[1] for x in opens if x[1] is not None]
        open_pt = statistics.median(open_pts) if open_pts else None
        best = None
        bettable = [(b, x) for b, x in lv if b in ctx.rec] or lv  # prefer books you can bet in the US
        for b, x in bettable:
            key = (-ctx.support(mk, outcome, [0, cur_pt, x[2]], [0, x[1], x[2]]) if x[1] is not None else 0, -prob(x[2]))
            if not best or key > best[0]:
                best = (key, b, x)
        p.update({
            "id": f"{eid}|{mk}|{desc}|{outcome}", "sport": ctx.sport["key"], "mk": mk, "desc": desc,
            "outcome": outcome, "home": e["home"], "away": e["away"],
            "pick_logged": selection(mk, outcome, desc, best[2][1]) if best else None,
            "event": f"{e['away']} @ {e['home']}", "start": e["start"], "league": ctx.sport["label"],
            "market": market_label(mk), "prop": mk not in MAIN, "pick": selection(mk, outcome, desc, cur_pt),
            "open": fmt_pt(mk, open_pt) if mk != "h2h" else fmt_px(opens[0][2]) if opens else "",
            "now": fmt_pt(mk, cur_pt) if mk != "h2h" else (fmt_px(best[2][2]) if best else ""),
            "best": {"book": best[1], "line": f"{fmt_pt(mk, best[2][1])} {fmt_px(best[2][2])}".strip(),
                     "point": best[2][1], "price": best[2][2]} if best else None,
        })


def main():
    cfg = load(os.path.join(ROOT, "config.json"), {})
    state = load(os.path.join(HIST_DIR, "_state.json"), {})
    splits = load(os.path.join(ROOT, "data", "public_splits.json"), [])
    now = int(time.time())
    out_picks, out_pulled = [], []
    for sp in cfg["sports"]:
        hist = load(os.path.join(HIST_DIR, f"{sp['key']}.json"), {"events": {}})
        ctx = Ctx(cfg, sp)
        for eid, e in hist["events"].items():
            if not e.get("start") or not e.get("home"):
                continue
            picks, pulled = {}, defaultdict(list)
            analyze_event(ctx, eid, e, now, splits, picks, pulled)
            for p in picks.values():
                if "event" in p and p["score"] >= cfg["signals"]["min_score"]:
                    p["score"] = round(p["score"], 1)
                    out_picks.append(p)
            for (_, player), items in pulled.items():
                out_pulled.append({"event": f"{e['away']} @ {e['home']}", "start": e["start"],
                                   "league": sp["label"], "player": player, "items": items,
                                   "at": max(i["at"] for i in items)})
    out_picks.sort(key=lambda p: -p["score"])
    out_pulled.sort(key=lambda p: -p["at"])
    result = {
        "generated": now,
        "credits_remaining": state.get("credits_remaining"),
        "credits_spent_last_run": state.get("credits_spent_last_run"),
        "has_key": state.get("last_run") is not None,
        "splits_loaded": len(splits),
        "picks": out_picks,
        "pulled": out_pulled,
        "tracker": tracker.public_copy(),
    }
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w") as f:
        json.dump(result, f, indent=1)
    print(f"{len(out_picks)} signals, {len(out_pulled)} pulled props")
    return result


if __name__ == "__main__":
    main()
