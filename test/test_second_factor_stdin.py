"""DAH-8327: every command reads a two-factor or recovery code through one helper (lium.cli.second_factor): a hidden
terminal prompt, or one line of stdin per code with --totp-code-stdin. No command takes the code as a command-line
value. One row per surface: signup's sign-in, signup --billing-key's key retry, workspaces login, keys create,
provider portal login and provider config set-email.
"""

import io
import json
from unittest.mock import Mock

import pytest
import responses
from click.testing import CliRunner
from test_keys_budgets_cli import calls_to, created, session
from test_keys_second_factor import asks_for_a_code
from test_signup_cli import CHALLENGE, FakeResponse, ssh_setup_ok, stored_config  # noqa: F401 - fixtures
from test_workspaces_cli import API, config_text, fixture, home, run  # noqa: F401 - the `home` fixture

from lium.cli.cli import cli
from lium.cli.provider.command import provider_command
from lium.cli.signup import actions as signup_actions
from lium.provider.client import ProviderClient
from lium.provider.errors import ARG_INVALID, ProviderAuthError, ProviderError

MFA_CHALLENGE = {"mfa_required": True, "mfa_token": "mfa.fixture.token"}


def refused_as_a_value(result, flag: str = "--totp-code") -> bool:
    return result.exit_code == 2 and f"No such option '{flag}'" in result.output


# ------------------------------------------------------------------------------------------------- signup sign-in
def _signup_server(monkeypatch, keys: list[tuple[int, dict]] | None = None, *,
                   challenge=True) -> list[tuple[str, dict | None]]:
    sent: list[tuple[str, dict | None]] = []

    def fake_post(url, **kwargs):
        path = url.rsplit("/api", 1)[-1]
        sent.append((path, kwargs.get("json")))
        if path == "/users":
            return FakeResponse(200, {"msg": "success"})
        if path == "/auth/login-totp":
            return FakeResponse(200, {"token": "jwt-token"})
        if path == "/keys":
            return FakeResponse(*keys.pop(0))
        return FakeResponse(200, CHALLENGE if challenge else {"token": "jwt-token"})

    monkeypatch.setattr(signup_actions.requests, "post", fake_post)
    monkeypatch.setattr(signup_actions.requests, "get",
                        lambda url, **kwargs: FakeResponse(200, [{"name": "Default", "key": "sk_minted"}]))
    return sent


def test_signup_takes_no_code_as_a_command_line_value(monkeypatch, stored_config, ssh_setup_ok):
    sent = _signup_server(monkeypatch)

    result = CliRunner().invoke(cli, ["signup", "--email", "ada@example.com", "--totp-code", "123456"])

    assert refused_as_a_value(result), result.output
    assert sent == []


def test_signup_enter_at_hidden_prompt_uses_browser(monkeypatch, stored_config, ssh_setup_ok):
    sent = _signup_server(monkeypatch)
    monkeypatch.setattr("lium.cli.second_factor.is_interactive", lambda: True)
    browser = []

    def confirm(token):
        browser.append(token)
        return "jwt-token", None

    monkeypatch.setattr(signup_actions, "_browser_second_step", confirm)
    result = CliRunner().invoke(cli, ["signup", "--email", "ada@example.com"], input="\n")

    assert result.exit_code == 0, result.output
    assert browser == [CHALLENGE["mfa_token"]]
    assert "/auth/login-totp" not in [path for path, _ in sent]


