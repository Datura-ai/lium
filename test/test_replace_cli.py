"""`lium replace` / `Lium.set_automatic_replacement`: the switch "Replace automatically" on a pod (DAH-8942)."""

import json
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from lium.cli.cli import cli
from lium.sdk import Lium

OFF = {"max_price_per_gpu_hour": None, "price_per_gpu_hour": 3.2, "backup_completed_at": None,
       "restore_path": "/root/restored", "has_volume": False}
ON = {**OFF, "max_price_per_gpu_hour": 3.5}


def _run(monkeypatch, args, answer):
    sent = []

    def request(self, method, endpoint, **kwargs):
        sent.append((method, endpoint, kwargs.get("json")))
        return SimpleNamespace(json=lambda: answer)

    monkeypatch.setattr(Lium, "__init__", lambda self, *a, **k: None)
    monkeypatch.setattr(Lium, "ps", lambda self: [
        SimpleNamespace(id="pod-uuid-1", huid="eager-wolf-aa", name="my-pod", executor=None, created_at="")])
    monkeypatch.setattr(Lium, "_request", request)
    return CliRunner().invoke(cli, ["replace", *args]), sent


def test_max_price_turns_it_on_and_says_that_a_new_pod_starts_empty(monkeypatch):
    result, sent = _run(monkeypatch, ["my-pod", "--max-price", "3.5"], ON)

    assert result.exit_code == 0, result.output
    assert sent == [("PUT", "/pods/pod-uuid-1/keep-running", {"max_price_per_gpu_hour": 3.5})]
    assert "is on for eager-wolf-aa, up to $3.50" in result.output and "no backup" in result.output


def test_off_sends_null(monkeypatch):
    result, sent = _run(monkeypatch, ["my-pod", "--off"], OFF)

    assert result.exit_code == 0, result.output
    assert sent == [("PUT", "/pods/pod-uuid-1/keep-running", {"max_price_per_gpu_hour": None})]
    assert "is off for eager-wolf-aa" in result.output


def test_no_option_only_reads(monkeypatch):
    state = {**ON, "backup_completed_at": "2026-12-26T10:00:00Z"}
    result, sent = _run(monkeypatch, ["my-pod"], state)
    assert sent == [("GET", "/pods/pod-uuid-1/keep-running", None)]
    assert "/root/restored" in result.output and "no backup" not in result.output

    result, _ = _run(monkeypatch, ["my-pod", "--json"], state)
    assert json.loads(result.stdout) == state


@pytest.mark.parametrize("price", ["3.5", "0"])
def test_price_and_off_together_change_nothing(monkeypatch, price):
    result, sent = _run(monkeypatch, ["my-pod", "--max-price", price, "--off"], ON)

    assert result.exit_code == 2 and "not both" in result.output
    assert sent == []
