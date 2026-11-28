"""P235: `lium topup card` and `Lium.topup_card` — a card top-up with no browser.

The route is lium-platform's `POST /payments/topup` (#633, behind `API_CARD_TOPUP_ENABLED`). The
SDK tests record its answers with `responses`: the 200, the 202 `processing`, the three 402s a
caller must act on (`CARD_AUTHENTICATION_REQUIRED`, `CARD_DECLINED`, `NO_SAVED_CARD`), a 402 of
another code, the 403 a key without the `billing` scope gets, and the lost answer (timeout, 5xx)
that must never read as "nothing happened". The CLI tests fake the SDK: what is printed, the
exit codes, that a failed balance read after a successful charge is not a failure (a caller
would retry it — and charge twice), and the confirmation gate `lium fund` has: a question before
the charge, `--yes` to skip it, a refusal under `--json` without it.
"""

import json

import pytest
import requests
import responses
from click.testing import CliRunner

from lium.cli.cli import cli
from lium.cli.topup import command as topup_module
from lium.cli.utils import EXIT_API_ERROR, EXIT_CONFIGURATION_ERROR, EXIT_PERMISSION_DENIED
from lium.sdk import (
    Config,
    Lium,
    LiumBudgetExceededError,
    LiumCardTopUpError,
    LiumChargeOutcomeUnknownError,
    LiumError,
    LiumInsufficientBalanceError,
    LiumPermissionError,
    LiumScopeError,
    LiumServerError,
)

BASE = "https://lium.io/api"
TOPUP = f"{BASE}/payments/topup"
BILLING = "https://lium.io/billing"

CHARGED = {
    "status": "succeeded",
    "payment_intent_id": "pi_3Test",
    "transaction_id": "0c7e301f-9826-4258-a13d-d82f98fd1339",
    "idempotency_key": "nightly-1",
    "amount_usd": 50.0,
    "card": {"brand": "visa", "last4": "4242"},
}
PROCESSING = {**CHARGED, "status": "processing", "payment_intent_id": None}
# the platform's 403 for a key without the scope: utils/auth.py require_api_key_scope, classified `forbidden`
# by errors/codes.py


def _error_body(status_code, detail, hint=""):
    # lium-platform core/exception_handlers.py error_response: `error` carries the code, `message` the raw detail
    return {
        "success": False,
        "error": {"code": detail["code"], "message": detail["message"], "hint": hint, "request_id": "req-1"},
        "message": detail,
        "status_code": status_code,
        "request_id": "req-1",
    }


AUTHENTICATION_REQUIRED = _error_body(
    402,
    {
        "code": "CARD_AUTHENTICATION_REQUIRED",
        "message": "Your bank asks for a confirmation this API path cannot show. Top up once by card in the "
        "dashboard (that confirms and saves the card), then retry.",
        "status": "requires_action",
        "payment_intent_id": "pi_3Auth",
        "dashboard_url": BILLING,
    },
    hint=f"Top up once by card at {BILLING} — that confirms and saves the card — then retry.",
)
DECLINED = _error_body(
    402,
    {
        "code": "CARD_DECLINED",
        "message": "Your card has insufficient funds.",
        "status": "failed",
        "decline_code": "insufficient_funds",
        "payment_intent_id": "pi_3Declined",
        "dashboard_url": BILLING,
    },
    hint=f"The bank declined the card (decline_code says why); use another saved card or fix it at {BILLING}.",
)
NO_SAVED_CARD = _error_body(
    402,
    {
        "code": "NO_SAVED_CARD",
        "message": "No card is saved on this account. Add one, or top up once by card, in the dashboard.",
        "dashboard_url": BILLING,
    },
)
# a saved Link / Apple Pay / Google Pay method is refused before anything is created
WALLET_NOT_SUPPORTED = _error_body(
    402,
    {
        "code": "WALLET_NOT_SUPPORTED",
        "message": "The payment method is a wallet (link); a top-up by API charges a saved card only, so "
        "nothing was charged.",
        "status": "failed",
        "wallet": "link",
        "dashboard_url": BILLING,
    },
)
# lium-platform#912: a risk step-up (or a bank asking for authentication) leaves the payment open and answers
# the URL the cardholder confirms at, and the row id; the body does not echo the idempotency key
STEP_UP_URL = "https://hooks.stripe.com/3d_secure_2/hosted?merchant=acct_1&payment_intent=pi_3StepUp"
STEP_UP_TRANSACTION = "5d0c2a8e-7b1f-5c3e-9a4d-2e6f8b1c0d3a"
STEP_UP = _error_body(
    402,
    {
        "code": "CARD_AUTHENTICATION_REQUIRED",
        "message": "This payment needs the cardholder to confirm it with their bank (3-D Secure). Open "
        "next_action_url, or hand it to the cardholder; the balance is credited seconds after they confirm, with "
        "no further call. A repeat with the same idempotency_key answers this URL again and cannot charge twice.",
        "hint": "Hand next_action_url to the cardholder and wait for the balance; do not retry with a new "
        "idempotency_key (that opens a second payment). The same key answers this URL again.",
        "status": "requires_action",
        "payment_intent_id": "pi_3StepUp",
        "transaction_id": STEP_UP_TRANSACTION,
        "next_action_url": STEP_UP_URL,
        "step_up_reasons": ["velocity_count"],
        "dashboard_url": BILLING,
    },
    hint="Hand next_action_url to the cardholder and wait for the balance; do not retry with a new "
    "idempotency_key (that opens a second payment). The same key answers this URL again.",
)
# the platform's 403 for a key without the scope: `require_api_key_scope` (utils/auth.py), which
# errors/codes.py classifies as `forbidden`
SCOPE_MISSING_MESSAGE = "API key 'agent' does not have the 'billing' scope"
SCOPE_MISSING = _error_body(403, {"code": "forbidden", "message": SCOPE_MISSING_MESSAGE})


