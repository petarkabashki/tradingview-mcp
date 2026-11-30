"""Order tracking against prices, with a fake scanner."""

import urllib.error
from argparse import Namespace
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from t212_tv import monitor
from t212_tv.live import Order
from test_live import imported, order, position, snapshot

NOW = datetime(2026, 1, 2, 4, 4, 5, tzinfo=UTC)


def an_order(side="buy", kind="limit", price="80"):
    return Order("AAA_US_EQ", "AAA", "NASDAQ", "AAA Inc", side, kind, Decimal(10), Decimal(price), "USD")


def quote(close, low=None, high=None, currency="USD", mode="streaming"):
    return {"close": close, "low": low, "high": high, "currency": currency, "update_mode": mode}


@pytest.mark.parametrize(
    "side, kind, row, status",
    [
        ("buy", "limit", quote(100, low=95), monitor.WAITING),
        ("buy", "limit", quote(81, low=81), monitor.NEAR),
        ("buy", "limit", quote(85, low=79), monitor.TOUCHED),
        ("buy", "limit", quote(80), monitor.REACHED),
        ("sell", "limit", quote(70, high=75), monitor.WAITING),
        ("sell", "limit", quote(75, high=81), monitor.TOUCHED),
        ("sell", "limit", quote(82), monitor.REACHED),
        ("buy", "stop", quote(82), monitor.REACHED),
        ("buy", "stop", quote(70), monitor.WAITING),
        ("sell", "stop", quote(79), monitor.REACHED),
    ],
)
def test_status_depends_on_which_way_the_order_is_reached(side, kind, row, status):
    assert monitor.order_status(an_order(side, kind), row, near=3)[0] == status


SINCE = NOW.timestamp() - 3600


def session(opened, updated, **kwargs):
    return quote(**kwargs) | {"time": SINCE + opened, "last_bar_update_time": SINCE + updated}


def test_a_low_traded_before_the_snapshot_cannot_have_filled_the_order():
    row = session(-90_000, -60_000, close=81, low=79)
    assert monitor.order_status(an_order(), row, 3, SINCE)[0] == monitor.NEAR


@pytest.mark.parametrize("opened, unsure", [(60, False), (-60, True)])
def test_a_later_low_counts_and_says_when_it_is_unsure(opened, unsure):
    row = session(opened, 120, close=81, low=79)
    assert monitor.order_status(an_order(), row, 3, SINCE)[0] == monitor.TOUCHED
    assert bool(monitor._caveat(monitor.TOUCHED, monitor.session_age(row, SINCE))) is unsure


def test_a_closed_market_past_the_level_is_not_called_a_fill(tmp_path):
    closed = session(-90_000, -60_000, close=79)
    result = report(tmp_path, {"NASDAQ:AAA": closed})
    assert result["orders"][0]["status"] == monitor.REACHED
    text = monitor.render(result)
    assert "no trade since the snapshot" in text and "may have filled" not in text


def test_a_quote_in_another_currency_is_not_used():
    assert monitor.order_status(an_order(), quote(70, currency="USDT"), near=3) == (monitor.UNPRICED, None)


def test_the_move_is_what_the_price_still_has_to_do():
    assert monitor.order_status(an_order(), quote(100), near=3)[1] == pytest.approx(-20)


def test_delay_is_read_from_the_update_mode():
    assert monitor.delay_note("delayed_streaming_900") == "delayed 15m"
    assert monitor.delay_note("streaming") == ""


def prices(table):
    return lambda symbol: table.get(symbol, {})


STATE = {
    "symbols": {"AAA_US_EQ": "NASDAQ:AAA", "BBl_EQ": "LSE:BB."},
    "feeds": {"perp": {"rows": {"AAA": {"symbol": "BINANCE:AAAUSDT.P", "status": "verified"}}}},
}


def report(tmp_path, table):
    imported(tmp_path, snapshot(orders=[order()], positions=[position()]))
    return monitor.collect(monitor.live.load_live(tmp_path), STATE, 3, prices(table), NOW)


def test_report_prices_orders_and_positions(tmp_path):
    result = report(tmp_path, {
        "NASDAQ:AAA": quote(90, mode="delayed_streaming_900"),
        "BINANCE:AAAUSDT.P": quote(79, currency="USDT"),
        "LSE:BB.": quote(275.55, currency="GBX"),
    })
    (found,) = result["orders"]
    assert (found["status"], found["delay"]) == (monitor.WAITING, "delayed 15m")
    # The perpetual is past the price, but it cannot fill the order.
    assert found["perp"]["past"] is True
    (held,) = result["positions"]
    assert held["pnl_percent"] == pytest.approx(10.0)
    assert result["accounts"]["STOCKS ISA"]["age_hours"] == pytest.approx(1.0)
    text = monitor.render(result)
    assert "perp 79.00" in text and "STALE" not in text and "may have filled" not in text


def test_a_reached_level_asks_for_a_new_snapshot(tmp_path):
    result = report(tmp_path, {"NASDAQ:AAA": quote(79)})
    assert "may have filled" in monitor.render(result)


def test_only_news_is_a_change(tmp_path):
    waiting = report(tmp_path, {"NASDAQ:AAA": quote(100)})
    changes, statuses = monitor.changed_orders({}, waiting)
    assert changes == []

    near = report(tmp_path, {"NASDAQ:AAA": quote(81)})
    changes, statuses = monitor.changed_orders(statuses, near)
    assert [c["status"] for c in changes] == [monitor.NEAR]

    outage = report(tmp_path, {})
    changes, kept = monitor.changed_orders(statuses, outage)
    assert changes == [] and kept == statuses
    assert monitor.changed_orders(kept, near)[0] == []


def run_args(tmp_path, **kwargs):
    return Namespace(**{"ingest": tmp_path, "near": 3.0, "watch": None, "changes": False, "json": False, **kwargs})


def test_run_reports_an_unpriced_item_in_the_exit_code(tmp_path, capsys):
    imported(tmp_path, snapshot(orders=[order()]))

    def broken(_):
        raise urllib.error.URLError("down")

    assert monitor.run(run_args(tmp_path), STATE, quote=broken) == 2
    assert "no price" in capsys.readouterr().out


def test_changes_mode_is_silent_until_something_moves(tmp_path, capsys):
    imported(tmp_path, snapshot(orders=[order()]))
    args = run_args(tmp_path, changes=True)
    monitor.run(args, STATE, quote=lambda _: quote(100))
    assert capsys.readouterr().out == ""
    monitor.run(run_args(tmp_path), STATE, quote=lambda _: quote(79))
    capsys.readouterr()
    monitor.run(args, STATE, quote=lambda _: quote(79))
    assert "REACHED" in capsys.readouterr().out


def test_watching_too_fast_is_refused(tmp_path):
    with pytest.raises(ValueError, match="--watch"):
        monitor.run(run_args(tmp_path, watch=1), STATE)
