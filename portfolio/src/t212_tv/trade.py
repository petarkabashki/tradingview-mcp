"""`t212-order`: place, cancel and move Trading 212 limit orders. For a person only.

Every change needs a terminal and a typed confirmation that spells out the
order, and the command refuses to run inside a coding agent. That stops mistakes
and automation; it is not a security boundary, since anything that can read the
key can call the API. So the trade key is separate from the read key, and may be
typed at each run instead of stored.

The API is in beta. Its order requests are not idempotent, so nothing here is
retried: when the outcome is unknown it says so. It has no "modify" request, so
a move is a cancel followed by a new order, with a gap between them.
"""

import argparse
import contextlib
import getpass
import http.client
import json
import os
import re
import shlex
import sys
import time
import urllib.error
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from t212_tv import live
from t212_tv.api import HOSTS, PREFIX, ApiError, Client, Credentials, credentials_path, describe_error, load_credentials
from t212_tv.pull import INSTRUMENTS_FILE

AUDIT_FILE = "t212-orders-audit.log"
LOCK_FILE = ".t212-order.lock"
# Set by agent tools in the shells they start: Claude Code, Codex, Grok, Omnigent,
# Gemini CLI, Cursor's agent, OpenCode, and the generic AI_AGENT.
AGENT_MARKERS = (
    "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT",
    "CODEX_THREAD_ID", "CODEX_CI", "CODEX_SANDBOX", "CODEX_SANDBOX_NETWORK_DISABLED",
    "GROK_AGENT", "OMNIGENT", "GEMINI_CLI", "CURSOR_AGENT", "OPENCODE", "AI_AGENT",
)
# The same tools by program name, for a shell that lost or never had a marker.
AGENT_PROGRAMS = re.compile(r"(claude|codex|grok|omnigent|gemini|cursor-agent|opencode|aider)(-\d.*)?")
VALIDITY = {"day": "DAY", "gtc": "GOOD_TILL_CANCEL"}
MOVABLE = {"NEW", "CONFIRMED", "UNCONFIRMED", "LOCAL", "PARTIALLY_FILLED"}
# An order in one of these will not change again.
FINAL = ("FILLED", "REPLACED", "REJECTED", "CANCELLED")  # most cautious first
FAR_PERCENT = Decimal(25)
SETTLE_ATTEMPTS = 12


class Refused(RuntimeError):
    """Stopped before anything was sent."""


class Uncertain(ApiError):
    """The request may or may not have taken effect."""


def agent_ancestors(proc: Path = Path("/proc"), pid: int | None = None) -> list[str]:
    """Agent tools among the processes that started this one. Needs /proc (Linux)."""
    found, seen = [], set()
    pid = os.getpid() if pid is None else pid
    while pid > 1 and pid not in seen:
        seen.add(pid)
        folder = proc / str(pid)
        try:
            stat = (folder / "stat").read_text(errors="replace")
            words = (folder / "cmdline").read_bytes().decode(errors="replace").split("\0")
        except OSError:
            break
        # "pid (name) state parent ...", where the name may itself hold spaces or brackets.
        name = stat[stat.find("(") + 1 : stat.rfind(")")]
        # The program, or the script an interpreter runs (`python -m omnigent.server`).
        script = words[2].split(".")[0] if words[1:2] == ["-m"] and len(words) > 2 else "".join(words[1:2])
        for word in (name, words[0], script):
            base = os.path.basename(word)
            if AGENT_PROGRAMS.fullmatch(base) and base not in found:
                found.append(base)
        pid = int(stat[stat.rfind(")") + 1 :].split()[1])
    return found


def require_human(environ=os.environ, streams=None, ancestors=agent_ancestors) -> None:
    found = [name for name in AGENT_MARKERS if name in environ]
    found += [f"started by {name}" for name in ancestors()]
    if found:
        raise Refused(
            f"Order changes are for a person at a terminal, and this looks like an agent session ({', '.join(found)}). "
            "Run the command yourself in your own terminal."
        )
    if not all(s.isatty() for s in (streams or (sys.stdin, sys.stdout))):
        raise Refused("Order changes need an interactive terminal; input and output may not be piped.")


