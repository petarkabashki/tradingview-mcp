"""Compare the stored orders and positions with prices from TradingView.

Read only: it prices what the last snapshot recorded. Whether an order really
filled is known only to Trading 212, so a reached level asks for a new snapshot.
"""

import json
import time
import urllib.error
from collections.abc import Callable
from datetime import UTC, datetime

from t212_tv import live
from t212_tv.feeds import USABLE, scan

MONITOR_STATE = "t212-monitor-state.json"
EXTENDED = ("premarket_close", "postmarket_close", "overnight_close")
# `time` is when the day's bar opened, `last_bar_update_time` when it last traded.
FIELDS = ",".join(("close", "high", "low", "currency", "update_mode", "time", "last_bar_update_time", *EXTENDED))
MIN_WATCH = 15
STALE_HOURS = 24

REACHED = "REACHED"
TOUCHED = "TOUCHED"
NEAR = "NEAR"
WAITING = "waiting"
UNPRICED = "no price"


def delay_note(update_mode: str | None) -> str:
    """"delayed_streaming_900" is 15 minutes behind."""
    if not (update_mode or "").startswith("delayed"):
        return ""
    seconds = update_mode.rsplit("_", 1)[-1]
    return f"delayed {int(seconds) // 60}m" if seconds.isdigit() else "delayed"


def reaches_down(order) -> bool:
    """A buy limit and a sell stop are reached by a falling price."""
    return (order.side, order.kind) in {("buy", "limit"), ("sell", "stop")}


def session_age(quote: dict, since: float | None) -> str:
    """Whether the quoted session traded "before" or "after" `since`, or "overlap"s it."""
    if since is None:
        return "overlap"
    opened, updated = quote.get("time"), quote.get("last_bar_update_time")
    if updated and updated <= since:
        return "before"
    if opened and opened >= since:
        return "after"
    return "overlap"


def order_status(order, quote: dict, near: float, since: float | None = None) -> tuple[str, float | None]:
    """Return (status, percent the price must move to reach the order).

    Judged on the listing only: a feed on another venue cannot fill it. `since` is
    when the order was last seen pending, so a high or low that was all traded
    before then cannot have filled it.
    """
    last = quote.get("close")
    if not last or quote.get("currency") != order.currency:
        return UNPRICED, None
    price = float(order.price)
    move = (price / last - 1) * 100
    down = reaches_down(order)
    if (last <= price) if down else (last >= price):
        return REACHED, move
    extreme = quote.get("low") if down else quote.get("high")
    if extreme and ((extreme <= price) if down else (extreme >= price)) and session_age(quote, since) != "before":
        return TOUCHED, move
    return (NEAR if abs(move) <= near else WAITING), move


def _caveat(status: str, age: str) -> str:
    if status == REACHED and age == "before":
        return "no trade since the snapshot"
    if status == TOUCHED and age != "after":
        return "the high or low may predate the snapshot"
    return ""


def _feed_symbol(state: dict, ticker: str) -> str | None:
    row = state.get("feeds", {}).get("perp", {}).get("rows", {}).get(ticker, {})
    return row.get("symbol") if row.get("status") in USABLE else None


def _listing(state: dict, item) -> str:
    return state.get("symbols", {}).get(item.key) or f"{item.market}:{item.ticker}"


def collect(stored: dict, state: dict, near: float, quote: Callable, now: datetime) -> dict:
    cache: dict[str, dict] = {}

    def priced(symbol: str) -> dict:
        if symbol not in cache:
            try:
                cache[symbol] = quote(symbol)
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError):
                cache[symbol] = {}
        return cache[symbol]

    taken = {name: datetime.fromisoformat(record["taken_at"]) for name, record in stored["accounts"].items()}

    orders = []
    for account, o in live.live_orders(stored):
        symbol = _listing(state, o)
        row = priced(symbol)
        since = taken[account].timestamp()
        status, move = order_status(o, row, near, since)
        age = session_age(row, since)
        entry = {
            "account": account,
            "ticker": o.ticker,
            "order": f"{o.side} {o.kind}",
            "quantity": float(o.quantity),
            "price": float(o.price),
            "currency": o.currency,
            "symbol": symbol,
            "last": row.get("close") if move is not None else None,
            "move_percent": move,
            "status": status,
            "caveat": _caveat(status, age),
            # False when the market has not traded since the order was seen pending.
            "may_have_filled": status in (REACHED, TOUCHED) and age != "before",
            "delay": delay_note(row.get("update_mode")),
            # Whichever the scanner fills in for the current out-of-hours session.
            "extended": {k.removesuffix("_close"): row[k] for k in EXTENDED if row.get(k)},
            "perp": None,
        }
        perp = _feed_symbol(state, o.ticker) if o.currency == "USD" else None
        if perp:
            last = priced(perp).get("close")
            if last:
                move = (float(o.price) / last - 1) * 100
                past = last <= float(o.price) if reaches_down(o) else last >= float(o.price)
                entry["perp"] = {"symbol": perp, "last": last, "move_percent": move, "past": past}
        orders.append(entry)

    positions = []
    for account, p in live.live_holdings(stored):
        symbol = state.get("symbols", {}).get(p["code"]) or f"{p['market']}:{p['ticker']}"
        row = priced(symbol)
        shares, average = float(p["shares"]), float(p["average_price"])
        last = row.get("close") if row.get("currency") == p["currency"] else None
        positions.append({
            "account": account,
            "ticker": p["ticker"],
            "shares": shares,
            "average": average,
            "currency": p["currency"],
            "symbol": symbol,
            "last": last,
            "value": shares * last if last else None,
            "pnl": shares * (last - average) if last else None,
            "pnl_percent": (last / average - 1) * 100 if last else None,
            "delay": delay_note(row.get("update_mode")),
        })

    accounts = {
        name: {"taken_at": record["taken_at"], "age_hours": (now - taken[name]).total_seconds() / 3600}
        for name, record in stored["accounts"].items()
    }
    return {"as_of": now.strftime("%Y-%m-%d %H:%M:%S UTC"), "accounts": accounts, "orders": orders, "positions": positions}