@pytest.fixture
def client():
    return Lium(Config(api_key="test-key"))


# -- SDK


@responses.activate
def test_topup_card_posts_the_body_and_returns_the_charge(client):
    responses.post(TOPUP, json=CHARGED)

    result = client.topup_card(50, payment_method_id="pm_1Card", idempotency_key="nightly-1")

    assert result == CHARGED
    request = responses.calls[0].request
    assert request.headers["X-API-KEY"] == "test-key"
    assert json.loads(request.body) == {"amount_usd": 50, "payment_method_id": "pm_1Card", "idempotency_key": "nightly-1"}


@responses.activate
def test_topup_card_always_sends_an_idempotency_key_and_omits_the_card_it_was_not_given(client):
    """No key from the caller: the SDK makes one, so a lost answer can be repeated as a replay and never as a
    second charge. The server picks the default card: no `null`s that a strict body validator refuses."""
    responses.post(TOPUP, json=CHARGED)

    client.topup_card(50)

    body = json.loads(responses.calls[0].request.body)
    assert set(body) == {"amount_usd", "idempotency_key"}
    assert body["amount_usd"] == 50
    assert len(body["idempotency_key"]) == 32 and int(body["idempotency_key"], 16) >= 0


@responses.activate
def test_a_202_processing_is_returned_not_raised(client):
    """The platform took the charge and its outcome is pending (Stripe's answer to it was lost, or the network has
    not settled): the balance settles by webhook, so this is an answer, not an error."""
    responses.post(TOPUP, json=PROCESSING, status=202)

    result = client.topup_card(50, idempotency_key="nightly-1")

    assert result == PROCESSING
    assert len(responses.calls) == 1


@responses.activate
def test_a_body_without_the_key_gets_the_key_the_charge_was_made_under(client):
    """An older platform's 202 does not echo `idempotency_key`; the SDK made (or was given) the key the charge
    went out under, so the result carries it anyway — the CLI never prints `--idempotency-key None`."""
    responses.post(TOPUP, json={k: v for k, v in PROCESSING.items() if k != "idempotency_key"}, status=202)

    result = client.topup_card(50, idempotency_key="nightly-1")
    assert result["idempotency_key"] == "nightly-1"

    responses.post(TOPUP, json={k: v for k, v in CHARGED.items() if k != "idempotency_key"})
    result = client.topup_card(50)
    sent = json.loads(responses.calls[1].request.body)["idempotency_key"]
    assert result["idempotency_key"] == sent and len(sent) == 32


@responses.activate
def test_authentication_required_is_a_card_topup_error_with_the_dashboard_url(client):
    responses.post(TOPUP, json=AUTHENTICATION_REQUIRED, status=402)

    with pytest.raises(LiumCardTopUpError) as raised:
        client.topup_card(50)

    error = raised.value
    assert error.code == "CARD_AUTHENTICATION_REQUIRED"
    assert error.status == "requires_action"
    assert error.dashboard_url == BILLING
    assert error.payment_intent_id == "pi_3Auth"
    assert error.decline_code is None
    assert error.hint == AUTHENTICATION_REQUIRED["error"]["hint"]
    assert error.request_id == "req-1"
    assert "Your bank asks for a confirmation" in str(error)


@responses.activate
def test_a_decline_carries_the_banks_decline_code(client):
    responses.post(TOPUP, json=DECLINED, status=402)

    with pytest.raises(LiumCardTopUpError) as raised:
        client.topup_card(50)

    assert raised.value.code == "CARD_DECLINED"
    assert raised.value.status == "failed"
    assert raised.value.decline_code == "insufficient_funds"
    assert str(raised.value) == "Your card has insufficient funds."


@responses.activate
def test_no_saved_card_is_a_card_topup_error_too(client):
    responses.post(TOPUP, json=NO_SAVED_CARD, status=402)

    with pytest.raises(LiumCardTopUpError) as raised:
        client.topup_card(50)

    assert raised.value.code == "NO_SAVED_CARD"
    assert raised.value.dashboard_url == BILLING
    assert raised.value.status is None


@responses.activate
def test_a_saved_wallet_is_a_card_topup_error(client):
    responses.post(TOPUP, json=WALLET_NOT_SUPPORTED, status=402)

    with pytest.raises(LiumCardTopUpError) as raised:
        client.topup_card(50)

    assert raised.value.code == "WALLET_NOT_SUPPORTED"
    assert raised.value.status == "failed"
    assert raised.value.dashboard_url == BILLING
    assert raised.value.payment_intent_id is None
    assert "a wallet (link)" in str(raised.value)


@responses.activate
def test_a_402_of_another_code_stays_a_plain_lium_error(client):
    """A per-key spend cap (lium-platform#621) also answers 402; it is not a card failure."""
    responses.post(
        TOPUP, status=402, json=_error_body(402, {"code": "spend_cap_reached", "message": "This key's 24 h cap is spent."})
    )

    with pytest.raises(LiumError) as raised:
        client.topup_card(50)

    assert type(raised.value) is LiumError
    assert raised.value.code == "spend_cap_reached"


