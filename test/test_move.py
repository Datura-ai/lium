"""`lium move` / `Lium.move`: a pod from a dead machine goes to another one with the same GPUs (DAH-8958)."""

import copy
import json
from contextlib import contextmanager
from types import SimpleNamespace

import click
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
from lium.sdk.utils import generate_huid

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
    monkeypatch.delenv("LIUM_API_API_KEY", raising=False)
    monkeypatch.delenv("LIUM_WORKSPACE", raising=False)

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
            if answer._body is NEW:  # a fresh move answers with the machine it was asked for
                answer = copy.copy(answer)
                answer._body = {**NEW, "executor_id": kwargs["json"]["executor_id"]}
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


@pytest.mark.parametrize(
    "code, hint",
    [
        ("rent_outcome_unknown", "Remove train and try again"),
        (None, "Delete the new pod train yourself"),
    ],
)
@pytest.mark.parametrize("legacy", [False, True])
def test_an_unfinished_move_never_passes_on_cleanup_advice(api, code, hint, legacy):
    detail = {"code": code, "message": "Cleanup incomplete", "hint": hint}
    reply = _Resp(
        {"detail": detail}
        if legacy
        else {"error": {**detail, "request_id": "req-7"}, "message": detail}
    )
    if legacy:
        reply.headers = {"X-Request-Id": "req-7"}
    reply.ok, reply.status_code = False, 409
    api.answers = [reply]
    lium = Lium(Config(api_key="test"))
    (pod,) = lium.ps()
    with pytest.raises(LiumRentOutcomeUnknownError) as failed:
        lium.move(pod)
    assert failed.value.code == "rent_outcome_unknown" and len(api.sent) == 1
    assert failed.value.request_id == "req-7" and not failed.value.data
    assert "Remove no pod" in failed.value.hint and "pod-old" in failed.value.hint

    api.sent.clear()
    result = CliRunner().invoke(cli, ["move", "pod-old", "--yes", "--json"])
    failure = json.loads(result.stderr.splitlines()[-1])
    assert failure["error"]["code"] == "rent_outcome_unknown" and len(api.sent) == 1
    assert failure["data"]["request_id"] == "req-7" and hint not in result.output


@pytest.mark.parametrize(
    "body",
    [
        {"status": "PENDING"},
        {"id": "pod-old"},
        {"id": ""},
        {"id": None},
        [],
        None,
        ValueError("not JSON"),
    ],
)
def test_an_answer_that_names_no_new_pod_is_an_unknown_outcome(api, body):
    reply = _Resp(body)
    reply.headers = {"X-Request-Id": "req-9"}
    api.answers = [reply]
    failed = CliRunner().invoke(cli, ["move", "pod-old", "--yes", "--json"])
    error = json.loads(failed.stderr.splitlines()[-1])["error"]
    assert error["code"] == "rent_outcome_unknown" and len(api.sent) == 1
    assert "Remove no pod and do not move it again" in error["hint"] and error["hint"].endswith("request ID req-9")


@pytest.mark.parametrize("status", [302, 307, 308])
def test_a_redirect_cannot_confirm_or_repeat_a_move(api, status):
    redirect = _Resp(NEW)
    redirect.status_code = status
    redirect.headers = {
        "Location": "/api/pods/pod-old/move/v2",
        "X-Request-Id": "req-8",
    }
    api.answers = [redirect, _Resp(NEW)]
    lium = Lium(Config(api_key="test"))
    (pod,) = lium.ps()
    with pytest.raises(LiumRentOutcomeUnknownError) as failed:
        lium.move(pod)
    assert len(api.sent) == 1 and failed.value.request_id == "req-8"


def test_a_rate_limited_move_is_a_refusal_and_is_not_sent_again(api):
    api.answers = [LiumRateLimitError("Rate limit exceeded"), LiumServerError("bad gateway")]
    lium = Lium(Config(api_key="test"))
    (pod,) = lium.ps()
    with pytest.raises(LiumRateLimitError) as refused:
        lium.move(pod)
    assert len(api.sent) == 1 and "decide again" in refused.value.hint


