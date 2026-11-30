"""Load Trading 212 web snapshots: pending orders and open positions.

The snapshot comes from `portfolio/browser/t212_snapshot.js`, which passes the
page's text through raw. Everything is parsed here, strictly: an order read
wrongly draws a real price on a real chart, so unknown wording stops the import.
"""

import json
import re
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from t212_tv.parser import ExportError
from t212_tv.positions import Position

LIVE_FILE = "t212-live.json"
HISTORY_DIR = "snapshots"
EVENTS_FILE = "t212-events.log"

CURRENCIES = {"$": "USD", "£": "GBP", "€": "EUR", "p": "GBX"}
_MONEY = r"([£$€p])\s?([0-9][0-9,]*(?:\.[0-9]+)?)"
_NUMBER = r"([0-9][0-9,]*(?:\.[0-9]+)?)"
_PART = re.compile(r"T212SNAP (\d+)/(\d+) ([0-9a-f]{8}) <<(.*?)>>(?=\s*(?:T212SNAP |\Z))", re.DOTALL)
_ORDER_NAME = re.compile(r"^(buy|sell)\s+(.+)$", re.IGNORECASE)
_ORDER_DETAIL = re.compile(rf"^{_NUMBER}\s*·\s*(limit|stop)\s*@\s*{_MONEY}$", re.IGNORECASE)
# The investments header is in the account currency, as each row's value is.
_VALUE_TOLERANCE = Decimal("0.01")


class SnapshotError(ExportError):
    pass


@dataclass(frozen=True)
class Order:
    code: str
    ticker: str
    market: str
    name: str
    side: str
    kind: str
    quantity: Decimal
    price: Decimal
    currency: str

    isin = ""

    @property
    def key(self) -> str:
        return self.code

    @property
    def level_kind(self) -> str:
        return f"{self.side}_{self.kind}"


def _hash(payload: str) -> str:
    value = 0x811C9DC5
    for char in payload:
        value = ((value ^ ord(char)) * 0x01000193) & 0xFFFFFFFF
    return f"{value:08x}"


def _ascii(chunk: str) -> str:
    """Restore the \\uXXXX escapes of the sent payload.

    Whatever carried the text here may have turned them into the characters. The
    checksum still has to match afterwards.
    """

    def escape(found: re.Match) -> str:
        units = found.group().encode("utf-16-be")
        return "".join(f"\\u{units[i:i + 2].hex()}" for i in range(0, len(units), 2))

    return re.sub(r"[^\x00-\x7e]", escape, chunk)


def decode(text: str) -> list[dict]:
    """Join the parts in `text`, which may hold several snapshots, and check each."""
    groups: dict[str, dict[int, str]] = {}
    totals: dict[str, int] = {}
    for index, total, crc, chunk in _PART.findall(text):
        # A pasted chunk may have been wrapped; the payload itself has no newlines.
        groups.setdefault(crc, {})[int(index)] = _ascii(chunk.replace("\r", "").replace("\n", ""))
        totals[crc] = int(total)
    if not groups:
        raise SnapshotError("No T212SNAP parts found")

    snapshots = []
    for crc, parts in groups.items():
        missing = [i for i in range(1, totals[crc] + 1) if i not in parts]
        if missing:
            raise SnapshotError(f"Snapshot {crc} is missing part(s) {missing} of {totals[crc]}")
        payload = "".join(parts[i] for i in range(1, totals[crc] + 1))
        if _hash(payload) != crc:
            raise SnapshotError(f"Snapshot {crc} failed its checksum: a part was copied wrong. Fetch the parts again")
        snapshots.append(json.loads(payload))
    return snapshots


def _decimal(text: str) -> Decimal:
    return Decimal(text.replace(",", ""))


def money(text: str | None) -> tuple[Decimal, str]:
    """The first amount in the text, with its currency: "p250.5 (£2.505)" is GBX."""
    found = re.search(_MONEY, text or "")
    if not found:
        raise SnapshotError(f"No amount in {text!r}")
    return _decimal(found.group(2)), CURRENCIES[found.group(1)]


def _instrument(raw: dict, code: str) -> dict:
    header = raw.get("instruments", {}).get(code, {}).get("header") or []
    if len(header) < 3 or "·" not in header[0] or header[2] not in CURRENCIES:
        raise SnapshotError(f"{code}: unrecognised instrument panel {header}")
    ticker, market = (part.strip() for part in header[0].split("·", 1))
    return {
        "code": code,
        "ticker": ticker,
        "market": market,
        "name": header[1],
        # header[3] is the price, which follows the chart crosshair: not stored.
        "currency": CURRENCIES[header[2]],
    }