@responses.activate
def test_a_write_by_a_key_on_an_account_with_no_balance_is_the_funding_refusal(client):
    """402 `account_unfunded`: the typed funding error, so callers and MCP agents get the top-up instruction."""
    body = _error_body(
        402,
        {"code": "account_unfunded", "message": "This account has no balance, so its API keys can read ..."},
        hint="Top up on the Billing page, then retry",
    )
    responses.post(TOPUP, status=402, json=body)

    with pytest.raises(LiumInsufficientBalanceError) as raised:
        client.topup_card(50)

    assert raised.value.code == "account_unfunded"
    assert raised.value.hint == "Top up on the Billing page, then retry"
    assert "Insufficient balance: This account has no balance" in str(raised.value)


@responses.activate
def test_the_first_rentals_pod_list_on_a_zero_balance_account_is_the_funding_refusal(client):
    """402 `BALANCE_REQUIRED` from GET /pods (an API key on a $0 account; the server sends no hint): the typed
    funding error with its code kept and a top-up hint supplied, so an agent's first rental knows what to do."""
    body = _error_body(402, {"code": "BALANCE_REQUIRED", "message": "Add balance to use pods with an API key: lium topup."})
    responses.get(f"{BASE}/pods", status=402, json=body)

    with pytest.raises(LiumInsufficientBalanceError) as raised:
        client.ps()

    assert raised.value.code == "BALANCE_REQUIRED"
    assert "lium topup" in raised.value.hint


@responses.activate
def test_a_key_at_its_budget_is_not_a_card_topup_error(client):
    """A shared 402 `API_KEY_BUDGET_EXCEEDED` is the key's budget refusal, never a card top-up error."""
    body = _error_body(
        402,
        {
            "code": "API_KEY_BUDGET_EXCEEDED",
            "message": "API key 'agent' is at its daily budget of $20.00 ($20.00 used); a $50.00 top-up "
            "through it is refused.",
            "window": "daily",
            "budget_usd": 20.0,
            "spent_usd": 20.0,
        },
        hint="Raise or clear the budget on the key.",
    )
    responses.post(TOPUP, status=402, json=body)

    with pytest.raises(LiumError) as raised:
        client.topup_card(50)

    assert isinstance(raised.value, LiumBudgetExceededError)
    assert not isinstance(raised.value, LiumCardTopUpError)
    assert raised.value.code == "API_KEY_BUDGET_EXCEEDED"
    assert raised.value.window == "daily"
    assert "at its daily budget" in str(raised.value)


@responses.activate
def test_a_key_without_the_billing_scope_is_a_permission_error(client):
    responses.post(TOPUP, status=403, json=SCOPE_MISSING)

    with pytest.raises(LiumScopeError) as raised:
        client.topup_card(50)

    assert raised.value.code == "missing_scope"
    assert SCOPE_MISSING_MESSAGE in str(raised.value)


@responses.activate
def test_a_server_error_is_sent_once_and_is_an_unknown_outcome_carrying_the_key(client):
    """A 5xx after the POST may follow a charge Stripe already made: the SDK sends it exactly once and says the
    outcome is unknown — never "nothing happened" — with the key that makes a repeat a replay."""
    responses.post(TOPUP, status=502, json={"detail": "Stripe refused the request"})

    with pytest.raises(LiumChargeOutcomeUnknownError) as raised:
        client.topup_card(50, idempotency_key="nightly-1")

    assert len(responses.calls) == 1
    assert raised.value.idempotency_key == "nightly-1"
    assert raised.value.code == "charge_outcome_unknown"
    assert "may have gone through" in str(raised.value)


@pytest.mark.parametrize(
    ("prior", "status", "code", "expected"),
    [
        (None, 502, "STRIPE_UNAVAILABLE", LiumServerError),
        (None, 503, "TOP_UP_BUSY", LiumChargeOutcomeUnknownError),
        ("step_up", 503, "TOP_UP_BUSY", LiumChargeOutcomeUnknownError),
        ("timeout", 503, "TOP_UP_BUSY", LiumChargeOutcomeUnknownError),
    ],
)
@responses.activate
def test_a_5xx_before_the_card_is_touched_is_a_server_error_not_an_unknown_outcome(
    client, prior, status, code, expected
):
    """`STRIPE_UNAVAILABLE` is a retrieve/list failure: nothing was charged, so it is not exit 6. A busy
    submission pool (`TOP_UP_BUSY`) only says this attempt submitted nothing: a same-key repeat after an
    open step-up or a lost answer can still find the earlier payment going through, so it stays an
    unknown outcome that carries the key."""
    if prior:
        if prior == "step_up":
            responses.post(TOPUP, status=402, json=STEP_UP)
        else:
            responses.post(TOPUP, body=requests.exceptions.ReadTimeout())
        with pytest.raises(LiumError):
            client.topup_card(50, idempotency_key="nightly-1")

    responses.post(
        TOPUP,
        status=status,
        json=_error_body(status, {"code": code, "message": "Busy"}),
    )
    with pytest.raises(expected) as raised:
        client.topup_card(50, idempotency_key="nightly-1")

    if expected is LiumChargeOutcomeUnknownError:
        assert raised.value.idempotency_key == "nightly-1"
    else:
        assert raised.value.code == code
    assert len(responses.calls) == 1 + bool(prior)


