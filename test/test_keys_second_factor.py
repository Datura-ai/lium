"""DAH-8086: minting an API key on an account with two-factor on takes a second factor (lium-platform asks for it on
`POST /keys` with 400 `{"totp": …}`). The CLI sends `totp_code` only on the retry the server asked for: a server
before that rule answers the first call and refuses the field (`extra="forbid"`, 422), so it must never see it.

Covered: `lium keys create` (old server, asked + --totp-code-stdin, asked + hidden terminal prompt, asked without a
terminal, a refused code; the code is never a command-line value), the SDK (`Lium.api_keys.create`), and
`lium signup --billing-key` (MintBillingKeyAction, whose key code is only ever prompted for).
"""

import json

import pytest
import responses
from test_keys_budgets_cli import calls_to, created, session
from test_workspaces_cli import API, home, run  # noqa: F401 - the `home` fixture

from lium.cli.signup import actions
from lium.cli.utils import EXIT_CONFIGURATION_ERROR
from lium.sdk import Config, Lium, LiumSecondFactorRequired

ASKED = (
    "Creating an API key on an account with two-factor authentication on needs a code from your authenticator app "
    "or a recovery code; lium-cli 0.53.3 or newer asks for it."
)
WRONG = "Wrong code"


def asks_for_a_code(message: str = ASKED) -> dict:
    """The platform envelope of `HTTPException(400, {"totp": …, "message": …})` (core/exception_handlers.py)."""
    return {
        "success": False,
        "error": {"code": "BAD_REQUEST", "message": message, "hint": None, "request_id": "req-1"},
        "message": {"totp": message, "message": message},
        "status_code": 400,
    }


def bodies() -> list[dict]:
    return [json.loads(c.request.body) for c in calls_to("/keys", "POST")]


# ------------------------------------------------------------------------------------------------- keys create
@responses.activate
def test_a_code_is_never_a_command_line_value(home, monkeypatch):
    session(monkeypatch)
    responses.add(responses.POST, f"{API}/keys", json=created("ci"))

    result = run("keys", "create", "ci", "--totp-code", "123456")

    assert result.exit_code == 2, result.output
    assert "No such option '--totp-code'" in result.output
    assert bodies() == []


@responses.activate
def test_an_older_server_never_reads_stdin_and_sees_no_code(home, monkeypatch):
    session(monkeypatch)
    responses.add(responses.POST, f"{API}/keys", json=created("ci"))
    read: list[bool] = []
    monkeypatch.setattr("lium.cli.keys.command._stdin_code", lambda *_: read.append(True) or "123456")

    result = run("keys", "create", "ci", "--totp-code-stdin")

    assert result.exit_code == 0, result.output
    assert bodies() == [{"name": "ci", "scopes": ["read", "rent", "manage"]}]  # the server did not ask: no code sent
    assert read == []


@responses.activate
def test_asked_for_a_code_the_stdin_one_is_sent_on_the_retry(home, monkeypatch):
    session(monkeypatch)
    responses.add(responses.POST, f"{API}/keys", status=400, json=asks_for_a_code())
    responses.add(responses.POST, f"{API}/keys", json=created("ci"))

    result = run("keys", "create", "ci", "--totp-code-stdin", input="123456\n")

    assert result.exit_code == 0, result.output
    first, second = bodies()
    assert "totp_code" not in first
    assert second == {**first, "totp_code": "123456"}


@responses.activate
def test_asked_for_a_code_a_terminal_is_asked_with_the_input_hidden(home, monkeypatch):
    session(monkeypatch)
    monkeypatch.setattr("lium.cli.keys.command.is_interactive", lambda: True)
    hidden: list[bool] = []
    real_prompt = __import__("click").prompt

    def prompt(*args, **kwargs):
        hidden.append(kwargs.get("hide_input"))
        return real_prompt(*args, **kwargs)

    monkeypatch.setattr("lium.cli.keys.command.click.prompt", prompt)
    responses.add(responses.POST, f"{API}/keys", status=400, json=asks_for_a_code())
    responses.add(responses.POST, f"{API}/keys", json=created("ci"))

    result = run("keys", "create", "ci", input="654321\n")

    assert result.exit_code == 0, result.output
    assert bodies()[1]["totp_code"] == "654321"
    assert hidden == [True]


