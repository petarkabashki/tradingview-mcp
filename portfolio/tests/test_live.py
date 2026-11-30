"""Web snapshots, with synthetic data: real ones hold personal trade data."""

import json
from argparse import Namespace
from decimal import Decimal

import pytest
from t212_tv import live
from t212_tv.cli import load_book
from t212_tv.plan import build_plan


def transport(payload: dict, size: int = 90) -> str:
    """What the browser script prints: ASCII JSON in checksummed parts."""
    text = json.dumps(payload, separators=(",", ":"))
    crc = live._hash(text)
    total = (len(text) + size - 1) // size
    return "\n".join(f"T212SNAP {i + 1}/{total} {crc} <<{text[i * size:(i + 1) * size]}>>" for i in range(total))


def order(code="AAA_US_EQ", detail="10 · LIMIT @ $80.00", name="Buy AAA Inc"):
    return {"code": code, "lines": [name, detail]}


def position(code="BBl_EQ", shares="2.5", value="£12.50"):
    return {
        "code": code,
        "value": value,
        "quantity": f"{shares}\xa0BB",
        "panel_quantity": shares,
        "average": "p250.5 (£2.505)",
    }


def snapshot(account="STOCKS\xa0ISA", orders=(), positions=(), taken="2026-01-02T03:04:05.000Z", **extra):
    sections = {"investments": "£12.50" if positions else "£0.00"}
    if orders:
        sections["pending-orders"] = "£600.00 reserved"
    return {
        "version": 1,
        "taken_at": taken,
        "account": account,
        "account_value": "£1,000.00",
        "cash": ["CASH", "£400.00", "Deposit"],
        "sections": sections,
        "order_rows": len(orders),
        "position_rows": len(positions),
        "orders": list(orders),
        "positions": list(positions),
        "instruments": {
            "AAA_US_EQ": {"header": ["AAA · NASDAQ", "AAA Inc", "$", "90.00"]},
            "BBl_EQ": {"header": ["BB · LSE", "BB", "p", "500.0"]},
        },
        **extra,
    }


def imported(tmp_path, *snapshots):
    return live.import_snapshots(tmp_path, "\n".join(transport(s) for s in snapshots))


def test_a_snapshot_round_trips_through_parts(tmp_path):
    imported(tmp_path, snapshot(orders=[order()], positions=[position()]))
    record = live.load_live(tmp_path)["accounts"]["STOCKS ISA"]
    assert record["cash"] == "£400.00"
    assert record["orders"][0] == {
        "code": "AAA_US_EQ", "ticker": "AAA", "market": "NASDAQ", "name": "AAA Inc",
        "side": "buy", "kind": "limit", "quantity": "10", "price": "80.00", "currency": "USD",
    }
    assert record["positions"][0]["average_price"] == "250.5"
    assert record["positions"][0]["currency"] == "GBX"


def test_two_accounts_in_one_file_are_both_kept(tmp_path):
    imported(tmp_path, snapshot(orders=[order()]), snapshot("INVEST", positions=[position()]))
    assert set(live.load_live(tmp_path)["accounts"]) == {"STOCKS ISA", "INVEST"}


def test_a_wrapped_part_still_decodes():
    text = transport(snapshot(orders=[order()]), size=10_000)
    assert live.decode(text[:80] + "\n" + text[80:])[0]["account"]


def test_escapes_turned_into_characters_on_the_way_are_restored(tmp_path):
    text = transport(snapshot(orders=[order()]), size=10_000)
    assert "\\u00a3" in text
    unescaped = text.replace("\\u00a3", "£").replace("\\u00a0", "\xa0").replace("\\u00b7", "·")
    live.import_snapshots(tmp_path, unescaped)
    assert live.load_live(tmp_path)["accounts"]["STOCKS ISA"]["cash"] == "£400.00"


def test_a_changed_character_is_refused(tmp_path):
    text = transport(snapshot(orders=[order()])).replace("80.00", "86.00")
    with pytest.raises(live.SnapshotError, match="checksum"):
        live.import_snapshots(tmp_path, text)
    assert not (tmp_path / live.LIVE_FILE).exists()


def test_a_missing_part_is_refused():
    parts = transport(snapshot(orders=[order()])).split("\n")
    with pytest.raises(live.SnapshotError, match="missing part"):
        live.decode("\n".join(parts[:1] + parts[2:]))


@pytest.mark.parametrize("detail", ["10 · STOP LIMIT @ $80.00", "£500 · LIMIT @ $80.00", "10 · LIMIT @ 80.00"])
def test_unknown_order_wording_stops_the_import(tmp_path, detail):
    with pytest.raises(live.SnapshotError, match="unrecognised pending order"):
        imported(tmp_path, snapshot(orders=[order(detail=detail)]))


def test_stop_and_sell_orders_are_read(tmp_path):
    imported(tmp_path, snapshot(orders=[order(detail="1,200.5 · Stop @ $1,080.25", name="Sell AAA Inc")]))
    _, found = live.live_orders(live.load_live(tmp_path))[0]
    assert (found.level_kind, found.quantity, found.price) == ("sell_stop", Decimal("1200.5"), Decimal("1080.25"))