class TradeClient(Client):
    def _send(self, method: str, path: str, body: dict | None = None):
        """Exactly one attempt."""
        route = path.partition("?")[0]
        self._wait(route)
        try:
            payload, headers = self._once(method, path, body)
        except urllib.error.HTTPError as err:
            # A 4xx is a refusal. A timeout or server error says nothing either way.
            if 400 <= err.code < 500 and err.code != 408:
                detail = err.read().decode("utf-8", "replace")[:300] if err.fp else ""
                raise ApiError(f"{describe_error(err.code, route)}. {detail}".strip(), err.code) from err
            raise Uncertain(describe_error(err.code, route), err.code) from err
        except (OSError, http.client.HTTPException, ValueError) as err:
            raise Uncertain(f"{route}: no clear answer: {getattr(err, 'reason', err)}") from err
        self._note_limit(route, headers)
        return payload

    def place_limit(self, code: str, signed_quantity: Decimal, price: Decimal, validity: str) -> dict:
        body = {"ticker": code, "quantity": float(signed_quantity), "limitPrice": float(price), "timeValidity": validity}
        return self._send("POST", f"{PREFIX}orders/limit", body)

    def cancel(self, order_id: int) -> None:
        self._send("DELETE", f"{PREFIX}orders/{int(order_id)}")

    def pending(self) -> list[dict]:
        return self.get(f"{PREFIX}orders")

    def order(self, order_id: int) -> dict | None:
        try:
            return self.get(f"{PREFIX}orders/{int(order_id)}")
        except ApiError as err:
            if err.status == 404:
                return None
            raise

    def finished(self, order_id: int, code: str) -> dict | None:
        """The order's final state in the history, or None while there is none."""
        payload = self.get(f"{PREFIX}history/orders", {"ticker": code, "limit": 50})
        found = [i for i in payload.get("items", []) if (i.get("order") or {}).get("id") == int(order_id)]
        final = [i["order"] for i in found if i["order"].get("status") in FINAL]
        if not final:
            return None
        # An order may be listed once per fill. Count the most that any of it shows,
        # and call it cancelled only if no final entry says otherwise.
        listed = max(abs(Decimal(str(i["order"].get("filledQuantity") or 0))) for i in found)
        filled = sum(abs(Decimal(str(i["fill"].get("quantity") or 0))) for i in found if i.get("fill"))
        order = min(final, key=lambda o: FINAL.index(o["status"]))
        return {**order, "filledQuantity": max(listed, filled)}


@dataclass
class Session:
    client: TradeClient
    ingest: Path
    price_of: object  # code -> (last price, currency) or None
    ask: object = input
    say: object = print
    sleep: object = time.sleep

    @property
    def env(self) -> str:
        return self.client.creds.env

    def audit(self, action: str, outcome: str, **detail) -> None:
        """Log a step. Nothing is sent unless it can be logged; a later failure only warns."""
        entry = {
            "at": datetime.now(UTC).isoformat(timespec="seconds"), "env": self.env,
            "account": self.client.creds.account, "action": action, "outcome": outcome, **detail,
        }
        try:
            self.ingest.mkdir(parents=True, exist_ok=True)
            with (self.ingest / AUDIT_FILE).open("a", encoding="utf-8") as log:
                log.write(json.dumps(entry, default=str) + "\n")
        except OSError as err:
            if outcome == "sending":
                raise Refused(f"Cannot write the audit log, so nothing was sent: {err}") from err
            self.say(f"WARNING: could not write the audit log ({err}): {json.dumps(entry, default=str)}")

    @contextlib.contextmanager
    def exclusive(self):
        """One change at a time, so two terminals cannot both replace one order."""
        try:
            import fcntl
        except ImportError:  # no flock on Windows
            yield
            return
        try:
            self.ingest.mkdir(parents=True, exist_ok=True)
            handle = (self.ingest / LOCK_FILE).open("a")
        except OSError as err:
            raise Refused(f"Cannot write to {self.ingest}, so nothing was sent: {err}") from err
        with handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as err:
                raise Refused("Another t212-order change is in progress. Nothing was sent.") from err
            yield

    def confirm(self, phrase: str) -> None:
        self.say(f"\nType exactly this to go ahead, anything else stops:\n  {phrase}")
        if self.ask("> ").strip() != phrase:
            raise Refused("Not confirmed. Nothing was sent.")

    def banner(self) -> None:
        money = "LIVE account, real money" if self.env == "live" else "demo account, paper money"
        self.say(f"\n{self.client.creds.account}: {money}")