@pytest.mark.parametrize(
    "amount",
    [50.0, 10.5, 12.34, 10.0049999, 12.3449999, 999999.9849999, 0.1 + 0.2],
)
def test_the_printed_retry_amount_is_the_same_charge_in_cents(amount):
    """The re-run printed after a step-up must send the amount the backend rounds to the same cents
    (decimal half-up on str(float)); a shortened "10.005" for 10.0049999 would charge a cent more under
    a different Stripe key, i.e. a second payment."""
    from decimal import ROUND_HALF_UP, Decimal

    def cents(value):
        return int(Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) * 100)

    command = topup_module.card_retry_command(amount, None, "nightly-1")
    printed = command.split(" -a ", 1)[1].split(" ", 1)[0]

    assert float(printed) == amount
    assert cents(float(printed)) == cents(amount)


def test_a_nan_amount_is_refused_before_any_request(client):
    """`--amount nan` never leaves the process; it must not look like a lost charge."""
    with pytest.raises(LiumError) as raised:
        client.topup_card(float("nan"))

    assert type(raised.value) is LiumError
    assert "finite" in str(raised.value)


@responses.activate
def test_a_read_timeout_is_an_unknown_outcome_carrying_the_generated_key(client):
    import requests

    responses.post(TOPUP, body=requests.exceptions.ReadTimeout("Read timed out"))

    with pytest.raises(LiumChargeOutcomeUnknownError) as raised:
        client.topup_card(50)

    assert len(responses.calls) == 1
    sent = json.loads(responses.calls[0].request.body)["idempotency_key"]
    assert raised.value.idempotency_key == sent and len(sent) == 32
    assert raised.value.__cause__.__class__ is requests.exceptions.ReadTimeout


@responses.activate
def test_a_step_up_carries_the_url_the_transaction_and_the_generated_key(client):
    """lium-platform#912: the step-up 402 leaves the payment open. The error keeps `next_action_url` and
    `transaction_id` from the body, and the key the SDK made (the body does not echo it): a repeat must carry
    that key, since a new one opens a second payment."""
    responses.post(TOPUP, json=STEP_UP, status=402)

    with pytest.raises(LiumCardTopUpError) as raised:
        client.topup_card(50)

    error = raised.value
    sent = json.loads(responses.calls[0].request.body)["idempotency_key"]
    assert error.code == "CARD_AUTHENTICATION_REQUIRED"
    assert error.is_step_up
    assert error.next_action_url == STEP_UP_URL
    assert error.transaction_id == STEP_UP_TRANSACTION
    assert error.idempotency_key == sent and len(sent) == 32
    assert error.status == "requires_action"
    assert error.payment_intent_id == "pi_3StepUp"
    assert "3-D Secure" in str(error)


@responses.activate
def test_a_step_up_keeps_the_callers_key(client):
    responses.post(TOPUP, json=STEP_UP, status=402)

    with pytest.raises(LiumCardTopUpError) as raised:
        client.topup_card(50, idempotency_key="nightly-1")

    assert raised.value.idempotency_key == "nightly-1"
    assert raised.value.is_step_up


@responses.activate
def test_a_decline_is_final_and_still_names_the_key_it_was_sent_with(client):
    responses.post(TOPUP, json=DECLINED, status=402)

    with pytest.raises(LiumCardTopUpError) as raised:
        client.topup_card(50, idempotency_key="nightly-1")

    error = raised.value
    assert error.code == "CARD_DECLINED"
    assert not error.is_step_up
    assert error.next_action_url is None
    assert error.transaction_id is None
    assert error.idempotency_key == "nightly-1"


@responses.activate
def test_authentication_required_without_a_url_is_not_a_step_up(client):
    """The older 402 (no `next_action_url`) is final: nothing is open, a new key is right."""
    responses.post(TOPUP, json=AUTHENTICATION_REQUIRED, status=402)

    with pytest.raises(LiumCardTopUpError) as raised:
        client.topup_card(50)

    assert raised.value.code == "CARD_AUTHENTICATION_REQUIRED"
    assert not raised.value.is_step_up
    assert raised.value.idempotency_key == json.loads(responses.calls[0].request.body)["idempotency_key"]


@pytest.mark.parametrize(
    "code", ["CARD_AUTHENTICATION_NOT_COMPLETED", "CARD_AUTHENTICATION_UNAVAILABLE", "CARD_AUTHENTICATION_EXPIRED"]
)
@responses.activate
def test_the_final_3ds_codes_are_card_topup_errors(client, code):
    responses.post(
        TOPUP,
        status=402,
        json=_error_body(402, {"code": code, "message": "Nothing was charged.", "status": "failed",
                               "payment_intent_id": "pi_3Auth", "dashboard_url": BILLING}),
    )

    with pytest.raises(LiumCardTopUpError) as raised:
        client.topup_card(50, idempotency_key="nightly-1")

    assert raised.value.code == code
    assert not raised.value.is_step_up
    assert raised.value.idempotency_key == "nightly-1"


