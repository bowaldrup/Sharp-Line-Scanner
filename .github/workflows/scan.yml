name: Scan lines

on:
  schedule:
    - cron: 3,18,33,48 * * * *
  workflow_dispatch:
  push:
    branches: [main]

permissions:
  contents: read
  pages: write
  id-token: write

concurrency:
  group: scan
  cancel-in-progress: false

jobs:
  scan:
    runs-on: ubuntu-latest
    environment:
      name: github-pages
      url: ${{ steps.deploy.outputs.page_url }}
    steps:
      - uses: actions/checkout@v4

      - uses: actions/setup-python@v5
        with:
          python-version: 3.12

      - name: Restore line history
        uses: actions/cache/restore@v4
        with:
          path: data/history
          key: history-${{ github.run_id }}-${{ github.run_attempt }}
          restore-keys: history-

      - name: Pull odds snapshot
        env:
          ODDS_API_KEY: ${{ secrets.ODDS_API_KEY }}
        run: python scripts/scanner.py

      - name: Save line history
        if: always()
        uses: actions/cache/save@v4
        with:
          path: data/history
          key: history-${{ github.run_id }}-${{ github.run_attempt }}

      - name: Build signals
        run: python scripts/signals.py

      - name: Assemble site
        run: |
          mkdir -p _site/data
          cp index.html _site/
          cp data/signals.json _site/data/

      - uses: actions/upload-pages-artifact@v3
        with:
          path: _site

      - id: deploy
        uses: actions/deploy-pages@v4
