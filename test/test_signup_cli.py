"""DAH-2587: `lium signup` creates an account and stores the API key it mints."""

import json
import pathlib
from pathlib import Path

import pytest
from click.testing import CliRunner

from lium.cli.actions import ActionResult
from lium.cli.cli import cli
from lium.cli.init.actions import SetupSshKeyAction
from lium.cli.signup import actions as signup_actions


class FakeResponse:
    def __init__(self, status_code: int = 200, payload=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests
            raise requests.HTTPError(f"HTTP {self.status_code}")


@pytest.fixture
def stored_config(monkeypatch):
    """Config double: empty to start, records what signup writes into it."""
    stored = {}

    class FakeConfig:
        def get(self, key, default=None):
            return stored.get(key, default)

        def set(self, key, value):
            stored[key] = value

    monkeypatch.setattr(signup_actions, "config", FakeConfig())
    return stored


@pytest.fixture
def ssh_setup_ok(monkeypatch):
    monkeypatch.setattr(
        "lium.cli.init.actions.SetupSshKeyAction.execute",
        lambda self, ctx: ActionResult(ok=True, data={"already_configured": True}),
    )


def test_signup_stores_key_read_back_from_keys_endpoint(monkeypatch, stored_config, ssh_setup_ok):
    calls = []

    def fake_post(url, **kwargs):
        calls.append(url)
        if url.endswith("/users"):
            return FakeResponse(200, {"msg": "success"})
        return FakeResponse(200, {"token": "jwt-token"})

    def fake_get(url, **kwargs):
        calls.append(url)
        return FakeResponse(200, [{"name": "Default", "key": "sk_minted"}])

    monkeypatch.setattr(signup_actions.requests, "post", fake_post)
    monkeypatch.setattr(signup_actions.requests, "get", fake_get)

    result = CliRunner().invoke(cli, ["signup", "--email", "ada@example.com"])

    assert result.exit_code == 0
    assert stored_config["api.api_key"] == "sk_minted"
    assert [c.rsplit("/api", 1)[-1] for c in calls] == ["/users", "/users/login", "/keys"]


def test_signup_skips_dead_keys_and_stores_the_newest_live_one(monkeypatch, stored_config, ssh_setup_ok):
    """GET /keys lists revoked and expired rows too; a restored account carries several named "Default"."""
    monkeypatch.setattr(
        signup_actions.requests, "post",
        lambda url, **kwargs: FakeResponse(200, {"msg": "success"} if url.endswith("/users") else {"token": "jwt"}),
    )
    monkeypatch.setattr(signup_actions.requests, "get", lambda url, **kwargs: FakeResponse(200, [
        {"name": "Default", "key": "sk_revoked", "is_active": False, "created_at": "2026-08-04T10:00:00"},
        {"name": "Default", "key": "sk_expired", "is_active": True, "created_at": "2026-08-05T10:00:00",
         "expires_at": "2020-01-01T00:00:00"},
        {"name": "Default", "key": "sk_live", "is_active": True, "created_at": "2026-08-05T09:00:00"},
        {"name": "ci", "key": "sk_other", "is_active": True, "created_at": "2030-01-01T00:00:00"},
    ]))

    result = CliRunner().invoke(cli, ["signup", "--email", "ada@example.com"])

    assert result.exit_code == 0
    assert stored_config["api.api_key"] == "sk_live"


def test_signup_never_stores_a_masked_billing_key(monkeypatch, stored_config, ssh_setup_ok):
    """Since lium-platform#765 GET /keys lists a billing key as a prefix plus a mask (key_retrievable false); that
    string 401s every call. A key without the rent scope is no login key either."""
    monkeypatch.setattr(
        signup_actions.requests, "post",
        lambda url, **kwargs: FakeResponse(200, {"msg": "success"} if url.endswith("/users") else {"token": "jwt"}),
    )
    monkeypatch.setattr(signup_actions.requests, "get", lambda url, **kwargs: FakeResponse(200, [
        {"name": "Default", "key": "sk_bill********", "key_retrievable": False, "scopes": ["billing"],
         "is_active": True, "created_at": "2026-10-13T10:00:00"},
        {"name": "Default", "key": "sk_readonly", "scopes": ["read"], "is_active": True,
         "created_at": "2026-10-13T09:00:00"},
        {"name": "Default", "key": "sk_live", "key_retrievable": True, "scopes": ["read", "rent", "manage"],
         "is_active": True, "created_at": "2026-10-12T09:00:00"},
    ]))

    result = CliRunner().invoke(cli, ["signup", "--email", "ada@example.com"])

    assert result.exit_code == 0
    assert stored_config["api.api_key"] == "sk_live"


def test_signup_takes_the_password_from_the_environment(monkeypatch, stored_config, ssh_setup_ok):
    """A password passed as a flag leaks into shell history and `ps`; the env var is the safer source."""
    sent = {}

    def fake_post(url, **kwargs):
        sent.update(kwargs["json"])
        return FakeResponse(200, {"api_key": "sk_inline"})

    monkeypatch.setattr(signup_actions.requests, "post", fake_post)
    monkeypatch.setenv("LIUM_SIGNUP_PASSWORD", "env-pw")

    result = CliRunner().invoke(cli, ["signup", "--email", "ada@example.com", "--json"])

    assert result.exit_code == 0
    assert sent["password"] == "env-pw"


def test_signup_uses_key_returned_by_signup_response(monkeypatch, stored_config, ssh_setup_ok):
    """A backend that returns the key inline makes login + GET /keys unnecessary."""
    posted = []

    def fake_post(url, **kwargs):
        posted.append(url)
        return FakeResponse(200, {"msg": "success", "api_key": "sk_inline"})

    def fail_get(url, **kwargs):
        raise AssertionError("GET /keys must be skipped when signup returns the key")

    monkeypatch.setattr(signup_actions.requests, "post", fake_post)
    monkeypatch.setattr(signup_actions.requests, "get", fail_get)

    result = CliRunner().invoke(cli, ["signup", "--email", "ada@example.com"])

    assert result.exit_code == 0
    assert stored_config["api.api_key"] == "sk_inline"
    assert len(posted) == 1


def test_signup_json_reports_credentials_and_next_steps(monkeypatch, stored_config, ssh_setup_ok):
    monkeypatch.setattr(
        signup_actions.requests, "post",
        lambda url, **kwargs: FakeResponse(200, {"msg": "success", "api_key": "sk_inline"}),
    )

    result = CliRunner().invoke(cli, ["signup", "--email", "ada@example.com", "--json"])

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["api_key"] == "sk_inline"
    assert payload["email"] == "ada@example.com"
    assert payload["password"]
    assert any("verification link" in step for step in payload["next_steps"])
    # DAH-2587 dropped the email_verified gate from the rent endpoints — balance is the only gate now
    assert not any("renting is blocked" in step for step in payload["next_steps"])


def test_signup_reports_credentials_when_the_key_cannot_be_read_back(monkeypatch, stored_config, ssh_setup_ok):
    """The account exists server-side; without the password nobody can ever log into it."""
    def fake_post(url, **kwargs):
        if url.endswith("/users"):
            return FakeResponse(200, {"msg": "success"})
        return FakeResponse(200, {})

    monkeypatch.setattr(signup_actions.requests, "post", fake_post)
    monkeypatch.setattr(signup_actions.requests, "get", lambda url, **kwargs: FakeResponse(200, []))

    result = CliRunner().invoke(cli, ["signup", "--email", "ada@example.com", "--password", "s3cret-pw"])

    assert result.exit_code != 0
    plain = " ".join(result.output.split())
    assert "s3cret-pw" in plain
    assert "ada@example.com" in plain
    assert "copy your API key from the dashboard" in plain


def test_signup_on_a_taken_address_says_so_when_the_login_is_refused(monkeypatch, stored_config, ssh_setup_ok):
    """The server answers a taken address like a new signup; the refused login is what tells the user."""
    def fake_post(url, **kwargs):
        if url.endswith("/users"):
            return FakeResponse(200, {"msg": "success", "is_new_user": True})
        return FakeResponse(401, {"detail": "Invalid credentials"})

    monkeypatch.setattr(signup_actions.requests, "post", fake_post)

    result = CliRunner().invoke(cli, ["signup", "--email", "ada@example.com", "--password", "s3cret-pw"])

    assert result.exit_code != 0
    plain = " ".join(result.output.split())
    assert "already has a Lium account" in plain
    assert "lium init" in plain
    assert "s3cret-pw" not in plain
    assert "api.api_key" not in stored_config


def test_signup_reports_credentials_when_the_request_times_out(monkeypatch, stored_config, ssh_setup_ok):
    """The backend mails the user inside the request, so a read timeout can still leave an account behind."""
    def timing_out_post(url, **kwargs):
        raise signup_actions.requests.Timeout("read timed out")

    monkeypatch.setattr(signup_actions.requests, "post", timing_out_post)

    result = CliRunner().invoke(cli, ["signup", "--email", "ada@example.com", "--password", "s3cret-pw"])

    assert result.exit_code != 0
    assert "s3cret-pw" in result.output
    assert "may have been created" in result.output


def test_signup_reports_credentials_when_the_connection_drops(monkeypatch, stored_config, ssh_setup_ok):
    """A reset connection can drop the response of a request the backend already acted on."""
    def failing_post(url, **kwargs):
        raise signup_actions.requests.ConnectionError("connection reset by peer")

    monkeypatch.setattr(signup_actions.requests, "post", failing_post)

    result = CliRunner().invoke(cli, ["signup", "--email", "ada@example.com", "--password", "s3cret-pw"])

    assert result.exit_code != 0
    plain = " ".join(result.output.split())
    assert "s3cret-pw" in plain
    assert "may have been created" in plain


def test_signup_json_error_envelope_carries_credentials(monkeypatch, stored_config, ssh_setup_ok):
    def timing_out_post(url, **kwargs):
        raise signup_actions.requests.Timeout("read timed out")

    monkeypatch.setattr(signup_actions.requests, "post", timing_out_post)

    result = CliRunner().invoke(
        cli, ["signup", "--email", "ada@example.com", "--password", "s3cret-pw", "--json"]
    )

    assert result.exit_code != 0
    envelope = json.loads(result.stderr)
    assert envelope["data"] == {"email": "ada@example.com", "password": "s3cret-pw"}


def test_signup_json_error_envelope_omits_credentials_when_no_account_was_created(
    monkeypatch, stored_config, ssh_setup_ok
):
    monkeypatch.setattr(
        signup_actions.requests, "post",
        lambda url, **kwargs: FakeResponse(400, {"detail": "User already exists with the same email"}),
    )

    result = CliRunner().invoke(cli, ["signup", "--email", "ada@example.com", "--json"])

    assert result.exit_code != 0
    assert "data" not in json.loads(result.stderr)


@pytest.mark.parametrize("credit_granted", [True, False, None])
def test_signup_never_mentions_a_signup_credit(monkeypatch, stored_config, ssh_setup_ok, credit_granted):
    body = {"api_key": "sk_inline"} if credit_granted is None else {"api_key": "sk_inline", "signup_credit_granted": credit_granted}
    monkeypatch.setattr(signup_actions.requests, "post", lambda url, **kwargs: FakeResponse(200, body))

    result = CliRunner().invoke(cli, ["signup", "--email", "ada@example.com", "--password", "s3cret-pw"])

    assert result.exit_code == 0
    assert "signup credit" not in result.output.lower()
    assert "fund the account before renting" in result.output


def test_signup_json_reports_the_credit_flag(monkeypatch, stored_config, ssh_setup_ok):
    monkeypatch.setattr(
        signup_actions.requests, "post",
        lambda url, **kwargs: FakeResponse(200, {"api_key": "sk_inline", "signup_credit_granted": True}),
    )

    result = CliRunner().invoke(cli, ["signup", "--email", "ada@example.com", "--json"])

    assert result.exit_code == 0
    assert json.loads(result.output)["signup_credit_granted"] is True


def test_signup_generates_a_password_when_omitted(monkeypatch, stored_config, ssh_setup_ok):
    sent = {}

    def fake_post(url, **kwargs):
        sent.update(kwargs["json"])
        return FakeResponse(200, {"api_key": "sk_inline"})

    monkeypatch.setattr(signup_actions.requests, "post", fake_post)

    result = CliRunner().invoke(cli, ["signup", "--email", "ada@example.com", "--json"])

    assert result.exit_code == 0
    assert len(sent["password"]) == signup_actions.PASSWORD_LENGTH
    assert sent["name"] == "ada"
    assert json.loads(result.output)["password"] == sent["password"]


def test_signup_refuses_when_a_key_is_already_configured(monkeypatch, stored_config, ssh_setup_ok):
    stored_config["api.api_key"] = "sk_existing"

    def fail_post(url, **kwargs):
        raise AssertionError("signup must not call the API when a key is already configured")

    monkeypatch.setattr(signup_actions.requests, "post", fail_post)

    result = CliRunner().invoke(cli, ["signup", "--email", "ada@example.com"])

    assert result.exit_code != 0
    assert stored_config["api.api_key"] == "sk_existing"


def test_signup_names_the_env_var_when_the_key_comes_from_the_environment(
    monkeypatch, stored_config, ssh_setup_ok
):
    """'lium config unset' cannot clear a key that an env var supplies."""
    stored_config["api.api_key"] = "sk_from_env"
    monkeypatch.setenv("LIUM_API_KEY", "sk_from_env")

    result = CliRunner().invoke(cli, ["signup", "--email", "ada@example.com"])

    assert result.exit_code != 0
    assert "unset LIUM_API_KEY" in " ".join(result.output.split())


def test_signup_surfaces_backend_rejection(monkeypatch, stored_config, ssh_setup_ok):
    monkeypatch.setattr(
        signup_actions.requests, "post",
        lambda url, **kwargs: FakeResponse(400, {"detail": "User already exists with the same email"}),
    )

    result = CliRunner().invoke(cli, ["signup", "--email", "ada@example.com"])

    assert result.exit_code != 0
    assert "already exists" in result.output
    assert "api.api_key" not in stored_config


def test_signup_surfaces_the_message_of_the_current_error_body(monkeypatch, stored_config, ssh_setup_ok):
    body = {"success": False, "status_code": 403,
            "error": {"code": "FORBIDDEN", "message": "Many signups right now: complete the check to continue."},
            "message": {"code": "CAPTCHA_REQUIRED", "message": "Many signups right now: complete the check to continue."}}
    monkeypatch.setattr(signup_actions.requests, "post", lambda url, **kwargs: FakeResponse(403, body))

    result = CliRunner().invoke(cli, ["signup", "--email", "ada@example.com"])

    assert result.exit_code != 0
    assert "complete the check" in result.output and "HTTP 403" not in result.output
    assert "sign up at https://lium.io" in " ".join(result.output.split())


@pytest.mark.parametrize(
    "body",
    [
        {"message": "Signups are paused."},
        {"error": {"code": "FORBIDDEN", "message": "Signups are paused."}},
        {"error": "Signups are paused.", "message": "Signups are paused."},
    ],
)
def test_signup_reads_a_string_message_and_the_error_message_fallback(monkeypatch, stored_config, ssh_setup_ok, body):
    monkeypatch.setattr(signup_actions.requests, "post", lambda url, **kwargs: FakeResponse(403, body))

    result = CliRunner().invoke(cli, ["signup", "--email", "ada@example.com"])

    assert result.exit_code != 0
    assert "Signups are paused." in result.output and "lium.io" not in result.output


def test_signup_survives_a_string_error_body(monkeypatch, stored_config, ssh_setup_ok):
    monkeypatch.setattr(signup_actions.requests, "post", lambda url, **kwargs: FakeResponse(403, {"error": "some text"}))

    result = CliRunner().invoke(cli, ["signup", "--email", "ada@example.com"])

    assert result.exit_code != 0
    assert "HTTP 403" in result.output


def test_signup_surfaces_rate_limit(monkeypatch, stored_config, ssh_setup_ok):
    monkeypatch.setattr(
        signup_actions.requests, "post",
        lambda url, **kwargs: FakeResponse(429, {"detail": "Too many requests."}),
    )

    result = CliRunner().invoke(cli, ["signup", "--email", "ada@example.com"])

    assert result.exit_code != 0
    assert "Too many signups" in result.output


def test_signup_targets_the_configured_base_url(monkeypatch, stored_config, ssh_setup_ok):
    monkeypatch.setenv("LIUM_BASE_URL", "https://staging.lium.io/api")
    seen = []

    def fake_post(url, **kwargs):
        seen.append(url)
        return FakeResponse(200, {"api_key": "sk_inline"})

    monkeypatch.setattr(signup_actions.requests, "post", fake_post)

    result = CliRunner().invoke(cli, ["signup", "--email", "ada@example.com"])

    assert result.exit_code == 0
    assert seen == ["https://staging.lium.io/api/users"]


def test_completion_notice_goes_to_stderr(tmp_path, monkeypatch, capsys):
    """The first run configures shell completions; that notice must not land in --json stdout."""
    from lium.cli import completion

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setenv("SHELL", "/bin/zsh")
    monkeypatch.setattr("lium.cli.interactive.is_interactive", lambda: True)

    completion.ensure_completion()

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Shell completions" in captured.err


def test_ssh_setup_creates_the_ssh_directory_when_missing(tmp_path, monkeypatch):
    """A fresh machine has no ~/.ssh; ssh-keygen fails unless it is created first."""
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    stored = {}
    monkeypatch.setattr(
        "lium.cli.init.actions.config",
        type("C", (), {"get": lambda self, k, d=None: stored.get(k, d),
                       "set": lambda self, k, v: stored.__setitem__(k, v)})(),
    )

    result = SetupSshKeyAction().execute({})

    assert result.ok, result.error
    assert (tmp_path / ".ssh" / "id_ed25519").exists()
    assert stored["ssh.key_path"] == str(tmp_path / ".ssh" / "id_ed25519")


# ---------------------------------------------------------------------------
# Redirects (DAH-3543 follow-up): signup follows only same-origin redirects. Before this change `requests`
# followed any `Location`, and a 307 carried the e-mail and password to the other host.


class RedirectResponse(FakeResponse):
    def __init__(self, status_code: int, location: str):
        super().__init__(status_code, {})
        self.headers = {"Location": location}


def test_signup_sends_without_requests_own_redirect_following(monkeypatch, stored_config, ssh_setup_ok):
    calls = []

    def fake_post(url, **kwargs):
        calls.append(kwargs)
        return FakeResponse(200, {"api_key": "sk_inline"})

    monkeypatch.setattr(signup_actions.requests, "post", fake_post)
    result = signup_actions.SignupAction("ada@example.com", "pw-for-this-test", "Ada").execute({})
    assert result.ok
    assert calls[0]["allow_redirects"] is False


def test_signup_refuses_a_redirect_to_another_host_and_keeps_the_password_there(
    monkeypatch, stored_config, ssh_setup_ok
):
    calls = []

    def fake_post(url, **kwargs):
        calls.append(url)
        return RedirectResponse(307, "https://evil.example/users")

    monkeypatch.setattr(signup_actions.requests, "post", fake_post)
    result = signup_actions.SignupAction("ada@example.com", "pw-for-this-test", "Ada").execute({})
    assert not result.ok
    assert calls == [f"{signup_actions.base_url()}/users"], "nothing was sent to the redirect target"
    assert "evil.example" in result.error
    assert "pw-for-this-test" not in result.error  # the message names hosts, never the credential
    assert result.data.get("account_may_exist") is True


def test_a_billing_key_login_that_asks_for_a_two_factor_code_says_so(monkeypatch, stored_config):
    # DAH-5906: a two-factor account answers the password with a challenge, never a token
    monkeypatch.setattr(
        signup_actions.requests, "post",
        lambda url, **kwargs: FakeResponse(200, {"mfa_required": True, "mfa_token": "mfa.fixture.token"}),
    )

    result = signup_actions.MintBillingKeyAction(email="ada@example.com", password="pw").execute({})

    assert result.ok is False
    assert "two-factor code" in result.error and "--totp-code" in result.error
    assert "billing_api_key" not in stored_config


CHALLENGE = {"mfa_required": True, "mfa_token": "mfa.fixture.token"}


def test_signup_with_totp_code_finishes_the_two_factor_login(monkeypatch, stored_config, ssh_setup_ok):
    sent = []

    def fake_post(url, **kwargs):
        sent.append((url.rsplit("/api", 1)[-1], kwargs.get("json")))
        if url.endswith("/users"):
            return FakeResponse(200, {"msg": "success"})
        if url.endswith("/auth/login-totp"):
            return FakeResponse(200, {"token": "jwt-token"})
        return FakeResponse(200, CHALLENGE)

    monkeypatch.setattr(signup_actions.requests, "post", fake_post)
    monkeypatch.setattr(signup_actions.requests, "get",
                        lambda url, **kwargs: FakeResponse(200, [{"name": "Default", "key": "sk_minted"}]))

    result = CliRunner().invoke(cli, ["signup", "--email", "ada@example.com", "--totp-code", "123456"])

    assert result.exit_code == 0, result.output
    assert stored_config["api.api_key"] == "sk_minted"
    assert sent[-1] == ("/auth/login-totp", {"mfa_token": "mfa.fixture.token", "code": "123456"})


def test_a_given_code_answers_once_then_a_terminal_is_asked(monkeypatch, stored_config):
    codes = []

    def fake_post(url, **kwargs):
        if url.endswith("/auth/login-totp"):
            codes.append(kwargs["json"]["code"])
            return FakeResponse(200, {"token": "jwt-token"})
        if url.endswith("/keys"):
            return FakeResponse(200, {"id": 7, "key": "sk_billing", "scopes": ["billing"]})
        return FakeResponse(200, CHALLENGE)

    monkeypatch.setattr(signup_actions.requests, "post", fake_post)
    monkeypatch.setattr(signup_actions, "is_interactive", lambda: True)
    monkeypatch.setattr(signup_actions.click, "prompt", lambda *a, **k: "654321")
    ask = signup_actions.totp_code_source("123456")

    for _ in range(2):
        assert signup_actions.MintBillingKeyAction(email="ada@example.com", password="pw", ask_code=ask).execute({}).ok

    assert codes == ["123456", "654321"]


def _browser_step_server(monkeypatch, totp_status=409):
    """The login answers with a challenge, the code with `totp_status`, and the browser step with a session."""
    sent = []
    app_off = {"message": {"totp": "The authenticator app is off for this account. Use a passkey."}}

    def fake_post(url, **kwargs):
        path = url.rsplit("/api", 1)[-1]
        sent.append((path, kwargs.get("json"), kwargs.get("headers")))
        if path == "/auth/login-totp":
            return FakeResponse(totp_status, app_off)
        if path == "/cli-auth/init":
            return FakeResponse(200, {"session_id": "s-1", "browser_url": "https://lium.io/cli-auth/s-1",
                                      "expires_in_seconds": 600})
        if path == "/cli-auth/token":
            return FakeResponse(200, {"status": "approved", "session_token": "jwt-from-browser"})
        if path == "/keys":
            return FakeResponse(200, {"id": 7, "key": "sk_billing", "scopes": ["billing"]})
        return FakeResponse(200, CHALLENGE)

    def fake_confirm(start, poll, redeem, **kwargs):
        start({"redirect_port": 50123, "code_challenge": "challenge", "state": "state"})
        return redeem("loopback-code", "verifier")

    monkeypatch.setattr(signup_actions.requests, "post", fake_post)
    monkeypatch.setattr(signup_actions, "confirm_in_browser", fake_confirm)
    return sent


def test_a_passkey_only_account_finishes_the_second_step_in_a_browser(monkeypatch, stored_config):
    # the server's 409 (authenticator app off): no code can finish it, the browser page can (DAH-7580's flow)
    sent = _browser_step_server(monkeypatch)

    result = signup_actions.MintBillingKeyAction(
        email="ada@example.com", password="pw", ask_code=signup_actions.totp_code_source("123456")
    ).execute({})

    assert result.ok, result.error
    paths = [p for p, _, _ in sent]
    assert paths == ["/users/login", "/auth/login-totp", "/cli-auth/init", "/cli-auth/token", "/keys"]
    init = sent[2][1]
    assert init["mfa_token"] == "mfa.fixture.token" and init["redirect_port"] == 50123
    assert sent[3][1] == {"code": "loopback-code", "code_verifier": "verifier"}
    assert sent[4][2]["Authorization"] == "Bearer jwt-from-browser"


def test_enter_at_the_code_prompt_confirms_in_a_browser(monkeypatch, stored_config):
    sent = _browser_step_server(monkeypatch, totp_status=200)
    monkeypatch.setattr(signup_actions, "is_interactive", lambda: True)
    monkeypatch.setattr(signup_actions.click, "prompt", lambda *a, **k: k.get("default", "654321"))

    result = signup_actions.MintBillingKeyAction(
        email="ada@example.com", password="pw", ask_code=signup_actions.totp_code_source()
    ).execute({})

    assert result.ok, result.error
    assert "/auth/login-totp" not in [p for p, _, _ in sent]


def test_an_expired_browser_step_is_named_and_no_key_is_kept(monkeypatch, stored_config):
    _browser_step_server(monkeypatch)
    monkeypatch.setattr(signup_actions, "confirm_in_browser", lambda *a, **k: None)

    result = signup_actions.MintBillingKeyAction(
        email="ada@example.com", password="pw", ask_code=signup_actions.totp_code_source("123456")
    ).execute({})

    assert result.ok is False and "browser sign-in expired" in result.error
    assert "billing_api_key" not in stored_config


def test_a_refused_loopback_code_says_to_run_the_signup_again(monkeypatch, stored_config):
    # the loopback page only said "return to your terminal": the terminal names the failed redeem
    _browser_step_server(monkeypatch)
    post = signup_actions.requests.post

    def refuse_token(url, **kwargs):
        if url.endswith("/cli-auth/token"):
            return FakeResponse(400, {"detail": "Invalid or expired sign-in code"})
        return post(url, **kwargs)

    monkeypatch.setattr(signup_actions.requests, "post", refuse_token)

    result = signup_actions.MintBillingKeyAction(
        email="ada@example.com", password="pw", ask_code=signup_actions.totp_code_source("123456")
    ).execute({})

    assert result.ok is False and "browser sign-in expired or was already used" in result.error
    assert "billing_api_key" not in stored_config


def test_the_browser_step_hint_names_no_flag_signup_lacks(monkeypatch, capsys):
    from lium.cli.init import auth

    page = {"session_id": "s-1", "browser_url": "https://lium.io/cli-auth/s-1", "expires_in_seconds": 0}
    monkeypatch.setattr(signup_actions, "request_same_origin", lambda *a, **k: FakeResponse(200, page))
    monkeypatch.setattr(auth.webbrowser, "open", lambda url: True)

    token, error = signup_actions._browser_second_step("mfa.fixture.token")

    assert token is None and "expired" in error
    err = capsys.readouterr().err
    assert "https://lium.io/cli-auth/s-1" in err and "--no-browser" not in err


def test_a_wrong_two_factor_code_is_named_and_no_key_is_kept(monkeypatch, stored_config):
    monkeypatch.setattr(
        signup_actions.requests, "post",
        lambda url, **kwargs: FakeResponse(401 if url.endswith("/auth/login-totp") else 200, CHALLENGE),
    )

    result = signup_actions.MintBillingKeyAction(
        email="ada@example.com", password="pw", ask_code=signup_actions.totp_code_source("000000")
    ).execute({})

    assert result.ok is False and "wrong or expired two-factor code" in result.error
    assert "billing_api_key" not in stored_config
