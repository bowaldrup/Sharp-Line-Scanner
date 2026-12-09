# Sharp Line Scanner

Flags "insider" line moves across NFL, CFB, NBA, CBB, NHL, MLB and soccer: moneylines, spreads, totals and player props.

Every 15 minutes a GitHub Action pulls odds from **The Odds API** for 3 sharp books (Pinnacle, BetOnline, LowVig) and 7 rec books (DraftKings, FanDuel, BetMGM, Caesars, ESPN BET, Fanatics, BetRivers). It saves the line history and scores each side. The results go to the web page on GitHub Pages.

## Signals

| Tag | What it means | Points |
|---|---|---|
| STEAM | 3+ books (2+ for props) move the same line the same way within 45 min | 3 + 0.5 per extra book |
| SHARP FIRST | A sharp book moved before the rec books in that steam | +1 |
| RLM | Line moved against the side with 60%+ of bets (needs `data/public_splits.json`) | 3 |
| RLM* | Proxy RLM when no splits are loaded: line moved off the favorite or the over | 1.5 |
| $>TIX | Money % is 15+ points above ticket % on a side (needs splits) | 2 |
| STALE | A rec book still beats the sharp book's no-vig fair price (2%+ EV) or number | 1–3 |
| OUTLIER | One book's prop number is far off the market median (when no sharp prop is posted) | 1.5 |
| PROP MOVE | A prop number moved about 2+ units since first seen | 2 |
| OFF BOARD | Books pulled a player's prop before the game (often injury or lineup news) | own card |

Steam that happened more than 3 hours ago counts for half. Picks with a score below 2 are hidden. The cut-offs are in `config.json`.

## Setup (one time)

1. Get a key at the-odds-api.com.
2. In this repo, go to **Settings → Secrets and variables → Actions → New repository secret**. Name it `ODDS_API_KEY` and paste the key as the value.
3. Go to **Settings → Pages**. Under **Source**, choose **GitHub Actions**.
4. Go to **Actions → Scan lines → Run workflow**. The page is live at `https://<you>.github.io/Sharp-Line-Scanner/`.

Line moves only show up after the scanner has a few snapshots. Expect real signals about an hour after the first run.

## Credits

Each game-line pull costs 3 credits per sport that has games in the next 36 hours. Each prop pull costs 1 credit per prop market per game. With the defaults (game lines every 30 min, props every 2 hours), a busy day uses about 1,500–2,500 credits. That's roughly 50k–70k a month, which fits the 100k plan. The free 500-credit tier only covers testing. To use fewer credits, raise `main_interval_min` and `props_interval_min`, or remove sports or prop markets in `config.json`. Prop pulls stop below 3,000 credits left, and all pulls stop below 300.

## Public betting splits (optional, makes RLM real)

The Odds API doesn't provide bet or money percentages. To use real splits, commit `data/public_splits.json`:

```json
[
  {"event": "Celtics", "market": "spreads", "side": "Boston Celtics", "bets_pct": 74, "money_pct": 41},
  {"event": "Celtics", "market": "totals", "side": "Over", "bets_pct": 68, "money_pct": 52}
]
```

`event` is any part of either team's name. `side` is the team name exactly as the books list it, or Over/Under. `market` is `h2h`, `spreads` or `totals`.

## Files

- `scripts/scanner.py`: pulls odds and stores the history (kept in the Actions cache, not committed)
- `scripts/signals.py`: scores the signals and writes `data/signals.json`
- `index.html`: the phone-friendly page
- `tests/make_demo.py`: builds fake history that triggers every signal (`python tests/make_demo.py && python scripts/signals.py`)

GitHub turns off scheduled workflows after 60 days with no commits. If that happens, push any small change.

These are market signals, not guarantees.
