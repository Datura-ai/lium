"""Provider portal sign-in with an authenticator (TOTP) step: a security guard kept through the DAH-4027 cut (DAH-4746)."""

from __future__ import annotations

import base64
import json
import threading
import time
from typing import Any

import pytest

from lium.provider.auth import LocalKeypairSigner
from lium.provider.client import ProviderClient
from lium.provider.errors import (
    ProviderAuthError,
)
from lium.provider.token_store import TokenStore


class _FakePortal:
    """Tiny in-memory portal for client-level tests."""

    def __init__(self) -> None:
        self.posts: list[tuple[str, dict, bool]] = []
        self.gets: list[tuple[str, bool]] = []
        self.next_post: dict | None = None
        self.next_post_raises: BaseException | None = None
        self.next_get: dict | None = None
        self.next_get_raises: BaseException | None = None

    def post(
        self,
        path: str,
        *,
        json_body: dict | None = None,
        auth: bool = True,
    ) -> dict:
        self.posts.append((path, json_body or {}, auth))
        if self.next_post_raises is not None:
            raise self.next_post_raises
        return self.next_post or {}

    def get(self, path: str, *, params: dict | None = None, auth: bool = True) -> dict:
        self.gets.append((path, auth))
        if self.next_get_raises is not None:
            raise self.next_get_raises
        return self.next_get or {}

    # Unused stubs to satisfy structural typing if anything depends on them.
    def put(self, *a: Any, **k: Any) -> dict:  # pragma: no cover
        return {}

    def delete(self, *a: Any, **k: Any) -> dict:  # pragma: no cover
        return {}


def _make_jwt(exp: int) -> str:
    header = base64.urlsafe_b64encode(b'{"alg":"HS256"}').rstrip(b"=").decode()
    payload = (
        base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode())
        .rstrip(b"=")
        .decode()
    )
    sig = base64.urlsafe_b64encode(b"fakesignature").rstrip(b"=").decode()
    return f"{header}.{payload}.{sig}"


def _login_response_body(token: str, hotkey: str) -> dict:
    return {
        "provider": {
            "id": "m-1",
            "miner_hotkey": hotkey,
            "provider_coldkey": "5CK",
            "created_at": "2026-05-06T00:00:00",
            "updated_at": "2026-05-06T00:00:00",
        },
        "token": token,
    }


def _build_client(
    portal: _FakePortal,
    token_store: TokenStore,
    fake_signer: LocalKeypairSigner,
) -> ProviderClient:
    # PortalHTTP is the type we lie about; the in-memory fake matches the
    # methods ProviderClient actually calls.
    return ProviderClient(
        signer=fake_signer,
        portal_url="https://portal.example.com",
        token_store=token_store,
        http=portal,  # type: ignore[arg-type]
    )


class _SequencedPortal(_FakePortal):
    """Answers each POST with the next body in ``answers``."""

    def __init__(self, answers: list[dict]) -> None:
        super().__init__()
        self.answers = answers

    def post(self, path: str, *, json_body: dict | None = None, auth: bool = True) -> dict:
        self.posts.append((path, json_body or {}, auth))
        return self.answers.pop(0)


def _mfa_challenge_body(hotkey: str) -> dict:
    body = _login_response_body("", hotkey)
    body.update(token=None, mfa_required=True, mfa_token="challenge-1")
    return body


def test_login_sends_the_authenticator_code_when_the_portal_asks_for_it(
    fake_signer: LocalKeypairSigner, tmp_token_store: TokenStore
) -> None:
    token = _make_jwt(int(time.time()) + 3600)
    tmp_token_store.save(fake_signer.ss58_address, _make_jwt(int(time.time()) + 7200))
    portal = _SequencedPortal(
        [_mfa_challenge_body(fake_signer.ss58_address), _login_response_body(token, fake_signer.ss58_address)]
    )
    client = _build_client(portal, tmp_token_store, fake_signer)
    client.totp_code = lambda: " 123456 "

    response = client.login()

    assert response.token == token
    assert portal.posts[1] == ("/auth/login-totp", {"mfa_token": "challenge-1", "code": "123456"}, False)
    cached = tmp_token_store.load(fake_signer.ss58_address, origin="https://portal.example.com:443")
    assert cached is not None and cached.token == token