@responses.activate
def test_a_step_up_then_the_same_key_returns_the_charge(client):
    """The success path after the cardholder confirmed: the repeat with the error's key is the same payment."""
    responses.post(TOPUP, json=STEP_UP, status=402)
    responses.post(TOPUP, json={**CHARGED, "transaction_id": STEP_UP_TRANSACTION, "idempotency_key": None})

    with pytest.raises(LiumCardTopUpError) as raised:
        client.topup_card(50)
    result = client.topup_card(50, idempotency_key=raised.value.idempotency_key)

    first, second = (json.loads(call.request.body)["idempotency_key"] for call in responses.calls)
    assert first == second == raised.value.idempotency_key
    assert result["status"] == "succeeded"
    assert result["transaction_id"] == STEP_UP_TRANSACTION


# -- CLI


class _FakeLium:
    """The SDK as the command sees it: one recorded answer for ``topup_card`` and one for ``balance``."""

    calls: list = []
    charge = CHARGED
    balance_value = 61.25

    def __init__(self):
        type(self).calls = []

    def topup_card(self, amount_usd, payment_method_id=None, idempotency_key=None):
        type(self).calls.append((amount_usd, payment_method_id, idempotency_key))
        if isinstance(self.charge, Exception):
            raise self.charge
        return self.charge

    def balance(self):
        if isinstance(self.balance_value, Exception):
            raise self.balance_value
        return self.balance_value


def _card_error(body, idempotency_key=None):
    detail = body["message"]
    return LiumCardTopUpError(
        detail["message"],
        code=detail["code"],
        hint=body["error"]["hint"] or None,
        request_id="req-1",
        status=detail.get("status"),
        decline_code=detail.get("decline_code"),
        dashboard_url=detail.get("dashboard_url"),
        payment_intent_id=detail.get("payment_intent_id"),
        transaction_id=detail.get("transaction_id"),
        next_action_url=detail.get("next_action_url"),
        idempotency_key=idempotency_key,
    )


@pytest.fixture
def fake_lium(monkeypatch):
    fake = type("FakeLium", (_FakeLium,), {})
    monkeypatch.setattr(topup_module, "Lium", fake)
    return fake


def _run(*args, yes=True, input=None):
    # `--yes` by default: these tests are about the charge, not the question in front of it
    return CliRunner().invoke(cli, ["topup", "card", *args, *(["--yes"] if yes else [])], input=input)


def _text(result):
    # Rich wraps the human rendering at the runner's 80 columns; one line for the assertions
    return " ".join(result.output.split())


def test_card_asks_before_charging_and_a_no_charges_nothing(fake_lium, monkeypatch):
    """The same gate as `lium fund`: a person at a terminal is asked; 'n' leaves the card alone."""
    monkeypatch.setattr(topup_module.ui, "is_interactive", lambda: True)

    declined = _run("-a", "50", yes=False, input="n\n")
    assert declined.exit_code == 0, declined.output
    assert "Charge $51.50 to the default saved card ($50.00 credit plus the 3% card fee)?" in _text(declined)
    assert "Nothing charged." in declined.output
    assert "Charged" not in declined.output
    assert fake_lium.calls == []

    accepted = _run("-a", "50", "--card", "pm_1Card", yes=False, input="y\n")
    assert accepted.exit_code == 0, accepted.output
    assert "Charge $51.50 to card pm_1Card ($50.00 credit plus the 3% card fee)?" in _text(accepted)
    assert "Charged $51.50 to Visa ····4242 ($50.00 credit plus the 3% card fee)" in accepted.output
    assert fake_lium.calls == [(50.0, "pm_1Card", None)]


def test_card_without_a_terminal_or_yes_fails_before_anything_is_sent(fake_lium):
    """Behind a pipe nobody can answer: confirmation_required (exit 2), and no request was made."""
    result = _run("-a", "50", yes=False)

    assert result.exit_code == EXIT_CONFIGURATION_ERROR, result.output
    assert "confirmation_required" in result.output or "Confirmation required" in result.output
    assert "re-run with --yes" in _text(result)
    assert fake_lium.calls == []


def test_card_json_without_yes_is_refused_not_prompted(fake_lium, monkeypatch):
    """`--json` never prompts, even at a terminal: the envelope names --yes and no charge is made."""
    monkeypatch.setattr(topup_module.ui, "is_interactive", lambda: True)

    result = _run("-a", "50", "--json", yes=False, input="y\n")

    assert result.exit_code == EXIT_CONFIGURATION_ERROR, result.output
    assert result.stdout == ""
    payload = json.loads(result.stderr)
    assert payload["error"]["code"] == "confirmation_required"
    assert "Pass --yes with --json" in payload["error"]["message"]
    assert fake_lium.calls == []


def test_card_charges_and_prints_the_card_and_the_balance(fake_lium):
    result = _run("-a", "50")

    assert result.exit_code == 0, result.output
    assert "Charged $51.50 to Visa ····4242 ($50.00 credit plus the 3% card fee)" in result.output
    assert "pi_3Test" in result.output
    assert "Idempotency key: nightly-1" in result.output
    assert "Balance:         $61.25" in result.output
    assert "'lium balance' shows it" in _text(result)
    assert fake_lium.calls == [(50.0, None, None)]


def test_card_prints_the_servers_values_literally_not_as_rich_markup(fake_lium):
    """The intent id and the key go through Rich: a value with brackets prints as it is, not as a style tag."""
    fake_lium.charge = {**CHARGED, "payment_intent_id": "pi_[bold]x", "idempotency_key": "[red]run-1[/red]"}

    result = _run("-a", "50")

    assert result.exit_code == 0, result.output
    assert "Payment intent:  pi_[bold]x" in result.output
    assert "Idempotency key: [red]run-1[/red]" in result.output