def positive(text: str, what: str) -> Decimal:
    try:
        value = Decimal(str(text))
    except InvalidOperation as err:
        raise Refused(f"{what} is not a number: {text!r}") from err
    if not value.is_finite() or value <= 0:
        raise Refused(f"{what} must be above zero: {text}")
    return value


def plain(value) -> str:
    return format(Decimal(str(value)).normalize(), "f")


def resolve_code(ingest: Path, name: str) -> str:
    """`AAPL` or `AAPL_US_EQ` to the Trading 212 code; never a guess."""
    if "_" in name:
        return name
    wanted = name.upper()
    found = {
        item["code"]
        for record in live.load_live(ingest)["accounts"].values()
        for item in [*record["orders"], *record["positions"]]
        if item["ticker"].upper() == wanted
    }
    path = ingest / INSTRUMENTS_FILE
    if not found and path.exists():
        cache = json.loads(path.read_text(encoding="utf-8"))
        found = {code for code, row in cache.items() if (row.get("ticker") or "").upper() == wanted}
    if len(found) != 1:
        why = f"matches {sorted(found)}" if found else "is not in the stored data"
        raise Refused(f"{name} {why}. Give the Trading 212 code, such as AAPL_US_EQ.")
    return found.pop()


def market_warnings(side: str, price: Decimal, quote) -> tuple[list[str], str]:
    """Warnings, and the word the confirmation must carry if it would fill at once."""
    if not quote:
        return ["No current price was found, so the limit price is unchecked."], ""
    last, currency = Decimal(str(quote[0])), quote[1]
    away = (price / last - 1) * 100
    lines = [f"Last price {plain(last)} {currency} (may be delayed); this limit is {away:+.1f}% from it."]
    if abs(away) > FAR_PERCENT:
        lines.append(f"That is more than {FAR_PERCENT}% away. Check the price and its currency.")
    marketable = price >= last if side == "buy" else price <= last
    if marketable:
        lines.append(f"A {side} limit here is at or past the market: it is likely to fill immediately.")
    return lines, " MARKETABLE" if marketable else ""


def check_value(session: Session, quantity: Decimal, price: Decimal) -> None:
    cap = session.client.creds.options.get("T212_MAX_ORDER_VALUE")
    if cap and quantity * price > Decimal(cap):
        raise Refused(f"Order value {quantity * price:,.2f} is above T212_MAX_ORDER_VALUE={cap}.")


def describe(order: dict) -> str:
    price = order.get("limitPrice") if order.get("type") == "LIMIT" else order.get("stopPrice")
    filled = abs(Decimal(str(order.get("filledQuantity") or 0)))
    done = f", {plain(filled)} filled" if filled else ""
    return (
        f"id {order.get('id')}: {order.get('side')} {order.get('type')} {order.get('ticker')} "
        f"{plain(abs(Decimal(str(order.get('quantity') or 0))))} @ {price} "
        f"{order.get('timeInForce')} {order.get('status')}{done}"
    )


