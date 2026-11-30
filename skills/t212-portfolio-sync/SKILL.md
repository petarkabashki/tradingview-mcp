---
name: t212-portfolio-sync
description: Read pending limit/stop orders and positions from the signed-in Trading 212 web app (or CSV exports), mirror them into one paged TradingView layout with a watchlist and level lines, and track them against live prices. Use when the user asks to extract, store, sync or monitor Trading 212 orders or positions, asks whether an order is close or has filled, adds or changes a Trading 212 export, asks to flip pages or change page size, asks to see prices outside US hours or manage feeds and providers, asks to update entry lines or the positions list, asks about unrealized profit and loss, returns or portfolio weights, or asks what is being managed in TradingView.
---

# Trading 212 Portfolio Sync

Paths here are relative to the repository root, two directories above this skill's
real location (resolve links first). Run commands from there.

You keep TradingView in step with the user's Trading 212 orders and positions. The Python tool in `portfolio/` reads a web snapshot or the CSV exports. The `tv portfolio` commands do the TradingView writes.

The loop is: snapshot (step A) → import (step B) → sync to TradingView (steps 1 to 6) → monitor (step C).

## What it manages

| Artefact | Default | Notes |
|----------|---------|-------|
| Layout | `T212 Positions` | One layout. Held and ordered instruments fill pages of 4 or 8 charts, and a page flip swaps the symbols in place |
| Watchlist | `t212-positions` | Every open position and pending order; made the active list in the layout |
| Feed watchlists | `t212-overnight`, `t212-perps` | The same positions on another provider, plus `ES1!` and `NQ1!` |
| Level lines | Private Pine indicator `T212 Entries`. Entry: green, width 4, dashed. Orders: solid, width 2; buy limit orange, sell limit red, stops purple | On every pane in use, so any held or ordered symbol shows its lines, however it was picked. Labels give price, quantity, distance and, with two accounts, the account. Each order level has an alert condition; no alert is created |
| Notes | `<ingest>/tradingview-notes.md` | Assets, ids, pages, feeds and line style; rewritten on every sync |

Files in the ingest folder:

- `inbox/*.txt`: snapshot parts as saved from the browser.
- `t212-live.json`: the latest snapshot of each account. `snapshots/` keeps each one, and `t212-events.log` what changed between them.
- `t212-monitor-state.json`: the statuses `monitor --changes` last reported.
- `*.csv`: the Trading 212 exports. Overlapping exports are fine, rows are deduplicated by `ID`.
- `.t212-tv-state.json`: the ids of what the tool owns, plus the last feed check and page size. It only touches these.
- `t212-plan.json`: the last plan, including the generated Pine source with the levels.
- `tradingview-notes.md`: the notes.
- `symbol-map.toml` (optional): your overrides from ISIN or ticker to TradingView symbol.
- `feeds.toml` (optional): your feeds and pinned symbols.

The ingest folder holds personal trade data. Never commit it, and never copy it into the repo.

## Step A: Snapshot Trading 212

Pending orders are only in the app, not in the CSV exports. Read them from the user's signed-in browser with any tool that can run JavaScript in a tab (in Claude Code, `javascript_tool` from claude-in-chrome).

Without such a tool, ask the user to do it: on the signed-in tab, open the developer console, run the whole of `portfolio/browser/t212_snapshot.js`, run `copy(window.__t212snap.join('\n'))`, and save the clipboard to `<folder>/inbox/<account>.txt`. Then go to step B.

1. Open a new tab on `https://app.trading212.com`. If it asks for a sign-in, stop and ask the user to sign in. Never enter credentials.
2. Take a screenshot and note which account shows at the top left.
3. Run the whole of `portfolio/browser/t212_snapshot.js` in that tab. It returns part 1, headed `T212SNAP 1/<n>`. Fetch the others with `window.__t212snap[1]`, `[2]` and so on.
4. Write every part exactly as returned to `<folder>/inbox/<account>.txt`. A checksum refuses a part that was copied wrong or left out.
5. For another account, open the account switcher at the top left, pick it, then run `await window.__t212take()` and repeat from step 4. Snapshot Invest and Stocks ISA. The CFD account is not supported.
6. Switch back to the account that showed first, and close the tab.