def test_card_passes_the_named_card_and_the_idempotency_key(fake_lium):
    result = _run("--amount", "25", "--card", "pm_1Card", "--idempotency-key", "nightly-2026-09-21")

    assert result.exit_code == 0, result.output
    assert fake_lium.calls == [(25.0, "pm_1Card", "nightly-2026-09-21")]


def test_card_json_is_the_servers_answer_plus_the_balance(fake_lium):
    result = _run("-a", "50", "--json")

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {**CHARGED, "balance": 61.25}
    assert result.stderr == ""


def test_card_processing_with_payment_intent_is_success_exit_0(fake_lium):
    """lium-platform#633 answers a taken charge with 202 `processing` plus a `pi_` id. That is
    success (exit 0): the intent exists, the same idempotency key repeats it, no second charge."""
    fake_lium.charge = {**CHARGED, "status": "processing"}

    human = _run("-a", "50")
    assert human.exit_code == 0, human.output
    assert "Charged $51.50 to Visa ····4242 ($50.00 credit plus the 3% card fee)" in human.output
    assert "pi_3Test" in human.output
    assert "Idempotency key: nightly-1" in human.output

    machine = _run("-a", "50", "--json")
    assert machine.exit_code == 0, machine.output
    payload = json.loads(machine.stdout)
    assert payload["status"] == "processing"
    assert payload["payment_intent_id"] == "pi_3Test"
    assert payload["idempotency_key"] == "nightly-1"
    assert payload["balance"] == 61.25
    assert fake_lium.calls == [(50.0, None, None)]


def test_help_and_sdk_docs_say_only_202_without_payment_intent_exits_6():
    """The command help, charge_pending_failure, and Lium.topup_card must not say every 202
    exits 6: only a 202 without payment_intent_id does (d65bebd)."""
    help_text = " ".join((topup_module.card_command.__doc__ or "").split())
    pending_doc = " ".join((topup_module.charge_pending_failure.__doc__ or "").split())
    sdk_doc = " ".join((Lium.topup_card.__doc__ or "").split())
    assert "A 202 with" in help_text and "exit 0" in help_text
    assert "A 202 without" in help_text and "exit 6" in help_text
    assert "no ``payment_intent_id``" in pending_doc
    assert "exit 0), not this path" in pending_doc
    assert "A 202 that includes a ``payment_intent_id``" in sdk_doc
    assert "Treat that case as unknown" in sdk_doc
    assert "Treat it as unknown" not in sdk_doc
    assert "never a second charge" in sdk_doc


def test_card_processing_is_payment_submitted_still_confirming_exit_6(fake_lium):
    """A 202 without payment_intent_id: the outcome is NOT known (Stripe's answer was lost) —
    the charge may never have happened. Not "Payment accepted" and not exit 0 (the r2 review):
    the outcome-unknown exit, the key, and the repeat that shows the status without a second charge."""
    fake_lium.charge = PROCESSING

    human = _run("-a", "50")
    assert human.exit_code == EXIT_PERMISSION_DENIED, human.output
    text = _text(human)
    assert (
        "Payment submitted; the charge is still being confirmed. Check `lium balance` in a minute — if nothing "
        "arrived, re-run with `--idempotency-key nightly-1` and the same amount ($50.00) to see its status." in text
    )
    for wording in ("Payment accepted", "Charged", "retry", "Retry"):
        assert wording not in text

    machine = _run("-a", "50", "--json")
    assert machine.exit_code == EXIT_PERMISSION_DENIED, machine.output
    assert machine.stdout == ""
    payload = json.loads(machine.stderr)
    assert (payload["error"]["code"], payload["error"]["exit_code"]) == ("charge_pending", EXIT_PERMISSION_DENIED)
    assert payload["data"] == PROCESSING  # status: processing, the key, the row
    assert "--idempotency-key nightly-1" in payload["error"]["hint"]
    assert fake_lium.calls == [(50.0, None, None)]


def test_a_lost_answer_says_the_charge_may_have_gone_through_and_exits_6(fake_lium):
    """A timeout or 5xx after the charge was posted: not exit 3 ("retry in a minute") nor exit 1 ("re-run with
    LIUM_DEBUG=1") — both read as "run it again", and a second run is a second charge."""
    fake_lium.charge = LiumChargeOutcomeUnknownError(
        "The charge may have gone through: the API did not answer after the top-up was posted.",
        idempotency_key="8d5b4f1c0e2a4c7f9a3b6d1e2f4a5b6c",
        code="charge_outcome_unknown",
    )

    human = _run("-a", "50")
    assert human.exit_code == EXIT_PERMISSION_DENIED, human.output
    text = _text(human)
    assert "The charge may have gone through. Check your balance with `lium balance` before trying again." in text
    assert "--idempotency-key 8d5b4f1c0e2a4c7f9a3b6d1e2f4a5b6c" in text
    for retry_wording in ("Re-run with LIUM_DEBUG", "retry in a minute", "re-run", "Retry"):
        assert retry_wording not in text
    assert "Charged" not in human.output

    machine = _run("-a", "50", "--json")
    assert machine.exit_code == EXIT_PERMISSION_DENIED, machine.output
    assert machine.stdout == ""
    payload = json.loads(machine.stderr)
    assert payload["error"]["code"] == "charge_outcome_unknown"
    assert payload["error"]["exit_code"] == EXIT_PERMISSION_DENIED
    assert payload["error"]["message"] == (
        "The charge may have gone through. Check your balance with `lium balance` before trying again."
    )
    assert payload["data"] == {"idempotency_key": "8d5b4f1c0e2a4c7f9a3b6d1e2f4a5b6c"}
    assert "--idempotency-key 8d5b4f1c0e2a4c7f9a3b6d1e2f4a5b6c" in payload["error"]["hint"]
    assert fake_lium.calls == [(50.0, None, None)]