@pytest.mark.parametrize("lines", ["", "\n\n", "123456\n"])
def test_signup_stdin_sign_in(monkeypatch, stored_config, ssh_setup_ok, lines):
    billing = {"id": "k-1", "key": "sk_billing", "scopes": ["billing"]}
    sent = _signup_server(monkeypatch, keys=[(200, billing)])
    browser = []

    def confirm(token):
        browser.append(token)
        return "jwt-token", None

    monkeypatch.setattr(signup_actions, "_browser_second_step", confirm)
    args = ["signup", "--email", "ada@example.com", "--totp-code-stdin"]
    if lines == "\n\n":
        args.append("--billing-key")
    result = CliRunner().invoke(cli, args, input=lines)
    assert browser == [CHALLENGE["mfa_token"]] * (2 if lines == "\n\n" else 0)
    codes = [body for path, body in sent if path == "/auth/login-totp"]
    if not lines:
        assert result.exit_code != 0 and "expected a line on stdin" in result.output
        assert not codes and "api.api_key" not in stored_config
    else:
        assert result.exit_code == 0, result.output
        assert stored_config["api.api_key"] == "sk_minted"
        if lines.strip():
            assert codes == [{"mfa_token": "mfa.fixture.token", "code": "123456"}]
        else:
            assert not codes and stored_config["api.billing_api_key"] == "sk_billing"


# ------------------------------------------------------------------------------------------------- billing retry
def test_signup_billing_key_reads_each_code_from_its_own_stdin_line(monkeypatch, stored_config, ssh_setup_ok):
    billing = {"id": "k-1", "key": "sk_billing", "scopes": ["billing"]}
    sent = _signup_server(monkeypatch, keys=[(400, asks_for_a_code()), (200, billing)])

    result = CliRunner().invoke(
        cli, ["signup", "--email", "ada@example.com", "--billing-key", "--totp-code-stdin"],
        input="111111\n222222\n333333\n",
    )

    assert result.exit_code == 0, result.output
    codes = [body["code"] for path, body in sent if path == "/auth/login-totp"]
    keys = [body for path, body in sent if path == "/keys"]
    assert codes == ["111111", "222222"]  # the account's sign-in, then the billing key's own sign-in
    assert "totp_code" not in keys[0] and keys[1]["totp_code"] == "333333"
    assert stored_config["api.billing_api_key"] == "sk_billing"


# ------------------------------------------------------------------------------------------------- workspaces login
@responses.activate
@pytest.mark.parametrize("flag", ["--totp-code", "--code"])
def test_workspaces_login_takes_no_code_as_a_command_line_value(home, flag):
    result = run("workspaces", "login", "--email", "ana@example.com", flag, "123456", "--password-stdin",
                 input="pw\n")

    assert refused_as_a_value(result, flag), result.output
    assert len(responses.calls) == 0


@responses.activate
def test_workspaces_login_reads_the_code_from_the_stdin_line_after_the_password(home):
    responses.add(responses.POST, f"{API}/users/login", json=MFA_CHALLENGE)
    responses.add(responses.POST, f"{API}/auth/login-totp", json=fixture("login"))

    result = run("workspaces", "login", "--email", "ana@example.com", "--password-stdin", "--totp-code-stdin",
                 input="pw\n123456\n")

    assert result.exit_code == 0, result.output
    assert json.loads(responses.calls[1].request.body) == {"mfa_token": "mfa.fixture.token", "code": "123456"}
    assert "[session]\ntoken = eyJ.fixture.session" in config_text(home)


# ------------------------------------------------------------------------------------------------- keys create
@responses.activate
def test_keys_create_takes_no_code_as_a_command_line_value(home, monkeypatch):
    session(monkeypatch)
    responses.add(responses.POST, f"{API}/keys", json=created("ci"))

    result = run("keys", "create", "ci", "--totp-code", "123456")

    assert refused_as_a_value(result), result.output
    assert calls_to("/keys", "POST") == []


@responses.activate
def test_keys_create_reads_the_code_through_the_shared_reader(home, monkeypatch):
    session(monkeypatch)
    responses.add(responses.POST, f"{API}/keys", status=400, json=asks_for_a_code())
    responses.add(responses.POST, f"{API}/keys", json=created("ci"))
    from lium.cli import second_factor

    read: list[bool] = []
    reader = second_factor.code_reader
    monkeypatch.setattr(second_factor, "code_reader", lambda from_stdin: read.append(from_stdin) or reader(from_stdin))

    result = run("keys", "create", "ci", "--totp-code-stdin", input="123456\n")

    assert result.exit_code == 0, result.output
    assert read == [True]
    assert json.loads(calls_to("/keys", "POST")[1].request.body)["totp_code"] == "123456"