@responses.activate
def test_asked_for_a_code_without_a_terminal_names_the_option_and_mints_nothing(home, monkeypatch):
    session(monkeypatch)
    monkeypatch.setattr("lium.cli.keys.command.is_interactive", lambda: False)
    responses.add(responses.POST, f"{API}/keys", status=400, json=asks_for_a_code())

    result = run("keys", "create", "ci", "--json")

    assert result.exit_code == EXIT_CONFIGURATION_ERROR, result.output
    assert json.loads(result.output)["data"]["request_id"] == "req-1"
    assert "--totp-code-stdin" in result.output and "0.53.3" in result.output
    assert len(bodies()) == 1


@responses.activate
def test_an_empty_answer_mints_nothing(home, monkeypatch):
    session(monkeypatch)
    monkeypatch.setattr("lium.cli.keys.command.is_interactive", lambda: True)
    responses.add(responses.POST, f"{API}/keys", status=400, json=asks_for_a_code())

    result = run("keys", "create", "ci", input="\n")

    assert result.exit_code == EXIT_CONFIGURATION_ERROR, result.output
    assert "No code given, so no key was created" in result.output and len(bodies()) == 1


@responses.activate
@pytest.mark.parametrize("output", [(), ("--json",)])
def test_a_refused_code_is_the_servers_words_and_one_retry_only(home, monkeypatch, output):
    session(monkeypatch)
    responses.add(responses.POST, f"{API}/keys", status=400, json=asks_for_a_code())
    responses.add(responses.POST, f"{API}/keys", status=400, json=asks_for_a_code(WRONG))

    result = run("keys", "create", "ci", "--totp-code-stdin", *output, input="000000\n")

    assert result.exit_code == EXIT_CONFIGURATION_ERROR, result.output
    assert WRONG in result.output
    if output:
        assert json.loads(result.output)["error"]["code"] == "second_factor_required"
    assert len(bodies()) == 2


# ------------------------------------------------------------------------------------------------- SDK
@responses.activate
def test_sdk_raises_the_servers_ask_and_sends_a_given_code(monkeypatch):
    monkeypatch.setenv("LIUM_SESSION_TOKEN", "eyJ.fixture.session")
    responses.add(responses.POST, f"{API}/keys", status=400, json=asks_for_a_code())
    responses.add(responses.POST, f"{API}/keys", json=created("ci"))
    lium = Lium(Config(api_key="k", session_token="eyJ.fixture.session"))

    with pytest.raises(LiumSecondFactorRequired) as asked:
        lium.api_keys.create("ci")
    key = lium.api_keys.create("ci", totp_code="123456")

    assert str(asked.value) == ASKED and asked.value.code_sent is False
    assert key.name == "ci"
    assert [b.get("totp_code") for b in bodies()] == [None, "123456"]


@responses.activate
def test_sdk_workspace_key_retries_with_a_given_code(monkeypatch):
    monkeypatch.setenv("LIUM_SESSION_TOKEN", "eyJ.fixture.session")
    responses.add(responses.POST, f"{API}/keys", status=400, json=asks_for_a_code())
    responses.add(responses.POST, f"{API}/keys", json=created("ci"))
    lium = Lium(Config(api_key="k", session_token="eyJ.fixture.session"))

    with pytest.raises(LiumSecondFactorRequired):
        lium.workspaces.create_key("ci", "ws-1")
    key = lium.workspaces.create_key("ci", "ws-1", totp_code="123456")

    assert key["name"] == "ci"
    assert [b.get("totp_code") for b in bodies()] == [None, "123456"]


@responses.activate
def test_sdk_keeps_other_400s_as_they_were(monkeypatch):
    responses.add(responses.POST, f"{API}/keys", status=400, json={"detail": "name taken"})
    lium = Lium(Config(api_key="k", session_token="eyJ.fixture.session"))

    with pytest.raises(Exception) as refused:
        lium.api_keys.create("ci")

    assert not isinstance(refused.value, LiumSecondFactorRequired)
    assert "name taken" in str(refused.value)


# ------------------------------------------------------------------------------------------------- signup --billing-key
def _signup_server(monkeypatch, answers: list[tuple[int, dict]]) -> list[dict]:
    """`POST /users/login` signs in without two-factor; `POST /keys` answers from ``answers`` in order."""
    sent: list[dict] = []
    monkeypatch.setattr(actions, "base_url", lambda: API)

    class Answer:
        def __init__(self, status: int, body: dict):
            self.status_code, self._body = status, body

        def json(self):
            return self._body

    def send(method, url, **kwargs):
        if url.endswith(("/users/login", "/auth/login")):
            return Answer(200, {"token": "jwt-1"})
        sent.append(kwargs["json"])
        return Answer(*answers.pop(0))

    monkeypatch.setattr(actions, "request_same_origin", lambda _send, method, url, **kw: send(method, url, **kw))
    monkeypatch.setattr(actions.config, "set", lambda *a, **k: None)
    monkeypatch.setattr(actions.config, "get", lambda *a, **k: None)
    return sent