def test_a_failed_balance_read_after_the_charge_is_not_a_failure(fake_lium):
    """The charge went through; exiting non-zero would invite a retry — and a second charge."""
    fake_lium.balance_value = LiumError("Server error: 503")

    human = _run("-a", "50")
    assert human.exit_code == 0, human.output
    assert "Charged $51.50" in human.output
    assert "Balance:" not in human.output

    machine = _run("-a", "50", "--json")
    assert machine.exit_code == 0, machine.output
    assert json.loads(machine.stdout)["balance"] is None


def test_a_read_timeout_on_balance_after_the_charge_is_not_a_failure(fake_lium):
    """`balance()` re-raises requests.ReadTimeout after its retries; that is not a LiumError."""
    fake_lium.balance_value = requests.ReadTimeout("HTTPSConnectionPool(host='lium.io'): Read timed out.")

    human = _run("-a", "50")
    assert human.exit_code == 0, human.output
    assert "Charged $51.50" in human.output
    assert "Idempotency key: nightly-1" in human.output
    assert "Balance:" not in human.output

    machine = _run("-a", "50", "--json")
    assert machine.exit_code == 0, machine.output
    payload = json.loads(machine.stdout)
    assert payload["balance"] is None
    assert payload["idempotency_key"] == "nightly-1"


def test_authentication_required_names_the_billing_page_and_exits_3(fake_lium):
    fake_lium.charge = _card_error(AUTHENTICATION_REQUIRED)

    result = _run("-a", "50")

    assert result.exit_code == EXIT_API_ERROR
    text = _text(result)
    assert "Your bank asks for a confirmation this API path cannot show" in text
    assert f"Billing page: {BILLING}" in text
    assert "confirms and saves the card" in text  # the hint
    assert "Charged" not in result.output


def test_authentication_required_json_envelope_carries_the_structured_fields(fake_lium):
    fake_lium.charge = _card_error(AUTHENTICATION_REQUIRED)

    result = _run("-a", "50", "--json")

    assert result.exit_code == EXIT_API_ERROR
    assert result.stdout == ""
    payload = json.loads(result.stderr)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "CARD_AUTHENTICATION_REQUIRED"
    assert payload["error"]["exit_code"] == EXIT_API_ERROR
    assert payload["error"]["hint"] == AUTHENTICATION_REQUIRED["error"]["hint"]
    assert payload["data"] == {
        "status": "requires_action",
        "dashboard_url": BILLING,
        "payment_intent_id": "pi_3Auth",
        "request_id": "req-1",
    }


def test_a_step_up_prints_the_url_and_the_retry_command_with_the_same_key(fake_lium):
    """The step-up leaves the payment open: the text names the URL, the transaction and the exact repeat with
    the key the charge went out under, and says not to use a new one. Exit 6, not 3 ("retry")."""
    key = "run-2026-10-12"
    fake_lium.charge = _card_error(STEP_UP, idempotency_key=key)

    result = _run("-a", "50")

    assert result.exit_code == EXIT_PERMISSION_DENIED, result.output
    text = _text(result)
    # Rich folds the long URL at the runner's 80 columns
    assert f"Completeitat:{STEP_UP_URL}" in "".join(result.output.split())
    assert f"Transaction: {STEP_UP_TRANSACTION}" in text
    assert f"Idempotency key: {key}" in text
    assert f"lium topup card -a 50 --idempotency-key {key} --yes" in text
    assert "do not retry with a new --idempotency-key" in text
    assert "Charged" not in result.output
    assert fake_lium.calls == [(50.0, None, None)]


def test_a_step_up_json_carries_the_url_the_transaction_and_the_same_key(fake_lium):
    fake_lium.charge = _card_error(STEP_UP, idempotency_key="nightly-1")

    result = _run("-a", "12.5", "--card", "pm_1Card", "--idempotency-key", "nightly-1", "--json")

    assert result.exit_code == EXIT_PERMISSION_DENIED
    assert result.stdout == ""
    payload = json.loads(result.stderr)
    assert payload["error"]["code"] == "CARD_AUTHENTICATION_REQUIRED"
    assert payload["data"]["next_action_url"] == STEP_UP_URL
    assert payload["data"]["transaction_id"] == STEP_UP_TRANSACTION
    assert payload["data"]["idempotency_key"] == "nightly-1"
    assert payload["data"]["amount_usd"] == 12.5
    retry = "lium topup card -a 12.5 --card pm_1Card --idempotency-key nightly-1 --yes"
    assert retry in payload["error"]["message"]
    assert retry in payload["error"]["hint"]
    assert "new --idempotency-key" in payload["error"]["hint"]
    assert fake_lium.calls == [(12.5, "pm_1Card", "nightly-1")]


