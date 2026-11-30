import csv
from decimal import Decimal

from t212_tv import history
from t212_tv.api import Credentials

HEADER = "Action,Time (UTC),ISIN,Ticker,Name,ID,No. of shares,Price / share,Currency (Price / share),Total,Currency (Total)"


def api_order(number, status="FILLED", at="2026-01-05T10:00:00Z", price="10.5"):
    order = {"id": number, "ticker": "ACME_US_EQ", "createdAt": "2026-01-05T09:00:00Z", "side": "BUY", "type": "LIMIT",
             "status": status, "quantity": Decimal("3"), "limitPrice": Decimal(price),
             "instrument": {"ticker": "ACME_US_EQ", "isin": "US0000000001", "name": "Acme", "currency": "USD"}}
    fill = {"id": number * 10, "filledAt": at, "price": Decimal(price), "quantity": Decimal("3"), "type": "TRADE",
            "walletImpact": {"currency": "GBP", "netValue": Decimal("25"), "taxes": [{"currency": "GBP", "quantity": Decimal("0.04")}]}}
    return {"order": order, **({"fill": fill} if status == "FILLED" else {})}


class FakeClient:
    creds = Credentials("isa", "STOCKS ISA", "demo", "k", "s")

    def __init__(self, orders, fail_after=None):
        self.data = {"orders": orders, "dividends": [], "transactions": []}
        self.fail_after = fail_after
        self.fetched = []

    pending: list = []

    def get(self, path):
        return self.pending

    def pages(self, stream):
        for index, page in enumerate(self.data[stream]):
            if index == self.fail_after:
                raise RuntimeError("network")
            self.fetched.append((stream, index))
            yield page


def export_file(path, *rows):
    path.write_text("\n".join([HEADER, *rows]) + "\n", encoding="utf-8")
    return path


def test_sync_stores_fills_and_cancelled_orders(tmp_path):
    history.sync_api(tmp_path, FakeClient([[api_order(2, "CANCELLED"), api_order(1)]]))
    assert [o["status"] for o in history.table(tmp_path, "orders")] == ["FILLED", "CANCELLED"]
    trade, = history.trades(tmp_path)
    assert (trade["side"], trade["quantity"], trade["price"], trade["fees"]) == ("buy", "3", "10.5", '{"GBP": "0.04"}')


def dated(number, day):
    item = api_order(number, at=f"{day}T10:00:00Z")
    item["order"]["createdAt"] = f"{day}T09:00:00Z"
    return item


def walked(client):
    return [i for stream, i in client.fetched if stream == "orders"]


def test_refresh_stops_at_a_known_page_older_than_the_look_back(tmp_path):
    recent, old, oldest = [dated(3, "2099-01-01")], [dated(2, "2001-02-01")], [dated(1, "2001-01-01")]
    history.sync_api(tmp_path, FakeClient([recent, old, oldest]))
    again = FakeClient([recent, old, oldest])
    history.sync_api(tmp_path, again)
    # The recent page is unchanged but inside the look-back, so it does not stop there.
    assert walked(again) == [0, 1]
    full = FakeClient([recent, old, oldest])
    history.sync_api(tmp_path, full, full=True)
    assert walked(full) == [0, 1, 2]


def test_refresh_reaches_back_to_an_order_that_was_pending(tmp_path):
    recent, old, oldest = [dated(3, "2099-01-01")], [dated(2, "2001-02-01")], [dated(1, "2001-01-01")]
    first = FakeClient([recent, old, oldest])
    first.pending = [{"createdAt": "2001-01-01T09:00:00Z"}]
    history.sync_api(tmp_path, first)
    again = FakeClient([recent, old, oldest])
    history.sync_api(tmp_path, again)
    assert walked(again) == [0, 1, 2]


def test_refresh_walks_everything_if_pages_are_oldest_first(tmp_path):
    pages = [[dated(1, "2001-01-01")], [dated(2, "2001-02-01")], [dated(3, "2001-03-01")]]
    history.sync_api(tmp_path, FakeClient(pages[:2]))
    again = FakeClient(pages)
    history.sync_api(tmp_path, again)
    assert len(history.trades(tmp_path)) == 3


def test_an_interrupted_sync_is_walked_to_the_end_next_time(tmp_path):
    pages = [[api_order(2)], [api_order(1)]]
    try:
        history.sync_api(tmp_path, FakeClient(pages, fail_after=1))
    except RuntimeError:
        pass
    assert any("INCOMPLETE" in line for line in history.summary(tmp_path))
    again = FakeClient(pages)
    history.sync_api(tmp_path, again)
    assert [i for stream, i in again.fetched if stream == "orders"] == [0, 1]
    assert len(history.trades(tmp_path)) == 2


def test_csv_keeps_every_action_and_is_idempotent(tmp_path):
    source = export_file(
        tmp_path / "a.csv",
        "Limit buy,2026-01-05 10:00:30,US0000000001,ACME,Acme,EOF1,3,10.5,USD,25,GBP",
        "Deposit,2026-01-01 08:00:00,,,,D1,,,,100,GBP",
        "Dividend (Ordinary),2026-01-09 08:00:00,US0000000001,ACME,Acme,,3,0.1,USD,0.2,GBP",
    )
    assert history.import_csv(tmp_path, [source])["new"] == 3
    assert history.import_csv(tmp_path, [source])["same"] == 3
    assert [c["kind"] for c in history.table(tmp_path, "cash")] == ["transaction", "dividend"]


def test_a_fill_in_both_sources_counts_once_and_identical_fills_twice(tmp_path):
    row = "Limit buy,2026-01-05 10:00:30,US0000000001,ACME,Acme,{},3,10.5,USD,25,GBP"
    history.import_csv(tmp_path, [export_file(tmp_path / "a.csv", row.format("A"), row.format("B"))])
    history.sync_api(tmp_path, FakeClient([[api_order(1)]]))
    trades = history.trades(tmp_path)
    assert sorted(t["source"] for t in trades) == ["api", "csv"]
    assert next(t for t in trades if t["source"] == "api")["ticker"] == "ACME"


def test_export_writes_instruments_for_other_price_sources(tmp_path):
    history.sync_api(tmp_path, FakeClient([[api_order(1)]]))
    counts = history.export(tmp_path, tmp_path / "out", {"ACME_US_EQ": "NASDAQ:ACME"})
    assert counts["instruments"] == 1
    with (tmp_path / "out" / "instruments.csv").open() as handle:
        row, = csv.DictReader(handle)
    assert (row["isin"], row["code"], row["currency"], row["tradingview"]) == ("US0000000001", "ACME_US_EQ", "USD", "NASDAQ:ACME")
