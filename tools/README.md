# Desk Board — generator tools

`build_board.py` rebuilds Jay's News Portal (the LED Ticker Board) as a
single `index.html`: Google News RSS per desk, StockTwits trending, and
Open-Meteo weather for Tallahassee.

- `watchlist.json` — the 10 desks, verbatim from the Dec 23, 2026 build.
- `state/` — per-desk fallback content + last weather. The GitHub Action
  commits refreshed state back to `main` after each run so a failed feed
  falls back to the previous good content instead of going blank.

Runs: the "Update news board" Action in `.github/workflows/` rebuilds
every 10 minutes on GitHub's runners and publishes to `gh-pages`
(https://dattaconsulting.github.io/desk-board-live/). Editing anything
under `tools/**` also triggers a rebuild.