def submit(session: Session, side: str, code: str, quantity: Decimal, price: Decimal, validity: str) -> int:
    signed = quantity if side == "buy" else -quantity
    detail = {"side": side, "code": code, "quantity": quantity, "price": price, "validity": validity}
    session.audit("place", "sending", **detail)
    try:
        placed = session.client.place_limit(code, signed, price, validity)
    except Uncertain as err:
        session.audit("place", "UNKNOWN", error=str(err), **detail)
        session.say(f"\nUNKNOWN whether the order was placed: {err}")
        session.say("Do NOT run this again yet. Check with `t212-order list` and in the Trading 212 app first.")
        return 3
    except ApiError as err:
        session.audit("place", "refused", error=str(err), **detail)
        session.say(f"\nNot placed: {err}")
        return 1
    except BaseException:
        session.audit("place", "UNKNOWN", error="interrupted", **detail)
        session.say("\nStopped while sending: it is UNKNOWN whether the order was placed.")
        raise
    if not isinstance(placed, dict) or placed.get("id") is None:
        session.audit("place", "UNKNOWN", error="accepted without an order id", **detail)
        session.say("\nThe request was answered without an order id, so it is UNKNOWN whether an order exists.")
        session.say("Do NOT run this again yet. Check with `t212-order list` and in the Trading 212 app first.")
        return 3
    if placed.get("status") in ("REJECTED", "CANCELLED"):
        session.audit("place", placed["status"], order_id=placed["id"], **detail)
        session.say(f"\nNot placed: Trading 212 answered {placed['status']}.")
        return 1
    session.audit("place", "accepted", order_id=placed["id"], **detail)
    session.say(f"\nAccepted: {describe(placed)}")
    session.say("Refresh the stored data: `scripts/t212.sh refresh`.")
    return 0


def cmd_place(session: Session, side: str, name: str, quantity: str, price: str, validity: str) -> int:
    code = resolve_code(session.ingest, name)
    shares, limit = positive(quantity, "Quantity"), positive(price, "Limit price")
    check_value(session, shares, limit)
    session.banner()
    session.say(f"New order: {side.upper()} LIMIT {code} {plain(shares)} @ {plain(limit)} ({VALIDITY[validity]})")
    session.say(f"Value at the limit: {shares * limit:,.2f} in the instrument's currency")
    warnings, extra = market_warnings(side, limit, session.price_of(code))
    for line in warnings:
        session.say(f"  {line}")
    existing = [o for o in session.client.pending() if o.get("ticker") == code]
    if existing:
        session.say("Already pending on this instrument (a new order is added to these):")
        for order in existing:
            session.say(f"  {describe(order)}")
    with session.exclusive():
        session.confirm(f"{side.upper()} {plain(shares)} {code} @ {plain(limit)} {session.env.upper()}{extra}")
        return submit(session, side, code, shares, limit, VALIDITY[validity])


def _pending(session: Session, order_id: int) -> dict:
    order = session.client.order(order_id)
    if not order:
        raise Refused(f"No pending order {order_id}. `t212-order list` shows what is pending.")
    return order


def filled_of(order: dict) -> Decimal:
    return abs(Decimal(str(order.get("filledQuantity") or 0)))


def _cancel(session: Session, order: dict) -> tuple[dict | None, bool]:
    """Cancel and wait until the history says how it ended.

    Returns (final order, or None if unknown; whether our own request was accepted).
    """
    order_id, code = order["id"], order["ticker"]
    session.audit("cancel", "sending", order_id=order_id, code=code)
    accepted = False
    try:
        session.client.cancel(order_id)
        accepted = True
    except Uncertain as err:
        session.say(f"No clear answer to the cancel: {err}. Checking what happened.")
    except ApiError as err:
        if err.status != 404:
            session.audit("cancel", "refused", order_id=order_id, error=str(err))
            raise
        session.say("It was no longer pending when the cancel arrived.")
    for attempt in range(SETTLE_ATTEMPTS):
        session.sleep(min(2 + attempt, 6))
        try:
            if session.client.order(order_id) is None:
                ended = session.client.finished(order_id, code)
                # A record showing less filled than already seen is out of date.
                if ended and filled_of(ended) >= filled_of(order):
                    session.audit("cancel", ended["status"], order_id=order_id, filled=ended.get("filledQuantity"))
                    return ended, accepted
        except ApiError as err:
            session.say(f"  still checking: {err}")
    session.audit("cancel", "UNKNOWN", order_id=order_id)
    return None, accepted


