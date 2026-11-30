"""Generate the Pine indicator that draws entry and order levels for any symbol.

A TradingView drawing stays with one pane and one symbol, so it cannot follow a
symbol picked from the watchlist. A study stays with the pane and reruns on every
symbol, so this one holds all the levels and looks up the chart's symbol.

The output holds personal trade data. It belongs in the git-ignored plan and in
a private TradingView script, never in the repo.
"""

import re

INDICATOR_NAME = "T212 Entries"
# Each slot costs a plot and an alert condition, and Pine allows 64 of those.
MAX_LEVELS = 20
_KEY = re.compile(r"^[A-Z0-9_.!|-]+$")
_UNSAFE = re.compile(r"[^A-Za-z0-9 .,&()/+-]")


def _ticker(tv_symbol: str) -> str:
    return tv_symbol.split(":")[-1]


def _quoted(key: str) -> str:
    if not _KEY.fullmatch(key):
        raise ValueError(f"Cannot put {key!r} in a Pine string")
    return f'"{key}"'


def _number(value: float) -> str:
    return f"{value:.8f}".rstrip("0").rstrip(".")


def lookup_keys(instruments: list[dict], feeds: list[dict]) -> tuple[dict[str, dict], dict[str, str]]:
    """Return {"TICKER|CUR": instrument} and {feed ticker: that key}.

    Listings match on ticker and currency, so a same-named foreign listing stays
    bare. A feed on the same ticker, like BOATS, is covered by the listing's key.
    The rest quote in USDT or similar, so they match on their own ticker. Feeds
    are US venues: a level in another currency would sit at the wrong height.
    """
    listed = {f"{_ticker(i['tv_symbol'])}|{i['currency']}": i for i in instruments}
    keys = {i["ticker"]: key for key, i in listed.items()}
    plain = {_ticker(i["tv_symbol"]) for i in instruments}
    aliases = {
        _ticker(symbol): keys[ticker]
        for feed in feeds
        for ticker, symbol in feed["symbols"].items()
        if _ticker(symbol) not in plain and keys[ticker].endswith("|USD")
    }
    return listed, aliases


def _label(level: dict, style: dict, with_account: bool) -> str:
    # Short on purpose: a long label runs off the left of a narrow pane.
    text = f"{style['label']} {_number(level['price'])} x {_number(level['quantity'])}"
    account = _UNSAFE.sub("", level.get("account") or "") if with_account else ""
    return f"{text} ({account})" if account else text


def _assignments(listed: dict[str, dict], styles: dict) -> list[str]:
    # The account is only worth its width when there is more than one to tell apart.
    accounts = {level.get("account") for i in listed.values() for level in i["levels"]} - {"", None}
    lines = []
    for position, (key, instrument) in enumerate(listed.items()):
        lines.append(f"{'if' if position == 0 else 'else if'} key == {_quoted(key)}")
        for slot, level in enumerate(instrument["levels"]):
            style = styles[level["kind"]]
            lines += [
                f"    p{slot} := {_number(level['price'])}",
                f"    c{slot} := {style['color']}",
                f'    t{slot} := "{_label(level, style, len(accounts) > 1)}"',
                f"    d{slot} := {style['direction']}",
            ]
    return lines


def _slot(i: int) -> list[str]:
    n = i + 1
    return [
        f'plot(p{i}, "Level {n}", c{i}, display=display.price_scale, editable=false)',
        f"var line line{i} = line.new(na, na, na, na, extend=extend.both)",
        f'var label label{i} = label.new(na, na, "", style=label.style_label_lower_right, '
        "color=color.new(color.black, 100), size=size.small)",
        f"if barstate.islast and not na(p{i})",
        f"    line{i}.set_xy1(bar_index - 1, p{i})",
        f"    line{i}.set_xy2(bar_index, p{i})",
        f"    line{i}.set_color(c{i})",
        f"    line{i}.set_style(d{i} == 0 ? line.style_dashed : line.style_solid)",
        f"    line{i}.set_width(d{i} == 0 ? 4 : 2)",
        f"    label{i}.set_xy(bar_index, p{i})",
        f"    label{i}.set_textcolor(c{i})",
        f"    label{i}.set_text(t{i} + note(p{i}, d{i}))",
        f"alertcondition(d{i} == -1 and low <= p{i} or d{i} == 1 and high >= p{i}, "
        f'"T212 order level {n} reached", "A Trading 212 order level was reached")',
        "",
    ]


def render_pine(instruments: list[dict], feeds: list[dict], styles: dict, name: str = INDICATOR_NAME) -> str:
    listed, aliases = lookup_keys(instruments, feeds)
    slots = max(len(i["levels"]) for i in instruments)
    if slots > MAX_LEVELS:
        raise ValueError(f"A symbol has {slots} levels; the indicator holds {MAX_LEVELS}")

    body = [
        "//@version=6",
        f'indicator("{name}", overlay=true, max_lines_count={slots}, max_labels_count={slots})',
        "",
        'string key = syminfo.ticker + "|" + syminfo.currency',
    ]
    if aliases:
        body += [
            "key := switch syminfo.ticker",
            *[f"    {_quoted(ticker)} => {_quoted(key)}" for ticker, key in aliases.items()],
            "    => key",
        ]
    body.append("")
    for i in range(slots):
        body += [f"float p{i} = na", f"color c{i} = color.gray", f'string t{i} = ""', f"int d{i} = 0"]
    body += [
        "",
        *_assignments(listed, styles),
        "",
        "// An entry shows profit or loss; an order shows how far the price still has to move.",
        "note(float level, int direction) =>",
        "    float gap = (direction == 0 ? close / level - 1 : level / close - 1) * 100",
        '    string signed = (gap >= 0 ? "+" : "") + str.tostring(gap, "0.0") + "%"',
        '    direction == 0 ? " | " + signed : " | " + signed + " away"',
        "",
    ]
    for i in range(slots):
        body += _slot(i)
    return "\n".join(body)