The script only selects rows. Never click buy, sell, edit or cancel, and never place or change an order from this skill. Do not drive Trading 212 through a CDP debug port.

## Step B: Import

```bash
uv run --project portfolio t212-tv --ingest <folder> live import <folder>/inbox/*.txt
uv run --project portfolio t212-tv --ingest <folder> live show
```

Import reports what changed since the last snapshot: new orders, `order likely filled` (the order went and the share count moved to match), `order gone: cancelled, replaced or expired`, and position changes. Pass those on in the words used: "likely" is an inference.

Import stores nothing if any snapshot fails. It refuses order wording it does not know (such as stop-limit or an order by value), money reserved with no order rows, and positions that do not add up to the account's investments total. Report the message; do not edit a snapshot to get past it.

Once a snapshot exists, the later commands use snapshots, not CSVs. `--source csv` (before the subcommand) switches back.

## Step 1: Check the connection

```bash
node src/cli/index.js status
```

TradingView Desktop needs a debug port. The default is 9222; a browser may already hold it, so check that `status` shows a TradingView chart. For another port, start the app with `--remote-debugging-port=9223` (`/snap/bin/tradingview` for the snap) and set `TV_CDP_PORT=9223` on every command here. Do not use `tv_launch` with its default `kill_existing`: that closes their running app.

## Step 2: Review the positions

```bash
uv run --project portfolio t212-tv --ingest <folder> positions
```

Stop and tell the user if this fails. With CSV exports, it refuses an action type it does not recognise and a sale of more shares than the exports show as held, because guessing there would put lines at the wrong price. The usual cause of the second one is an export that starts after the first purchase, so ask for a longer export.

## Step 3: Preview, then sync

```bash
uv run --project portfolio t212-tv --ingest <folder> plan
uv run --project portfolio t212-tv --ingest <folder> sync
```

`plan` resolves symbols and writes the plan without changing TradingView. If a symbol cannot be resolved, add it to `symbol-map.toml`, for example:

```toml
[symbols]
US0378331005 = "NASDAQ:AAPL"
```

`sync` is idempotent. It saves `T212 Entries` when the prices changed, puts the indicator on every pane, and removes any drawn entry line left by an earlier version. It leaves the layout on page 1. Options, which go before the subcommand:

- `--page-size N`: charts per page, 4 or 8 in normal use. Defaults to 8, the Premium limit. It sticks until changed.
- `--layout NAME`, `--watchlist NAME`: use other names.
- `--no-activate`: leave the active watchlist alone.

## Step 4: Flip pages

```bash
uv run --project portfolio t212-tv --ingest <folder> page next
uv run --project portfolio t212-tv --ingest <folder> page prev
uv run --project portfolio t212-tv --ingest <folder> page 2
uv run --project portfolio t212-tv --ingest <folder> --page-size 4 page 1
```

`next` and `prev` wrap around. Each page puts its positions in the grid and adds the indicator to any pane that lacks it, so a page heals itself. The result lists the entries on the page.

Grids fill column by column on an 8-chart page, so read a pane's symbol from the output and not from its position on screen.

From an agent, `portfolio_page` does the same with a `plan_path`, `page` and optional `feed`. Pass the page as a number, `next`, `prev` or `current`.

## Step 5: See prices outside US hours

A feed shows the same positions from another provider. Switch with `--feed`, and the feed stays on while you flip pages:

```bash
uv run --project portfolio t212-tv --ingest <folder> page --feed boats
uv run --project portfolio t212-tv --ingest <folder> page next
uv run --project portfolio t212-tv --ingest <folder> page --feed primary
```

| Feed | Symbols | Hours | Use |
|------|---------|-------|-----|
| `primary` | The listing, such as `NASDAQ:AAPL` | US sessions | The real price |
| `boats` | `BOATS:AAPL` | Overnight, 24/5 | Real US share trades, but thin |
| `perp` | `BINANCE:AAPLUSDT.P`, then `BINANCE:AAPLXUSDT.P` | 24/7 | A crypto perpetual tracking the stock, for reference only |