def cmd_cancel(session: Session, order_id: int) -> int:
    order = _pending(session, order_id)
    session.banner()
    session.say(f"Cancel: {describe(order)}")
    with session.exclusive():
        session.confirm(f"CANCEL {order['id']} {order['ticker']} {session.env.upper()}")
        ended, _ = _cancel(session, order)
    if not ended:
        session.say("\nUNKNOWN how the order ended. Check the Trading 212 app before doing anything else.")
        return 3
    session.say(f"\nOrder {order_id} ended as {ended['status']}; {plain(filled_of(ended))} filled.")
    return 0 if ended["status"] == "CANCELLED" else 1


def restore_command(session: Session, order: dict, filled: Decimal) -> str:
    """How to put back what was left of a cancelled order."""
    left = abs(Decimal(str(order["quantity"]))) - filled
    if left <= 0:
        return "Nothing of the old order was left to restore."
    validity = next(k for k, v in VALIDITY.items() if v == order["timeInForce"])
    command = [
        "scripts/t212.sh", "order", order["side"].lower(), order["ticker"], plain(left), plain(order["limitPrice"]),
        "--validity", validity, "--env", session.env, "--profile", session.client.creds.profile,
        "--ingest", str(session.ingest.resolve()),
    ]
    return f"To restore the old order, after checking what is pending:\n  {shlex.join(command)}"


def cmd_move(session: Session, order_id: int, price: str, quantity: str | None = None) -> int:
    order = _pending(session, order_id)
    if order.get("type") != "LIMIT" or order.get("strategy") not in (None, "QUANTITY"):
        raise Refused(f"Only limit orders by quantity can be moved: {describe(order)}")
    if order.get("status") not in MOVABLE:
        raise Refused(f"The order is {order.get('status')} and cannot be moved now.")
    validity = order.get("timeInForce")
    if validity not in VALIDITY.values():
        raise Refused(f"Unknown time in force {validity!r}; move this order in the app.")
    side, code = order["side"].lower(), order["ticker"]
    total = abs(Decimal(str(order["quantity"])))
    filled = filled_of(order)
    # --quantity is what should be left open after the move.
    wanted = positive(quantity, "Quantity") if quantity else total - filled
    limit = positive(price, "Limit price")
    check_value(session, wanted, limit)

    session.banner()
    session.say(f"Move: {describe(order)}")
    session.say(f"  to: {side.upper()} LIMIT {code} {plain(wanted)} @ {plain(limit)} ({validity})")
    session.say("This cancels the order and then places a new one. In between you have no order,")
    session.say("and if the new one is refused the old one stays cancelled.")
    warnings, extra = market_warnings(side, limit, session.price_of(code))
    for line in warnings:
        session.say(f"  {line}")

    with session.exclusive():
        session.confirm(f"MOVE {order['id']} {code} TO {plain(wanted)} @ {plain(limit)} {session.env.upper()}{extra}")
        now = _pending(session, order_id)
        same = ("ticker", "side", "type", "quantity", "limitPrice", "filledQuantity", "timeInForce")
        if now.get("status") not in MOVABLE or any(now.get(k) != order.get(k) for k in same):
            raise Refused("The order changed while you were confirming. Nothing was sent; run the command again.")
        try:
            ended, accepted = _cancel(session, order)
        except (Refused, ApiError):
            raise  # the cancel was not sent, or was refused: the order is as it was
        except BaseException:
            session.say("\nSTOPPED while cancelling: the old order may be cancelled, and NO new order has been placed.")
            session.say("Check `scripts/t212.sh order list` and the app for what is pending and what filled.")
            raise
        if not ended:
            session.say("\nUNKNOWN how the old order ended, so NO new order was placed. Check the Trading 212 app.")
            return 3
        gone = filled_of(ended)
        if ended["status"] != "CANCELLED":
            session.say(f"\nThe old order ended as {ended['status']}, so NO new order was placed.")
            return 1
        if not accepted:
            # Someone or something else may have cancelled it, and may be replacing it.
            session.say("\nThe old order is cancelled, but not certainly by this command, so NO new order was placed.")
            session.say(restore_command(session, order, gone))
            return 1
        # Whatever filled while the cancel was in flight comes off the new order.
        late = gone - filled
        shares = wanted - max(late, Decimal(0))
        if shares <= 0:
            session.say(f"\n{plain(late)} filled during the cancel, which covers the {plain(wanted)} wanted; "
                        "NO new order was placed.")
            return 1
        if late > 0:
            session.say(f"{plain(late)} filled during the cancel; the new order is for {plain(shares)}.")
        try:
            result = submit(session, side, code, shares, limit, validity)
        except BaseException:
            session.say("\nSTOPPED during a move: the old order is CANCELLED, and the new one may or may not exist.")
            session.say(restore_command(session, order, gone))
            raise
    if result:
        outcome = "may or may not exist" if result == 3 else "was not placed"
        session.say(f"The old order is CANCELLED and the new one {outcome}.")
        session.say(restore_command(session, order, gone))
    return result