def test_a_step_up_retry_command_quotes_a_key_for_the_shell(fake_lium):
    fake_lium.charge = _card_error(STEP_UP, idempotency_key="run 1;rm")

    payload = json.loads(_run("-a", "50", "--json").stderr)

    assert "--idempotency-key 'run 1;rm' --yes" in payload["error"]["hint"]


@pytest.mark.parametrize(
    "code", ["CARD_AUTHENTICATION_NOT_COMPLETED", "CARD_AUTHENTICATION_UNAVAILABLE", "CARD_AUTHENTICATION_EXPIRED"]
)
def test_the_final_3ds_codes_exit_3_with_a_new_key_hint(fake_lium, code):
    fake_lium.charge = LiumCardTopUpError("Nothing was charged.", code=code, status="failed", idempotency_key="k-1")

    result = _run("-a", "50", "--json")

    assert result.exit_code == EXIT_API_ERROR
    payload = json.loads(result.stderr)
    assert payload["error"]["code"] == code
    assert payload["error"]["hint"] == topup_module._CARD_HINTS[code]
    assert "new --idempotency-key" in payload["error"]["hint"]
    assert "next_action_url" not in payload["data"]


def test_a_decline_prints_the_banks_reason(fake_lium):
    fake_lium.charge = _card_error(DECLINED)

    result = _run("-a", "50", "--json")

    assert result.exit_code == EXIT_API_ERROR
    payload = json.loads(result.stderr)
    assert payload["error"]["code"] == "CARD_DECLINED"
    assert payload["error"]["message"] == (
        f"Your card has insufficient funds (decline_code: insufficient_funds). Billing page: {BILLING}"
    )
    assert payload["data"]["decline_code"] == "insufficient_funds"


def test_an_older_server_without_a_hint_gets_the_clis_own(fake_lium):
    fake_lium.charge = _card_error(NO_SAVED_CARD)

    result = _run("-a", "50", "--json")

    payload = json.loads(result.stderr)
    assert payload["error"]["code"] == "NO_SAVED_CARD"
    assert payload["error"]["hint"] == topup_module._CARD_HINTS["NO_SAVED_CARD"]


def test_a_saved_wallet_exits_3_with_a_hint_to_pass_a_plain_card(fake_lium):
    fake_lium.charge = _card_error(WALLET_NOT_SUPPORTED)

    result = _run("-a", "10", "--json")

    assert result.exit_code == EXIT_API_ERROR
    assert result.stdout == ""
    payload = json.loads(result.stderr)
    assert payload["error"]["code"] == "WALLET_NOT_SUPPORTED"
    assert payload["error"]["exit_code"] == EXIT_API_ERROR
    assert "--card" in payload["error"]["hint"]
    assert payload["data"]["dashboard_url"] == BILLING
    assert "payment_intent_id" not in payload["data"]
    assert fake_lium.calls == [(10.0, None, None)]


def test_a_budget_refusal_is_a_plain_lium_error(fake_lium):
    # Since 0a36a61 a 402 API_KEY_BUDGET_EXCEEDED is a plain LiumError; the keys PR maps it.
    fake_lium.charge = LiumError(
        "API key 'agent' is at its daily budget of $20.00 ($20.00 used); a $50.00 top-up through it is refused.",
        code="API_KEY_BUDGET_EXCEEDED",
    )

    result = _run("-a", "50", "--json")

    payload = json.loads(result.stderr)
    assert payload["error"]["code"] == "API_KEY_BUDGET_EXCEEDED"
    assert "daily budget" in payload["error"]["message"]
    assert "API_KEY_BUDGET_EXCEEDED" not in topup_module._CARD_HINTS


def test_a_key_without_the_billing_scope_exits_6(fake_lium):
    # what the SDK raises for SCOPE_MISSING (test_a_key_without_the_billing_scope_is_a_permission_error)
    fake_lium.charge = LiumPermissionError(f"Permission denied: {SCOPE_MISSING_MESSAGE}", code="forbidden")

    result = _run("-a", "50", "--json")

    assert result.exit_code == EXIT_PERMISSION_DENIED
    payload = json.loads(result.stderr)
    assert payload["error"]["code"] == "forbidden"
    assert SCOPE_MISSING_MESSAGE in payload["error"]["message"]
    assert fake_lium.calls == [(50.0, None, None)]


def test_amount_is_required():
    result = _run()

    assert result.exit_code == 2
    assert "--amount" in result.output


def test_a_nan_amount_is_refused_before_the_charge(fake_lium):
    result = _run("-a", "nan")

    assert result.exit_code == EXIT_CONFIGURATION_ERROR, result.output
    assert "finite" in _text(result)
    assert fake_lium.calls == []


@pytest.mark.parametrize(("amount", "charged"), [(50, 51.5), (10.5, 10.82), (10.005, 10.31), (100, 103.0)])
def test_the_card_charge_is_the_amount_plus_the_three_percent_card_fee(amount, charged):
    assert topup_module.card_charge_usd(amount) == charged


def test_the_confirmation_names_the_half_up_credit_the_server_books(fake_lium, monkeypatch):
    """10.045 is credited as $10.05 (float formatting would say $10.04 beside a $10.35 total)."""
    monkeypatch.setattr(topup_module.ui, "is_interactive", lambda: True)

    declined = _run("-a", "10.045", yes=False, input="n\n")
    assert declined.exit_code == 0, declined.output
    assert "Charge $10.35 to the default saved card ($10.05 credit plus the 3% card fee)?" in _text(declined)
    assert fake_lium.calls == []