Tell the user what a feed is not:

- A perpetual trades on Binance and is quoted in USDT. It can drift from the stock and it is not tradable on Trading 212.
- BOATS is thin and closed at weekends, so a weekend price is Friday's.
- An entry line is the same on every feed. It is the Trading 212 average cost, not a price on that venue.

Manage feeds with these:

```bash
uv run --project portfolio t212-tv --ingest <folder> feed list
uv run --project portfolio t212-tv --ingest <folder> feed check [NAME]
uv run --project portfolio t212-tv --ingest <folder> feed add okx --pattern 'OKX:{ticker}USDT.P' --extra CME_MINI:ES1!
uv run --project portfolio t212-tv --ingest <folder> feed remove okx
uv run --project portfolio t212-tv --ingest <folder> feed pin perp BRK.B BINANCE:BRKBUSDT.P
uv run --project portfolio t212-tv --ingest <folder> feed pin perp BRK.B
```

`feed add` on a built-in feed changes its patterns and keeps the rest. `feed remove` on a built-in feed switches it off. `feed pin` with no symbol clears the pin. Run `sync` after any change to put it into TradingView.

`feed check` tests each candidate symbol against the listing's price:

| Status | Meaning |
|--------|---------|
| `verified` | The price is within 15% of the listing and the quote currency fits |
| `listed` | The venue lists the company, but TradingView gave no price to compare |
| `pinned` | The user set it; nothing was checked |
| `missing` | Nothing passed. The page shows the primary symbol for that position and says so |

Never relax this check to fill a gap. Tickers collide across asset classes: `STXUSDT.P` is the Stacks token at a fraction of Seagate's price, and the price test is what refuses it. Pin the right symbol instead.

## Step 6: Verify

```bash
uv run --project portfolio t212-tv --ingest <folder> verify --reload
```

`--reload` reloads the layout's tab first, so a pass shows the indicator survived on the server and not only in the page. On each pane it reads the lines the indicator drew and compares them with the plan's levels; a spare pane must not run the indicator. A level far from the current price can be off screen on a zoomed-in pane even though it passed. Every page is flipped through and your view is put back. Report any `problems` to the user as they are. For a visual check, bring the layout forward and take a screenshot:

```bash
node src/cli/index.js tab switch <index>
node src/cli/index.js screenshot -r full -o <name>
```

`screenshots/` is ignored by git. Keep it that way: these images show the user's positions.

## Step 7: Unrealized P&L

```bash
uv run --project portfolio t212-tv --ingest <folder> pnl                 # table, primary listings
uv run --project portfolio t212-tv --ingest <folder> pnl --feed perp     # out-of-hours prices
uv run --project portfolio t212-tv --ingest <folder> pnl --base GBP      # totals and weights in GBP
uv run --project portfolio t212-tv --ingest <folder> pnl --json --save   # JSON, also kept as t212-pnl.json
```

Or call the `portfolio_pnl` MCP tool with `ingest`, and optionally `feed`, `base` and `prices`. Prices come from TradingView's scanner, so this needs no chart and writes nothing to TradingView. It does need network access, so run it outside the sandbox.

Each row reports:

| Column | Meaning |
|--------|---------|
| P&L | `shares × price − cost`, in the position's currency |
| P&L % | P&L over that position's cost |
| Weight % | Market value over the portfolio's market value: the share of the portfolio |
| Contrib % | P&L over the portfolio's total cost. These add up to the total return |

A feed price is tried first and the primary listing after it, so BOATS, which has no scanner prices, falls back to the primary listing. The `source` field in the JSON says which symbol priced each row. A quote in another currency, such as USDT on a perpetual, is skipped rather than mixed in. `--price TICKER=PRICE` sets a price by hand. Exit code 2, or `partial: true` from the tool, means some positions had no price. They are listed in `missing` and left out of the totals and weights, so say so when you report.

When reporting, include the caveat: these are price returns. Cost is shares × trade price from the exports. Trading 212's FX conversion fees, and FX moves since buying, are not included, so the figures differ from the app's return on a GBP account. `--base` converts cost and value at today's rate. The P&L output stays in the ingest folder; never commit it.