def test_reserved_money_without_order_rows_is_refused(tmp_path):
    empty = snapshot(sections={"investments": "£0.00", "pending-orders": "£600.00 reserved"})
    with pytest.raises(live.SnapshotError, match="no order rows"):
        imported(tmp_path, empty)


def test_a_collapsed_investments_section_is_refused(tmp_path):
    with pytest.raises(live.SnapshotError, match="listed positions add to"):
        imported(tmp_path, snapshot(sections={"investments": "£900.00"}))


def test_a_panel_showing_another_instrument_is_refused(tmp_path):
    stale = {**position(), "panel_quantity": "9"}
    with pytest.raises(live.SnapshotError, match="panel"):
        imported(tmp_path, snapshot(positions=[stale]))


def test_one_bad_snapshot_stores_nothing(tmp_path):
    with pytest.raises(live.SnapshotError):
        imported(tmp_path, snapshot(orders=[order()]), snapshot("INVEST", sections={"investments": "£5.00"}))
    assert not (tmp_path / live.LIVE_FILE).exists()


def test_a_filled_order_is_told_apart_from_a_cancelled_one(tmp_path):
    imported(tmp_path, snapshot(orders=[order(), order(detail="5 · LIMIT @ $70.00")]))
    bought = position("AAA_US_EQ", shares="10", value="£600.00")
    bought["average"] = "$80.00"
    after = snapshot(positions=[bought], taken="2026-01-03T00:00:00.000Z", sections={"investments": "£600.00"})
    events = imported(tmp_path, after)["STOCKS ISA"]
    assert events[0].startswith("order likely filled (shares +10): buy limit AAA 10 @ 80.00")
    assert events[-1] == "new position: AAA 10 shares"
    log = (tmp_path / live.EVENTS_FILE).read_text(encoding="utf-8")
    assert "likely filled" in log

    cancelled = snapshot(positions=[bought], sections={"investments": "£600.00"}, taken="2026-01-04T00:00:00.000Z")
    assert imported(tmp_path, cancelled)["STOCKS ISA"] == []


def test_an_order_that_vanishes_with_no_new_shares_is_not_called_filled(tmp_path):
    imported(tmp_path, snapshot(orders=[order()]))
    events = imported(tmp_path, snapshot(taken="2026-01-03T00:00:00.000Z"))["STOCKS ISA"]
    assert events == ["order gone: cancelled, replaced or expired: buy limit AAA 10 @ 80.00 USD"]


def test_two_identical_orders_are_two_orders(tmp_path):
    imported(tmp_path, snapshot(orders=[order(), order()]))
    events = imported(tmp_path, snapshot(orders=[order()], taken="2026-01-03T00:00:00.000Z"))["STOCKS ISA"]
    assert len(events) == 1


def test_an_older_snapshot_does_not_replace_a_newer_one(tmp_path):
    imported(tmp_path, snapshot(orders=[order()], taken="2026-01-05T00:00:00.000Z"))
    events = imported(tmp_path, snapshot(taken="2026-01-03T00:00:00.000Z"))["STOCKS ISA"]
    assert "older" in events[0]
    assert live.load_live(tmp_path)["accounts"]["STOCKS ISA"]["orders"]


def test_the_same_holding_in_two_accounts_is_pooled_for_pnl(tmp_path):
    cheaper = {**position(shares="7.5", value="£37.50"), "average": "p200 (£2.00)"}
    imported(
        tmp_path,
        snapshot(positions=[position()]),
        snapshot("INVEST", positions=[cheaper], sections={"investments": "£37.50"}),
    )
    stored = live.load_live(tmp_path)
    (pooled,) = live.live_positions(stored)
    assert pooled.shares == Decimal("10")
    assert pooled.entry_price == Decimal("212.625")
    assert len(live.account_positions(stored)) == 2


def test_a_plan_from_a_snapshot_draws_orders_and_entries(tmp_path):
    imported(tmp_path, snapshot(orders=[order()], positions=[position()]))
    book = load_book(Namespace(ingest=tmp_path, source="auto"))
    symbols = {"AAA_US_EQ": "NASDAQ:AAA", "BBl_EQ": "LSE:BB."}
    plan = build_plan(book.positions, symbols, {}, orders=book.orders, holdings=book.holdings)
    assert [(i["tv_symbol"], [level["kind"] for level in i["levels"]]) for i in plan["instruments"]] == [
        ("LSE:BB.", ["entry"]),
        ("NASDAQ:AAA", ["buy_limit"]),
    ]


def test_orders_alone_make_a_plan(tmp_path):
    imported(tmp_path, snapshot(orders=[order()]))
    book = load_book(Namespace(ingest=tmp_path, source="auto"))
    plan = build_plan(book.positions, {"AAA_US_EQ": "NASDAQ:AAA"}, {}, orders=book.orders, holdings=book.holdings)
    assert plan["instruments"][0]["levels"][0]["price"] == 80.0
