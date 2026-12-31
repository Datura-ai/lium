"""`lium request` / `Lium.request_machine`: a sold-out GPU type becomes a machine request."""

import json
import shlex

import pytest
from click.testing import CliRunner

from lium.cli.cli import cli
from lium.cli.up.actions import ResolveExecutorAction
from lium.sdk import Lium, LiumError

CATALOG = ["NVIDIA B300 SXM6 AC", "NVIDIA H100 80GB HBM3", "NVIDIA H100 NVL"]


class _Answer:
    def __init__(self, body):
        self._body = body

    def json(self):
        return self._body


def _lium(monkeypatch, sent):
    monkeypatch.setattr(Lium, "__init__", lambda self, *a, **k: None)
    monkeypatch.setattr(Lium, "gpu_types", lambda self: set(CATALOG))

    def request(self, method, endpoint, **kwargs):
        sent.append((method, endpoint, kwargs.get("json")))
        return _Answer({"success": True, "provider_notified_count": 4})

    monkeypatch.setattr(Lium, "_request", request)


@pytest.mark.parametrize("gpu", ["B300", "B300 SXM6 AC"])
def test_request_machine_resolves_a_type_to_its_catalog_name(monkeypatch, gpu):
    sent = []
    _lium(monkeypatch, sent)

    answer = Lium().request_machine(gpu, 8)

    assert sent == [("POST", "/machine-requests", {"machine_name": "NVIDIA B300 SXM6 AC", "gpu_count": 8})]
    assert answer["provider_notified_count"] == 4


def test_request_machine_refuses_a_short_type_covering_several_names(monkeypatch):
    sent = []
    _lium(monkeypatch, sent)

    with pytest.raises(ValueError, match="NVIDIA H100 NVL"):
        Lium().request_machine("H100")
    assert sent == []


