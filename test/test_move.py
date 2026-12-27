"""`lium move` / `Lium.move`: a pod from a dead machine goes to another one with the same GPUs (DAH-8958)."""

import json
from contextlib import contextmanager

import pytest
import requests
from click.testing import CliRunner

from lium.cli import utils
from lium.cli.cli import cli
from lium.cli.utils import EXIT_API_ERROR, EXIT_CONFIGURATION_ERROR, EXIT_GENERAL_ERROR, EXIT_POD_NOT_FOUND
from lium.sdk import (
    Config, Lium, LiumError, LiumNotFoundError, LiumRateLimitError, LiumRentOutcomeUnknownError, LiumServerError,
)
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
        if isinstance(self._body, ValueError):
            raise self._body
        return self._body


@pytest.fixture
def api(monkeypatch, tmp_path):
    """The API behind `requests.request`: ``sent`` collects the move bodies, ``answers`` scripts the move's replies."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("LIUM_API_KEY", "test")

    class Api:
        backup, backup_id, answers, pods = "2026-01-02T00:00:00", "backup-1", [_Resp(NEW)], [POD]

    state = Api()
    state.sent = []

    def request(method, url, **kwargs):
        if url.endswith("/move-targets"):
            return _Resp({
                "pod_id": "pod-old", "targets": TARGETS, "backup_completed_at": state.backup,
                "backup_id": state.backup and state.backup_id,
            })
        if url.endswith("/pods/pod-old/move/v2"):
            state.sent.append(kwargs["json"])
            answer = state.answers[len(state.sent) - 1]
            if isinstance(answer, BaseException):
                raise answer
            return answer
        if url.endswith("/users/me"):
            return _Resp({})  # a server without workspaces
        assert method == "GET" and url.endswith("/pods"), (method, url)
        return _Resp(state.pods)

    monkeypatch.setattr(client_module.requests, "request", request)
    return state


def test_a_move_asks_for_the_cheapest_machine_at_its_listed_price(api):
    lium = Lium(Config(api_key="test"))
    (pod,) = lium.ps()
    assert pod.node_offline is True

    new = lium.move(pod)

    assert (new["id"], new["name"], new["status"], new["ssh_cmd"]) == ("pod-new", "train", "PENDING", None)
    assert api.sent == [{
        "executor_id": "node-a", "expected_price_per_gpu_hour": 2.5, "allow_empty": False,
        "backup_id": "backup-1", "move_on_failed_start": True,
    }]


@pytest.mark.parametrize(
    "answer, code", [
        ("Resource not found: Not Found", "move_unavailable"),
        ("Resource not found: Pod not found", None),
        ("Resource not found: Node node-a doesn't exist.", None),
    ],
)
def test_a_server_without_the_v2_route_moves_nothing(api, answer, code):
    api.answers = [LiumNotFoundError(answer)]
    lium = Lium(Config(api_key="test"))
    (pod,) = lium.ps()
    with pytest.raises(LiumError) as refused:
        lium.move(pod)
    assert refused.value.code == code and len(api.sent) == 1


@pytest.mark.parametrize(
    "lost, support", [
        (requests.ConnectionError("reset"), "with pod ID pod-old"),
        (LiumServerError("bad gateway", request_id="req-1"), "with pod ID pod-old and request ID req-1"),
        (
            LiumError(
                "API error 409: A move of this pod is already in progress, or its outcome is unknown; check your pod list.",
                request_id="req-2",
            ),
            "and request ID req-2",
        ),
        (
            LiumError(
                "API error 409: Your new pod is starting; this pod's delete is still running. Press Move again in a "
                "minute, or delete this pod yourself."
            ),
            "with pod ID pod-old",
        ),
        (
            LiumError("API error 409: Another SSH key change on this pod is in progress; try again shortly"),
            "with pod ID pod-old",
        ),
        (
            LiumError(
                "API error 409: That machine turned Spot while it was being rented; delete the new pod train yourself. "
                "Your pod is untouched.", request_id="req-3",
            ),
            "with pod ID pod-old and request ID req-3",
        ),
    ],
)
def test_a_move_without_an_answer_is_sent_once_and_goes_to_support(api, lost, support):
    api.answers = [lost, _Resp(NEW)]
    lium = Lium(Config(api_key="test"))
    (pod,) = lium.ps()
    with pytest.raises(LiumRentOutcomeUnknownError) as failed:
        lium.move(pod)
    assert len(api.sent) == 1
    assert failed.value.code == "rent_outcome_unknown" and failed.value.executor_id == "node-a"
    assert "Remove no pod and do not move it again" in failed.value.hint and failed.value.hint.endswith(support)


@pytest.mark.parametrize("body", [{"status": "PENDING"}, {"id": ""}, {"id": None}, [], None, ValueError("not JSON")])
def test_an_answer_that_names_no_new_pod_is_an_unknown_outcome(api, body):
    reply = _Resp(body)
    reply.headers = {"X-Request-Id": "req-9"}
    api.answers = [reply]
    failed = CliRunner().invoke(cli, ["move", "train", "--yes", "--json"])
    error = json.loads(failed.stderr.splitlines()[-1])["error"]
    assert error["code"] == "rent_outcome_unknown" and len(api.sent) == 1
    assert "Remove no pod and do not move it again" in error["hint"] and error["hint"].endswith("request ID req-9")


def test_a_rate_limited_move_is_a_refusal_and_is_not_sent_again(api):
    api.answers = [LiumRateLimitError("Rate limit exceeded"), LiumServerError("bad gateway")]
    lium = Lium(Config(api_key="test"))
    (pod,) = lium.ps()
    with pytest.raises(LiumRateLimitError):
        lium.move(pod)
    assert len(api.sent) == 1


@pytest.mark.parametrize("text", [
    "The pod's node is up.",
    "That machine turned Spot while it was being rented; the new pod is being removed. Your pod is untouched.",
])
def test_a_refused_move_stays_a_plain_error(api, text):
    api.answers = [LiumError(f"API error 409: {text}")]
    lium = Lium(Config(api_key="test"))
    (pod,) = lium.ps()
    with pytest.raises(LiumError, match=text) as refused:
        lium.move(pod)
    assert refused.value.code != "rent_outcome_unknown"


@pytest.mark.parametrize("left", ["backup-0", None])
def test_a_move_is_refused_when_the_shown_backup_is_not_the_latest_any_more(api, left):
    lium = Lium(Config(api_key="test"))
    (pod,) = lium.ps()
    shown, api.backup_id = api.backup_id, left
    with pytest.raises(LiumError) as refused:
        lium.move(pod, allow_empty=True, expected_backup_id=shown)
    assert refused.value.code == "backup_gone" and not api.sent


def test_cli_moves_nothing_when_the_shown_backup_is_gone_after_the_question(api, monkeypatch):
    def answer(*args, **kwargs):
        api.backup_id = "backup-0"
        return True

    monkeypatch.setattr("lium.cli.ui.confirm", answer)
    result = CliRunner().invoke(cli, ["move", "train", "--json"])
    assert json.loads(result.stderr.splitlines()[-1])["error"]["code"] == "backup_gone" and not api.sent


def test_cli_moves_nothing_on_an_api_that_does_not_name_the_backup(api, monkeypatch):
    monkeypatch.setattr(client_module.requests, "request", lambda method, url, **kwargs: _Resp(
        {"targets": TARGETS, "backup_completed_at": api.backup} if url.endswith("/move-targets")
        else {} if url.endswith("/users/me") else api.pods
    ))
    result = CliRunner().invoke(cli, ["move", "train", "--yes", "--json"])
    assert json.loads(result.stderr.splitlines()[-1])["error"]["code"] == "move_unavailable"


def test_ctrl_c_during_a_move_ends_a_loop_that_catches_lium_errors(api):
    api.answers = [KeyboardInterrupt(), _Resp(NEW)]
    lium = Lium(Config(api_key="test"))
    (pod,) = lium.ps()
    with pytest.raises(KeyboardInterrupt) as stopped:
        for each in (pod, pod):
            try:
                lium.move(each)
            except LiumError:
                continue
    assert len(api.sent) == 1 and stopped.value.executor_id == "node-a"
    assert stopped.value.code == "rent_outcome_unknown" and stopped.value.hint.endswith("with pod ID pod-old")


def test_cli_ctrl_c_during_the_move_names_the_pod_and_support(api):
    api.answers = [KeyboardInterrupt()]
    result = CliRunner().invoke(cli, ["move", "train", "--yes", "--json"])
    error = json.loads(result.stderr.splitlines()[-1])["error"]
    assert error["code"] == "rent_outcome_unknown" and "pod-old" in error["hint"] and len(api.sent) == 1


def test_ctrl_c_after_a_confirmed_move_names_the_new_pod(api, monkeypatch):
    def interrupted(self, pod):
        raise KeyboardInterrupt

    confirmed = _Resp(NEW)
    confirmed.headers = {"X-Request-Id": "req-1"}
    api.answers = [confirmed]
    monkeypatch.setattr(Lium, "_release_ssh", interrupted)
    result = CliRunner().invoke(cli, ["move", "train", "--yes", "--json"])
    failure = json.loads(result.stderr.splitlines()[-1])
    assert failure["error"]["code"] == "move_interrupted" and "new pod is pod-new" in failure["error"]["message"]
    assert "billed" not in failure["error"]["message"]  # a pod still PENDING is not
    assert failure["data"] == {"id": "pod-new", "request_id": "req-1"} and len(api.sent) == 1


def test_cli_ctrl_c_while_stopping_the_spinner_keeps_the_confirmed_pod_id(api, monkeypatch):
    @contextmanager
    def interrupted_on_stop(*args):
        yield
        if api.sent:
            raise KeyboardInterrupt

    monkeypatch.setattr("lium.cli.ui.loading_status", interrupted_on_stop)
    result = CliRunner().invoke(cli, ["move", "train", "--yes", "--json"])
    assert result.exit_code == EXIT_API_ERROR and result.stdout == "" and len(api.sent) == 1
    failure = json.loads(result.stderr.splitlines()[-1])
    assert failure["error"]["code"] == "move_interrupted" and failure["data"]["id"] == "pod-new"
    assert "lium bk restore-logs pod-new" in failure["error"]["hint"]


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
    assert "$3.00/h (this pod: $2.00/h)" in result.stderr
    assert "may forfeit its deposit" in result.stderr
    warnings = " ".join(result.stderr.split())
    assert "requests deletion of the old pod before the files are restored" in warnings
    assert "check that the old workload has stopped before you move" in warnings
    assert api.sent == [{
        "executor_id": "node-b", "expected_price_per_gpu_hour": 3.0, "allow_empty": False,
        "backup_id": "backup-1", "move_on_failed_start": False,
    }]


def test_cli_restore_hint_follows_only_the_replacement_uuid(api, monkeypatch):
    replacement = "11111111-1111-4111-8111-111111111111"
    api.answers = [_Resp({**NEW, "id": replacement})]
    moved = CliRunner().invoke(cli, ["move", "train", "--yes"])
    assert moved.exit_code == 0, moved.output
    assert f"lium bk restore-logs {replacement}" in " ".join(moved.output.split())

    checked = []

    def logs(self, pod):
        checked.append(pod.id)
        return []

    monkeypatch.setattr("lium.cli.bk.restore_logs.command.ensure_config", lambda: None)
    monkeypatch.setattr(Lium, "restore_logs", logs)
    api.pods = [{**POD, "id": "pod-other", "pod_name": replacement}, {**POD, "id": replacement}]
    result = CliRunner().invoke(cli, ["bk", "restore-logs", replacement])
    assert result.exit_code == 0 and checked == [replacement], result.output

    api.pods.pop()
    missing = CliRunner().invoke(cli, ["bk", "restore-logs", replacement])
    assert missing.exit_code == EXIT_POD_NOT_FOUND and checked == [replacement]


@pytest.mark.parametrize("node", [None, "node-b"])
def test_cli_warns_before_confirming_an_empty_move_that_can_change_country(api, monkeypatch, node):
    api.backup = None
    monkeypatch.setitem(TARGETS[0], "country_code", "US")
    monkeypatch.setattr("lium.cli.ui.is_interactive", lambda: True)
    args = ["move", "train", "--empty", "--json"] + (["--to", node] if node else [])
    result = CliRunner().invoke(cli, args, input="y\n")
    assert result.exit_code == 0, result.output
    preview, question, _ = " ".join(result.stderr.split()).partition("delete the old pod?")
    assert question and ("another country" in preview) == (node is None)
    if node is None:
        assert "US" in preview and "--to node-a" in preview
    assert api.sent[0]["move_on_failed_start"] is (node is None)


def test_cli_says_before_the_question_that_the_dead_pod_costs_nothing_now(api, monkeypatch):
    api.pods = [{**POD, "billing_paused": True}]
    monkeypatch.setattr("lium.cli.ui.is_interactive", lambda: True)
    result = CliRunner().invoke(cli, ["move", "train"], input="n\n")
    preview, question, _ = " ".join(result.output.split()).partition("delete the old pod?")
    assert question and "$2.50/h (this pod: $2.00/h, billing paused now)" in preview and not api.sent


def test_cli_without_a_backup_needs_empty(api):
    api.backup = None
    refused = CliRunner().invoke(cli, ["move", "train", "--yes"])
    assert refused.exit_code == EXIT_CONFIGURATION_ERROR and "--empty" in refused.output and not api.sent

    moved = CliRunner().invoke(cli, ["move", "train", "--yes", "--empty"])
    assert moved.exit_code == 0, moved.output
    assert api.sent[0]["allow_empty"] is True


def test_cli_under_lium_output_json_keeps_stdout_for_the_new_pod(api, monkeypatch):
    monkeypatch.setenv("LIUM_OUTPUT", "json")
    moved = CliRunner().invoke(cli, ["move", "train", "--yes"])
    assert moved.exit_code == 0 and json.loads(moved.stdout)["id"] == "pod-new", moved.output

    api.backup = None
    refused = CliRunner().invoke(cli, ["move", "train", "--yes"])
    assert refused.exit_code == EXIT_CONFIGURATION_ERROR and refused.stdout == ""
    assert json.loads(refused.stderr.splitlines()[-1])["error"]["code"] == "confirmation_required"


def test_cli_a_no_under_json_is_a_failure(api, monkeypatch):
    monkeypatch.setattr("lium.cli.ui.confirm", lambda *args, **kwargs: False)
    result = CliRunner().invoke(cli, ["move", "train", "--json"])
    assert result.exit_code == EXIT_GENERAL_ERROR and result.stdout == "" and not api.sent
    assert json.loads(result.stderr.splitlines()[-1])["error"]["code"] == "cancelled"


def test_cli_a_name_of_two_pods_is_refused_and_a_full_id_wins_over_a_name(api):
    api.pods = [{**POD, "id": "pod-other"}, POD]
    refused = CliRunner().invoke(cli, ["move", "train", "--yes"])
    assert refused.exit_code == EXIT_CONFIGURATION_ERROR and not api.sent
    assert "pod-other, pod-old" in " ".join(refused.output.split())

    api.pods = [{**POD, "id": "pod-other", "pod_name": "pod-old"}, POD]
    moved = CliRunner().invoke(cli, ["move", "pod-old", "--yes"])
    assert moved.exit_code == 0 and len(api.sent) == 1, moved.output  # the API double answers only for pod-old


@pytest.mark.parametrize("target", ["train,archive", "train,", "all", "ALL", " train"])
def test_cli_the_target_is_one_whole_name_and_never_a_list(api, target):
    refused = CliRunner().invoke(cli, ["move", target, "--yes", "--json"])  # the only pod is named train
    assert refused.exit_code == EXIT_POD_NOT_FOUND and refused.stdout == "" and not api.sent
    assert json.loads(refused.stderr.splitlines()[-1])["error"]["code"] == "pod_not_found"

    api.pods = [{**POD, "id": "pod-other"}, {**POD, "pod_name": target}]
    moved = CliRunner().invoke(cli, ["move", target, "--yes"])
    assert moved.exit_code == 0 and len(api.sent) == 1, moved.output  # the API double answers only for pod-old


@pytest.mark.parametrize("code", ["backup_gone", "price_changed"])
def test_a_changed_backup_or_price_never_passes_on_the_hint_to_move_again(api, code):
    detail = {"code": code, "message": "changed", "hint": "Move again with allow_empty=true"}
    refusal = _Resp({"error": {**detail, "request_id": "req-1"}, "message": detail, "success": False})
    refusal.ok, refusal.status_code = False, 409
    api.answers = [refusal, refusal]
    lium = Lium(Config(api_key="test"))
    with pytest.raises(LiumError) as refused:
        lium.move(next(p for p in lium.ps() if p.id == "pod-old"))
    assert "decide again" in refused.value.hint and refused.value.data == {"code": code, "message": "changed"}
    api.sent.clear()
    result = CliRunner().invoke(cli, ["move", "train", "--yes", "--json"])
    error = json.loads(result.stderr.splitlines()[-1])["error"]
    assert error["code"] == code and error["exit_code"] == EXIT_API_ERROR and len(api.sent) == 1
    assert "decide again" in error["hint"] and "allow_empty" not in error["hint"]


def test_cli_a_missing_uuid_never_moves_the_pod_named_like_it(api):
    missing = "0b17236a-7a01-47f4-90e2-2d1ce591aeb3"
    api.pods = [{**POD, "pod_name": missing}]
    refused = CliRunner().invoke(cli, ["move", missing, "--yes", "--json"])
    assert refused.exit_code == EXIT_POD_NOT_FOUND and refused.stdout == "" and not api.sent
    assert json.loads(refused.stderr.splitlines()[-1])["error"]["code"] == "pod_not_found"


def test_cli_a_row_number_that_is_another_pods_name_is_refused(api, monkeypatch, tmp_path):
    monkeypatch.setattr(utils.config, "config_dir", tmp_path)
    api.pods = [{**POD, "id": "pod-other"}, {**POD, "pod_name": "1"}]
    CliRunner().invoke(cli, ["ps"])
    refused = CliRunner().invoke(cli, ["move", "1", "--yes"])
    assert refused.exit_code == EXIT_CONFIGURATION_ERROR and not api.sent
    assert "'1' names 2 pods" in refused.output and "Pass the full ID" in " ".join(refused.output.split())

    api.pods = [{**POD, "pod_name": "1"}, {**POD, "id": "pod-other"}]  # row 1 and the pod named 1 are one pod
    CliRunner().invoke(cli, ["ps"])
    moved = CliRunner().invoke(cli, ["move", "1", "--yes"])
    assert moved.exit_code == 0 and len(api.sent) == 1, moved.output


@pytest.mark.parametrize("old_listing", [False, True])
def test_cli_a_row_whose_pod_is_gone_never_moves_the_pod_named_like_it(api, monkeypatch, tmp_path, old_listing):
    monkeypatch.setattr(utils.config, "config_dir", tmp_path)
    named_1 = {**POD, "pod_name": "1"}
    api.pods = [{**POD, "id": "pod-other"}, named_1]
    CliRunner().invoke(cli, ["ps"])
    if old_listing:
        monkeypatch.setattr(utils, "POD_INDEX_TTL_SECONDS", -1)
    else:
        api.pods = [named_1]
    refused = CliRunner().invoke(cli, ["move", "1", "--yes", "--json"])
    assert refused.exit_code == EXIT_CONFIGURATION_ERROR and not api.sent, refused.output
    assert json.loads(refused.stderr.splitlines()[-1])["error"]["code"] == "stale_pod_index"

    monkeypatch.setattr(utils, "POD_INDEX_TTL_SECONDS", 600)
    api.pods = [{**named_1, "pod_name": "7"}]  # a number that was no row of the listing is only a name
    moved = CliRunner().invoke(cli, ["move", "7", "--yes"])
    assert moved.exit_code == 0 and len(api.sent) == 1, moved.output


def test_cli_a_number_without_a_listing_never_moves_the_pod_named_like_it(api, monkeypatch, tmp_path):
    monkeypatch.setattr(utils.config, "config_dir", tmp_path)
    api.pods = [{**POD, "pod_name": "1"}]
    refused = CliRunner().invoke(cli, ["move", "1", "--yes", "--json"])
    assert refused.exit_code == EXIT_CONFIGURATION_ERROR and not api.sent, refused.output
    assert json.loads(refused.stderr.splitlines()[-1])["error"]["code"] == "stale_pod_index"

    monkeypatch.setenv("LIUM_NO_POD_INDEX", "1")  # row numbers are off: a number can only be a name
    moved = CliRunner().invoke(cli, ["move", "1", "--yes"])
    assert moved.exit_code == 0 and len(api.sent) == 1, moved.output
