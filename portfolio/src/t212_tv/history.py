"""A local SQLite store of past orders, fills, dividends and cash movements.

Filled from the API (incrementally) and from CSV exports. Instruments carry
their ISIN, which is what to join on when pricing them from another source.
Quantities and prices are stored as text, to stay exact.
"""

import csv
import hashlib
import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from t212_tv.api import PREFIX, Client
from t212_tv.parser import TIME_COLUMNS, TRADE_ACTION, ExportError

DB_FILE = "t212-history.sqlite"
STREAMS = ("orders", "dividends", "transactions")
# Order history may be sorted by when orders were made, so a refresh looks this far
# behind the last one for older orders that have filled or been cancelled since.
LOOK_BACK = timedelta(days=90)
# An export and the API report one fill with slightly different timestamps.
SAME_FILL = timedelta(minutes=2)

FILL_COLUMNS = (
    "source", "fill_id", "account", "order_id", "filled_at", "ticker", "code", "isin", "name", "side", "kind",
    "fill_type", "quantity", "price", "currency", "net_value", "wallet_currency", "fx_rate", "realised_pl", "fees", "raw",
)
ORDER_COLUMNS = (
    "order_id", "account", "created_at", "code", "isin", "name", "side", "type", "status", "quantity",
    "filled_quantity", "limit_price", "stop_price", "currency", "raw",
)
CASH_COLUMNS = ("source", "kind", "reference", "account", "at", "type", "code", "isin", "amount", "currency", "raw")
TABLES = {
    "fills": (FILL_COLUMNS, ("source", "fill_id")),
    "orders": (ORDER_COLUMNS, ("order_id",)),
    "cash": (CASH_COLUMNS, ("source", "kind", "reference")),
}


def connect(ingest: Path) -> sqlite3.Connection:
    ingest.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(ingest / DB_FILE)
    db.row_factory = sqlite3.Row
    for table, (columns, key) in TABLES.items():
        body = ", ".join(f"{c} TEXT" for c in columns)
        db.execute(f"CREATE TABLE IF NOT EXISTS {table} ({body}, PRIMARY KEY ({', '.join(key)}))")
    db.execute("CREATE TABLE IF NOT EXISTS sync_state (account TEXT, stream TEXT, complete_at TEXT, PRIMARY KEY (account, stream))")
    # The oldest order still pending at the last sync: it may have finished since.
    db.execute("CREATE TABLE IF NOT EXISTS pending_mark (account TEXT PRIMARY KEY, oldest TEXT)")
    return db


def upsert(db: sqlite3.Connection, table: str, row: dict) -> str:
    """Store a row; return "new", "changed" or "same"."""
    columns, key = TABLES[table]
    values = {c: None if row.get(c) is None else str(row[c]) for c in columns}
    where = " AND ".join(f"{k} = ?" for k in key)
    old = db.execute(f"SELECT * FROM {table} WHERE {where}", [values[k] for k in key]).fetchone()
    if old:
        # An export does not say which account it came from: keep a known one.
        values["account"] = values["account"] or old["account"]
        if all(old[c] == values[c] for c in columns):
            return "same"
    db.execute(
        f"INSERT OR REPLACE INTO {table} ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))})",
        [values[c] for c in columns],
    )
    return "changed" if old else "new"


def _utc(stamp: str) -> str:
    """One spelling of a time, so text order is time order."""
    moment = datetime.fromisoformat(stamp.strip())
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _raw(item: dict) -> str:
    return json.dumps(item, default=str, sort_keys=True)


def _absolute(value):
    return None if value is None else format(abs(Decimal(str(value))), "f")


def _fees(taxes: list | None) -> str | None:
    totals: dict[str, Decimal] = {}
    for tax in taxes or []:
        totals[tax.get("currency", "")] = totals.get(tax.get("currency", ""), Decimal(0)) + Decimal(str(tax.get("quantity") or 0))
    return json.dumps({k: str(v) for k, v in sorted(totals.items())}) if totals else None


