import io
import json
import urllib.error
from decimal import Decimal

import pytest

from t212_tv import api


class Reply(io.BytesIO):
    def __init__(self, body, headers=None):
        super().__init__(body if isinstance(body, bytes) else json.dumps(body).encode())
        self.headers = headers or {}


class Opener:
    """Answers each request from a queue, and records what was asked."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.requests = []

    def open(self, request, timeout):
        self.requests.append(request)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def failure(code, headers=None):
    return urllib.error.HTTPError("u", code, "x", headers or {}, None)


CREDS = api.Credentials("isa", "STOCKS ISA", "demo", "test-key", "test-secret")


def client(*replies):
    slept = []
    opener = Opener(*replies)
    return api.Client(CREDS, opener=opener, sleep=slept.append, clock=lambda: 1000.0), opener, slept


def test_secret_never_shows_in_repr():
    assert "test-secret" not in repr(CREDS) and "test-key" not in repr(CREDS)


def test_an_unreadable_answer_is_an_api_error():
    c, _, _ = client(Reply(b"<html>"))
    with pytest.raises(api.ApiError, match="unreadable"):
        c.get("/api/v0/equity/orders")


def test_get_sends_basic_auth_to_the_chosen_host():
    c, opener, _ = client(Reply(b'{"price": 10.50}'))
    assert c.get("/api/v0/equity/orders") == {"price": Decimal("10.50")}
    request = opener.requests[0]
    assert request.full_url == "https://demo.trading212.com/api/v0/equity/orders"
    assert request.get_method() == "GET"
    assert request.get_header("Authorization").startswith("Basic ")


@pytest.mark.parametrize("path", ["https://evil.test/x", "//evil.test/x", "/api/v0/other", "@evil.test"])
def test_paths_outside_the_api_are_refused(path):
    c, opener, _ = client()
    with pytest.raises(api.ApiError):
        c.get(path)
    assert opener.requests == []


def test_redirects_are_not_followed():
    assert api._NoRedirect().redirect_request(None, None, 302, "", {}, "https://evil.test") is None


def test_rate_limit_waits_until_reset_then_retries():
    c, _, slept = client(failure(429, {"x-ratelimit-reset": "1004"}), Reply([]))
    assert c.get("/api/v0/equity/orders") == []
    assert slept == [4.5]


def test_exhausted_limit_is_waited_out_before_the_next_call():
    spent = {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1010"}
    c, _, slept = client(Reply([], spent), Reply([]))
    c.get("/api/v0/equity/orders")
    assert slept == []
    c.get("/api/v0/equity/orders")
    assert slept == [10.5]


def test_bad_key_is_not_retried():
    c, opener, _ = client(failure(401))
    with pytest.raises(api.ApiError, match="401"):
        c.get("/api/v0/equity/orders")
    assert len(opener.requests) == 1


def test_pages_follow_next_path_to_the_end():
    c, opener, _ = client(
        Reply({"items": [1], "nextPagePath": "/api/v0/equity/history/orders?cursor=5&limit=50"}),
        Reply({"items": [2], "nextPagePath": None}),
    )
    assert list(c.pages("orders")) == [[1], [2]]
    assert opener.requests[1].full_url.endswith("/history/orders?cursor=5&limit=50")


def test_pages_accept_a_bare_query_and_refuse_a_loop():
    c, _, _ = client(*[Reply({"items": [], "nextPagePath": "cursor=1"}) for _ in range(3)])
    with pytest.raises(api.ApiError, match="twice"):
        list(c.pages("transactions"))


def test_keys_are_saved_private_and_loose_modes_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("T212_CONFIG_DIR", str(tmp_path / "config"))
    path = api.save_credentials(CREDS, "read")
    assert path.stat().st_mode & 0o777 == 0o600
    loaded = api.load_credentials("isa")
    assert (loaded.account, loaded.env, loaded.key, loaded.secret) == ("STOCKS ISA", "demo", "test-key", "test-secret")
    assert "test-secret" not in repr(loaded) and "test-secret" not in str(loaded.options)
    assert api.profiles() == ["isa"] and api.profiles("trade") == []
    path.chmod(0o644)
    with pytest.raises(api.ApiError, match="chmod 600"):
        api.load_credentials("isa")


def test_profile_cannot_escape_the_config_folder():
    with pytest.raises(api.ApiError):
        api.credentials_path("../x", "read")
