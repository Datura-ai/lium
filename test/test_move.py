"""`lium move` / `Lium.move` (DAH-8958)."""

import json
from types import SimpleNamespace

import pytest
import requests
from click.testing import CliRunner

from lium.cli.cli import cli
from lium.cli.move import command as move_module
from lium.cli.utils import EXIT_API_ERROR, EXIT_CONFIGURATION_ERROR
from lium.sdk import Config, Lium, LiumError
from lium.sdk.utils import generate_huid

DEAR, CHEAP, NEW = (f"{n}1111111-1111-4111-8111-111111111111" for n in "abc")
TARGETS = [
    {"executor_id": node, "machine_name": "NVIDIA H100", "gpu_count": 2, "price_per_gpu": price, "hourly_price": 2 * price}
    for node, price in ((DEAR, 2.5), (CHEAP, 2.0))
]
ROW = {"id": NEW, "pod_name": "my-pod", "status": "PENDING", "executor_id": CHEAP}


class _Resp:
    headers: dict = {}

    def __init__(self, status, body):
        self.status_code, self._body, self.text, self.ok = status, body, json.dumps(body), status < 400

    def json(self):
        return self._body


def test_sdk_sends_the_price_shown_and_waits_longer_than_a_rent(monkeypatch):
    calls = []
    monkeypatch.setattr("lium.sdk.client.requests.request", lambda *a, **kw: calls.append((a, kw)) or _Resp(200, ROW))
    client = Lium(Config(api_key="test"))
    monkeypatch.setattr(client, "_release_ssh", lambda pod: None)

    assert client.move(SimpleNamespace(id="p"), CHEAP, expected_price_per_gpu_hour=2.0) == ROW
    ((method, url), kw), = calls
    assert method == "POST" and url.endswith("/pods/p/move") and kw["timeout"] == 120
    assert kw["json"] == {"executor_id": CHEAP, "expected_price_per_gpu_hour": 2.0, "allow_empty": False}


def _run(monkeypatch, *args, backup="2026-12-29T10:00:00", targets=TARGETS, answer=ROW):
    moves = []

    class _Fake:
        def __init__(self, **kwargs):
            pass

        def ps(self):
            return [SimpleNamespace(id="pod-1", huid="eager-wolf-aa", name="my-pod")]

        def move_targets(self, pod):
            return {"targets": targets, "backup_completed_at": backup}

        def move(self, pod, executor_id, **kwargs):
            moves.append((pod.id, executor_id, kwargs))
            if isinstance(answer, Exception):
                raise answer
            return answer

    monkeypatch.setattr(move_module, "Lium", _Fake)
    return CliRunner().invoke(cli, ["move", "my-pod", *args]), moves


@pytest.mark.parametrize("to, node, price", [
    ([], CHEAP, 2.0), (["--to", DEAR], DEAR, 2.5), (["--to", generate_huid(DEAR)], DEAR, 2.5),
])
def test_moves_to_the_cheapest_or_the_named_machine(monkeypatch, to, node, price):
    result, moves = _run(monkeypatch, "--yes", "--json", *to)
    assert result.exit_code == 0, result.output
    assert moves == [("pod-1", node, {"expected_price_per_gpu_hour": price, "allow_empty": False})]
    assert json.loads(result.stdout)["id"] == NEW


@pytest.mark.parametrize("args, kwargs, code", [
    ([], {}, EXIT_CONFIGURATION_ERROR),  # nobody can answer the question
    (["--yes"], {"backup": None}, EXIT_CONFIGURATION_ERROR),
    (["--yes"], {"targets": []}, EXIT_API_ERROR),
    (["--yes", "--to", "no-such-node"], {}, EXIT_API_ERROR),
])
def test_moves_nothing_unasked(monkeypatch, args, kwargs, code):
    result, moves = _run(monkeypatch, *args, **kwargs)
    assert (result.exit_code, moves) == (code, [])


def test_without_a_backup_only_with_empty(monkeypatch):
    result, moves = _run(monkeypatch, "--yes", "--empty", backup=None)
    assert result.exit_code == 0 and moves[0][2]["allow_empty"] is True


def test_the_answers_no_and_yes_at_the_prompt(monkeypatch):
    for answer, count in ((False, 0), (True, 1)):
        monkeypatch.setattr(move_module.ui, "confirm", lambda *a, **kw: answer)
        result, moves = _run(monkeypatch)
        assert result.exit_code == 0 and len(moves) == count


def test_a_lost_answer_and_a_refusal(monkeypatch):
    lost, _ = _run(monkeypatch, "--yes", answer=requests.ReadTimeout())
    assert lost.exit_code == EXIT_API_ERROR and "may have gone through" in " ".join(lost.output.split())
    refused, _ = _run(monkeypatch, "--yes", answer=LiumError("The pod's node is up.", code="conflict"))
    assert refused.exit_code != 0 and "node is up" in " ".join(refused.output.split())