def _percent(value: float | None) -> str:
    return "n/a" if value is None else f"{value:+.1f}%"


def _price(value: float | None) -> str:
    return "n/a" if value is None else f"{value:,.2f}"


def _order_line(o: dict) -> str:
    perp = o["perp"]
    reference = f"  perp {_price(perp['last'])} ({_percent(perp['move_percent'])}{', past' if perp['past'] else ''})" if perp else ""
    delay = "".join(f" [{note}]" for note in (o["delay"], o["caveat"]) if note)
    return (
        f"{o['status']:8} {o['ticker']:7} {o['order']:10} {o['quantity']:>10g} @ {_price(o['price']):>9} {o['currency']:3} "
        f"last {_price(o['last']):>9} {_percent(o['move_percent']):>7}{delay}{reference}  ({o['account']})"
    )


def render(report: dict) -> str:
    lines = [f"T212 monitor at {report['as_of']}"]
    for name, account in report["accounts"].items():
        stale = "  STALE: take a new snapshot" if account["age_hours"] > STALE_HOURS else ""
        lines.append(f"  {name}: snapshot {account['taken_at']} ({account['age_hours']:.1f}h old){stale}")
    if report["orders"]:
        lines += ["", "Pending orders (percent = move needed to reach the order)"]
        lines += [_order_line(o) for o in sorted(report["orders"], key=lambda o: abs(o["move_percent"] or 1e9))]
    if report["positions"]:
        lines += ["", "Positions"]
        for p in report["positions"]:
            delay = f" [{p['delay']}]" if p["delay"] else ""
            pnl = "n/a" if p["pnl"] is None else f"{p['pnl']:+,.2f}"
            lines.append(
                f"{p['ticker']:7} {p['shares']:>12g} avg {_price(p['average']):>9} {p['currency']:3} "
                f"last {_price(p['last']):>9}  P&L {pnl} ({_percent(p['pnl_percent'])}){delay}  ({p['account']})"
            )
    if any(o["may_have_filled"] for o in report["orders"]):
        lines += ["", "A level was reached. The order may have filled: take a new snapshot to confirm."]
    return "\n".join(lines)


def _identity(o: dict) -> str:
    return f"{o['account']}|{o['symbol']}|{o['order']}|{o['price']:g}|{o['quantity']:g}"


def changed_orders(previous: dict[str, str], report: dict) -> tuple[list[dict], dict[str, str]]:
    """Orders whose status differs from last time, and the statuses to remember.

    A failed price lookup keeps the earlier status, so an outage is not news and
    does not make the same status news again when it ends.
    """
    changes, now = [], {}
    for o in report["orders"]:
        key = _identity(o)
        before = previous.get(key)
        if o["status"] == UNPRICED:
            if before:
                now[key] = before
            continue
        now[key] = o["status"]
        # A first sighting is only worth saying when it is not just waiting.
        if before != o["status"] and not (before is None and o["status"] == WAITING):
            changes.append(o)
    return changes, now


def run(args, state: dict, quote: Callable | None = None, sleep: Callable = time.sleep) -> int:
    quote = quote or (lambda symbol: scan(symbol, FIELDS))
    if args.watch is not None and args.watch < MIN_WATCH:
        raise ValueError(f"--watch needs at least {MIN_WATCH} seconds")
    path = args.ingest / MONITOR_STATE
    while True:
        # Read again each time, so a newly imported snapshot is picked up.
        stored = live.load_live(args.ingest)
        if not stored["accounts"]:
            raise live.SnapshotError(f"No web snapshot in {args.ingest}; run `t212-tv live import` first")
        report = collect(stored, state, args.near, quote, datetime.now(UTC))

        if args.changes:
            # Only this mode remembers, so a full report never swallows the news.
            previous = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
            changes, statuses = changed_orders(previous, report)
            path.write_text(json.dumps(statuses, indent=2) + "\n", encoding="utf-8")
            for o in changes:
                print(f"{report['as_of']} {_order_line(o)}", flush=True)
        elif args.json:
            print(json.dumps(report, indent=2), flush=True)
        else:
            print(render(report) + "\n", flush=True)

        if args.watch is None:
            priced = report["orders"] + report["positions"]
            return 2 if any(item["last"] is None for item in priced) else 0
        sleep(args.watch)