def test_login_without_a_code_source_refuses_an_authenticator_account(
    fake_signer: LocalKeypairSigner, tmp_token_store: TokenStore
) -> None:
    portal = _SequencedPortal([_mfa_challenge_body(fake_signer.ss58_address)])
    client = _build_client(portal, tmp_token_store, fake_signer)

    with pytest.raises(ProviderAuthError) as excinfo:
        client.login()

    assert excinfo.value.code == "PORTAL_AUTH_TOTP_REQUIRED"
    assert [path for path, _, _ in portal.posts] == ["/auth/login-flexible"]
    assert tmp_token_store.load(fake_signer.ss58_address, origin="https://portal.example.com:443") is None


def test_a_wrong_authenticator_code_is_its_own_error_not_a_forbidden_action(
    fake_signer: LocalKeypairSigner, tmp_token_store: TokenStore
) -> None:
    class _WrongCodePortal(_SequencedPortal):
        def post(self, path: str, *, json_body: dict | None = None, auth: bool = True) -> dict:
            if path == "/auth/login-totp":
                self.posts.append((path, json_body or {}, auth))
                raise ProviderAuthError("portal forbade the requested action", code="PORTAL_FORBIDDEN")
            return super().post(path, json_body=json_body, auth=auth)

    portal = _WrongCodePortal([_mfa_challenge_body(fake_signer.ss58_address)])
    client = _build_client(portal, tmp_token_store, fake_signer)
    client.totp_code = lambda: "000000"

    with pytest.raises(ProviderAuthError) as excinfo:
        client.login()

    assert excinfo.value.code == "PORTAL_AUTH_TOTP_INVALID"
    assert tmp_token_store.load(fake_signer.ss58_address, origin="https://portal.example.com:443") is None


class _PasskeyOnlyPortal(_SequencedPortal):
    """Refuses a code the way the portal does for an account with passkeys and no authenticator app."""

    def post(self, path: str, *, json_body: dict | None = None, auth: bool = True) -> dict:
        if path == "/auth/login-totp":
            self.posts.append((path, json_body or {}, auth))
            raise ProviderAuthError(
                "portal forbade the requested action",
                code="PORTAL_FORBIDDEN",
                context={"body": {"detail": {"totp": "The authenticator app is off for this account. Use a passkey."}}},
            )
        return super().post(path, json_body=json_body, auth=auth)


def test_a_passkey_only_account_without_a_browser_step_is_told_how_to_sign_in(
    fake_signer: LocalKeypairSigner, tmp_token_store: TokenStore
) -> None:
    """An SDK caller that set no ``confirm_in_browser`` gets the ways that work instead of "wrong code"."""
    portal = _PasskeyOnlyPortal([_mfa_challenge_body(fake_signer.ss58_address)])
    client = _build_client(portal, tmp_token_store, fake_signer)
    client.totp_code = lambda: "123456"

    with pytest.raises(ProviderAuthError) as excinfo:
        client.login()

    assert excinfo.value.code == "PORTAL_AUTH_PASSKEY_ONLY"
    assert "browser" in str(excinfo.value) and "--token" in str(excinfo.value)
    assert tmp_token_store.load(fake_signer.ss58_address, origin="https://portal.example.com:443") is None


# --- browser second step (DAH-7580) ------------------------------------------------------------------------------

_START = {
    "session_id": "sess-1",
    "browser_url": "https://portal.example.com/cli-login/appr-1",
    "expires_in_seconds": 300,
    "match_code": "K7QX4M",
}