# ------------------------------------------------------------------------------------------------- provider portal
def test_portal_login_takes_no_code_as_a_command_line_value(monkeypatch):
    monkeypatch.setenv("LIUM_PROVIDER_PASSWORD", "pw")
    signed_in: list[bool] = []
    monkeypatch.setattr(ProviderClient, "login_email", lambda self, email, password: signed_in.append(True))

    result = CliRunner().invoke(provider_command, ["portal", "login", "--email", "a@b.co", "--totp-code", "123456"])

    assert refused_as_a_value(result), result.output
    assert signed_in == []


def test_portal_login_reads_the_code_from_stdin(monkeypatch):
    monkeypatch.setenv("LIUM_PROVIDER_PASSWORD", "pw")
    asked: list[str] = []

    def login_email(self, email, password):
        asked.append(self.sign_in_code())
        raise ProviderError("stop after the code was read", code=ARG_INVALID)

    monkeypatch.setattr(ProviderClient, "login_email", login_email)

    CliRunner().invoke(provider_command, ["portal", "login", "--email", "a@b.co", "--totp-code-stdin"],
                       input="123456\n")

    assert asked == ["123456"]


@pytest.mark.parametrize("args", [
    ["portal", "login", "--email", "a@b.co"],
    ["--hotkey", "hk1", "-y", "config", "set-email", "a@b.co"],
])
def test_provider_code_input_failure_is_json(monkeypatch, args, input_failure):
    monkeypatch.setenv("LIUM_PROVIDER_PASSWORD", "pw")
    monkeypatch.setattr(ProviderClient, "login_email", lambda self, email, password: self.sign_in_code())
    monkeypatch.setattr(ProviderClient, "set_email", lambda self, email: self.totp_code())

    result = CliRunner().invoke(provider_command, [*args, "--json", "--totp-code-stdin"])

    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "input.arg_invalid"
    assert payload["error"]["exit_code"] == result.exit_code
    assert input_failure in payload["error"]["message"]
    assert result.stderr == ""


def test_provider_required_prompt_asks_again_on_enter(monkeypatch):
    from lium.cli.provider import _client

    answers = iter(["", "123456"])
    monkeypatch.delenv("LIUM_NONINTERACTIVE", raising=False)
    monkeypatch.setattr("lium.cli.interactive.stdin_is_terminal", lambda: True)
    monkeypatch.setattr("click.termui.hidden_prompt_func", lambda prompt: next(answers))
    client = _client.attach_totp_code(ProviderClient(portal_url="https://portal.example.com", account="a"))

    code = client.totp_code()

    assert code == "123456"


def test_portal_set_email_takes_no_code_as_a_command_line_value():
    result = CliRunner().invoke(
        provider_command, ["--dry-run", "--hotkey", "hk1", "config", "set-email", "a@b.co", "--totp-code", "1234"]
    )

    assert refused_as_a_value(result), result.output


def test_portal_stdin_codes_answer_one_ask_each_then_a_script_is_refused(monkeypatch):
    from lium.cli.provider import _client

    monkeypatch.setattr("sys.stdin", io.StringIO("111111\n222222\n"))
    client = _client.attach_totp_code(ProviderClient(portal_url="https://portal.example.com", account="a"), True)

    assert client.totp_code() == "111111"  # the sign-in
    assert client.totp_code() == "222222"  # set-email's second code
    with pytest.raises(ProviderAuthError) as excinfo:
        client.totp_code()
    assert excinfo.value.code == "PORTAL_AUTH_TOTP_REQUIRED"