def api_rows(stream: str, account: str, item: dict) -> list[tuple[str, dict]]:
    """The (table, row) pairs one API history item makes."""
    if stream == "orders":
        order, fill = item.get("order") or {}, item.get("fill")
        instrument = order.get("instrument") or {}
        shared = {
            "account": account, "order_id": order.get("id"), "code": order.get("ticker") or instrument.get("ticker"),
            "isin": instrument.get("isin"), "name": instrument.get("name"), "side": (order.get("side") or "").lower(),
            "currency": instrument.get("currency") or order.get("currency"),
        }
        rows = [("orders", {
            **shared,
            "created_at": _utc(order["createdAt"]) if order.get("createdAt") else None,
            "type": order.get("type"), "status": order.get("status"), "quantity": _absolute(order.get("quantity")),
            "filled_quantity": _absolute(order.get("filledQuantity")), "limit_price": order.get("limitPrice"),
            "stop_price": order.get("stopPrice"), "raw": _raw(order),
        })]
        # A cancelled order comes with no fill.
        if fill and fill.get("id") is not None:
            wallet = fill.get("walletImpact") or {}
            rows.append(("fills", {
                **shared, "source": "api", "fill_id": fill["id"], "filled_at": _utc(fill["filledAt"]),
                "ticker": None, "kind": (order.get("type") or "").lower(), "fill_type": fill.get("type"),
                "quantity": _absolute(fill.get("quantity")), "price": fill.get("price"),
                "net_value": wallet.get("netValue"), "wallet_currency": wallet.get("currency"),
                "fx_rate": wallet.get("fxRate"), "realised_pl": wallet.get("realisedProfitLoss"),
                "fees": _fees(wallet.get("taxes")), "raw": _raw(item),
            }))
        return rows

    instrument = item.get("instrument") or {}
    dividend = stream == "dividends"
    return [("cash", {
        "source": "api", "kind": "dividend" if dividend else "transaction", "reference": item["reference"],
        "account": account, "at": _utc(item["paidOn" if dividend else "dateTime"]), "type": item.get("type"),
        "code": item.get("ticker"), "isin": instrument.get("isin"), "amount": item.get("amount"),
        "currency": item.get("currency"), "raw": _raw(item),
    })]


