"""Refresh pending orders and positions through the API, with no browser.

The result is the same record a web snapshot makes, so the monitor, the plan and
the TradingView sync do not care which way the data arrived.
"""

import json
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from t212_tv import live
from t212_tv.api import PREFIX, Client
from t212_tv.positions import Position
from t212_tv.resolve import find_symbol

INSTRUMENTS_FILE = "t212-instruments.json"


class Directory:
    """Turn a Trading 212 code such as `XYZ1_US_EQ` into a ticker and exchange.

    The code is not the ticker, so it is looked up: in what is already stored,
    then in the account's instrument list, then on TradingView for the exchange.
    """

    def __init__(self, ingest: Path, client: Client, search: Callable):
        self.ingest, self.client, self.search = ingest, client, search
        self.known: dict[str, dict] = {}
        for record in live.load_live(ingest)["accounts"].values():
            for item in [*record["orders"], *record["positions"]]:
                self.known[item["code"]] = {k: item[k] for k in ("ticker", "market", "name", "currency")}
        path = ingest / INSTRUMENTS_FILE
        self.cache = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        self.fetched = False

    def _listed(self, code: str) -> dict:
        if code not in self.cache and not self.fetched:
            self.fetched = True
            rows = self.client.get(f"{PREFIX}metadata/instruments")
            self.cache = {
                r["ticker"]: {"ticker": r.get("shortName"), "name": r.get("name"), "currency": r.get("currencyCode"), "isin": r.get("isin")}
                for r in rows
            }
            (self.ingest / INSTRUMENTS_FILE).write_text(json.dumps(self.cache) + "\n", encoding="utf-8")
        entry = self.cache.get(code)
        if not entry or not entry.get("ticker"):
            raise live.SnapshotError(f"{code}: not in the instrument list")
        return entry

    def lookup(self, code: str) -> dict:
        if code not in self.known:
            entry = self._listed(code)
            ticker, currency = entry["ticker"], entry["currency"]
            # Only the ticker, currency and name matter for choosing a listing.
            probe = Position(
                ticker=ticker, isin=entry.get("isin") or "", name=entry["name"], currency=currency,
                shares=Decimal(0), entry_price=Decimal(0), cost=Decimal(0),
                first_buy=datetime.now(UTC), trade_count=0, code=code,
            )
            symbol, _ = find_symbol(probe, self.search)
            if not symbol:
                raise live.SnapshotError(
                    f"{code}: no single TradingView listing for {ticker} in {currency}. "
                    "Take a web snapshot once, which names the exchange"
                )
            self.known[code] = {"ticker": ticker, "market": symbol.split(":")[0], "name": entry["name"], "currency": currency}
        return {"code": code, **self.known[code]}


def _number(value) -> str:
    return format(Decimal(str(value)), "f")


def order_record(row: dict, directory: Directory) -> dict:
    code = row.get("ticker") or row.get("instrument", {}).get("ticker")
    kind = (row.get("type") or "").lower()
    if kind not in ("limit", "stop") or row.get("strategy") not in (None, "QUANTITY"):
        raise live.SnapshotError(
            f"{code}: a {row.get('type')} order by {row.get('strategy')} is not supported yet"
        )
    side = row["side"].lower()
    # Quantities are signed in places; the side says which way the order goes.
    remaining = abs(Decimal(str(row["quantity"]))) - abs(Decimal(str(row.get("filledQuantity") or 0)))
    instrument = directory.lookup(code)
    return {
        **instrument,
        "side": side,
        "kind": kind,
        "quantity": _number(remaining),
        "price": _number(row[f"{kind}Price"]),
    }


def position_record(row: dict, directory: Directory) -> dict:
    code = row["instrument"]["ticker"]
    wallet = row.get("walletImpact") or {}
    return {
        **directory.lookup(code),
        "shares": _number(row["quantity"]),
        "average_price": _number(row["averagePricePaid"]),
        "value": _number(wallet.get("currentValue") or 0),
        "value_currency": wallet.get("currency") or "",
    }


def account_record(account: str, client: Client, directory: Directory, now: datetime) -> dict:
    summary = client.get(f"{PREFIX}account/summary")
    orders = client.get(f"{PREFIX}orders")
    # Stamped before positions are read: a fill after the orders list counts as newer.
    taken = now.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    positions = client.get(f"{PREFIX}positions")
    if not isinstance(orders, list) or not isinstance(positions, list):
        raise live.SnapshotError(f"{account}: unexpected response shape")
    currency = summary.get("currency", "")
    cash = summary.get("cash") or {}
    return {
        "account": account,
        "taken_at": taken,
        "account_value": f"{_number(summary.get('totalValue', 0))} {currency}",
        "cash": f"{_number(cash.get('availableToTrade', 0))} {currency}",
        "reserved": f"{_number(cash.get('reservedForOrders', 0))} {currency}",
        "orders": [order_record(o, directory) for o in orders],
        "positions": [position_record(p, directory) for p in positions],
    }


def pull(ingest: Path, clients: list[Client], search: Callable, now=lambda: datetime.now(UTC)) -> dict[str, list[str]]:
    """Fetch every account before storing any, so a failure changes nothing."""
    records = []
    for client in clients:
        directory = Directory(ingest, client, search)
        records.append(account_record(client.creds.account, client, directory, now()))
    return live.store_records(ingest, records)
