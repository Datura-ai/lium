"""`lium request` / `Lium.request_machine`: a sold-out GPU type becomes a machine request."""

import json

import pytest
from click.testing import CliRunner

from lium.cli.cli import cli
from lium.sdk import Lium

CATALOG = [
    "NVIDIA A100-PCIE-40GB",
    "NVIDIA A100-SXM4-80GB",
    "NVIDIA B300 SXM6 AC",
    "NVIDIA H100 80GB HBM3",
    "NVIDIA H100 NVL",
]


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


def test_request_machine_resolves_a_short_type_to_its_catalog_name(monkeypatch):
    sent = []
    _lium(monkeypatch, sent)

    answer = Lium().request_machine("B300", 8)

    assert sent == [("POST", "/machine-requests", {"machine_name": "NVIDIA B300 SXM6 AC", "gpu_count": 8})]
    assert answer["provider_notified_count"] == 4


def test_request_machine_refuses_a_short_type_with_two_memory_sizes(monkeypatch):
    sent = []
    _lium(monkeypatch, sent)

    with pytest.raises(ValueError, match="NVIDIA A100-SXM4-80GB"):
        Lium().request_machine("A100")
    assert sent == []


def test_request_asks_for_every_model_of_a_short_type_in_the_tier_given(monkeypatch):
    from types import SimpleNamespace

    sent = []
    _lium(monkeypatch, sent)
    monkeypatch.setattr(Lium, "config", SimpleNamespace(ssh_public_keys=["ssh-ed25519 AAAA me"]), raising=False)
    auto = ["--auto-rent", "--max-price", "8.5", "--hours", "24"]

    for args in (["H100"], ["H100", "-n", "8", "--tier", "secure", *auto], ["H100", "-n", "8", "--tier", "any", *auto]):
        result = CliRunner().invoke(cli, ["request", *args])
        assert result.exit_code == 0, result.output

    plain, secure, any_tier = (payload for _, _, payload in sent)
    assert plain == {"machine_name": "NVIDIA H100 80GB HBM3"}
    assert secure["machine_names"] == ["NVIDIA H100 80GB HBM3", "NVIDIA H100 NVL"]
    assert secure["machine_name"] == "NVIDIA H100 80GB HBM3"
    assert secure["tier"] == "secure"
    assert "tier" not in any_tier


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