def parse_order(row: dict, instrument: dict) -> Order:
    lines = row.get("lines") or []
    name = _ORDER_NAME.match(lines[0].strip()) if lines else None
    detail = _ORDER_DETAIL.match(lines[1].replace("\xa0", " ").strip()) if len(lines) == 2 else None
    if not name or not detail:
        raise SnapshotError(
            f"{row.get('code')}: unrecognised pending order {lines}. "
            "Add its wording to live.py with a test; do not edit the snapshot."
        )
    quantity, kind, symbol, price = detail.groups()
    currency = CURRENCIES[symbol]
    if currency != instrument["currency"]:
        raise SnapshotError(f"{instrument['ticker']}: order in {currency}, instrument in {instrument['currency']}")
    return Order(
        code=instrument["code"],
        ticker=instrument["ticker"],
        market=instrument["market"],
        name=instrument["name"],
        side=name.group(1).lower(),
        kind=kind.lower(),
        quantity=_decimal(quantity),
        price=_decimal(price),
        currency=currency,
    )


def _position(row: dict, instrument: dict) -> dict:
    ticker = instrument["ticker"]
    quantity = re.match(_NUMBER, row.get("quantity") or "")
    if not quantity:
        raise SnapshotError(f"{ticker}: unrecognised quantity {row.get('quantity')!r}")
    shares = _decimal(quantity.group(1))
    panel = row.get("panel_quantity")
    if panel and _decimal(panel) != shares:
        # The panel still showed another instrument, so its average is not this one's.
        raise SnapshotError(f"{ticker}: list shows {shares} shares, panel {panel}. Take the snapshot again")
    average, currency = money(row.get("average"))
    if currency != instrument["currency"]:
        raise SnapshotError(f"{ticker}: average in {currency}, instrument in {instrument['currency']}")
    value, value_currency = money(row.get("value"))
    return {
        **instrument,
        "shares": str(shares),
        "average_price": str(average),
        "value": str(value),
        "value_currency": value_currency,
    }


def _check_complete(raw: dict, orders: list, positions: list) -> None:
    """A collapsed or half-loaded section must not read as "nothing there"."""
    sections = raw.get("sections", {})
    account = raw.get("account")
    if len(orders) != raw.get("order_rows") or len(positions) != raw.get("position_rows"):
        raise SnapshotError(f"{account}: row counts do not match the rows captured")

    if "investments" in sections:
        invested, _ = money(sections["investments"])
        listed = sum((Decimal(p["value"]) for p in positions), Decimal(0))
        if abs(invested - listed) > max(invested * _VALUE_TOLERANCE, Decimal("0.05")):
            raise SnapshotError(
                f"{account}: investments total {invested} but listed positions add to {listed}. "
                "Expand the section, or there is a pie, which is not supported"
            )
    elif positions == [] and not sections:
        raise SnapshotError(f"{account}: no portfolio sections found; the page had not loaded")

    reserved = sections.get("pending-orders")
    if reserved and money(reserved)[0] > 0 and not orders:
        raise SnapshotError(f"{account}: {reserved} but no order rows. Expand the pending orders section")


def parse_snapshot(raw: dict) -> dict:
    """Turn one decoded snapshot into the stored account record."""
    if raw.get("version") != 1:
        raise SnapshotError(f"Unsupported snapshot version: {raw.get('version')}")
    account = " ".join((raw.get("account") or "").split())
    if not account:
        raise SnapshotError("Snapshot has no account name")

    orders = []
    for row in raw.get("orders", []):
        order = parse_order(row, _instrument(raw, row["code"]))
        orders.append({k: str(v) if isinstance(v, Decimal) else v for k, v in order.__dict__.items()})
    positions = [_position(row, _instrument(raw, row["code"])) for row in raw.get("positions", [])]
    _check_complete(raw, orders, positions)

    cash = next((line for line in raw.get("cash", []) if re.search(_MONEY, line)), None)
    return {
        "account": account,
        "taken_at": raw["taken_at"],
        "account_value": raw.get("account_value"),
        "cash": cash,
        "reserved": raw.get("sections", {}).get("pending-orders"),
        "orders": orders,
        "positions": positions,
    }


def load_live(ingest: Path) -> dict:
    path = ingest / LIVE_FILE
    if not path.exists():
        return {"version": 1, "accounts": {}}
    return json.loads(path.read_text(encoding="utf-8"))


def _order_key(order: dict) -> tuple:
    return (order["code"], order["side"], order["kind"], Decimal(order["price"]), Decimal(order["quantity"]))


