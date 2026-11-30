"""Keep the markdown record of managed assets and TradingView artefacts."""

from pathlib import Path

from t212_tv.plan import LEVEL_STYLES, plan_pages
from t212_tv.positions import PRICE_PLACES, Position

BEGIN = "<!-- t212-tv:begin (generated, edits here are replaced on sync) -->"
END = "<!-- t212-tv:end -->"
TITLE = "# TradingView portfolio notes\n\nAnything outside the generated block is yours and is kept.\n"


def _cell(value) -> str:
    return str(value).replace("|", "\\|")


def _table(headers: list[str], rows: list[list]) -> str:
    lines = ["| " + " | ".join(headers) + " |", "|" + " --- |" * len(headers)]
    lines += ["| " + " | ".join(_cell(c) for c in row) + " |" for row in rows]
    return "\n".join(lines)


def _layout_row(plan: dict) -> list:
    layout = plan["layout"]
    url = f"https://www.tradingview.com/chart/{layout['id']}/, " if layout["id"] else ""
    details = f"{url}{len(plan_pages(plan))} page(s) of {plan['page_size']}"
    return ["Layout", layout["name"], layout["id"] or "not created", details]


def _feed_rows(plan: dict, state: dict) -> list[list]:
    rows = []
    for feed in plan["feeds"]:
        missing = sorted({i["ticker"] for i in plan["instruments"] if i["currency"] == "USD"} - set(feed["symbols"]))
        details = f"{len(feed['symbols'])} symbols" + (f", missing {', '.join(missing)}" if missing else "")
        feed_id = state.get("feeds", {}).get(feed["name"], {}).get("watchlist_id") or "not created"
        rows.append([f"Feed `{feed['name']}`", feed["watchlist"]["name"], feed_id, details])
    return rows


def _feed_table(plan: dict, state: dict) -> str:
    known = state.get("feeds", {})
    names = [feed["name"] for feed in plan["feeds"]]

    def cell(name: str, ticker: str) -> str:
        row = known.get(name, {}).get("rows", {}).get(ticker)
        if not row:
            return "unchecked"
        if not row.get("symbol") or row.get("status") == "missing":
            return "none"
        return f"{row['symbol']} ({row['status']})"

    return _table(["Ticker", *names], [[i["ticker"], *[cell(n, i["ticker"]) for n in names]] for i in plan["instruments"]])


def _number(value) -> str:
    return f"{value.normalize():f}"


def _chart_table(plan: dict) -> str:
    rows = []
    for page, entries in enumerate(plan_pages(plan), start=1):
        for pane, instrument in enumerate(entries, start=1):
            levels = "; ".join(
                f"{LEVEL_STYLES[level['kind']]['label'].removeprefix('T212 ')} {level['price']:g} x {level['quantity']:g}"
                + (f" ({level['account']})" if level["account"] else "")
                for level in instrument["levels"]
            )
            rows.append([page, pane, instrument["ticker"], instrument["tv_symbol"], instrument["currency"], levels])
    return _table(["Page", "Pane", "Ticker", "TradingView", "Currency", "Levels"], rows)


def _position_table(positions: list[Position]) -> str:
    return _table(
        ["Ticker", "Name", "ISIN or code", "Shares", "Entry", "Cost", "First buy (UTC)"],
        [
            [
                p.ticker,
                p.name,
                p.isin or p.code,
                _number(p.shares),
                f"{_number(p.entry_price.quantize(PRICE_PLACES))} {p.currency}",
                f"{p.cost:.2f} {p.currency}",
                # A web snapshot does not say when it was bought.
                p.first_buy.strftime("%Y-%m-%d %H:%M") if p.trade_count else "n/a",
            ]
            for p in positions
        ],
    )


def _order_table(orders: list) -> str:
    return _table(
        ["Account", "Ticker", "Name", "Order", "Quantity", "Price", "Value"],
        [
            [
                account,
                o.ticker,
                o.name,
                f"{o.side} {o.kind}",
                _number(o.quantity),
                f"{_number(o.price)} {o.currency}",
                f"{o.quantity * o.price:.2f} {o.currency}",
            ]
            for account, o in orders
        ],
    )


def render(
    positions: list[Position],
    plan: dict,
    state: dict,
    closed: list[str],
    sources: list[str],
    synced_at: str,
    verified: str,
    orders: list | None = None,
) -> str:
    line = plan["line"]
    artefacts = _table(
        ["Artefact", "Name", "ID", "Details"],
        [
            ["Watchlist", plan["watchlist"]["name"], state.get("watchlist_id") or "not created", f"{len(plan['instruments'])} symbols"],
            _layout_row(plan),
            *_feed_rows(plan, state),
            [
                "Level lines",
                plan["indicator"]["name"],
                "private Pine script",
                f"entries {line['color']} dashed, orders solid (buy limit {LEVEL_STYLES['buy_limit']['color']}), any listed symbol",
            ],
        ],
    )
    body = [
        BEGIN,
        "## Sync status",
        f"- Last sync: {synced_at}\n- Verification: {verified}\n- Source: {', '.join(sources)}",
        "## TradingView artefacts",
        artefacts,
        "## Charts",
        _chart_table(plan),
    ]
    if orders:
        body += ["## Pending orders", _order_table(orders)]
    if positions:
        body += [
            "## Open positions",
            _position_table(positions),
            "Entry is the average price in the quote currency, before FX fees. From CSV exports it is "
            "pooled across them, so a position bought before the earliest export would differ from the "
            "Trading 212 average.",
        ]
    if plan["feeds"]:
        body += [
            "## Out-of-hours feeds",
            _feed_table(plan, state),
            "verified: price matched the primary close. listed: exact listing with the same company name, "
            "price unchecked. pinned: set by hand. Perpetuals quote USDT or USDC, are not tradable on "
            "Trading 212, and are a reference price only.",
        ]
    if closed:
        body += ["## Closed in these exports", ", ".join(closed)]
    return "\n\n".join(body + [END])


def write_notes(path: Path, block: str) -> None:
    """Replace only the generated block, so hand-written notes survive."""
    if not path.exists():
        path.write_text(f"{TITLE}\n{block}\n", encoding="utf-8")
        return
    text = path.read_text(encoding="utf-8")
    start, end = text.find(BEGIN), text.find(END)
    if start == -1 or end == -1:
        path.write_text(f"{text.rstrip()}\n\n{block}\n", encoding="utf-8")
        return
    path.write_text(text[:start] + block + text[end + len(END) :], encoding="utf-8")
