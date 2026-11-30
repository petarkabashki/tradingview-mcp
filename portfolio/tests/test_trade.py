import io
import json
import urllib.error
from decimal import Decimal

import pytest

from t212_tv import trade
from t212_tv.api import ApiError, Credentials

CREDS = Credentials("isa", "STOCKS ISA", "demo", "test-key", "test-secret")
CODE = "ACME_US_EQ"


class Tty(io.StringIO):
    def isatty(self):
        return True


def pending(**changes):
    base = {"id": 7, "ticker": CODE, "type": "LIMIT", "strategy": "QUANTITY", "side": "BUY", "status": "NEW",
            "quantity": Decimal("3"), "filledQuantity": Decimal("0"), "limitPrice": Decimal("10"),
            "timeInForce": "GOOD_TILL_CANCEL"}
    return {**base, **changes}


class FakeExchange:
    """Stands in for the API at the client level: no request is ever made."""

    creds = CREDS

    def __init__(self, orders=(), ends="CANCELLED", late_fill="0", place_error=None, cancel_error=None, stuck=False):
        self.orders = {o["id"]: o for o in orders}
        self.ends, self.late_fill = ends, Decimal(late_fill)
        self.place_error, self.cancel_error, self.stuck = place_error, cancel_error, stuck
        self.sent = []
        self.done = {}

    def pending(self):
        return list(self.orders.values())

    def order(self, order_id):
        return self.orders.get(order_id)

    def cancel(self, order_id):
        self.sent.append(("cancel", order_id))
        if not self.stuck:
            old = self.orders.pop(order_id)
            self.done[order_id] = {**old, "status": self.ends, "filledQuantity": old["filledQuantity"] + self.late_fill}
        if self.cancel_error:
            raise self.cancel_error

    def finished(self, order_id, code):
        return self.done.get(order_id)

    def place_limit(self, code, quantity, price, validity):
        self.sent.append(("place", code, quantity, price, validity))
        if self.place_error:
            raise self.place_error
        return pending(id=8, quantity=quantity, limitPrice=price, timeInForce=validity)


def session(tmp_path, exchange, answer=None, price=(Decimal("20"), "USD")):
    said = []

    def ask(prompt):
        if answer is not None:
            return answer
        return said[-1].strip().splitlines()[-1].strip()  # types the phrase shown

    made = trade.Session(exchange, tmp_path, lambda code: price, ask=ask, say=said.append, sleep=lambda s: None)
    return made, said


def audit(tmp_path):
    return [json.loads(line) for line in (tmp_path / trade.AUDIT_FILE).read_text().splitlines()]


@pytest.mark.parametrize("marker", trade.AGENT_MARKERS)
def test_refused_inside_an_agent(marker):
    with pytest.raises(trade.Refused, match="agent"):
        trade.require_human({marker: "1"}, (Tty(), Tty()), list)


def test_refused_without_a_terminal():
    with pytest.raises(trade.Refused, match="terminal"):
        trade.require_human({}, (Tty(), io.StringIO()), list)
    trade.require_human({}, (Tty(), Tty()), list)


def fake_proc(root, *chain):
    """Processes from the youngest up; each is (name, command line words)."""
    for index, (name, words) in enumerate(chain):
        pid, parent = 100 + index, 101 + index if index + 1 < len(chain) else 1
        (root / str(pid)).mkdir()
        (root / str(pid) / "stat").write_text(f"{pid} ({name}) S {parent} 0 0")
        (root / str(pid) / "cmdline").write_bytes("\0".join(words).encode() + b"\0")
    return trade.agent_ancestors(root, 100)


@pytest.mark.parametrize("name, words, agent", [
    ("claude", ["claude"], "claude"),
    ("2.1.0", ["/home/x/.local/bin/claude"], "claude"),
    ("codex", ["/opt/codex/bin/codex", "exec"], "codex"),
    ("grok-1.0.0-linu", ["grok"], "grok"),
    ("python", ["/venv/bin/python", "/venv/bin/omnigent"], "omnigent"),
    ("python", ["python", "-m", "omnigent.server"], "omnigent"),
    ("node", ["node", "/usr/bin/gemini"], "gemini"),
])
def test_an_agent_among_the_parents_is_found(tmp_path, name, words, agent):
    assert agent in fake_proc(tmp_path, ("t212-order", ["t212-order"]), (name, words), ("zsh", ["zsh"]))


