"""Keep one TradingView price alert on each pending order.

TradingView's servers watch these, so they fire with no terminal or chart open.
Only alerts whose message this module wrote are ever counted or deleted.
"""

import re
from collections.abc import Callable
from decimal import Decimal

from t212_tv import live

# Cboe One, which TradingView uses for its own US stock alerts without a paid exchange feed.
US_EXCHANGES = {"NASDAQ", "NYSE", "AMEX"}
OURS = re.compile(r"^T212 (buy|sell) (limit|stop) (\S+) @ ([\d.]+) (\S+) x ([\d.]+) \((.+)\)$")


def identity(message: str | None) -> tuple | None:
    """The order a message describes, or None if this module did not write it.

    Numbers are compared as numbers: a web snapshot says 10.50 where the API says 10.5.
    """
    found = OURS.match(message or "")
    if not found:
        return None
    side, kind, ticker, price, currency, quantity, account = found.groups()
    return side, kind, ticker, Decimal(price), currency, Decimal(quantity), account


def alert_symbol(listing: str) -> str:
    exchange, _, ticker = listing.partition(":")
    return f"BATS:{ticker}" if exchange in US_EXCHANGES else listing


def wanted(stored: dict, symbols: dict[str, str]) -> list[dict]:
    """One alert per distinct pending order."""
    found: dict[tuple, dict] = {}
    for account, order in live.live_orders(stored):
        listing = symbols.get(order.key)
        if not listing:
            raise ValueError(f"{order.ticker} has no TradingView symbol yet; run `t212-tv plan` first")
        message = (
            f"T212 {order.side} {order.kind} {order.ticker} @ {order.price} {order.currency} "
            f"x {order.quantity} ({account})"
        )
        found[identity(message)] = {"message": message, "symbol": alert_symbol(listing), "price": Decimal(order.price)}
    return list(found.values())


def compare(targets: list[dict], existing: list[dict]) -> dict[str, list]:
    """Sort into alerts to create, those already right, fired ones and stale ones."""
    ours: dict[tuple, list[dict]] = {}
    for alert in existing:
        key = identity(alert.get("message"))
        if key:
            ours.setdefault(key, []).append(alert)
    plan = {"create": [], "active": [], "fired": [], "stale": []}
    for target in targets:
        matches = ours.pop(identity(target["message"]), [])
        live_ones = [a for a in matches if a.get("active")]
        if live_ones:
            plan["active"].append(target)
            plan["stale"] += live_ones[1:] + [a for a in matches if not a.get("active")]
        elif matches:
            plan["fired"].append({**target, "alert_ids": [a["alert_id"] for a in matches]})
        else:
            plan["create"].append(target)
    plan["stale"] += [a for rest in ours.values() for a in rest]
    return plan


def _call(run_tv: Callable, *args: str) -> dict:
    ok, payload = run_tv("alert", *args)
    if not ok or payload.get("error"):
        raise RuntimeError(f"TradingView alert {args[0]} failed: {payload.get('error')}")
    return payload


def sync(stored: dict, symbols: dict, run_tv: Callable, apply: bool, prune: bool, rearm: bool, say=print) -> int:
    targets = wanted(stored, symbols)
    plan = compare(targets, _call(run_tv, "list")["alerts"])
    for target in plan["active"]:
        say(f"ok       {target['symbol']:14} {target['message']}")
    for target in plan["fired"]:
        say(f"fired    {target['symbol']:14} {target['message']}  (take a new snapshot; --rearm sets it again)")
    for target in plan["create"]:
        say(f"missing  {target['symbol']:14} {target['message']}")
    for alert in plan["stale"]:
        say(f"stale    {alert.get('symbol', ''):14} {alert['message']}  (no such pending order; --prune deletes it)")

    changes = list(plan["create"])
    doomed = [a["alert_id"] for a in plan["stale"]] if prune else []
    if rearm:
        changes += plan["fired"]
        doomed += [i for target in plan["fired"] for i in target["alert_ids"]]
    if not apply:
        if changes or doomed:
            say(f"\nDry run: would create {len(changes)} and delete {len(doomed)}. Add --apply to do it.")
        return 0

    for alert_id in doomed:
        _call(run_tv, "delete", "--id", str(alert_id))
    for target in changes:
        _call(run_tv, "create", "--symbol", target["symbol"], "--price", str(target["price"]),
              "--condition", "crossing", "--message", target["message"], "--expiry-days", "0")
        say(f"created  {target['symbol']:14} {target['message']}")

    # Read back: a request that said ok is not yet an alert that exists.
    after = compare(targets, _call(run_tv, "list")["alerts"])
    unfired = [] if rearm else plan["fired"]
    missing = [t for t in after["create"] if t["message"] not in {f["message"] for f in unfired}]
    if missing:
        say(f"FAILED to confirm {len(missing)} alert(s): {[t['message'] for t in missing]}")
        return 1
    say(f"\n{len(after['active'])} alert(s) active for {len(targets)} pending order(s); {len(doomed)} deleted.")
    return 0
