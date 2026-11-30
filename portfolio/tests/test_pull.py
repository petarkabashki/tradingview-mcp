from datetime import UTC, datetime
from decimal import Decimal

import pytest

from t212_tv import live, pull
from t212_tv.api import Credentials

NOW = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)
INSTRUMENT = {"ticker": "ACME1_US_EQ", "shortName": "ACME", "name": "Acme", "currencyCode": "USD", "isin": "US0000000001"}


def limit_order(**changes):
    base = {"id": 7, "ticker": "ACME1_US_EQ", "type": "LIMIT", "strategy": "QUANTITY", "side": "BUY",
            "quantity": Decimal("3"), "filledQuantity": Decimal("1"), "limitPrice": Decimal("10.5")}
    return {**base, **changes}


class FakeClient:
    creds = Credentials("isa", "STOCKS ISA", "demo", "k", "s")

    def __init__(self, orders=(), positions=()):
        self.replies = {
            "account/summary": {"currency": "GBP", "totalValue": Decimal("100"),
                                "cash": {"availableToTrade": Decimal("50"), "reservedForOrders": Decimal("20")}},
            "orders": list(orders),
            "positions": list(positions),
            "metadata/instruments": [INSTRUMENT],
        }

    def get(self, path):
        return self.replies[path.removeprefix("/api/v0/equity/")]


def search(text):
    return [{"symbol": "ACME", "full_name": "NASDAQ:ACME", "exchange": "NASDAQ", "type": "stock", "currency_code": "USD", "description": "Acme"}]


def test_pull_stores_the_open_quantity_and_looks_up_the_listing(tmp_path):
    position = {"instrument": {"ticker": "ACME1_US_EQ"}, "quantity": Decimal("2"), "averagePricePaid": Decimal("9"),
                "walletImpact": {"currency": "GBP", "currentValue": Decimal("15")}}
    changes = pull.pull(tmp_path, [FakeClient([limit_order()], [position])], search, now=lambda: NOW)
    assert list(changes) == ["STOCKS ISA"]
    (account, order), = live.live_orders(live.load_live(tmp_path))
    assert (order.ticker, order.market, order.side, order.currency) == ("ACME", "NASDAQ", "buy", "USD")
    assert (order.quantity, order.price) == (Decimal("2"), Decimal("10.5"))
    held, = live.load_live(tmp_path)["accounts"]["STOCKS ISA"]["positions"]
    assert (held["shares"], held["average_price"], held["value_currency"]) == ("2", "9", "GBP")


@pytest.mark.parametrize("changes", [{"type": "STOP_LIMIT"}, {"strategy": "VALUE"}])
def test_unsupported_orders_stop_the_pull_and_change_nothing(tmp_path, changes):
    with pytest.raises(live.SnapshotError, match="not supported"):
        pull.pull(tmp_path, [FakeClient([limit_order(**changes)])], search, now=lambda: NOW)
    assert not (tmp_path / live.LIVE_FILE).exists()


def test_an_unlisted_instrument_is_not_guessed(tmp_path):
    with pytest.raises(live.SnapshotError, match="no single TradingView listing"):
        pull.pull(tmp_path, [FakeClient([limit_order()])], lambda text: [], now=lambda: NOW)