def _browser_client(
    portal: _FakePortal, tmp_token_store: TokenStore, fake_signer: LocalKeypairSigner, polls: list[dict]
) -> tuple[ProviderClient, list]:
    """A client whose browser step records the start answer and polls ``polls`` in order."""
    client = _build_client(portal, tmp_token_store, fake_signer)
    seen: list = []

    def confirm(start: Any, poll: Any, redeem: Any) -> dict | None:
        started = start({})
        seen.append(started)
        while True:
            answer = poll(started["session_id"])
            if answer["status"] != "pending":
                return answer if answer["status"] == "approved" else None

    client.confirm_in_browser = confirm
    portal.get = lambda path, *, params=None, auth=True: portal.gets.append((path, auth)) or polls.pop(0)  # type: ignore[method-assign]
    return client, seen


def test_no_code_source_confirms_in_the_browser_and_caches_the_approved_token(
    fake_signer: LocalKeypairSigner, tmp_token_store: TokenStore
) -> None:
    token = _make_jwt(int(time.time()) + 3600)
    portal = _SequencedPortal([_mfa_challenge_body(fake_signer.ss58_address), _START])
    approved = {"status": "approved", **_login_response_body(token, fake_signer.ss58_address)}
    client, seen = _browser_client(portal, tmp_token_store, fake_signer, [{"status": "pending"}, approved])

    response = client.login()

    assert response.token == token and seen == [_START]
    path, body, auth = portal.posts[1]
    assert (path, body["mfa_token"], auth) == ("/auth/cli-login", "challenge-1", False)
    assert portal.gets == [("/auth/cli-login/poll/sess-1", False)] * 2
    assert "/auth/login-totp" not in [p for p, _, _ in portal.posts]
    cached = tmp_token_store.load(fake_signer.ss58_address, origin="https://portal.example.com:443")
    assert cached is not None and cached.token == token


def test_an_empty_code_at_the_prompt_confirms_in_the_browser(
    fake_signer: LocalKeypairSigner, tmp_token_store: TokenStore
) -> None:
    token = _make_jwt(int(time.time()) + 3600)
    portal = _SequencedPortal([_mfa_challenge_body(fake_signer.ss58_address), _START])
    approved = {"status": "approved", **_login_response_body(token, fake_signer.ss58_address)}
    client, _ = _browser_client(portal, tmp_token_store, fake_signer, [approved])
    client.totp_code = lambda: "999999"  # the step-up source; a sign-in asks sign_in_code first
    client.sign_in_code = lambda: "  "

    assert client.login().token == token
    assert [p for p, _, _ in portal.posts] == ["/auth/login-flexible", "/auth/cli-login"]


def test_a_passkey_only_account_falls_back_to_the_browser(
    fake_signer: LocalKeypairSigner, tmp_token_store: TokenStore
) -> None:
    token = _make_jwt(int(time.time()) + 3600)
    portal = _PasskeyOnlyPortal([_mfa_challenge_body(fake_signer.ss58_address), _START])
    approved = {"status": "approved", **_login_response_body(token, fake_signer.ss58_address)}
    client, _ = _browser_client(portal, tmp_token_store, fake_signer, [approved])
    client.totp_code = lambda: "123456"

    assert client.login().token == token
    assert [p for p, _, _ in portal.posts] == ["/auth/login-flexible", "/auth/login-totp", "/auth/cli-login"]


def test_an_expired_browser_step_says_to_log_in_again(
    fake_signer: LocalKeypairSigner, tmp_token_store: TokenStore
) -> None:
    portal = _SequencedPortal([_mfa_challenge_body(fake_signer.ss58_address), _START])
    client, _ = _browser_client(portal, tmp_token_store, fake_signer, [{"status": "pending"}, {"status": "expired"}])

    with pytest.raises(ProviderAuthError) as excinfo:
        client.login()

    assert excinfo.value.code == "PORTAL_AUTH_EXPIRED"
    assert "expired" in str(excinfo.value) and "login again" in str(excinfo.value)
    assert tmp_token_store.load(fake_signer.ss58_address, origin="https://portal.example.com:443") is None


