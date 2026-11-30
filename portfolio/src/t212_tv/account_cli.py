"""`t212-tv` subcommands for API keys, API refresh, history and alerts."""

import csv
import getpass
import sys
from pathlib import Path

from t212_tv import alerts, api, history, live, pull


def cmd_keys_add(args) -> int:
    if not sys.stdin.isatty():
        raise ValueError("`keys add` asks for the secret, so run it in your own terminal")
    path = api.credentials_path(args.profile, args.kind)
    if path.exists() and input(f"{path} exists. Replace it? [y/N] ").strip().lower() != "y":
        return 1
    creds = api.Credentials(
        # Upper case, as the web app writes it, so both sources mean one account.
        args.profile, " ".join(args.account.upper().split()), args.env,
        getpass.getpass("API key: ").strip(), getpass.getpass("API secret: ").strip(),
    )
    if not creds.key or not creds.secret:
        raise ValueError("Both the key and the secret are needed")
    print(f"Saved {api.save_credentials(creds, args.kind)} (readable by you only)")
    return 0


def cmd_keys_check(args) -> int:
    failed = False
    for name in args.profiles or api.profiles():
        try:
            client = api.Client(api.load_credentials(name))
            client.get(f"{api.PREFIX}account/summary")
            print(f"{name}: works ({client.creds.account}, {client.creds.env})")
        except api.ApiError as err:
            failed = True
            print(f"{name}: {err}")
    if not (args.profiles or api.profiles()):
        print(f"No keys in {api.config_dir()}")
        return 1
    return int(failed)


def clients(args) -> list[api.Client]:
    names = args.profile or api.profiles()
    if not names:
        raise ValueError("No read key yet. Create one with `t212-tv keys add isa --account \"STOCKS ISA\"`")
    found = [api.Client(api.load_credentials(name)) for name in names]
    demo = [c.creds.profile for c in found if c.creds.env != "live"]
    if demo and len(demo) != len(found):
        raise ValueError(f"Demo and live keys would be mixed ({demo} are demo). Pick them with --profile")
    return found


def cmd_live_pull(args) -> int:
    from t212_tv.cli import search

    for account, events in pull.pull(args.ingest, clients(args), search).items():
        print(f"{account}: {'no changes' if not events else ''}".rstrip())
        for event in events:
            print(f"  {event}")
    print(f"Stored in {args.ingest / live.LIVE_FILE}.")
    return 0


def cmd_history_sync(args) -> int:
    for client in clients(args):
        counts = history.sync_api(args.ingest, client, full=args.full, report=lambda line: print(line, file=sys.stderr))
        for stream, tally in counts.items():
            print(f"{client.creds.account} {stream}: {tally['new']} new, {tally['changed']} changed")
    return 0


def cmd_history_import(args) -> int:
    files = args.files or sorted(args.ingest.glob("*.csv"))
    if not files:
        raise ValueError(f"No CSV exports given or found in {args.ingest}")
    tally = history.import_csv(args.ingest, files, args.account)
    print(f"{len(files)} file(s): {tally['new']} new rows, {tally['changed']} changed, {tally['same']} already stored")
    return 0


def cmd_history_summary(args) -> int:
    print("\n".join(history.summary(args.ingest)))
    return 0


def cmd_history_trades(args) -> int:
    rows = [
        r for r in history.trades(args.ingest)
        if r["filled_at"] >= (args.since or "")
        and (not args.ticker or args.ticker.upper() in ((r["ticker"] or "").upper(), (r["code"] or "").upper(), r["isin"]))
    ]
    columns = ["filled_at", "account", "side", "kind", "ticker", "code", "isin", "quantity", "price", "currency", "source"]
    writer = csv.DictWriter(sys.stdout, columns, extrasaction="ignore", lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows[-args.last:] if args.last else rows)
    return 0


def cmd_history_export(args) -> int:
    from t212_tv.cli import load_state

    out = args.out or args.ingest / "export"
    counts = history.export(args.ingest, out, load_state(args.ingest).get("symbols", {}))
    print(", ".join(f"{n} {name}" for name, n in counts.items()) + f" written to {out}")
    return 0


def cmd_alerts(args) -> int:
    from t212_tv.cli import load_state, run_tv

    if (args.prune or args.rearm) and not args.apply:
        print("Showing what --apply would do.")
    stored = live.load_live(args.ingest)
    if not stored["accounts"]:
        raise ValueError(f"No stored orders in {args.ingest}; import a snapshot or run `live pull` first")
    return alerts.sync(stored, load_state(args.ingest).get("symbols", {}), run_tv, args.apply, args.prune, args.rearm)


def add_account_commands(commands, live_group) -> None:
    refresh = live_group.add_parser("pull", help="Refresh orders and positions through the API (needs a read key)")
    refresh.add_argument("--profile", action="append", help="Key to use; repeatable (default: all read keys)")
    refresh.set_defaults(run=cmd_live_pull)

    keys = commands.add_parser("keys", help="Store and check Trading 212 API keys").add_subparsers(dest="keys_command", required=True)
    add = keys.add_parser("add", help="Save a key and secret, asked for at the terminal")
    add.add_argument("profile", help="A short name, such as isa or invest")
    add.add_argument("--account", required=True, help='As the app names it: "STOCKS ISA" or "INVEST"')
    add.add_argument("--env", choices=sorted(api.HOSTS), default="live")
    add.add_argument("--kind", choices=api.KINDS, default="read")
    add.set_defaults(run=cmd_keys_add)
    check = keys.add_parser("check", help="Try each read key")
    check.add_argument("profiles", nargs="*")
    check.set_defaults(run=cmd_keys_check)

    past = commands.add_parser("history", help="Local store of past orders, trades and cash").add_subparsers(
        dest="history_command", required=True
    )
    sync = past.add_parser("sync", help="Download what is new through the API")
    sync.add_argument("--profile", action="append", help="Key to use; repeatable (default: all read keys)")
    sync.add_argument("--full", action="store_true", help="Fetch every page again")
    sync.set_defaults(run=cmd_history_sync)
    load = past.add_parser("import", help="Add CSV exports (default: every CSV in the ingest folder)")
    load.add_argument("files", nargs="*", type=Path)
    load.add_argument("--account", default="", help="Account the exports came from")
    load.set_defaults(run=cmd_history_import)
    past.add_parser("summary", help="What is stored, and over which dates").set_defaults(run=cmd_history_summary)
    show = past.add_parser("trades", help="Print trades as CSV")
    show.add_argument("--ticker", help="Ticker, code or ISIN")
    show.add_argument("--since", help="From this date, such as 2026-01-01")
    show.add_argument("--last", type=int, help="Only the latest N")
    show.set_defaults(run=cmd_history_trades)
    dump = past.add_parser("export", help="Write trades, orders, cash and instruments as CSV")
    dump.add_argument("--out", type=Path, help="Folder (default: <ingest>/export)")
    dump.set_defaults(run=cmd_history_export)

    watch = commands.add_parser("alerts", help="Match TradingView price alerts to the pending orders (dry run by default)")
    watch.add_argument("--apply", action="store_true", help="Create the missing alerts")
    watch.add_argument("--prune", action="store_true", help="Also delete this tool's alerts that match no pending order")
    watch.add_argument("--rearm", action="store_true", help="Also recreate alerts that fired while the order is pending")
    watch.set_defaults(run=cmd_alerts)
