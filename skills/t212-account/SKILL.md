---
name: t212-account
description: Work with a Trading 212 account through its API - refresh pending orders and positions, download and refresh the local trade history, export it for pricing against other sources, set TradingView price alerts on pending orders, and hand the user the commands to place, move or cancel limit orders. Use for "download my T212 history", "refresh my orders", "alert me on my limits", or "move my limit order".
---

# Trading 212 account

Paths here are relative to the repository root, two directories above this skill's
real location (resolve links first). Run commands from there.

Run everything through `scripts/t212.sh` from the repo root (`scripts/t212.sh help`).
It keeps data in `../ingest` (`T212_INGEST`) and uses CDP port 9223 (`TV_CDP_PORT`).
For web snapshots and chart sync, see `skills/t212-portfolio-sync/SKILL.md`.

## Orders: the user runs these, never you

`t212-order` changes real orders. Never run `buy`, `sell`, `move` or `cancel`, on
live or demo, and never get around its terminal and agent checks (unsetting
variables, faking a terminal, calling the API or `trade.py` yourself). Do not type
a confirmation phrase for the user.

When asked to change an order, give the command to run in their own terminal, one
per line with nothing else on the line, and say what it will ask:

```
scripts/t212.sh order list --env live
scripts/t212.sh order move ORDER_ID NEW_PRICE --env live
```

- `buy|sell TICKER QUANTITY PRICE --validity day|gtc --env live`
- `move ID PRICE [--quantity N]` cancels and then places a new order: the API has
  no modify request, so there is a gap, and the new order can be refused.
  It places nothing unless its own cancel was accepted and the history shows the
  order cancelled; shares filled meanwhile come off the new order. When it can
  say how to restore the old order it prints the command: pass that to the user.
- `cancel ID`
- Prices are in the instrument's currency (pence for GBX).
- `--env demo` is paper money and needs demo keys.
- If a result is `UNKNOWN`, tell the user not to repeat the command; check
  `order list` and the app first.

After they run one: refresh, then update TradingView (below).

## API keys

The user creates keys in the Trading 212 app (Invest and Stocks ISA only), and
types them into their own terminal. Never ask for a key in chat, read or print a
file in `~/.config/t212-tv`, or enter one yourself.

```
scripts/t212.sh keys add isa --account "STOCKS ISA"
scripts/t212.sh keys check
```

Read key permissions: account data, portfolio, orders (read), history (orders,
dividends, transactions) and instrument metadata. No order execution. Add
`--kind trade` for a separate key that can execute orders; without a stored one,
`t212-order` asks for it at each run. A `T212_MAX_ORDER_VALUE=` line in a trade key
file (the user adds it) refuses larger orders, in the instrument's currency.

Use the account name exactly as the web app shows it, so API and snapshot data
describe one account rather than two.

## Refresh orders and positions

```
scripts/t212.sh refresh
scripts/t212.sh monitor
```

Without a key, take a web snapshot instead (portfolio sync skill, steps A and B).
`refresh` stops, changing nothing, on order types it does not support (market,
stop-limit, or by value).

## History

```
scripts/t212.sh history import
scripts/t212.sh history sync
scripts/t212.sh history summary
scripts/t212.sh history trades --ticker AAPL --last 20
scripts/t212.sh history export
```

- `import` reads CSV exports from the ingest folder and works without a key.
- `sync` fetches what is new; the first run walks everything, slowly (rate limits).
  A refresh looks back 90 days; `--full` fetches it all again, which also picks up an
  order older than that which has filled since. An interrupted run is completed by
  the next one.
- The store is `ingest/t212-history.sqlite` (`fills`, `orders`, `cash`; the original
  item is kept in `raw`). A fill found in both CSV and API is counted once.
- `export` writes `trades.csv`, `orders.csv`, `cash.csv` and `instruments.csv`.
  To price against another source, join on `isin`; `instruments.csv` also gives the
  Trading 212 code, ticker, currency and TradingView symbol.
- Cancelled orders appear only through the API, not in CSV exports.

## Price alerts on pending orders

```
scripts/t212.sh alerts
scripts/t212.sh alerts --apply
scripts/t212.sh alerts --apply --prune
```

The first is a dry run. TradingView's servers watch the alerts, so nothing needs to
stay open. They fire once, on a cross of the limit price, with an app pop-up and
mobile push; US stocks are watched on `BATS:` (Cboe One), whose prints can differ
slightly from where Trading 212 fills.

- Only alerts with a `T212 buy limit …` style message are counted or deleted.
  Never touch the user's other alerts.
- `--prune` deletes this tool's alerts with no matching pending order. Refresh the
  stored orders first, or it judges by old data.
- A fired alert is reported, not recreated; `--rearm` recreates it.
- Creating or deleting alerts changes the user's account: use `--apply` when they
  asked for alerts or approved the dry run.

## After orders change

```
scripts/t212.sh refresh
scripts/t212.sh update
scripts/t212.sh alerts --apply --prune
```

## Rules

- The ingest folder holds personal trade data. Never commit it or copy it into the repo.
- Use made-up values in tests and examples.
- The API is in beta. Report an unexpected response; do not loosen a check to get past it.