## Step C: Monitor orders and positions

```bash
uv run --project portfolio t212-tv --ingest <folder> monitor                        # orders and positions now
uv run --project portfolio t212-tv --ingest <folder> monitor --near 5               # flag orders within 5%
uv run --project portfolio t212-tv --ingest <folder> monitor --changes              # only what changed since the last --changes run
uv run --project portfolio t212-tv --ingest <folder> monitor --watch 60 --changes   # keep watching; at least 15 seconds
uv run --project portfolio t212-tv --ingest <folder> monitor --json
```

It needs network access and no chart. Exit code 2 means something had no price.

| Status | Meaning |
|--------|---------|
| `REACHED` | The last price is at or past the order's price |
| `TOUCHED` | The session's low or high passed it; the price has since come back |
| `NEAR` | Within `--near` percent (default 3) |
| `waiting` | Further away |

The percentage is the move still needed. A high or low traded wholly before the snapshot is ignored, since the order was still pending afterwards. A caveat in brackets says when that cannot be told.

When reporting:

- A reached level does not prove a fill. Take a new snapshot (steps A and B) to find out.
- Prices are the listing's. US listings are typically 15 minutes delayed without a real-time subscription, shown as `[delayed 15m]`. The `perp` column is a crypto perpetual: live around the clock, for reference only, and it cannot fill the order.
- The monitor knows only the last snapshot. An order placed or cancelled since is not in it; a snapshot over 24 hours old is marked `STALE`.

To follow it from an agent session, use `/loop` with `monitor --changes` and report only when it prints something. After a level is reached, offer to take a new snapshot and sync. Creating TradingView price alerts, or any unattended refresh, needs the user's go-ahead first.

For price alerts that fire with nothing running, API refresh, trade history and order changes, see `skills/t212-account/SKILL.md`.

## Rules

- Only write through `t212-tv` or `tv portfolio`. Each `tv` call attaches to whichever chart tab comes first, so a loop of `tv draw` or `tv symbol` calls can land on the wrong layout. `apply` and `page` run in one process and confirm the layout's id and name before each write.
- Leave the user's other layouts, watchlists, drawings and Pine scripts alone.
- Save `T212 Entries` only through `sync`. `pine_set_source`, `pine_new` and `pine_open` replace the editor's text but leave it bound to the script that was open, so a save after them overwrites that script. `pine.saveNamed` checks the binding, and stops if the editor holds unsaved work.
- `tab_close` closes whichever tab the tab bar shows as active. Before closing, read `shell_tabs` from `tab_list` and confirm that is the tab you mean. `tab_switch` returns `shell_active: null` when it could not match the tab bar, for example when a layout is open twice: stop there.
- Never click an upgrade or purchase prompt. TradingView silently refuses a grid above the plan's limit and shows an upsell; the tool reports this as a grid error, and the answer is a lower `--page-size`.

## Known limits

- The indicator shows the levels from the last `sync`. A new order or position, or a changed price, has no correct line until `sync` runs. A closed position or finished order loses its line on that sync.
- Studies belong to a pane. `sync` covers the panes one page uses, and removes the indicator from spare panes of that grid. Panes opened by a bigger grid, or charts in other layouts, have no line until a page or sync has shown them with the indicator.
- A listing matches on ticker and currency, so a foreign listing of the same ticker gets no line. A feed with another ticker, such as a perpetual, matches on its ticker alone.
- A drawn line from an earlier version is removed when its pane shows its symbol. `sync` covers the current page size and feeds; one left by another page size goes when a page next shows it.
- A page does not change the active watchlist. Pick `t212-overnight` or `t212-perps` in the watchlist panel to see those prices listed.
- TradingView's 24h session toggle is a per-chart setting on intraday timeframes. The tool does not set it.
- TradingView may report another feed for a symbol, such as `BATS:AMAT` for `NASDAQ:AMAT`, or `BOATS_LS:AMAT` for `BOATS:AMAT`. On a primary page these are compared by ticker. On a feed page the exchange must match too.