@pytest.mark.parametrize("busy, status, code", [
    ("/pods", 429, "rate_limited"), ("/move-targets", 429, "rate_limited"), ("/move/v2", 429, "rate_limited"),
    ("/pods", 503, "server_error"), ("/move-targets", 503, "server_error"),
])
def test_cli_after_a_busy_api_asks_for_a_new_look_and_not_for_a_retry(api, monkeypatch, busy, status, code):
    limited = _Resp({
        "error": {"code": code, "hint": "Slow down and retry after a minute", "request_id": "req-1"},
        "detail": "Too many attempts. Try again later.",
    })
    limited.ok, limited.status_code, limited.headers = False, status, {"Retry-After": "60"}
    answer = client_module.requests.request
    monkeypatch.setattr(client_module.requests, "request", lambda method, url, **kwargs: (
        limited if url.endswith(busy) else answer(method, url, **kwargs)
    ))
    monkeypatch.setattr("lium.sdk.utils.time.sleep", lambda seconds: None)
    result = CliRunner().invoke(cli, ["move", "pod-old", "--yes", "--json"])
    error = json.loads(result.stderr.splitlines()[-1])["error"]
    assert error["code"] == code and error["exit_code"] == EXIT_API_ERROR
    assert "price and backup, then decide again" in error["hint"] and "retry" not in error["hint"].lower()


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


@pytest.mark.parametrize(
    "shown, left", [("backup-1", "backup-0"), ("backup-1", None), ("", "backup-0")]
)
def test_a_move_requires_the_exact_backup_id_supplied(api, shown, left):
    lium = Lium(Config(api_key="test"))
    (pod,) = lium.ps()
    api.backup_id = left
    with pytest.raises(LiumError) as refused:
        lium.move(pod, allow_empty=True, expected_backup_id=shown)
    assert refused.value.code == "backup_gone" and not api.sent


@pytest.mark.parametrize("empty_preview", [False, True])
def test_cli_moves_nothing_when_the_backup_changes_during_confirmation(
    api, monkeypatch, empty_preview
):
    if empty_preview:
        api.backup = None

    def answer(*args, **kwargs):
        api.backup = "2026-01-01T12:00:00"
        api.backup_id = "backup-0"
        return True

    monkeypatch.setattr("lium.cli.ui.confirm", answer)
    result = CliRunner().invoke(cli, ["move", "train", "--json"])
    assert json.loads(result.stderr.splitlines()[-1])["error"]["code"] == "backup_gone" and not api.sent


def test_missing_backup_id_stops_sdk_and_cli_before_the_move(api, monkeypatch):
    request = client_module.requests.request

    def legacy(method, url, **kwargs):
        if url.endswith("/move-targets"):
            return _Resp({"targets": TARGETS, "backup_completed_at": api.backup})
        return request(method, url, **kwargs)

    monkeypatch.setattr(client_module.requests, "request", legacy)
    lium = Lium(Config(api_key="test"))
    (pod,) = lium.ps()
    for call in (lium.move_targets, lium.move):
        with pytest.raises(LiumError) as refused:
            call(pod)
        assert refused.value.code == "move_unavailable"

    result = CliRunner().invoke(cli, ["move", "pod-old", "--yes", "--json"])
    error = json.loads(result.stderr.splitlines()[-1])["error"]
    assert error["code"] == "move_unavailable" and error["exit_code"] == EXIT_API_ERROR
    assert "does not support moves" in error["message"] and error["hint"].startswith(
        "Move it on its page"
    )
    assert not api.sent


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
    result = CliRunner().invoke(cli, ["move", "pod-old", "--yes", "--json"])
    error = json.loads(result.stderr.splitlines()[-1])["error"]
    assert error["code"] == "rent_outcome_unknown" and "pod-old" in error["hint"] and len(api.sent) == 1