def test_a_persons_own_shell_has_no_agent_parent(tmp_path):
    chain = [("python", ["python", "t212-order"]), ("uv", ["uv", "run"]), ("zsh (login)", ["-zsh"]),
             ("tmux: server", ["tmux"]), ("claude-notes", ["vim", "/home/x/claude/notes.md"])]
    assert fake_proc(tmp_path, *chain) == []


def test_refused_when_started_by_an_agent_without_markers():
    with pytest.raises(trade.Refused, match="started by codex"):
        trade.require_human({}, (Tty(), Tty()), lambda: ["codex"])


def test_main_refuses_before_reading_any_key(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setattr(trade, "credentials_for", lambda *a: pytest.fail("key was read"))
    assert trade.main(["cancel", "7", "--env", "demo", "--ingest", str(tmp_path)]) == 1
    assert "agent session" in capsys.readouterr().err


def test_sell_is_sent_as_a_negative_quantity_after_confirmation(tmp_path):
    exchange = FakeExchange()
    s, _ = session(tmp_path, exchange, price=(Decimal("9"), "USD"))
    assert trade.cmd_place(s, "sell", CODE, "3", "10", "gtc") == 0
    assert exchange.sent == [("place", CODE, Decimal("-3"), Decimal("10"), "GOOD_TILL_CANCEL")]
    assert [e["outcome"] for e in audit(tmp_path)] == ["sending", "accepted"]
    assert "test-secret" not in (tmp_path / trade.AUDIT_FILE).read_text()


@pytest.mark.parametrize("answer", ["", "yes", "y", "BUY 3 ACME_US_EQ @ 10 LIVE"])
def test_anything_but_the_phrase_sends_nothing(tmp_path, answer):
    exchange = FakeExchange()
    s, _ = session(tmp_path, exchange, answer=answer)
    with pytest.raises(trade.Refused):
        trade.cmd_place(s, "buy", CODE, "3", "10", "day")
    assert exchange.sent == []


def test_a_marketable_price_must_be_acknowledged(tmp_path):
    s, _ = session(tmp_path, FakeExchange(), answer=f"BUY 3 {CODE} @ 25 DEMO")
    with pytest.raises(trade.Refused):
        trade.cmd_place(s, "buy", CODE, "3", "25", "day")


@pytest.mark.parametrize("quantity", ["0", "-1", "NaN", "inf", "many"])
def test_bad_numbers_are_refused(tmp_path, quantity):
    exchange = FakeExchange()
    s, _ = session(tmp_path, exchange)
    with pytest.raises(trade.Refused):
        trade.cmd_place(s, "buy", CODE, quantity, "10", "day")
    assert exchange.sent == []


def test_value_cap(tmp_path):
    exchange = FakeExchange()
    exchange.creds = Credentials("isa", "STOCKS ISA", "demo", "k", "s", {"T212_MAX_ORDER_VALUE": "20"})
    s, _ = session(tmp_path, exchange)
    with pytest.raises(trade.Refused, match="MAX"):
        trade.cmd_place(s, "buy", CODE, "3", "10", "day")


def test_unknown_outcome_is_reported_and_not_retried(tmp_path):
    exchange = FakeExchange(place_error=trade.Uncertain("timed out"))
    s, said = session(tmp_path, exchange)
    assert trade.cmd_place(s, "buy", CODE, "3", "10", "day") == 3
    assert len(exchange.sent) == 1 and any("Do NOT run this again" in line for line in said)


def test_cancel(tmp_path):
    exchange = FakeExchange([pending()])
    s, _ = session(tmp_path, exchange)
    assert trade.cmd_cancel(s, 7) == 0
    assert exchange.sent == [("cancel", 7)]


def test_move_cancels_then_places_the_open_quantity(tmp_path):
    exchange = FakeExchange([pending(filledQuantity=Decimal("1"))])
    s, _ = session(tmp_path, exchange)
    assert trade.cmd_move(s, 7, "9") == 0
    assert exchange.sent == [("cancel", 7), ("place", CODE, Decimal("2"), Decimal("9"), "GOOD_TILL_CANCEL")]


def test_move_takes_off_what_filled_during_the_cancel(tmp_path):
    exchange = FakeExchange([pending()], late_fill="1")
    s, _ = session(tmp_path, exchange)
    assert trade.cmd_move(s, 7, "9") == 0
    assert exchange.sent[1][2] == Decimal("2")


@pytest.mark.parametrize("exchange, code", [
    (FakeExchange([pending()], ends="FILLED", late_fill="3"), 1),
    (FakeExchange([pending()], stuck=True), 3),
    (FakeExchange([pending()], stuck=True, cancel_error=trade.Uncertain("timed out")), 3),
])
def test_move_places_nothing_unless_the_cancel_is_confirmed(tmp_path, exchange, code):
    s, _ = session(tmp_path, exchange)
    assert trade.cmd_move(s, 7, "9") == code
    assert [sent[0] for sent in exchange.sent] == ["cancel"]


def test_move_says_how_to_restore_when_the_new_order_fails(tmp_path):
    exchange = FakeExchange([pending()], place_error=ApiError("rejected", 400))
    s, said = session(tmp_path, exchange)
    assert trade.cmd_move(s, 7, "9") == 1
    text = "\n".join(said)
    assert "old one" in text and f"order buy {CODE} 3 10 --validity gtc --env demo" in text


def test_move_stops_if_the_order_changed_while_confirming(tmp_path):
    exchange = FakeExchange([pending()])

    def ask(prompt):
        exchange.orders[7] = pending(filledQuantity=Decimal("1"))
        return f"MOVE 7 {CODE} TO 3 @ 9 DEMO"

    s = trade.Session(exchange, tmp_path, lambda code: (Decimal("20"), "USD"), ask=ask, say=lambda x: None)
    with pytest.raises(trade.Refused, match="changed"):
        trade.cmd_move(s, 7, "9")
    assert exchange.sent == []


class Opener:
    def __init__(self, error):
        self.error, self.requests = error, []

    def open(self, request, timeout):
        self.requests.append(request)
        raise self.error


@pytest.mark.parametrize("error, kind", [
    (urllib.error.HTTPError("u", 400, "x", {}, None), ApiError),
    (urllib.error.HTTPError("u", 408, "x", {}, None), trade.Uncertain),
    (urllib.error.HTTPError("u", 429, "x", {}, None), ApiError),
    (urllib.error.HTTPError("u", 502, "x", {}, None), trade.Uncertain),
    (urllib.error.URLError("reset"), trade.Uncertain),
    (TimeoutError(), trade.Uncertain),
])
def test_an_order_request_is_sent_exactly_once(error, kind):
    opener = Opener(error)
    client = trade.TradeClient(CREDS, opener=opener, sleep=lambda s: None)
    with pytest.raises(ApiError) as caught:
        client.place_limit(CODE, Decimal("1"), Decimal("10"), "DAY")
    assert type(caught.value) is kind
    assert len(opener.requests) == 1
    assert json.loads(opener.requests[0].data) == {"ticker": CODE, "quantity": 1.0, "limitPrice": 10.0, "timeValidity": "DAY"}


def test_code_resolution_never_guesses(tmp_path):
    assert trade.resolve_code(tmp_path, CODE) == CODE
    with pytest.raises(trade.Refused, match="not in the stored data"):
        trade.resolve_code(tmp_path, "ACME")


def history_client(*items):
    client = trade.TradeClient(CREDS)
    client.get = lambda path, params=None: {"items": list(items)}
    return client


def entry(status, filled=None, fill=None):
    order = {"id": 7, "status": status, **({"filledQuantity": Decimal(filled)} if filled else {})}
    return {"order": order, **({"fill": {"quantity": Decimal(fill)}} if fill else {})}


def test_history_counts_the_most_filled_any_entry_shows():
    ended = history_client(entry("CANCELLED", "0", "1")).finished(7, CODE)
    assert (ended["status"], ended["filledQuantity"]) == ("CANCELLED", Decimal("1"))
    ended = history_client(entry("PARTIALLY_FILLED", "2"), entry("CANCELLED")).finished(7, CODE)
    assert (ended["status"], ended["filledQuantity"]) == ("CANCELLED", Decimal("2"))


def test_history_without_a_final_entry_is_not_an_ending():
    assert history_client(entry("PARTIALLY_FILLED", "2")).finished(7, CODE) is None
    assert history_client(entry("CANCELLED"), entry("FILLED", "3")).finished(7, CODE)["status"] == "FILLED"


def test_move_waits_out_a_record_that_is_behind(tmp_path):
    exchange = FakeExchange([pending(filledQuantity=Decimal("2"))], late_fill="-1")
    s, _ = session(tmp_path, exchange)
    assert trade.cmd_move(s, 7, "9") == 3
    assert [sent[0] for sent in exchange.sent] == ["cancel"]


@pytest.mark.parametrize("change", [{"status": "CANCELLING"}, {"timeInForce": "DAY"}])
def test_move_stops_if_status_or_validity_changed(tmp_path, change):
    exchange = FakeExchange([pending()])

    def ask(prompt):
        exchange.orders[7] = pending(**change)
        return f"MOVE 7 {CODE} TO 3 @ 9 DEMO"

    s = trade.Session(exchange, tmp_path, lambda code: None, ask=ask, say=lambda x: None)
    with pytest.raises(trade.Refused, match="changed"):
        trade.cmd_move(s, 7, "9")
    assert exchange.sent == []


@pytest.mark.parametrize("error", [ApiError("gone", 404), trade.Uncertain("timed out")])
def test_move_does_not_replace_an_order_it_may_not_have_cancelled(tmp_path, error):
    exchange = FakeExchange([pending()], cancel_error=error)
    s, said = session(tmp_path, exchange)
    assert trade.cmd_move(s, 7, "9") == 1
    assert [sent[0] for sent in exchange.sent] == ["cancel"]
    assert "not certainly by this command" in "\n".join(said)


def test_restore_allows_for_late_fills_and_names_the_profile(tmp_path):
    exchange = FakeExchange([pending(quantity=Decimal("10"))], late_fill="4", place_error=ApiError("no", 400))
    exchange.creds = Credentials("invest", "INVEST", "demo", "k", "s")
    s, said = session(tmp_path, exchange)
    assert trade.cmd_move(s, 7, "9", "8") == 1
    assert f"order buy {CODE} 6 10 --validity gtc --env demo --profile invest --ingest" in "\n".join(said)


def test_interrupt_after_the_cancel_says_where_things_stand(tmp_path):
    exchange = FakeExchange([pending()], place_error=KeyboardInterrupt())
    s, said = session(tmp_path, exchange)
    with pytest.raises(KeyboardInterrupt):
        trade.cmd_move(s, 7, "9")
    text = "\n".join(said)
    assert "old order is CANCELLED" in text and "To restore" in text


def test_nothing_is_sent_if_it_cannot_be_logged(tmp_path):
    (tmp_path / trade.AUDIT_FILE).mkdir()
    exchange = FakeExchange()
    s, _ = session(tmp_path, exchange)
    with pytest.raises(trade.Refused, match="audit"):
        trade.cmd_place(s, "buy", CODE, "3", "10", "day")
    assert exchange.sent == []


def test_a_log_failure_after_sending_still_reports_the_result(tmp_path):
    exchange = FakeExchange()
    s, said = session(tmp_path, exchange)
    real = exchange.place_limit

    def place(*args):
        (tmp_path / trade.AUDIT_FILE).unlink()
        (tmp_path / trade.AUDIT_FILE).mkdir()
        return real(*args)

    exchange.place_limit = place
    assert trade.cmd_place(s, "buy", CODE, "3", "10", "day") == 0
    assert any("Accepted" in line for line in said)


def test_a_rejected_answer_is_not_success(tmp_path):
    exchange = FakeExchange()
    exchange.place_limit = lambda *args: pending(id=8, status="REJECTED")
    s, _ = session(tmp_path, exchange)
    assert trade.cmd_place(s, "buy", CODE, "3", "10", "day") == 1


def test_only_one_change_at_a_time(tmp_path):
    first, _ = session(tmp_path, FakeExchange())
    exchange = FakeExchange()
    second, _ = session(tmp_path, exchange)
    with first.exclusive():
        with pytest.raises(trade.Refused, match="in progress"):
            trade.cmd_place(second, "buy", CODE, "3", "10", "day")
    assert exchange.sent == []


def test_a_refused_cancel_leaves_the_order_and_offers_no_second_one(tmp_path):
    exchange = FakeExchange([pending()], cancel_error=ApiError("forbidden", 403))
    s, said = session(tmp_path, exchange)
    with pytest.raises(ApiError):
        trade.cmd_move(s, 7, "9")
    assert [sent[0] for sent in exchange.sent] == ["cancel"]
    assert "To restore" not in "\n".join(said)


def test_interrupt_while_cancelling_offers_no_command(tmp_path):
    exchange = FakeExchange([pending()], cancel_error=KeyboardInterrupt())
    s, said = session(tmp_path, exchange)
    with pytest.raises(KeyboardInterrupt):
        trade.cmd_move(s, 7, "9")
    text = "\n".join(said)
    assert "may be cancelled" in text and "To restore" not in text