def test_billing_key_asked_for_a_code_asks_and_retries(monkeypatch):
    billing = {"id": "k-1", "key": "sk_billing", "scopes": ["billing"]}
    sent = _signup_server(monkeypatch, [(400, asks_for_a_code()), (200, billing)])
    prompts: list[str] = []

    def ask(prompt=None, prompt_only=False):
        prompts.append((prompt, prompt_only))
        return "123456"

    result = actions.MintBillingKeyAction(email="a@b.c", password="pw", ask_code=ask).execute({})

    assert result.ok, result.error
    assert "totp_code" not in sent[0] and sent[1]["totp_code"] == "123456"
    assert prompts == [(actions.KEY_CODE_PROMPT, True)]  # the key's code is prompted for, never --totp-code's


def test_signups_totp_code_answers_the_sign_in_only_never_the_key(monkeypatch):
    monkeypatch.setattr(actions, "is_interactive", lambda: False)
    ask = actions.totp_code_source("111111")

    assert ask(actions.KEY_CODE_PROMPT, prompt_only=True) is None  # no terminal: nothing, not the command-line code
    assert ask() == "111111"  # the sign-in still takes it


def test_billing_key_on_an_older_server_sends_no_code(monkeypatch):
    billing = {"id": "k-1", "key": "sk_billing", "scopes": ["billing"]}
    sent = _signup_server(monkeypatch, [(200, billing)])

    result = actions.MintBillingKeyAction(
        email="a@b.c", password="pw", ask_code=lambda prompt=None, prompt_only=False: "1"
    ).execute({})

    assert result.ok and sent == [{"name": actions.BILLING_KEY_NAME, "scopes": ["billing"]}]


def test_billing_key_asked_without_a_code_source_mints_nothing(monkeypatch):
    sent = _signup_server(monkeypatch, [(400, asks_for_a_code())])

    result = actions.MintBillingKeyAction(fingerprint="fp").execute({})

    assert not result.ok and "0.53.3" in result.error and len(sent) == 1


@responses.activate
@pytest.mark.parametrize("terminal", [False, True])
def test_stdin_requires_redirected_nonempty_input_and_keeps_request_id(home, monkeypatch, terminal):
    session(monkeypatch)
    monkeypatch.setattr("lium.cli.keys.command.stdin_is_terminal", lambda: terminal)
    responses.add(responses.POST, f"{API}/keys", status=400, json=asks_for_a_code())
    result = run("keys", "create", "ci", "--totp-code-stdin", "--json", input="123456\n" if terminal else "\n")
    assert result.exit_code == EXIT_CONFIGURATION_ERROR, result.output
    envelope = json.loads(result.output)
    assert envelope["error"]["code"] == "second_factor_required"
    assert envelope["data"]["request_id"] == "req-1"
    if terminal:
        assert "hidden prompt" in envelope["error"]["message"]
    assert len(bodies()) == 1


def _unsafe_prompt(*args, **kwargs):
    import getpass
    import warnings

    assert kwargs["hide_input"]
    warnings.warn("echo unavailable", getpass.GetPassWarning)
    pytest.fail("continued to read after the terminal warning")


@responses.activate
def test_key_prompt_stops_before_visible_input(home, monkeypatch):
    session(monkeypatch)
    monkeypatch.setattr("lium.cli.keys.command.is_interactive", lambda: True)
    monkeypatch.setattr("click.prompt", _unsafe_prompt)
    responses.add(responses.POST, f"{API}/keys", status=400, json=asks_for_a_code())

    result = run("keys", "create", "ci", "--json")

    assert result.exit_code == EXIT_CONFIGURATION_ERROR, result.output
    assert json.loads(result.output)["error"]["code"] == "second_factor_required"
    assert len(bodies()) == 1


def test_billing_prompt_stops_before_visible_input(monkeypatch):
    monkeypatch.setattr(actions, "is_interactive", lambda: True)
    monkeypatch.setattr("click.prompt", _unsafe_prompt)
    assert actions.totp_code_source()(actions.KEY_CODE_PROMPT, prompt_only=True) == ""