def test_ctrl_c_after_a_confirmed_move_names_the_new_pod(api, monkeypatch):
    def interrupted(self, pod):
        raise KeyboardInterrupt

    confirmed = _Resp(NEW)
    confirmed.headers = {"X-Request-Id": "req-1"}
    api.answers = [confirmed]
    monkeypatch.setattr(Lium, "_release_ssh", interrupted)
    result = CliRunner().invoke(cli, ["move", "pod-old", "--yes", "--json"])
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
    result = CliRunner().invoke(cli, ["move", "pod-old", "--yes", "--json"])
    assert result.exit_code == EXIT_API_ERROR and result.stdout == "" and len(api.sent) == 1
    failure = json.loads(result.stderr.splitlines()[-1])
    assert failure["error"]["code"] == "move_interrupted" and failure["data"]["id"] == "pod-new"
    assert "lium bk restore-logs pod-new" in failure["error"]["hint"]


@pytest.mark.parametrize("flags", [["--json"], []])
@pytest.mark.parametrize("error", [BrokenPipeError(32, "Broken pipe"), OSError(28, "No space left on device")])
def test_cli_an_unwritable_stdout_after_the_move_keeps_the_confirmed_pod_id(api, monkeypatch, error, flags):
    echo = click.echo

    def unwritable_stdout(message=None, err=False, **kwargs):
        if not err:
            raise error
        echo(message, err=err, **kwargs)

    monkeypatch.setattr(click, "echo", unwritable_stdout)
    result = CliRunner().invoke(cli, ["move", "pod-old", "--yes", *flags])
    assert result.exit_code == EXIT_API_ERROR and len(api.sent) == 1
    if not flags:
        assert "new pod is pod-new" in result.stderr and "Do not repeat the move" in result.stderr
        return
    failure = json.loads(result.stderr.splitlines()[-1])
    assert failure["error"]["code"] == "move_interrupted" and failure["data"]["id"] == "pod-new"
    assert "Do not repeat the move" in failure["error"]["hint"]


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


@pytest.mark.parametrize("targets, node", [([], None), (TARGETS, "node-gone")])
def test_a_missing_machine_asks_for_a_new_look_at_price_and_backup(targets, node):
    with pytest.raises(LiumError) as refused:
        Lium.pick_move_target(targets, node)
    assert refused.value.code == "no_move_target"
    assert "price and the pod's current backup, then decide again" in refused.value.hint


