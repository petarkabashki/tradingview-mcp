"""Trading 212 public API: credentials and a read-only client.

Nothing here can change an account. Order placement lives in `trade.py`, with
its own credentials and entry point. API reference: https://docs.trading212.com/api
(beta). Keys exist for Invest and Stocks ISA accounts only.
"""

import base64
import contextlib
import http.client
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

HOSTS = {"live": "https://live.trading212.com", "demo": "https://demo.trading212.com"}
PREFIX = "/api/v0/equity/"
TIMEOUT = 30
ATTEMPTS = 4
PAGE_LIMIT = 50
KINDS = ("read", "trade")


class ApiError(RuntimeError):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Credentials:
    profile: str
    account: str  # as the web app names it, such as "STOCKS ISA"
    env: str
    key: str = field(repr=False)
    secret: str = field(repr=False)
    options: dict = field(default_factory=dict, repr=False)


def config_dir() -> Path:
    return Path(os.environ.get("T212_CONFIG_DIR") or Path.home() / ".config" / "t212-tv")


def credentials_path(profile: str, kind: str) -> Path:
    if not profile.replace("-", "").replace("_", "").isalnum():
        raise ApiError(f"Profile names are letters, digits, - and _: {profile!r}")
    return config_dir() / f"{profile}.{kind}.env"


def profiles(kind: str = "read") -> list[str]:
    return sorted(p.name.removesuffix(f".{kind}.env") for p in config_dir().glob(f"*.{kind}.env"))


def save_credentials(creds: Credentials, kind: str) -> Path:
    path = credentials_path(creds.profile, kind)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    text = (
        f"T212_ACCOUNT={creds.account}\nT212_ENV={creds.env}\n"
        f"T212_API_KEY={creds.key}\nT212_API_SECRET={creds.secret}\n"
    )
    # Created with the right mode, so the secret is never readable by others.
    handle = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(handle, "w", encoding="utf-8") as out:
        os.fchmod(out.fileno(), 0o600)
        out.write(text)
    return path


def load_credentials(profile: str, kind: str = "read") -> Credentials:
    path = credentials_path(profile, kind)
    if not path.exists():
        raise ApiError(f"No {kind} key for {profile!r}. Create one with `t212-tv keys add {profile} --kind {kind}`")
    if path.stat().st_mode & 0o077:
        raise ApiError(f"{path} is readable by others. Run `chmod 600 {path}`")
    values = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        name, found, value = line.strip().partition("=")
        if found and not name.startswith("#"):
            values[name.strip()] = value.strip()
    missing = [n for n in ("T212_ACCOUNT", "T212_ENV", "T212_API_KEY", "T212_API_SECRET") if not values.get(n)]
    if missing:
        raise ApiError(f"{path}: missing {', '.join(missing)}")
    if values["T212_ENV"] not in HOSTS:
        raise ApiError(f"{path}: T212_ENV must be live or demo")
    return Credentials(
        profile, values["T212_ACCOUNT"], values["T212_ENV"],
        values["T212_API_KEY"], values["T212_API_SECRET"],
        {k: v for k, v in values.items() if k not in ("T212_API_KEY", "T212_API_SECRET")},
    )


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A followed redirect would carry the key to wherever it points."""

    def redirect_request(self, *args, **kwargs):
        return None


def parse_json(text: str):
    """Decimals stay exact: quantities have more digits than a float keeps well."""
    return json.loads(text, parse_float=Decimal) if text.strip() else None


class Client:
    """GET only. Waits out the rate limits, which are per account and strict."""

    def __init__(self, creds: Credentials, opener=None, sleep=time.sleep, clock=time.time):
        self.creds = creds
        self._open = (opener or urllib.request.build_opener(_NoRedirect)).open
        self._sleep = sleep
        self._clock = clock
        self._resume: dict[str, float] = {}

    def _headers(self) -> dict:
        token = base64.b64encode(f"{self.creds.key}:{self.creds.secret}".encode()).decode()
        return {"Authorization": f"Basic {token}", "Accept": "application/json", "User-Agent": "t212-tv"}

    def _once(self, method: str, path: str, body: dict | None = None):
        """One request, no retry. Returns (parsed body, response headers)."""
        if not path.startswith(PREFIX):
            raise ApiError(f"Refusing to call {path!r}")
        headers = self._headers()
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(HOSTS[self.creds.env] + path, data=data, headers=headers, method=method)
        with self._open(request, timeout=TIMEOUT) as response:
            return parse_json(response.read().decode("utf-8")), response.headers

    def _wait(self, route: str) -> None:
        delay = self._resume.pop(route, 0) - self._clock()
        if delay > 0:
            self._sleep(min(delay + 0.5, 90))

    def _note_limit(self, route: str, headers) -> None:
        if headers and headers.get("x-ratelimit-remaining") == "0" and headers.get("x-ratelimit-reset"):
            with contextlib.suppress(ValueError):
                self._resume[route] = float(headers["x-ratelimit-reset"])

    def get(self, path: str, params: dict | None = None):
        if params:
            path = f"{path}?{urllib.parse.urlencode(params)}"
        route = path.partition("?")[0]
        for attempt in range(1, ATTEMPTS + 1):
            self._wait(route)
            try:
                payload, headers = self._once("GET", path)
            except urllib.error.HTTPError as err:
                retry = err.code in (408, 429) or err.code >= 500
                if not retry or attempt == ATTEMPTS:
                    raise ApiError(describe_error(err.code, route), err.code) from err
                reset = err.headers.get("x-ratelimit-reset") if err.headers else None
                if err.code == 429 and reset and reset.replace(".", "", 1).isdigit():
                    self._resume[route] = float(reset)
                else:
                    self._sleep(5 * attempt)
                continue
            except ValueError as err:
                raise ApiError(f"{route}: unreadable answer: {err}") from err
            except (OSError, http.client.HTTPException) as err:
                if attempt == ATTEMPTS:
                    raise ApiError(f"{route}: could not reach Trading 212: {getattr(err, 'reason', err)}") from err
                self._sleep(5 * attempt)
                continue
            self._note_limit(route, headers)
            return payload
        raise AssertionError("unreachable")

    def pages(self, stream: str, params: dict | None = None) -> Iterator[list]:
        """Pages of a history endpoint, following `nextPagePath` to the end."""
        base = f"{PREFIX}history/{stream}"
        path = f"{base}?{urllib.parse.urlencode({'limit': PAGE_LIMIT, **(params or {})})}"
        seen = set()
        while path:
            if path in seen:
                raise ApiError(f"{stream}: the same page was offered twice")
            seen.add(path)
            payload = self.get(path)
            if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
                raise ApiError(f"{stream}: unexpected response shape")
            yield payload["items"]
            path = payload.get("nextPagePath")
            if path and not path.startswith("/"):
                # Some endpoints may send only the query part.
                path = f"{base}?{path.lstrip('?')}"


def describe_error(status: int, route: str) -> str:
    meaning = {
        400: "the request was rejected",
        401: "bad API key, or a live key used on demo (or the reverse)",
        403: "the key lacks a permission this needs",
        404: "not found",
        408: "timed out",
        429: "rate limited",
    }.get(status, "request failed")
    return f"{route}: HTTP {status}, {meaning}"
