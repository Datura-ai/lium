"""A Secure node's Spot offer: `<id>:spot` rents it as Spot at the Spot price, the plain id as Secure."""

import json
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from lium.cli.cli import cli
from lium.cli.up import command as up_module
from lium.sdk import Config, Lium, LiumError
from test.test_ls_reliable import _executor_dict

TEMPLATE_ID = "11111111-1111-4111-8111-111111111111"  # any other text is looked up as a template name
ROWS = [_executor_dict("offer", spot_price_per_gpu=2.0, available_gpu_count=8), _executor_dict("secure-only")]


class _Response:
    def __init__(self, body):
        self._body = body

    def json(self):
        return self._body


@pytest.fixture
def sent(monkeypatch):
    """The rent requests that leave the real SDK; everything else it asks the API is answered from ROWS."""
    requests = []

    def request(self, method, endpoint, **kwargs):
        if endpoint.endswith("/rent"):
            requests.append((endpoint, kwargs["json"]))
            if kwargs["json"].get("rent_as_spot"):
                quote = kwargs["json"]["expected_price_per_gpu_hour"]
                if ROWS[0]["spot_price_per_gpu"] > quote:
                    raise LiumError("The price changed", code="price_changed")
            return _Response({"id": "pod-1", "name": kwargs["json"]["pod_name"]})
        return _Response(ROWS if endpoint == "/executors" else [])

    monkeypatch.setattr(Lium, "_request", request)
    monkeypatch.setattr(Lium, "_ensure_ssh_keys_registered", lambda self, keys, name=None: None)
    return requests


def _up(node):
    return Lium(Config(api_key="test-key")).up(
        executor_id=node, template_id=TEMPLATE_ID, ssh_keys=["ssh-ed25519 A test"], enable_volume_encryption=False,
    )


@pytest.mark.parametrize(("node", "as_spot"), [("offer:spot", True), ("offer", None)])
def test_up_rents_the_offer_only_when_it_is_named(sent, node, as_spot):
    _up(node)

    [(endpoint, payload)] = sent
    assert endpoint == "/executors/offer/rent"
    assert payload.get("rent_as_spot") is as_spot


def test_a_node_without_an_offer_is_never_rented_as_secure_instead(sent):
    with pytest.raises(ValueError, match="secure-only:spot"):
        _up("secure-only:spot")

    assert sent == []


def test_cli_up_quotes_the_spot_price_and_warns_before_renting(monkeypatch, sent):
    monkeypatch.setattr(up_module, "ensure_config", lambda: None)
    monkeypatch.setattr(up_module, "Lium", lambda **kwargs: Lium(Config(api_key="test-key")))
    monkeypatch.setattr(up_module, "show_workspace", lambda *args, **kwargs: None)
    monkeypatch.setattr(Lium, "get_template", lambda self, template: SimpleNamespace(id="tpl-1"))

    result = CliRunner().invoke(cli, ["up", "offer:spot", "-t", "tpl-1"], input="n\n")

    output = " ".join(result.output.split())
    assert "a Secure renter or the provider can reclaim it at any time" in output
    assert "8×H200) at $16.00/h?" in output
    assert sent == []

    def confirm(message):
        assert "8×H200) at $16.00/h?" in message
        monkeypatch.setitem(ROWS[0], "spot_price_per_gpu", 2.50)
        return True

    monkeypatch.setattr(up_module.ui, "confirm", confirm)
    monkeypatch.setattr(Config, "ssh_public_keys", ["ssh-ed25519 A test"])
    result = CliRunner().invoke(
        cli, ["up", "offer:spot", "-t", "tpl-1", "--no-volume-encryption", "--json"]
    )

    [(_, payload)] = sent
    assert payload["rent_as_spot"] and payload["expected_price_per_gpu_hour"] == 2.0
    assert result.exit_code == 3, result.output
    error = json.loads(result.stderr.splitlines()[-1])["error"]
    assert error["code"] == "price_changed"
