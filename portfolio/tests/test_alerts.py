from t212_tv import alerts


def order(**changes):
    base = {"code": "ACME_US_EQ", "ticker": "ACME", "market": "NASDAQ", "name": "Acme", "side": "buy",
            "kind": "limit", "quantity": "3", "price": "10.50", "currency": "USD"}
    return {**base, **changes}


def stored(*orders):
    return {"accounts": {"STOCKS ISA": {"account": "STOCKS ISA", "orders": list(orders), "positions": []}}}


SYMBOLS = {"ACME_US_EQ": "NASDAQ:ACME"}


class FakeTv:
    def __init__(self, *existing):
        self.alerts = list(existing)
        self.calls = []

    def __call__(self, group, verb, *args):
        self.calls.append((verb, args))
        options = dict(zip(args[::2], args[1::2]))
        if verb == "create":
            self.alerts.append(alert(100 + len(self.alerts), options["--message"], symbol=options["--symbol"]))
        if verb == "delete":
            self.alerts = [a for a in self.alerts if str(a["alert_id"]) != options["--id"]]
        return True, {"success": True, "alerts": list(self.alerts)}

    def verbs(self):
        return [verb for verb, _ in self.calls if verb != "list"]


def alert(ident, message, active=True, symbol="BATS:ACME"):
    return {"alert_id": ident, "message": message, "active": active, "symbol": symbol}


MINE = "T212 buy limit ACME @ 10.50 USD x 3 (STOCKS ISA)"
THEIRS = alert(1, "ACME Crossing 10.50")


def run(tv, *orders, apply=True, prune=False, rearm=False):
    return alerts.sync(stored(*orders), SYMBOLS, tv, apply, prune, rearm, say=lambda line: None)


def test_creates_once_with_us_symbol_and_no_expiry():
    tv = FakeTv(THEIRS)
    assert run(tv, order()) == 0
    assert run(tv, order()) == 0
    assert tv.verbs() == ["create"]
    args = tv.calls[1][1]
    assert args[args.index("--symbol") + 1] == "BATS:ACME"
    assert args[args.index("--expiry-days") + 1] == "0"
    assert args[args.index("--message") + 1] == MINE


def test_dry_run_changes_nothing():
    tv = FakeTv()
    assert run(tv, order(), apply=False, prune=True, rearm=True) == 0
    assert tv.verbs() == []


def test_same_numbers_spelled_differently_are_the_same_order():
    tv = FakeTv(alert(2, MINE))
    run(tv, order(price="10.5", quantity="3.0"), prune=True)
    assert tv.verbs() == []


def test_stale_alert_is_deleted_only_with_prune_and_others_never():
    tv = FakeTv(THEIRS, alert(2, MINE))
    run(tv, order(price="9"))
    assert tv.verbs() == ["create"]
    run(tv, order(price="9"), prune=True)
    assert tv.verbs() == ["create", "delete"]
    assert THEIRS in tv.alerts and all(a["alert_id"] != 2 for a in tv.alerts)


def test_fired_alert_waits_for_rearm():
    tv = FakeTv(alert(2, MINE, active=False))
    assert run(tv, order(), prune=True) == 0
    assert tv.verbs() == []
    assert run(tv, order(), rearm=True) == 0
    assert tv.verbs() == ["delete", "create"]


def test_unconfirmed_create_fails():
    def tv(group, verb, *args):
        return True, {"success": True, "alerts": []}

    assert run(tv, order()) == 1


def test_non_us_listing_keeps_its_symbol():
    assert alerts.alert_symbol("LSE:ACME.") == "LSE:ACME."