@pytest.mark.parametrize("json_mode", [False, True])
def test_email_stdin_needs_a_separate_password_before_prompt_or_login(monkeypatch, json_mode):
    monkeypatch.delenv("LIUM_PROVIDER_PASSWORD", raising=False)
    monkeypatch.setattr("click.prompt", lambda *a, **kw: pytest.fail("password prompt read the code"))
    monkeypatch.setattr(ProviderClient, "login_email", lambda *a: pytest.fail("called login without a password"))
    args = ["portal", "login", "--email", "a@b.co", "--totp-code-stdin"]
    if json_mode:
        args.append("--json")
    result = CliRunner().invoke(provider_command, args, input="123456\n")
    assert result.exit_code == 1, result.output
    message = "Set LIUM_PROVIDER_PASSWORD when using --email with --totp-code-stdin."
    if json_mode:
        payload = json.loads(result.stdout)
        assert payload["ok"] is False
        assert payload["error"]["code"] == "input.arg_invalid"
        assert payload["error"]["exit_code"] == result.exit_code
        assert payload["error"]["message"] == message
        assert result.stderr == ""
    else:
        assert message in result.stderr


@pytest.mark.parametrize("json_mode", [False, True])
def test_token_login_rejects_code_stdin_before_prompt(monkeypatch, json_mode):
    monkeypatch.setattr("click.prompt", lambda *a, **kw: pytest.fail("unexpected token prompt"))
    args = ["portal", "login", "--token", "--totp-code-stdin"]
    if json_mode:
        args.append("--json")
    result = CliRunner().invoke(provider_command, args, input="123456\n")
    assert result.exit_code == 1, result.output
    assert "123456" not in result.output
    if json_mode:
        assert json.loads(result.stdout)["error"]["code"] == "input.arg_invalid"
        assert result.stderr == ""
    else:
        assert "--token" in result.stderr and "--totp-code-stdin" in result.stderr


@pytest.mark.parametrize("billing", [False, True])
def test_signup_code_input_failure_preserves_recovery(monkeypatch, stored_config, ssh_setup_ok, billing, input_failure):
    _signup_server(monkeypatch, keys=[(400, asks_for_a_code())], challenge=not billing)
    args = ["signup", "--email", "ada@example.com", "--json", "--totp-code-stdin"]
    if billing:
        args.append("--billing-key")
    result = CliRunner().invoke(cli, args)

    assert result.exit_code == (0 if billing else 1)
    payload = json.loads(result.stdout if billing else result.stderr)
    if billing:
        assert payload["api_key"] == "sk_minted"
        assert payload["password"]
        assert payload["billing_key_configured"] is False
        assert input_failure in payload["billing_key_error"]
    else:
        assert payload["error"]["code"] == "signup_failed"
        assert input_failure in payload["error"]["message"]
        assert payload["data"]["password"]


def test_provider_unacknowledged_persona_preserves_code_input(monkeypatch):
    monkeypatch.setattr("lium.cli.provider._persona.is_acked", lambda *a, **kw: False)
    monkeypatch.setattr("click.prompt", lambda *a, **kw: pytest.fail("unexpected stdin read"))
    result = CliRunner().invoke(
        provider_command, ["--hotkey", "hk1", "config", "set-email", "a@b.co", "--json", "--totp-code-stdin"],
        input="123456\n",
    )

    assert result.exit_code == 1
    error = json.loads(result.stdout)["error"]
    assert error["code"] == "input.arg_invalid"
    assert "--yes" in error["hint"]


@pytest.fixture(params=["terminal", "io", "decode"])
def input_failure(monkeypatch, request):
    terminal = request.param == "terminal"
    monkeypatch.setattr("lium.cli.second_factor.stdin_is_terminal", lambda: terminal)
    if not terminal:
        stream = Mock()
        stream.stdin.readline.side_effect = (OSError if request.param == "io" else UnicodeError)("private input")
        monkeypatch.setattr("lium.cli.second_factor.sys", stream)
    return "Redirect input" if terminal else "Could not read"


@responses.activate
def test_workspace_code_input_failure_is_json(home, monkeypatch, input_failure):
    monkeypatch.setenv("LIUM_OUTPUT", "json")
    responses.add(responses.POST, f"{API}/users/login", json=MFA_CHALLENGE)
    result = run("workspaces", "login", "--email", "ana@example.com", "--password-stdin", "--totp-code-stdin",
                 input="pw\n")
    error = json.loads(result.stderr)["error"]
    assert result.exit_code != 0 and error["code"] == "invalid_arguments"
    assert input_failure in error["message"] and "private input" not in result.output
    assert len(responses.calls) == 1