def test_a_given_code_still_signs_in_with_the_code(
    fake_signer: LocalKeypairSigner, tmp_token_store: TokenStore
) -> None:
    token = _make_jwt(int(time.time()) + 3600)
    portal = _SequencedPortal(
        [_mfa_challenge_body(fake_signer.ss58_address), _login_response_body(token, fake_signer.ss58_address)]
    )
    client, seen = _browser_client(portal, tmp_token_store, fake_signer, [])
    client.totp_code = lambda: "123456"

    assert client.login().token == token
    assert portal.posts[1] == ("/auth/login-totp", {"mfa_token": "challenge-1", "code": "123456"}, False)
    assert seen == []


def test_the_loopback_code_and_verifier_are_traded_for_the_sign_in(
    fake_signer: LocalKeypairSigner, tmp_token_store: TokenStore
) -> None:
    token = _make_jwt(int(time.time()) + 3600)
    portal = _SequencedPortal(
        [
            _mfa_challenge_body(fake_signer.ss58_address),
            {**_START, "match_code": None},
            _login_response_body(token, fake_signer.ss58_address),
        ]
    )
    client = _build_client(portal, tmp_token_store, fake_signer)
    loopback = {"redirect_port": 53682, "code_challenge": "c" * 43, "state": "s" * 32}
    client.confirm_in_browser = lambda start, poll, redeem: start(loopback) and redeem("code-1", "v" * 64)

    assert client.login().token == token
    path, body, auth = portal.posts[1]
    assert (path, auth) == ("/auth/cli-login", False) and body["mfa_token"] == "challenge-1"
    assert {k: body[k] for k in loopback} == loopback
    assert portal.posts[2] == ("/auth/cli-login/token", {"code": "code-1", "code_verifier": "v" * 64}, False)


def test_a_refused_loopback_code_says_to_log_in_again(
    fake_signer: LocalKeypairSigner, tmp_token_store: TokenStore
) -> None:
    from lium.provider.errors import ProviderError

    portal = _SequencedPortal([_mfa_challenge_body(fake_signer.ss58_address), {**_START, "match_code": None}])
    client = _build_client(portal, tmp_token_store, fake_signer)

    def refuse(path: str, *, json_body: dict | None = None, auth: bool = True) -> dict:
        raise ProviderError("portal rejected the request (400)", code="PORTAL_REQUEST_REJECTED")

    def confirm(start: Any, poll: Any, redeem: Any) -> dict | None:
        start({})
        portal.post = refuse  # type: ignore[method-assign]
        return redeem("code-1", "wrong-verifier")

    client.confirm_in_browser = confirm

    with pytest.raises(ProviderAuthError) as excinfo:
        client.login()

    assert excinfo.value.code == "PORTAL_AUTH_EXPIRED"