def sync_api(ingest: Path, client: Client, full: bool = False, report=lambda line: None) -> dict[str, dict]:
    """Fetch what is new. Returns counts per stream.

    A refresh stops early at a page with nothing new that is newest first and
    wholly older than the look-back. The API does not document its ordering, so
    anything else is walked to the end. Stopping early is only safe after a run
    that reached the end, so completion is forgotten at the start and recorded
    again only on success.
    """
    account = client.creds.account
    counts = {}
    with closing(connect(ingest)) as db:
        mark = db.execute("SELECT oldest FROM pending_mark WHERE account = ?", (account,)).fetchone()
        pending = [_utc(o["createdAt"]) for o in client.get(f"{PREFIX}orders") if o.get("createdAt")]
        for stream in STREAMS:
            done = db.execute(
                "SELECT complete_at FROM sync_state WHERE account = ? AND stream = ?", (account, stream)
            ).fetchone()
            horizon = None
            if done and done["complete_at"] and not full:
                horizon = _utc(done["complete_at"])
                horizon = _utc((datetime.fromisoformat(horizon) - LOOK_BACK).isoformat())
                if stream == "orders" and mark and mark["oldest"]:
                    horizon = min(horizon, mark["oldest"])
            with db:
                db.execute("INSERT OR REPLACE INTO sync_state VALUES (?, ?, NULL)", (account, stream))
            tally = {"new": 0, "changed": 0, "same": 0}
            seen: list = []  # every time so far, in the order given
            for page in client.pages(stream):
                fresh, times = 0, []
                with db:
                    for item in page:
                        rows = api_rows(stream, account, item)
                        # The order's own time for orders, else the movement's.
                        times.append(rows[0][1].get("created_at") or rows[0][1].get("at"))
                        for table, row in rows:
                            result = upsert(db, table, row)
                            tally[result] += 1
                            fresh += result != "same"
                report(f"{account} {stream}: {tally['new']} new, {tally['changed']} changed")
                seen += [t or "" for t in times]
                # Shown to be newest first, not merely consistent with it.
                newest_first = bool(seen) and all(seen) and seen == sorted(seen, reverse=True) and seen[0] > seen[-1]
                if horizon and times and not fresh and newest_first and times[0] < horizon:
                    break
            with db:
                db.execute(
                    "INSERT OR REPLACE INTO sync_state VALUES (?, ?, ?)",
                    (account, stream, datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")),
                )
            counts[stream] = tally
            if stream == "orders":
                with db:
                    db.execute("INSERT OR REPLACE INTO pending_mark VALUES (?, ?)", (account, min(pending, default=None)))
    return counts


def csv_row(row: dict, time_column: str, account: str) -> tuple[str, dict]:
    action = (row.get("Action") or "").strip()
    trade = TRADE_ACTION.match(action)
    at = _utc(row[time_column])
    isin, ticker = (row.get("ISIN") or "").strip() or None, (row.get("Ticker") or "").strip() or None
    # Some rows, dividends among them, have no ID: the content identifies them.
    reference = (row.get("ID") or "").strip() or hashlib.sha256(
        "|".join((action, at, isin or "", row.get("Total") or "", row.get("No. of shares") or "")).encode()
    ).hexdigest()[:24]
    raw = _raw({k: v for k, v in row.items() if k})
    if trade:
        fee = (row.get("Currency conversion fee") or "").strip()
        return "fills", {
            "source": "csv", "fill_id": reference, "account": account or None, "filled_at": at, "ticker": ticker,
            "isin": isin, "name": (row.get("Name") or "").strip(), "side": trade.group(1).lower(),
            "kind": action.rsplit(" ", 1)[0].lower(), "fill_type": "TRADE",
            "quantity": _absolute(row["No. of shares"]), "price": row.get("Price / share"),
            "currency": row.get("Currency (Price / share)"), "net_value": row.get("Total") or None,
            "wallet_currency": row.get("Currency (Total)") or None, "fx_rate": row.get("Exchange rate") or None,
            "realised_pl": row.get("Result") or None,
            "fees": json.dumps({row.get("Currency (Currency conversion fee)") or "": fee}) if fee else None,
            "raw": raw,
        }
    kind = "dividend" if action.lower().startswith("dividend") else "other" if ticker else "transaction"
    return "cash", {
        "source": "csv", "kind": kind, "reference": reference, "account": account or None, "at": at,
        "type": action, "code": ticker, "isin": isin, "amount": row.get("Total") or None,
        "currency": row.get("Currency (Total)") or None, "raw": raw,
    }


def import_csv(ingest: Path, files: list[Path], account: str = "") -> dict[str, int]:
    """Store every row of the exports. Unlike the positions reader, keeps all actions."""
    tally = {"new": 0, "changed": 0, "same": 0}
    with closing(connect(ingest)) as db, db:
        for path in sorted(files):
            with path.open(newline="", encoding="utf-8-sig") as handle:
                reader = csv.DictReader(handle)
                columns = set(reader.fieldnames or [])
                time_column = next((c for c in TIME_COLUMNS if c in columns), None)
                if not time_column or "Action" not in columns:
                    raise ExportError(f"{path.name}: not a Trading 212 export")
                for row in reader:
                    tally[upsert(db, *csv_row(row, time_column, account))] += 1
    return tally


def _same_fill(api: dict, export: dict) -> bool:
    return (
        api["isin"] == export["isin"]
        and api["side"] == export["side"]
        and Decimal(api["quantity"]) == Decimal(export["quantity"])
        and Decimal(api["price"]) == Decimal(export["price"])
        and abs(datetime.fromisoformat(api["filled_at"]) - datetime.fromisoformat(export["filled_at"])) <= SAME_FILL
    )


def trades(ingest: Path) -> list[dict]:
    """Every fill once, oldest first: a fill in both sources is taken from the API."""
    with closing(connect(ingest)) as db:
        rows = [dict(r) for r in db.execute("SELECT * FROM fills ORDER BY filled_at, fill_id")]
    api = [r for r in rows if r["source"] == "api"]
    unmatched = list(api)
    kept = list(api)
    for row in (r for r in rows if r["source"] == "csv"):
        # One for one, so two identical fills stay two.
        match = next((a for a in unmatched if _same_fill(a, row)), None)
        if match:
            unmatched.remove(match)
            match["ticker"] = match["ticker"] or row["ticker"]
        else:
            kept.append(row)
    return sorted(kept, key=lambda r: (r["filled_at"], r["fill_id"]))


def table(ingest: Path, name: str) -> list[dict]:
    order = {"orders": "created_at, order_id", "cash": "at, reference"}[name]
    with closing(connect(ingest)) as db:
        return [dict(r) for r in db.execute(f"SELECT * FROM {name} ORDER BY {order}")]


def instruments(ingest: Path, symbols: dict[str, str]) -> list[dict]:
    """One row per instrument ever seen: the join key for other price sources."""
    found: dict[str, dict] = {}
    for row in [*table(ingest, "orders"), *trades(ingest), *table(ingest, "cash")]:
        if not row.get("isin"):
            continue
        entry = found.setdefault(row["isin"], {"isin": row["isin"], "code": "", "ticker": "", "name": "", "currency": "", "tradingview": ""})
        for column in ("code", "ticker", "name", "currency"):
            # A cash row's currency is the account's, not the instrument's.
            if not (column == "currency" and "kind" in row and "fill_id" not in row):
                value = row.get(column) or ""
                if column == "code" and "_" not in value:
                    continue
                entry[column] = entry[column] or value
    for entry in found.values():
        entry["tradingview"] = symbols.get(entry["code"]) or symbols.get(entry["isin"]) or ""
    return sorted(found.values(), key=lambda e: (e["ticker"] or e["code"], e["isin"]))


def export(ingest: Path, out: Path, symbols: dict[str, str]) -> dict[str, int]:
    """Write trades, orders, cash and instruments as CSV files."""
    sets = {
        "trades": (trades(ingest), [c for c in FILL_COLUMNS if c != "raw"]),
        "orders": (table(ingest, "orders"), [c for c in ORDER_COLUMNS if c != "raw"]),
        "cash": (table(ingest, "cash"), [c for c in CASH_COLUMNS if c != "raw"]),
        "instruments": (instruments(ingest, symbols), ["isin", "code", "ticker", "name", "currency", "tradingview"]),
    }
    out.mkdir(parents=True, exist_ok=True)
    for name, (rows, columns) in sets.items():
        with (out / f"{name}.csv").open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, columns, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(rows)
    return {name: len(rows) for name, (rows, _) in sets.items()}


def summary(ingest: Path) -> list[str]:
    lines = []
    with closing(connect(ingest)) as db:
        for name, stamp in (("fills", "filled_at"), ("orders", "created_at"), ("cash", "at")):
            account = "COALESCE(account, 'account unknown')"
            source = "'api'" if name == "orders" else "source"
            query = f"SELECT {source} AS s, {account} AS a, COUNT(*) AS n, MIN({stamp}) AS lo, MAX({stamp}) AS hi FROM {name} GROUP BY s, a ORDER BY s, a"
            lines += [f"{name:7} {r['s']:4} {r['a']:16} {r['n']:>6}  {(r['lo'] or '')[:10]} to {(r['hi'] or '')[:10]}" for r in db.execute(query)]
        for r in db.execute("SELECT * FROM sync_state ORDER BY account, stream"):
            lines.append(f"synced  {r['account']} {r['stream']}: {r['complete_at'] or 'INCOMPLETE, run history sync again'}")
    return lines or ["No history stored yet."]
