"""Build the plan that `tv portfolio apply` executes."""

from decimal import ROUND_HALF_UP, Decimal

from t212_tv.pine import INDICATOR_NAME, render_pine
from t212_tv.positions import PRICE_PLACES, Position

DEFAULT_LAYOUT = "T212 Positions"
DEFAULT_WATCHLIST = "t212-positions"
# TradingView caps charts per tab by plan: this account is on Premium.
DEFAULT_PAGE_SIZE = 8
# Drawn lines left by earlier versions carry this tag, so they can be cleared.
ENTRY_LINE = {"color": "#00C853", "width": 4, "style": 2, "tag": "T212 entry"}
# direction: the way the price must move to reach the level. An entry is not waited for.
LEVEL_STYLES = {
    "entry": {"label": "entry", "color": ENTRY_LINE["color"], "direction": 0},
    "buy_limit": {"label": "buy limit", "color": "#FF9800", "direction": -1},
    "sell_limit": {"label": "sell limit", "color": "#FF5252", "direction": 1},
    "buy_stop": {"label": "buy stop", "color": "#AB47BC", "direction": 1},
    "sell_stop": {"label": "sell stop", "color": "#E040FB", "direction": -1},
}


def plan_pages(plan: dict) -> list[list[dict]]:
    """Pages are consecutive slices of the instruments, so the plan stores only the size."""
    size = plan["page_size"]
    instruments = plan["instruments"]
    return [instruments[i : i + size] for i in range(0, len(instruments), size)]


def _level(kind: str, price: Decimal, quantity: Decimal, account: str) -> dict:
    return {
        "kind": kind,
        "price": float(price.quantize(PRICE_PLACES, rounding=ROUND_HALF_UP)),
        "quantity": float(quantity),
        "account": account,
    }


def collect_instruments(holdings: list, orders: list, symbols: dict[str, str]) -> list[dict]:
    """One chart per listing, with every level on it: held listings first.

    `holdings` and `orders` are (account, position or order) pairs.
    """
    found: dict[str, dict] = {}
    markets: dict[str, str] = {}

    def add(item, kind: str, price: Decimal, quantity: Decimal, account: str) -> None:
        symbol = symbols[item.key]
        instrument = found.setdefault(
            symbol, {"ticker": item.ticker, "tv_symbol": symbol, "currency": item.currency, "levels": []}
        )
        markets[symbol] = item.market or symbol.split(":")[0]
        instrument["levels"].append(_level(kind, price, quantity, account))

    for account, p in sorted(holdings, key=lambda pair: pair[1].ticker):
        add(p, "entry", p.entry_price, p.shares, account)
    for account, o in sorted(orders, key=lambda pair: (pair[1].ticker, pair[1].price)):
        add(o, o.level_kind, o.price, o.quantity, account)

    # The same ticker on two exchanges needs two names.
    tickers = [i["ticker"] for i in found.values()]
    for symbol, instrument in found.items():
        if tickers.count(instrument["ticker"]) > 1:
            instrument["ticker"] = f"{instrument['ticker']}@{markets[symbol]}"
    return list(found.values())


def build_plan(
    positions: list[Position],
    symbols: dict[str, str],
    state: dict,
    layout_name: str = DEFAULT_LAYOUT,
    watchlist_name: str = DEFAULT_WATCHLIST,
    activate: bool = True,
    page_size: int = DEFAULT_PAGE_SIZE,
    feeds: list[dict] | None = None,
    orders: list | None = None,
    holdings: list | None = None,
) -> dict:
    """`holdings` gives per-account entries; without it each position is one entry."""
    if holdings is None:
        holdings = [("", p) for p in positions]
    instruments = collect_instruments(holdings, orders or [], symbols)
    if not instruments:
        raise ValueError("No open positions or pending orders to plan")
    if not 1 <= page_size <= 16:
        raise ValueError(f"page_size must be between 1 and 16, got {page_size}")
    feeds = feeds or []
    return {
        "version": 5,
        "watchlist": {"name": watchlist_name, "id": state.get("watchlist_id"), "activate": activate},
        "layout": {"name": layout_name, "id": state.get("layout_id")},
        "page_size": page_size,
        "instruments": instruments,
        "feeds": feeds,
        "line": ENTRY_LINE,
        "indicator": {"name": INDICATOR_NAME, "source": render_pine(instruments, feeds, LEVEL_STYLES)},
    }
