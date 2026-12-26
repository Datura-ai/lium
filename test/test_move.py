"""`lium move` / `Lium.move`: a pod from a dead machine goes to another one with the same GPUs (DAH-8958)."""

import json

import pytest
import requests
from click.testing import CliRunner

from lium.cli.cli import cli
from lium.cli.utils import EXIT_CONFIGURATION_ERROR
from lium.sdk import Config, Lium, LiumError, LiumRentOutcomeUnknownError, LiumServerError
from lium.sdk import client as client_module

POD = {
    "id": "pod-old", "pod_name": "train", "status": "RUNNING", "node_offline": True, "price": 2.0, "gpu_count": "1",
    "created_at": "2026-01-01T00:00:00", "executor": {"id": "node-dead", "machine_name": "NVIDIA H100", "specs": {}},
}
TARGETS = [
    {"executor_id": "node-a", "machine_name": "NVIDIA H100", "gpu_count": 1, "price_per_gpu": 2.5, "hourly_price": 2.5},
    {"executor_id": "node-b", "machine_name": "NVIDIA H100", "gpu_count": 1, "price_per_gpu": 3.0, "hourly_price": 3.0},
]
NEW = {"id": "pod-new", "pod_name": "train", "status": "PENDING", "ssh_connect_cmd": "", "executor_id": "node-a"}


class _Resp:
    ok, status_code, headers, text = True, 200, {}, ""

    def __init__(self, body):
        self._body = body

    def json(self):
        return self._body


@pytest.fixture
def api(monkeypatch, tmp_path):
    """The API behind `requests.request`: ``sent`` collects the move bodies, ``answers`` scripts the move's replies."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("LIUM_API_KEY", "test")
    monkeypatch.setattr(client_module.time, "sleep", lambda seconds: None)

    class Api:
        backup, answers, targets = "2026-01-02T00:00:00", [_Resp(NEW)], TARGETS

    state = Api()
    state.sent = []

    def request(method, url, **kwargs):
        if url.endswith("/move-targets"):
            return _Resp({"pod_id": "pod-old", "targets": state.targets, "backup_completed_at": state.backup})
        if url.endswith("/pods/pod-old/move"):
            state.sent.append(kwargs["json"])
            answer = state.answers[len(state.sent) - 1]
            if isinstance(answer, Exception):
                raise answer
            return answer
        assert method == "GET" and url.endswith("/pods"), (method, url)
        return _Resp([POD])

    monkeypatch.setattr(client_module.requests, "request", request)
    return state


def test_a_lost_answer_is_repeated_and_gives_the_new_pod(api):
    api.answers = [requests.ConnectionError("reset"), _Resp(NEW)]
    lium = Lium(Config(api_key="test"))
    (pod,) = lium.ps()
    assert pod.node_offline is True

    new = lium.move(pod)

    assert (new["id"], new["name"], new["status"], new["ssh_cmd"]) == ("pod-new", "train", "PENDING", None)
    # the cheapest machine at the price it was listed for, and the repeat asks for the same machine
    assert api.sent == [{"executor_id": "node-a", "expected_price_per_gpu_hour": 2.5, "allow_empty": False}] * 2


def test_an_unknown_move_is_repeated_by_id_when_no_machine_is_free_and_the_old_pod_is_gone(api):
    api.answers = [requests.ConnectionError("reset"), LiumServerError("bad gateway", request_id="req-1"), _Resp(NEW)]
    lium = Lium(Config(api_key="test"))
    (pod,) = lium.ps()
    with pytest.raises(LiumRentOutcomeUnknownError) as failed:
        lium.move(pod)
    assert failed.value.code == "rent_outcome_unknown"
    assert "lium rm pod-old" in failed.value.hint and "request ID req-1" in failed.value.hint
    assert "do not move it again" in failed.value.hint  # a new pod that is being removed is not listed

    api.targets = []  # the new pod took the last one
    assert lium.repeat_move("pod-old", **failed.value.payload)["id"] == "pod-new"
    assert api.sent == [{"executor_id": "node-a", "expected_price_per_gpu_hour": 2.5, "allow_empty": False}] * 3


def test_a_move_takes_only_a_listed_machine_also_with_a_full_id_and_a_price(api):
    (pod,) = Lium(Config(api_key="test")).ps()
    with pytest.raises(LiumError) as refused:
        Lium(Config(api_key="test")).move(
            pod, "11111111-1111-4111-8111-111111111111", expected_price_per_gpu_hour=2.5
        )
    assert refused.value.code == "no_move_target" and not api.sent


def test_a_huid_of_two_machines_is_refused_and_a_full_id_is_not(monkeypatch):
    monkeypatch.setattr(client_module, "generate_huid", lambda value: "cosmic-hawk-f2")
    with pytest.raises(LiumError, match="node-a, node-b") as refused:
        Lium.pick_move_target(TARGETS, "cosmic-hawk-f2")
    assert refused.value.code == "no_move_target"
    assert Lium.pick_move_target(TARGETS, "node-b") is TARGETS[1]


def test_cli_moves_to_the_named_machine_and_prints_json(api):
    result = CliRunner().invoke(cli, ["move", "train", "--to", "node-b", "--yes", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["id"] == "pod-new"
    assert "$3.00/h (now $2.00/h)" in result.stderr
    assert "may forfeit its deposit" in result.stderr
    assert api.sent == [{"executor_id": "node-b", "expected_price_per_gpu_hour": 3.0, "allow_empty": False}]


def test_cli_without_a_backup_needs_empty(api):
    api.backup = None
    refused = CliRunner().invoke(cli, ["move", "train", "--yes"])
    assert refused.exit_code == EXIT_CONFIGURATION_ERROR and "--empty" in refused.output and not api.sent

    moved = CliRunner().invoke(cli, ["move", "train", "--yes", "--empty"])
    assert moved.exit_code == 0, moved.output
    assert api.sent[0]["allow_empty"] is True