def prompt_credentials(profile: str, env: str, ask=input, secret=getpass.getpass) -> Credentials:
    print(f"No stored trade key for {profile!r}; nothing typed here is saved.")
    account = " ".join(ask("Account name (STOCKS ISA or INVEST): ").upper().split())
    return Credentials(profile, account, env, secret("API key: ").strip(), secret("API secret: ").strip())


def credentials_for(profile: str, env: str, changing: bool) -> Credentials:
    if credentials_path(profile, "trade").exists():
        creds = load_credentials(profile, "trade")
    elif not changing and credentials_path(profile, "read").exists():
        creds = load_credentials(profile, "read")
    else:
        return prompt_credentials(profile, env)
    if creds.env != env:
        raise Refused(f"--env {env}, but the stored key for {profile!r} is for {creds.env}.")
    return creds


def scanner_price(ingest: Path):
    def price_of(code: str):
        from t212_tv.cli import load_state
        from t212_tv.feeds import scan

        symbol = load_state(ingest).get("symbols", {}).get(code)
        if not symbol:
            return None
        try:
            row = scan(symbol, "close,currency")
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError):
            return None
        return (row["close"], row.get("currency", "")) if row.get("close") else None

    return price_of


def build_parser() -> argparse.ArgumentParser:
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument("--profile", default="isa", help="Which key to use (default: isa)")
    shared.add_argument("--env", choices=sorted(HOSTS), required=True, help="demo is paper money; live is real")
    shared.add_argument("--ingest", type=Path, default=os.environ.get("T212_INGEST"))
    parser = argparse.ArgumentParser(prog="t212-order", description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list", parents=[shared], help="Pending orders with their ids")
    for side in ("buy", "sell"):
        new = commands.add_parser(side, parents=[shared], help=f"Place a {side} limit order")
        new.add_argument("instrument", help="Ticker or Trading 212 code")
        new.add_argument("quantity")
        new.add_argument("price", help="Limit price, in the instrument's currency")
        new.add_argument("--validity", choices=sorted(VALIDITY), required=True)
    cancel = commands.add_parser("cancel", parents=[shared], help="Cancel a pending order")
    cancel.add_argument("order_id", type=int)
    move = commands.add_parser("move", parents=[shared], help="Change a limit order's price (cancel, then place)")
    move.add_argument("order_id", type=int)
    move.add_argument("price")
    move.add_argument("--quantity", help="Quantity for the new order (default: what is still open)")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.ingest:
        parser.error("--ingest or T212_INGEST is required")
    ingest = Path(args.ingest)
    changing = args.command != "list"
    try:
        # Checked before any key is read.
        if changing:
            require_human()
        creds = credentials_for(args.profile, args.env, changing)
        session = Session(TradeClient(creds), ingest, scanner_price(ingest))
        if args.command == "list":
            session.banner()
            orders = session.client.pending()
            for order in orders:
                session.say(f"  {describe(order)}")
            if not orders:
                session.say("  no pending orders")
            return 0
        if args.command == "cancel":
            return cmd_cancel(session, args.order_id)
        if args.command == "move":
            return cmd_move(session, args.order_id, args.price, args.quantity)
        return cmd_place(session, args.command, args.instrument, args.quantity, args.price, args.validity)
    except (KeyboardInterrupt, EOFError):
        print("\nInterrupted. If a request had been sent, check `t212-order list`.", file=sys.stderr)
        return 130
    except (Refused, ApiError, live.SnapshotError) as err:
        print(f"error: {err}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