def diff_accounts(before: dict | None, after: dict) -> list[str]:
    """What changed between two snapshots of one account, as readable lines."""
    if before is None:
        return [f"first snapshot: {len(after['orders'])} pending order(s), {len(after['positions'])} position(s)"]

    def describe(order: dict) -> str:
        return f"{order['side']} {order['kind']} {order['ticker']} {order['quantity']} @ {order['price']} {order['currency']}"

    held_before = {p["code"]: Decimal(p["shares"]) for p in before["positions"]}
    held_after = {p["code"]: Decimal(p["shares"]) for p in after["positions"]}
    old = [(_order_key(o), o) for o in before["orders"]]
    new = [(_order_key(o), o) for o in after["orders"]]

    # Match one for one, so two identical orders are two orders.
    unmatched = list(new)
    gone = []
    for key, order in old:
        match = next((pair for pair in unmatched if pair[0] == key), None)
        if match:
            unmatched.remove(match)
        else:
            gone.append(order)

    events = []
    for order in gone:
        change = held_after.get(order["code"], Decimal(0)) - held_before.get(order["code"], Decimal(0))
        moved = change > 0 if order["side"] == "buy" else change < 0
        outcome = f"likely filled (shares {change:+})" if moved else "gone: cancelled, replaced or expired"
        events.append(f"order {outcome}: {describe(order)}")
    events += [f"new order: {describe(order)}" for _, order in unmatched]

    names = {p["code"]: p["ticker"] for p in before["positions"] + after["positions"]}
    for code in sorted(held_before.keys() | held_after.keys()):
        was, now = held_before.get(code), held_after.get(code)
        if was is None:
            events.append(f"new position: {names[code]} {now} shares")
        elif now is None:
            events.append(f"position closed: {names[code]} (was {was} shares)")
        elif was != now:
            events.append(f"position changed: {names[code]} {was} -> {now} shares")
    return events


def _time(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp)


def import_snapshots(ingest: Path, text: str) -> dict[str, list[str]]:
    """Store every snapshot in `text`; return the changes per account.

    Everything is parsed before anything is written, so a bad part changes nothing.
    """
    return store_records(ingest, [parse_snapshot(raw) for raw in decode(text)])


def store_records(ingest: Path, records: list[dict]) -> dict[str, list[str]]:
    """Store parsed account records, from a web snapshot or the API."""
    records = list(records)
    records.sort(key=lambda r: _time(r["taken_at"]))
    live = load_live(ingest)
    changes: dict[str, list[str]] = {}
    history = ingest / HISTORY_DIR
    history.mkdir(parents=True, exist_ok=True)

    for record in records:
        name = record["account"]
        before = live["accounts"].get(name)
        if before and _time(record["taken_at"]) < _time(before["taken_at"]):
            changes.setdefault(name, []).append(f"ignored a snapshot older than the stored one ({record['taken_at']})")
            continue
        events = diff_accounts(before, record)
        live["accounts"][name] = record
        changes.setdefault(name, []).extend(events)

        slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
        stamp = _time(record["taken_at"]).strftime("%Y%m%dT%H%M%SZ")
        (history / f"{stamp}-{slug}.json").write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
        with (ingest / EVENTS_FILE).open("a", encoding="utf-8") as log:
            log.writelines(f"{record['taken_at']} {name}: {event}\n" for event in events)

    (ingest / LIVE_FILE).write_text(json.dumps(live, indent=2) + "\n", encoding="utf-8")
    return changes


def live_orders(live: dict) -> list[tuple[str, Order]]:
    """(account, order) for every pending order, in a stable order."""
    found = []
    for name, record in live["accounts"].items():
        for o in record["orders"]:
            order = Order(**{
                **{k: o[k] for k in ("code", "ticker", "market", "name", "side", "kind", "currency")},
                "quantity": Decimal(o["quantity"]),
                "price": Decimal(o["price"]),
            })
            found.append((name, order))
    return sorted(found, key=lambda pair: (pair[1].ticker, pair[0], pair[1].price))


def live_holdings(live: dict) -> list[tuple[str, dict]]:
    found = [(name, p) for name, record in live["accounts"].items() for p in record["positions"]]
    return sorted(found, key=lambda pair: (pair[1]["ticker"], pair[0]))


def account_positions(live: dict) -> list[tuple[str, Position]]:
    """(account, position) as held in each account: each has its own average."""
    found = []
    for name, p in live_holdings(live):
        shares, average = Decimal(p["shares"]), Decimal(p["average_price"])
        found.append((name, Position(
            ticker=p["ticker"],
            isin="",
            code=p["code"],
            market=p["market"],
            name=p["name"],
            currency=p["currency"],
            shares=shares,
            entry_price=average,
            cost=shares * average,
            # The web snapshot does not say when it was bought.
            first_buy=_time(live["accounts"][name]["taken_at"]),
            trade_count=0,
        )))
    return found


def live_positions(live: dict) -> list[Position]:
    """Open positions pooled across accounts, in the form the P&L code uses."""
    pooled: dict[str, Position] = {}
    for _, p in account_positions(live):
        held = pooled.get(p.code)
        if held:
            shares, cost = held.shares + p.shares, held.cost + p.cost
            p = replace(held, shares=shares, cost=cost, entry_price=cost / shares)
        pooled[p.code] = p
    return list(pooled.values())
