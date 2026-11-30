"""The generated indicator must key levels so only the right instrument gets a line."""

import pytest
from t212_tv.pine import MAX_LEVELS, lookup_keys, render_pine
from t212_tv.plan import LEVEL_STYLES


def level(price, kind="entry", account=""):
    return {"kind": kind, "price": price, "quantity": 2.0, "account": account}


def instrument(ticker, exchange, currency, *levels):
    return {"ticker": ticker, "tv_symbol": f"{exchange}:{ticker}", "currency": currency, "levels": list(levels)}


AAA = instrument("AAA", "NASDAQ", "USD", level(10.5), level(8.0, "buy_limit", "STOCKS ISA"))
BBB = instrument("BBB", "NYSE", "USD", level(20.0, "sell_limit"))
EUR = instrument("CCC", "XETR", "EUR", level(30.0))
INSTRUMENTS = [AAA, BBB, EUR]
FEEDS = [
    {"name": "boats", "symbols": {"AAA": "BOATS:AAA"}},
    {"name": "perp", "symbols": {"AAA": "BINANCE:AAAUSDT.P", "BBB": "BINANCE:BBBXUSDT.P"}},
]


def render(instruments=INSTRUMENTS, feeds=FEEDS):
    return render_pine(instruments, feeds, LEVEL_STYLES)


def test_a_listing_matches_on_ticker_and_currency():
    listed, _ = lookup_keys(INSTRUMENTS, [])
    assert list(listed) == ["AAA|USD", "BBB|USD", "CCC|EUR"]


def test_a_feed_on_the_same_ticker_needs_no_alias():
    _, aliases = lookup_keys(INSTRUMENTS, FEEDS)
    assert aliases == {"AAAUSDT.P": "AAA|USD", "BBBXUSDT.P": "BBB|USD"}


def test_a_dollar_feed_never_shows_a_level_in_another_currency():
    london = instrument("BB", "LSE", "GBX", level(250.5))
    london["tv_symbol"] = "LSE:BB."
    _, aliases = lookup_keys([london], [{"name": "boats", "symbols": {"BB": "BOATS:BB"}}])
    assert aliases == {}


def test_every_level_of_an_instrument_gets_its_own_slot():
    source = render()
    assert 'if key == "AAA|USD"\n    p0 := 10.5\n    c0 := #00C853\n    t0 := "entry 10.5 x 2"\n    d0 := 0\n' in source
    assert '    p1 := 8\n    c1 := #FF9800\n    t1 := "buy limit 8 x 2"\n    d1 := -1\n' in source
    assert 'else if key == "BBB|USD"\n    p0 := 20\n' in source
    assert "max_lines_count=2" in source
    assert source.count("alertcondition(") == 2


def test_the_alias_switch_is_left_out_when_there_is_nothing_to_alias():
    assert "switch" not in render(feeds=[])


def test_accounts_are_named_only_when_there_are_two_to_tell_apart():
    both = instrument("AAA", "NASDAQ", "USD", level(1.0, account="INVEST"), level(2.0, "buy_limit", "STOCKS ISA"))
    source = render([both], [])
    assert 't0 := "entry 1 x 2 (INVEST)"' in source
    assert 't1 := "buy limit 2 x 2 (STOCKS ISA)"' in source


def test_an_account_name_cannot_break_out_of_its_string():
    hostile = level(1.0, account='x") strategy("')
    source = render([instrument("AAA", "NASDAQ", "USD", hostile, level(2.0, account="INVEST"))], [])
    assert 't0 := "entry 1 x 2 (x) strategy()"' in source


def test_an_unsafe_symbol_never_reaches_the_source():
    bad = {"ticker": "AAA", "tv_symbol": 'NASDAQ:A"A', "currency": "USD", "levels": [level(1.0)]}
    with pytest.raises(ValueError, match="Pine string"):
        render([bad], [])


def test_too_many_levels_are_refused():
    crowded = instrument("AAA", "NASDAQ", "USD", *[level(float(i + 1)) for i in range(MAX_LEVELS + 1)])
    with pytest.raises(ValueError, match="levels"):
        render([crowded], [])