def test_the_cli_helper_with_no_browser_prints_the_url_and_code_and_polls_every_two_seconds(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from lium.cli.init import auth

    opened: list[str] = []
    slept: list[float] = []
    starts: list[dict] = []
    monkeypatch.setattr(auth.webbrowser, "open", lambda url: opened.append(url) or True)
    monkeypatch.setattr(auth.time, "sleep", slept.append)
    answers = iter([{"status": "pending"}, {"status": "approved", "token": "t"}])

    answer = auth.confirm_in_browser(
        lambda fields: starts.append(fields) or _START, lambda sid: next(answers), None, no_browser=True
    )

    assert answer == {"status": "approved", "token": "t"} and starts == [{}]
    err = capsys.readouterr().err
    assert "Open this page on any device: https://portal.example.com/cli-login/appr-1" in err
    assert "Code: K7QX4M" in err
    assert opened == [] and slept == [2]


def _fake_browser(started: list[dict], state: str | None = None, path: str = "/callback"):
    """Plays the browser: once the page is 'opened', follows the hand-back the server would send it."""
    import urllib.error
    import urllib.request
    from urllib.parse import urlsplit

    pages: list[bytes] = []
    threads: list[threading.Thread] = []

    def follow() -> None:
        fields = started[0]
        port = fields["redirect_port"]
        url = f"http://127.0.0.1:{port}{path}?code=code-1&state={state or fields['state']}"
        try:
            with urllib.request.urlopen(url, timeout=5) as page:
                pages.append(page.read())
        except urllib.error.HTTPError as e:
            pages.append(e.read())

    def open_page(url: str) -> bool:
        threads.append(threading.Thread(target=follow, daemon=True))
        threads[-1].start()
        return True

    def read_pages() -> list[bytes]:
        for thread in threads:
            thread.join(5)
        return pages

    return open_page, read_pages


def test_the_cli_helper_listens_on_127_0_0_1_and_trades_the_handed_back_code(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import hashlib
    import re
    from lium.cli.init import auth

    started: list[dict] = []
    redeemed: list[tuple[str, str]] = []
    open_page, read_pages = _fake_browser(started)
    monkeypatch.setattr(auth.webbrowser, "open", open_page)

    answer = auth.confirm_in_browser(
        lambda fields: started.append(fields) or {**_START, "match_code": None},
        lambda sid: pytest.fail("the loopback flow never polls"),
        lambda code, verifier: redeemed.append((code, verifier)) or {"token": "t"},
    )

    assert answer == {"token": "t"}
    fields = started[0]
    assert isinstance(fields["redirect_port"], int) and 0 < fields["redirect_port"] < 65536
    assert re.fullmatch(r"[A-Za-z0-9_-]{16,128}", fields["state"])
    (code, verifier), = redeemed
    assert code == "code-1" and re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", verifier)
    digest = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    assert fields["code_challenge"] == digest
    # the page is served before the redeem runs, so it claims no result: only "go back to the terminal"
    page = read_pages()[0]
    assert b"signed in" not in page.lower() and b"Confirmed. Return to your terminal." in page
    assert "Code:" not in capsys.readouterr().err


def test_the_cli_helper_ignores_a_hand_back_with_the_wrong_state(monkeypatch: pytest.MonkeyPatch) -> None:
    from lium.cli.init import auth

    started: list[dict] = []
    open_page, read_pages = _fake_browser(started, state="not-the-state-we-sent")
    monkeypatch.setattr(auth.webbrowser, "open", open_page)

    answer = auth.confirm_in_browser(
        lambda fields: started.append(fields) or {**_START, "match_code": None, "expires_in_seconds": 2},
        None,
        lambda code, verifier: pytest.fail("a wrong state is never traded"),
    )

    assert answer is None and b"not the sign-in" in read_pages()[0]


def test_the_cli_helper_survives_a_browser_that_cannot_open(monkeypatch: pytest.MonkeyPatch) -> None:
    from lium.cli.init import auth

    def _boom(url: str) -> bool:
        raise RuntimeError("no display")

    monkeypatch.setattr(auth.webbrowser, "open", _boom)
    answer = auth.confirm_in_browser(lambda fields: {**_START, "expires_in_seconds": 0}, None, None)
    assert answer is None


def test_the_portal_login_command_attaches_the_browser_step_and_other_commands_do_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from lium.cli.provider import _client
    from lium.provider.client import ProviderClient as _Client

    monkeypatch.setattr(_client, "is_interactive", lambda: False)
    login = _client.attach_totp_code(_Client(portal_url="https://p.example.com", account="a"), None, browser=True)
    headless = _client.attach_totp_code(
        _Client(portal_url="https://p.example.com", account="a"), None, browser=True, no_browser=True
    )
    other = _client.attach_totp_code(_Client(portal_url="https://p.example.com", account="a"), None)

    assert login.confirm_in_browser.func is _client.confirm_in_browser and login.totp_code is None
    assert login.confirm_in_browser.keywords == {"no_browser": False}
    assert headless.confirm_in_browser.keywords == {"no_browser": True}
    assert other.confirm_in_browser is None


def test_email_sign_in_sends_the_authenticator_code_too(
    fake_signer: LocalKeypairSigner, tmp_token_store: TokenStore
) -> None:
    """The portal asks every sign-in route for the code (DAH-4455), /auth/login-email included."""
    token = _make_jwt(int(time.time()) + 3600)
    portal = _SequencedPortal([_mfa_challenge_body("acct-1"), _login_response_body(token, "acct-1")])
    client = ProviderClient(
        portal_url="https://portal.example.com",
        account="me@example.com",
        token_store=tmp_token_store,
        http=portal,  # type: ignore[arg-type]
    )
    client.totp_code = lambda: "123456"

    response = client.login_email("me@example.com", "pw")

    assert response.token == token
    assert portal.posts[1] == ("/auth/login-totp", {"mfa_token": "challenge-1", "code": "123456"}, False)
    cached = tmp_token_store.load("acct-1", origin="https://portal.example.com:443")
    assert cached is not None and cached.token == token


def test_set_email_asks_for_a_second_code(
    fake_signer: LocalKeypairSigner, tmp_token_store: TokenStore
) -> None:
    """The portal spends one code on the sign-in and asks for another one for the address itself (DAH-4456)."""
    token = _make_jwt(int(time.time()) + 3600)
    portal = _SequencedPortal(
        [
            _mfa_challenge_body(fake_signer.ss58_address),
            _login_response_body(token, fake_signer.ss58_address),
            {"email": "new@example.com"},
        ]
    )
    client = _build_client(portal, tmp_token_store, fake_signer)
    codes = iter(["111111", "222222"])
    client.totp_code = lambda: next(codes)

    client.set_email("new@example.com")

    assert portal.posts[1][1]["code"] == "111111"
    assert portal.posts[2] == ("/auth/set-email", {"email": "new@example.com", "totp_code": "222222"}, True)


def test_set_email_of_an_account_without_an_authenticator_asks_nothing(
    fake_signer: LocalKeypairSigner, tmp_token_store: TokenStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Today every account is this one: a terminal must not be asked for a code it does not have."""
    from lium.cli.provider import _client

    token = _make_jwt(int(time.time()) + 3600)
    portal = _SequencedPortal(
        [_login_response_body(token, fake_signer.ss58_address), {"email": "new@example.com"}]
    )
    client = _build_client(portal, tmp_token_store, fake_signer)
    monkeypatch.setattr(_client, "is_interactive", lambda: True)
    asked: list[str] = []
    monkeypatch.setattr(_client.click, "prompt", lambda text, **kw: asked.append(text) or "999999")
    _client.attach_totp_code(client, None)

    client.set_email("new@example.com")

    assert asked == []
    assert portal.posts[-1][1] == {"email": "new@example.com", "totp_code": None}


def test_the_given_code_answers_one_ask_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """`--totp-code` is one code: a command that needs a second one asks, and a script is refused."""
    from lium.cli.provider import _client
    from lium.provider.client import ProviderClient as _Client

    monkeypatch.setattr(_client, "is_interactive", lambda: False)
    client = _client.attach_totp_code(
        _Client(portal_url="https://portal.example.com", account="me@example.com"), "111111"
    )

    assert client.totp_code() == "111111"
    with pytest.raises(ProviderAuthError) as excinfo:
        client.totp_code()
    assert excinfo.value.code == "PORTAL_AUTH_TOTP_REQUIRED"


def test_a_wrong_code_on_the_new_address_reads_as_a_wrong_code(
    fake_signer: LocalKeypairSigner, tmp_token_store: TokenStore
) -> None:
    """The portal refuses it with the same 403 it uses for a forbidden action; the CLI must not say that."""
    token = _make_jwt(int(time.time()) + 3600)

    class _RefusingPortal(_SequencedPortal):
        def post(self, path: str, *, json_body: dict | None = None, auth: bool = True) -> dict:
            if path == "/auth/set-email":
                raise ProviderAuthError("portal forbade the requested action", code="PORTAL_FORBIDDEN")
            return super().post(path, json_body=json_body, auth=auth)

    portal = _RefusingPortal(
        [_mfa_challenge_body(fake_signer.ss58_address), _login_response_body(token, fake_signer.ss58_address)]
    )
    client = _build_client(portal, tmp_token_store, fake_signer)
    codes = iter(["111111", "222222"])
    client.totp_code = lambda: next(codes)

    with pytest.raises(ProviderAuthError) as excinfo:
        client.set_email("new@example.com")

    assert excinfo.value.code == "PORTAL_AUTH_TOTP_INVALID"
