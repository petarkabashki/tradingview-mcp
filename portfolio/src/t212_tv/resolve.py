"""Map Trading 212 tickers to exact TradingView symbols.

A wrong match draws a real entry price on the wrong chart, so anything other
than one clear candidate stops the run instead of picking the likeliest.
"""

import tomllib
from collections.abc import Callable
from pathlib import Path

from t212_tv.positions import Position

PRIMARY_EXCHANGES = {
    "USD": {"NASDAQ", "NYSE", "AMEX"},
    "GBP": {"LSE"},
    "GBX": {"LSE"},
    "EUR": {"XETR", "EURONEXT", "BME", "MIL"},
}

# "dr" covers ADRs: ARM and other foreign companies list in the US this way.
SHARE_TYPES = {"stock", "dr"}

Search = Callable[[str], list[dict]]


class UnresolvedSymbols(ValueError):
    def __init__(self, failures: dict[str, str]):
        self.failures = failures
        lines = [f"  {ticker}: {why}" for ticker, why in failures.items()]
        super().__init__("Could not resolve:\n" + "\n".join(lines))


def load_overrides(path: Path) -> dict[str, str]:
    """Read `symbol-map.toml`: a [symbols] table keyed by ISIN or ticker."""
    if not path.exists():
        return {}
    return tomllib.loads(path.read_text(encoding="utf-8")).get("symbols", {})


def _matches(ticker: str, results: list[dict], exchanges: set[str]) -> set[str]:
    return {
        r["full_name"]
        for r in results
        if r.get("symbol") == ticker and r.get("type") in SHARE_TYPES and r.get("exchange") in exchanges
    }


def pick_symbol(position: Position, results: list[dict]) -> tuple[str | None, str]:
    """Return (symbol, "") for exactly one candidate, or (None, reason)."""
    exchanges = PRIMARY_EXCHANGES.get(position.currency)
    if exchanges is None:
        return None, f"no primary exchanges known for {position.currency}"

    # The web snapshot names the exchange, which settles a ticker listed on several.
    if position.market in exchanges:
        exchanges = {position.market}

    candidates = _matches(position.ticker, results, exchanges)
    if not candidates and "LSE" in exchanges:
        # TradingView writes short London tickers with a trailing dot: LSE:RR.
        candidates = _matches(f"{position.ticker}.", results, {"LSE"})
    if len(candidates) == 1:
        return candidates.pop(), ""
    if candidates:
        return None, f"ambiguous: {sorted(candidates)}"
    return None, f"no {position.currency} stock listing among {len(results)} results"


def find_symbol(position: Position, search: Search) -> tuple[str | None, str]:
    symbol, why = pick_symbol(position, search(position.ticker))
    london = "LSE" in PRIMARY_EXCHANGES.get(position.currency, set())
    if symbol is None and london and not why.startswith("ambiguous"):
        # A search for RR does not list LSE:RR. at all; the dotted spelling does.
        symbol = pick_symbol(position, search(f"{position.ticker}."))[0]
    return symbol, "" if symbol else why


def resolve_all(
    positions: list[Position],
    search: Search,
    overrides: dict[str, str],
    known: dict[str, str],
) -> dict[str, str]:
    """Return {key: tv_symbol}. Overrides win, then earlier resolutions, then search.

    Takes positions and pending orders alike; an instrument in both is searched once.
    """
    resolved, failures = {}, {}
    for position in positions:
        key = position.key
        if key in resolved or position.ticker in failures:
            continue
        override = overrides.get(position.isin) or overrides.get(position.code) or overrides.get(position.ticker)
        if override or key in known:
            resolved[key] = override or known[key]
            continue
        symbol, why = find_symbol(position, search)
        if symbol:
            resolved[key] = symbol
        else:
            failures[position.ticker] = why
    if failures:
        raise UnresolvedSymbols(failures)
    return resolved