def test_request_command_prints_the_answer_as_json(monkeypatch):
    _lium(monkeypatch, [])

    result = CliRunner().invoke(cli, ["request", "NVIDIA H100 NVL", "--json"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["provider_notified_count"] == 4


def test_request_machine_auto_rent_sends_the_resolved_template_and_configured_keys(monkeypatch):
    from datetime import datetime
    from types import SimpleNamespace

    sent = []
    _lium(monkeypatch, sent)
    monkeypatch.setattr(Lium, "get_template", lambda self, ref: SimpleNamespace(id="tpl-1") if ref == "pytorch" else None)
    monkeypatch.setattr(Lium, "config", SimpleNamespace(ssh_public_keys=["ssh-ed25519 AAAA me"]), raising=False)

    Lium().request_machine(
        "B300", 8, auto_rent=True, max_price_per_gpu_hour=6.5, hours=24, template_id="pytorch",
        start_before=datetime(2026, 11, 10, 12, 0),
    )

    assert sent == [("POST", "/machine-requests", {
        "machine_name": "NVIDIA B300 SXM6 AC", "gpu_count": 8, "auto_rent": True, "max_price_per_gpu_hour": 6.5,
        "hours": 24, "template_id": "tpl-1", "ssh_public_keys": ["ssh-ed25519 AAAA me"],
        "start_before": "2026-11-10T12:00:00",
    })]


def test_request_machine_auto_rent_refuses_an_unknown_template_before_sending(monkeypatch):
    sent = []
    _lium(monkeypatch, sent)
    monkeypatch.setattr(Lium, "get_template", lambda self, ref: None)

    with pytest.raises(ValueError, match="No template matches 'nope'"):
        Lium().request_machine("B300", 8, auto_rent=True, max_price_per_gpu_hour=6.5, hours=24, template_id="nope")
    assert sent == []


def test_auto_rent_help_and_sdk_docs_exclude_transfers_from_administrator_accounts():
    # the server does not count what an administrator account sends
    result = CliRunner().invoke(cli, ["request", "--help"])

    assert result.exit_code == 0, result.output
    for text in (result.output, Lium.request_machine.__doc__ or ""):
        plain = " ".join(text.split())
        assert "credits from another account (not from an administrator account)" in plain


def test_request_command_auto_rent_names_the_missing_flags(monkeypatch):
    sent = []
    _lium(monkeypatch, sent)

    result = CliRunner().invoke(cli, ["request", "B300", "-n", "8", "--auto-rent", "--hours", "24"])

    assert result.exit_code == 2
    assert "--auto-rent needs --max-price" in result.output
    assert sent == []


def test_request_command_auto_rent_without_hours_runs_until_deleted(monkeypatch):
    from types import SimpleNamespace

    sent = []
    _lium(monkeypatch, sent)
    monkeypatch.setattr(Lium, "config", SimpleNamespace(ssh_public_keys=["ssh-ed25519 AAAA me"]), raising=False)

    result = CliRunner().invoke(cli, ["request", "B300", "-n", "8", "--auto-rent", "--max-price", "6.5"])

    assert result.exit_code == 0, result.output
    assert "bills until you delete it" in " ".join(result.output.split())
    assert sent[0][2]["hours"] is None and sent[0][2]["auto_rent"] is True


def test_request_machine_auto_rent_without_a_template_leaves_the_choice_to_the_server(monkeypatch):
    from types import SimpleNamespace

    sent = []
    _lium(monkeypatch, sent)
    monkeypatch.setattr(Lium, "get_template", lambda self, ref: pytest.fail("no template was asked for"))
    monkeypatch.setattr(Lium, "config", SimpleNamespace(ssh_public_keys=["ssh-ed25519 AAAA me"]), raising=False)

    Lium().request_machine("B300", 8, auto_rent=True, max_price_per_gpu_hour=6.5, hours=24)

    assert sent == [("POST", "/machine-requests", {
        "machine_name": "NVIDIA B300 SXM6 AC", "gpu_count": 8, "auto_rent": True, "max_price_per_gpu_hour": 6.5,
        "hours": 24, "ssh_public_keys": ["ssh-ed25519 AAAA me"],
    })]


@pytest.mark.parametrize("by_spec", [True, False])
@pytest.mark.parametrize(("gpu", "requested"), [
    ("RTX 4090", "NVIDIA GeForce RTX 4090"), ("RTX 4090 D", "NVIDIA GeForce RTX 4090 D"),
    ("H100", "NVIDIA H100 80GB HBM3"), ("B300", "NVIDIA B300 SXM6 AC"), ("NVIDIA H100 NVL", "NVIDIA H100 NVL"),
])
def test_the_request_up_suggests_runs_as_printed(monkeypatch, by_spec, gpu, requested):
    """`lium up --gpu "RTX 4090" --count 3` suggested a command that stopped: first at the space in the name, then, quoted,
    with "'RTX 4090' covers several GPU types; name one"."""
    counts = {"NVIDIA GeForce RTX 4090": 2, "NVIDIA GeForce RTX 4090 48GB": 5, "NVIDIA GeForce RTX 4090 D": 0,
              "NVIDIA GeForce RTX 4090 D 48GB": 2, "NVIDIA H100 80GB HBM3": 68, "NVIDIA H100 NVL": 0, "NVIDIA B300 SXM6 AC": 8}
    sent = []

    def request(self, method, endpoint, **kwargs):
        if endpoint == "/machines":
            return _Answer([{"name": name, "total_gpu_count": count} for name, count in counts.items()])
        sent.append((method, endpoint, kwargs.get("json")))
        return _Answer({"success": True, "provider_notified_count": 4})

    def rent(self, **_):
        raise LiumError("API error 409: no node", code="no_executor_matches_spec")

    monkeypatch.setattr(Lium, "__init__", lambda self, *a, **k: None)
    monkeypatch.setattr(Lium, "_request", request)
    monkeypatch.setattr(Lium, "supports", lambda self, _: by_spec)
    monkeypatch.setattr(Lium, "rent", rent)
    monkeypatch.setattr(Lium, "ls", lambda self, **_: [])
    error = ResolveExecutorAction().execute({"lium": Lium(), "gpu": gpu, "count": 3}).error

    result = CliRunner().invoke(cli, shlex.split(error.split("Ask providers for it: ")[1])[1:])

    assert result.exit_code == 0, result.output
    assert sent == [("POST", "/machine-requests", {"machine_name": requested, "gpu_count": 3})]