def test_cli_moves_to_the_named_machine_and_prints_json(api):
    result = CliRunner().invoke(cli, ["move", "pod-old", "--to", "node-b", "--yes", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["id"] == "pod-new"
    assert "$3.00/h (this pod: $2.00/h)" in result.stderr
    assert "may forfeit its deposit" in result.stderr
    warnings = " ".join(result.stderr.split())
    assert "up to $0.01 per GPU-hour" in warnings
    assert "Local files outside the backup and later changes are lost" in warnings
    assert "requests deletion of the old pod before the files are restored" in warnings
    assert "check that the old workload has stopped before you move" in warnings
    assert "DELETED (user_initiated)" in warnings and "bare metal" in warnings
    assert "lium describe pod-old" in warnings
    assert api.sent == [{
        "executor_id": "node-b", "expected_price_per_gpu_hour": 3.0, "allow_empty": False,
        "backup_id": "backup-1", "move_on_failed_start": False,
    }]


def test_cli_describe_finds_the_old_pods_history_before_a_matching_name(
    api, monkeypatch
):
    old_id = "11111111-1111-4111-8111-111111111111"
    api.pods = [{**POD, "pod_name": old_id}]
    event = {"to_status": "DELETED", "reason": "undeploy_failed"}
    monkeypatch.setattr(
        Lium, "pod_events", lambda self, pod_id: [event] if pod_id == old_id else []
    )

    # a runner with only an API key and no ssh-keygen must be able to run the check that the move prints
    monkeypatch.setenv("LIUM_SSH_KEY_PATH", "")
    monkeypatch.setattr("lium.cli.init.actions.SetupSshKeyAction.execute", lambda self, ctx: pytest.fail("SSH key set up"))
    shown = CliRunner().invoke(cli, ["describe", old_id])
    assert shown.exit_code == 0 and "DELETED (undeploy_failed)" in " ".join(shown.output.split()), shown.output
    listed = CliRunner().invoke(cli, ["ps"])
    assert listed.exit_code == 0, listed.output

    result = CliRunner().invoke(cli, ["describe", old_id, "--json"])
    assert result.exit_code == 0, result.output
    manifest = json.loads(result.stdout)
    assert (
        manifest["pod"]["id"] == old_id
        and manifest["last_event"]["reason"] == "undeploy_failed"
    )


@pytest.mark.parametrize("listed, code", [(True, 0), (False, EXIT_API_ERROR)])
def test_cli_describe_shows_the_live_pod_when_the_history_lookup_drops(api, monkeypatch, listed, code):
    old_id = "11111111-1111-4111-8111-111111111111"
    api.pods = [{**POD, "pod_name": old_id}] if listed else []

    def dropped(self, pod_id):
        raise requests.ConnectionError("reset")

    monkeypatch.setattr(Lium, "pod_events", dropped)
    monkeypatch.setattr(Lium, "pod", lambda self, pod_id: {})
    monkeypatch.setattr("lium.cli.describe.command.billed_totals", lambda lium, pods: {})
    result = CliRunner().invoke(cli, ["describe", old_id, "--json"])
    assert result.exit_code == code, result.output
    assert ("pod-old" in result.stdout) is listed


@pytest.mark.parametrize("args", [["bk", "restore-logs", "pod-old"], ["move", "pod-old", "--yes"]])
def test_cli_starts_the_login_on_a_terminal_without_an_api_key(api, monkeypatch, args):
    logins = []

    def login(self, ctx):
        logins.append(1)
        monkeypatch.setenv("LIUM_API_KEY", "test")
        return SimpleNamespace(ok=True)

    monkeypatch.delenv("LIUM_API_KEY")
    monkeypatch.setattr(utils, "is_interactive", lambda: True)
    monkeypatch.setattr("lium.cli.init.actions.SetupApiKeyAction.execute", login)
    monkeypatch.setattr(Lium, "restore_logs", lambda self, pod: [])
    result = CliRunner().invoke(cli, args)
    assert result.exit_code == 0 and logins == [1], result.output


def test_cli_move_and_restore_logs_with_workspace_key(api, monkeypatch, tmp_path):
    monkeypatch.delenv("LIUM_API_KEY")
    monkeypatch.setenv("LIUM_NONINTERACTIVE", "1")
    monkeypatch.setenv("LIUM_WORKSPACE", "research")
    (tmp_path / ".lium").mkdir()
    (tmp_path / ".lium/config.ini").write_text("[workspace.research]\napi_key = team\n")
    monkeypatch.setattr(Lium, "restore_logs", lambda self, pod: [])

    moved = CliRunner().invoke(cli, ["move", "pod-old", "--yes"])
    assert moved.exit_code == 0 and len(api.sent) == 1, moved.output
    api.pods = [{**POD, "id": NEW["id"]}]
    logs = CliRunner().invoke(cli, ["bk", "restore-logs", NEW["id"]])
    assert logs.exit_code == 0 and "No restore logs" in logs.output, logs.output


@pytest.mark.parametrize("command", ["restore-logs", "logs"])
def test_cli_backup_logs_require_a_target_before_login(api, monkeypatch, command):
    monkeypatch.delenv("LIUM_API_KEY")
    monkeypatch.setattr(utils, "is_interactive", lambda: True)
    monkeypatch.setattr(
        "lium.cli.init.actions.SetupApiKeyAction.execute",
        lambda *_: pytest.fail("login before validation"),
    )
    result = CliRunner().invoke(cli, ["bk", command])
    assert result.exit_code == EXIT_CONFIGURATION_ERROR
    assert "specify either a pod ID or use --id" in result.output


def test_cli_restore_hint_follows_only_the_replacement_uuid(api, monkeypatch):
    replacement = "11111111-1111-4111-8111-111111111111"
    api.pods = [{**POD, "local_volume_path": "/old-mount"}]
    api.answers = [_Resp({**NEW, "id": replacement})]
    moved = CliRunner().invoke(cli, ["move", "pod-old", "--yes"])
    assert moved.exit_code == 0, moved.output
    assert "/old-mount" not in moved.output and "restore path" in moved.output
    assert f"lium bk restore-logs {replacement}" in " ".join(moved.output.split())

    checked = []

    def logs(self, pod):
        checked.append(pod.id)
        return []

    # a runner with only an API key and no ssh-keygen must be able to follow the restore
    monkeypatch.setenv("LIUM_SSH_KEY_PATH", "")
    monkeypatch.setattr("lium.cli.init.actions.SetupSshKeyAction.execute", lambda self, ctx: pytest.fail("SSH key set up"))
    monkeypatch.setattr(Lium, "restore_logs", logs)
    api.pods = [{**POD, "id": "pod-other", "pod_name": replacement}, {**POD, "id": replacement}]
    result = CliRunner().invoke(cli, ["bk", "restore-logs", replacement])
    assert result.exit_code == 0 and checked == [replacement], result.output

    api.pods.pop()
    missing = CliRunner().invoke(cli, ["bk", "restore-logs", replacement])
    assert missing.exit_code == EXIT_POD_NOT_FOUND and checked == [replacement]


def test_cli_restore_logs_refuses_a_shared_pod_name(api):
    api.pods = [POD, {**POD, "id": "pod-new"}]
    result = CliRunner().invoke(cli, ["bk", "restore-logs", "train"])
    assert result.exit_code == EXIT_CONFIGURATION_ERROR, result.output
    assert "pod-old, pod-new" in " ".join(result.output.split())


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
    refused = CliRunner().invoke(cli, ["move", "pod-old", "--yes"])
    assert refused.exit_code == EXIT_CONFIGURATION_ERROR and "--empty" in refused.output and not api.sent

    moved = CliRunner().invoke(cli, ["move", "pod-old", "--yes", "--empty"])
    assert moved.exit_code == 0, moved.output
    assert api.sent[0]["allow_empty"] is True


def test_cli_under_lium_output_json_keeps_stdout_for_the_new_pod(api, monkeypatch):
    monkeypatch.setenv("LIUM_OUTPUT", "json")
    moved = CliRunner().invoke(cli, ["move", "pod-old", "--yes"])
    assert moved.exit_code == 0 and json.loads(moved.stdout)["id"] == "pod-new", moved.output

    api.backup = None
    refused = CliRunner().invoke(cli, ["move", "pod-old", "--yes"])
    assert refused.exit_code == EXIT_CONFIGURATION_ERROR and refused.stdout == ""
    assert json.loads(refused.stderr.splitlines()[-1])["error"]["code"] == "confirmation_required"


@pytest.mark.parametrize(
    "answer, exit_code, code",
    [
        ("n\n", EXIT_GENERAL_ERROR, "cancelled"),
        ("", EXIT_CONFIGURATION_ERROR, "confirmation_required"),
        ("y\n", EXIT_API_ERROR, "rent_outcome_unknown"),
    ],
)
@pytest.mark.parametrize("force_color", [False, True])
def test_cli_json_error_after_a_prompt_is_on_its_own_line(
    api, monkeypatch, answer, exit_code, code, force_color
):
    if force_color:  # a captured stderr then counts as a terminal
        monkeypatch.setattr(utils, "_notice_console", utils.ThemedConsole(stderr=True, force_terminal=True))
        monkeypatch.setattr(utils.console, "_force_terminal", True)
    monkeypatch.setattr("lium.cli.ui.is_interactive", lambda: True)
    api.answers = [requests.ConnectionError("reset")]
    result = CliRunner().invoke(cli, ["move", "train", "--json"], input=answer)
    assert result.exit_code == exit_code and result.stdout == "", result.output
    assert len(api.sent) == (1 if answer == "y\n" else 0)
    assert json.loads(result.stderr.splitlines()[-1])["error"]["code"] == code


def test_cli_a_name_of_two_pods_is_refused_and_a_full_id_wins_over_a_name(api):
    api.pods = [{**POD, "id": "pod-other"}, POD]
    refused = CliRunner().invoke(cli, ["move", "train", "--yes"])
    assert refused.exit_code == EXIT_CONFIGURATION_ERROR and not api.sent
    assert "pod-other, pod-old" in " ".join(refused.output.split())

    api.pods = [{**POD, "id": "pod-other", "pod_name": "pod-old"}, POD]
    moved = CliRunner().invoke(cli, ["move", "pod-old", "--yes"])
    assert moved.exit_code == 0 and len(api.sent) == 1, moved.output  # the API double answers only for pod-old


@pytest.mark.parametrize("target", ["train,archive", "train,", "all", "ALL", " train"])
def test_cli_the_target_is_one_whole_name_and_never_a_list(api, monkeypatch, target):
    refused = CliRunner().invoke(cli, ["move", target, "--yes", "--json"])  # the only pod is named train
    assert refused.exit_code == EXIT_POD_NOT_FOUND and refused.stdout == "" and not api.sent
    assert json.loads(refused.stderr.splitlines()[-1])["error"]["code"] == "pod_not_found"

    api.pods = [{**POD, "id": "pod-other"}, {**POD, "pod_name": target}]
    monkeypatch.setattr("lium.cli.ui.is_interactive", lambda: True)
    moved = CliRunner().invoke(cli, ["move", target], input="y\n")
    assert moved.exit_code == 0 and len(api.sent) == 1, moved.output  # the API double answers only for pod-old


LOOK = "price and backup, then decide again"


@pytest.mark.parametrize("status, code, detail, hint, message, new_hint", [
    (409, "price_changed", "The node's price changed. Please retry the rental.", "re-read it and retry.",
     "The node's price changed.", "The pod was not changed. Look at its current " + LOOK),
    (409, "conflict", "The node's tier changed. Please retry the rental.", "It changed; re-read it and retry.",
     "The node's tier changed.", "It changed; re-read it. The pod was not changed. Look at its current " + LOOK),
    (409, "backup_gone", {"code": "backup_gone", "message": "changed", "hint": "Move again with allow_empty=true"},
     "Move again with allow_empty=true", "changed", "The pod was not changed. Look at its current backup, then decide again"),
    (409, "price_changed", {
        "code": "price_changed", "price_per_gpu_hour": 2.52, "hint": "Move again",
        "message": "This node's price changed to $2.52/GPU/hr since it was shown ($2.50). Check the new price and rent again.",
    }, "It asks more now; rent again with the new price, or pick another node.",
     "This node's price changed to $2.52/GPU/hr since it was shown ($2.50). Check the new price.",
     "The pod was not changed. Look at its current " + LOOK),
    (409, "BACKUP_STORAGE_BUSY", {
        "code": "BACKUP_STORAGE_BUSY", "active_operation_id": "op-1", "active_operation_type": "RESTORE",
        "message": "A restore of this backup is already running (started 12:00 UTC). Wait for it to finish or cancel it, "
                   "then rent again, or rent without restoring and restore later.",
    }, "", "A restore of this backup is already running (started 12:00 UTC). Wait for it to finish or cancel it.",
     "The pod was not changed. When that backup or restore has ended, look at the pod's current " + LOOK),
    (400, "own_rent_in_progress",
     "Your earlier request is still being processed. Wait for its result and check your pods before retrying.",
     "Wait for its result and check `lium ps` before retrying.",
     "Your earlier request is still being processed. Wait for its result and check your pods.",
     "Wait for its result and check `lium ps`. The pod was not changed. Look at its current " + LOOK),
    (402, "account_unfunded", "This account has no balance. Top up at https://lium.io/billing, then retry",
     "Add funds on the Billing page, then retry.", "This account has no balance. Top up at https://lium.io/billing (key",
     "Add funds on the Billing page. The pod was not changed. Look at its current " + LOOK),
    (409, "node_unavailable", "This node was just rented as Spot; you can rent it as Spot again in 1 hour.", "Pick another node.",
     "This node was just rented as Spot; you can rent it as Spot again in 1 hour.", "Pick another node."),
])
def test_a_refusal_worded_for_a_rent_never_tells_to_send_the_move_again(
    api, status, code, detail, hint, message, new_hint
):
    text = detail["message"] if isinstance(detail, dict) else detail
    refusal = _Resp({
        "error": {"code": code if isinstance(detail, dict) or code != "price_changed" else "conflict", "message": text,
                  "hint": hint, "request_id": "req-1"},
        "message": detail, "status_code": status, "success": False,
    })
    refusal.ok, refusal.status_code = False, status
    api.answers = [refusal, refusal]
    lium = Lium(Config(api_key="test"))
    with pytest.raises(LiumError) as refused:
        lium.move(next(p for p in lium.ps() if p.id == "pod-old"))
    error = refused.value
    assert message in str(error) and "retry" not in str(error) and "rent again" not in str(error)
    assert (error.code, error.hint, error.request_id) == (code, new_hint, "req-1") and len(api.sent) == 1
    if isinstance(detail, dict):
        # the quote and the running operation stay
        assert error.data == {**{k: v for k, v in detail.items() if k != "hint"}, "message": message}
    api.sent.clear()
    result = CliRunner().invoke(cli, ["move", "pod-old", "--yes", "--json"])
    printed = json.loads(result.stderr.splitlines()[-1])["error"]
    assert (printed["code"], printed["hint"]) == (code, new_hint) and message in printed["message"]
    assert "req-1" in result.stderr and len(api.sent) == 1


@pytest.mark.parametrize("missing", ["0b17236a-7a01-47f4-90e2-2d1ce591aeb3", "0b17236a7a0147f490e22d1ce591aeb3"])
def test_cli_a_missing_uuid_never_moves_the_pod_named_like_it(api, missing):
    api.pods = [{**POD, "pod_name": missing}]
    refused = CliRunner().invoke(cli, ["move", missing, "--yes", "--json"])
    assert refused.exit_code == EXIT_POD_NOT_FOUND and refused.stdout == "" and not api.sent
    assert json.loads(refused.stderr.splitlines()[-1])["error"]["code"] == "pod_not_found"


@pytest.mark.parametrize("typed, pod_id", [
    ("0b17236a7a0147f490e22d1ce591aeb3", "0b17236a-7a01-47f4-90e2-2d1ce591aeb3"),
    ("0B17236A-7A01-47F4-90E2-2D1CE591AEB3", "0b17236a-7a01-47f4-90e2-2d1ce591aeb3"),
    ("11111111111141118111111111111111", "11111111-1111-4111-8111-111111111111"),
])
def test_cli_an_id_without_dashes_or_in_capitals_is_the_pod_with_that_id(api, monkeypatch, typed, pod_id):
    api.pods = [{**POD, "pod_name": typed}, {**POD, "id": pod_id}]
    moved = []
    monkeypatch.setattr(Lium, "move", lambda self, pod, *args, **kwargs: moved.append(pod.id) or {**NEW, "huid": "new"})
    result = CliRunner().invoke(cli, ["move", typed, "--yes", "--json"])
    assert result.exit_code == 0 and moved == [pod_id], result.output


def test_cli_a_row_number_that_is_another_pods_name_is_refused(api, monkeypatch, tmp_path):
    monkeypatch.setattr(utils.config, "config_dir", tmp_path)
    api.pods = [{**POD, "id": "pod-other"}, {**POD, "pod_name": "1"}]
    CliRunner().invoke(cli, ["ps"])
    refused = CliRunner().invoke(cli, ["move", "1", "--yes"])
    assert refused.exit_code == EXIT_CONFIGURATION_ERROR and not api.sent
    assert "'1' names 2 pods" in refused.output and "Pass the full ID" in " ".join(refused.output.split())

    api.pods = [{**POD, "pod_name": "1"}, {**POD, "id": "pod-other"}]  # row 1 and the pod named 1 are one pod
    CliRunner().invoke(cli, ["ps"])
    monkeypatch.setattr("lium.cli.ui.is_interactive", lambda: True)
    moved = CliRunner().invoke(cli, ["move", "1"], input="y\n")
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
    monkeypatch.setattr("lium.cli.ui.is_interactive", lambda: True)
    moved = CliRunner().invoke(cli, ["move", "7"], input="y\n")
    assert moved.exit_code == 0 and len(api.sent) == 1, moved.output


def test_cli_a_number_without_a_listing_never_moves_the_pod_named_like_it(api, monkeypatch, tmp_path):
    monkeypatch.setattr(utils.config, "config_dir", tmp_path)
    api.pods = [{**POD, "pod_name": "1"}]
    refused = CliRunner().invoke(cli, ["move", "1", "--yes", "--json"])
    assert refused.exit_code == EXIT_CONFIGURATION_ERROR and not api.sent, refused.output
    assert json.loads(refused.stderr.splitlines()[-1])["error"]["code"] == "stale_pod_index"

    monkeypatch.setenv("LIUM_NO_POD_INDEX", "1")  # row numbers are off: a number can only be a name
    monkeypatch.setattr("lium.cli.ui.is_interactive", lambda: True)
    moved = CliRunner().invoke(cli, ["move", "1"], input="y\n")
    assert moved.exit_code == 0 and len(api.sent) == 1, moved.output


@pytest.mark.parametrize("target", ["train", generate_huid("pod-old"), "1"])
def test_cli_with_yes_takes_only_the_full_id(api, monkeypatch, tmp_path, target):
    monkeypatch.setattr(utils.config, "config_dir", tmp_path)
    CliRunner().invoke(cli, ["ps"])  # row 1 is the pod named train
    refused = CliRunner().invoke(cli, ["move", target, "--yes", "--json"])
    error = json.loads(refused.stderr.splitlines()[-1])["error"]
    assert refused.exit_code == EXIT_CONFIGURATION_ERROR and error["code"] == "invalid_arguments" and not api.sent
    assert "full pod ID" in error["message"]

    monkeypatch.setattr("lium.cli.ui.is_interactive", lambda: True)
    asked = CliRunner().invoke(cli, ["move", target], input="y\n")  # the question names the pod
    assert asked.exit_code == 0 and len(api.sent) == 1, asked.output


@pytest.mark.parametrize("node", [["--to", "node-b"], []])
def test_cli_a_pod_that_was_already_moved_elsewhere_is_not_reported_as_this_move(api, node):
    api.answers = [_Resp({**NEW, "executor_id": "node-de"})]  # a teammate moved it while this one read the quote
    result = CliRunner().invoke(cli, ["move", "pod-old", *node, "--yes", "--json"])
    envelope = json.loads(result.stderr.splitlines()[-1])
    error = envelope["error"]
    assert result.exit_code == EXIT_API_ERROR and result.stdout == "" and len(api.sent) == 1
    assert (error["code"], envelope["data"]) == ("already_moved", {"id": "pod-new", "executor_id": "node-de"})
    assert "pod-new is on machine node-de" in error["message"] and "do not move again" in error["hint"]


@pytest.mark.parametrize(
    "failure, error",
    [
        (requests.ConnectionError("connection refused"), LiumRentOutcomeUnknownError),
        (LiumError("API error 409: refused", code="conflict"), LiumError),
        (_Resp({**NEW, "executor_id": "node-de"}), LiumError),
    ],
)
@pytest.mark.filterwarnings("error::UserWarning")
def test_a_rental_block_keeps_the_pod_whose_move_failed(
    api, monkeypatch, failure, error, caplog
):
    lium = Lium(Config(api_key="test"))
    (pod,) = lium.ps()
    removed = []
    monkeypatch.setattr(lium, "_rent", lambda **_: {"id": pod.id})
    monkeypatch.setattr(lium, "wait_ready", lambda *_, **__: pod)
    monkeypatch.setattr(lium, "_remove_quietly", removed.append)
    api.answers = [failure, failure, _Resp(NEW)]
    with pytest.raises(error):
        with lium.rental(executor_id="node-dead"):
            lium.move(pod)
    with lium.rental(executor_id="node-dead"):
        with pytest.raises(error):
            lium.move(pod)
    assert removed == []
    assert caplog.text.count("pod-old was not removed") == 2

    with lium.rental(executor_id="node-dead"):
        lium.move(pod)
    assert removed == [{"id": "pod-old"}]


def test_a_move_keeps_the_old_pods_host_key(api):
    lium = Lium(Config(api_key="test"))
    (pod,) = lium.ps()
    pin = client_module.known_hosts_path(pod)
    pin.parent.mkdir(parents=True)
    pin.write_text("pinned key")
    lium.move(pod)
    assert pin.read_text() == "pinned key"
