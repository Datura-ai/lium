"""`lium move` / `Lium.move`: a pod from a dead machine goes to another one with the same GPUs (DAH-8958)."""

import json
import os
import shlex
import signal
import sys
import warnings
from contextlib import redirect_stdout
from io import TextIOWrapper
from pathlib import Path

import pytest
import requests
from click.testing import CliRunner

from lium.cli.cli import cli
from lium.cli.init.actions import SetupSshKeyAction
from lium.cli.utils import EXIT_API_ERROR, EXIT_CONFIGURATION_ERROR, EXIT_PERMISSION_DENIED, EXIT_POD_NOT_FOUND
from lium.sdk import (
    Config, Lium, LiumError, LiumMoveInterruptedError, LiumRateLimitError, LiumRentOutcomeUnknownError, LiumServerError,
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
NEW = {
    "id": "pod-new", "pod_name": "train", "status": "PENDING", "ssh_connect_cmd": "", "executor_id": "node-a",
    "replayed": False,
}
RECOVERY_ID = "22222222-2222-4222-8222-222222222222"


class _Resp:
    headers, text = {}, ""

    def __init__(self, body, status=200):
        self._body = body
        self.status_code, self.ok = status, status < 400

    def json(self):
        return self._body


class _InterruptedResp(_Resp):
    """Ctrl-C after the headers arrived, before the body was read."""

    def json(self):
        raise KeyboardInterrupt


@pytest.fixture
def api(monkeypatch, tmp_path):
    """The API behind `requests.request`: ``sent`` collects the move bodies, ``answers`` scripts the move's replies."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("LIUM_API_KEY", "test")
    monkeypatch.delenv("LIUM_API_API_KEY", raising=False)
    monkeypatch.delenv("LIUM_WORKSPACE", raising=False)

    class Api:
        backup, backup_id, answers, pods = "2026-01-02T00:00:00", "backup-1", [_Resp(NEW)], [POD]
        preview = None
        workspace = {"id": "ws-1", "name": "research", "role": "owner"}

    state = Api()
    state.sent = []

    def request(method, url, **kwargs):
        if url.endswith("/move-targets"):
            if state.preview is not None:
                return state.preview
            return _Resp({
                "pod_id": "pod-old", "targets": TARGETS, "backup_completed_at": state.backup,
                "backup_id": state.backup and state.backup_id,
            })
        if url.endswith("/pods/pod-old/move/v2"):
            state.move_headers = kwargs["headers"]
            state.sent.append(kwargs["json"])
            answer = state.answers[len(state.sent) - 1]
            if isinstance(answer, BaseException):
                raise answer
            return answer
        if method == "POST" and url.endswith(f"/pods/{RECOVERY_ID}/restore"):
            state.restored = kwargs["json"]
            state.restore_key = kwargs["headers"]["X-API-KEY"]
            return _Resp({})
        if url.endswith(f"/pods/{RECOVERY_ID}/restore-logs"):
            state.log_headers = kwargs["headers"]
            return _Resp([])
        if url.endswith("/users/me"):
            # like the server: a workspace's key names its workspace; without one, a server without workspaces
            return _Resp({"workspace": state.workspace} if kwargs["headers"]["X-API-KEY"] == "workspace-owner" else {})
        assert method == "GET" and url.endswith("/pods"), (method, url)
        return _Resp(state.pods)

    monkeypatch.setattr(client_module.requests, "request", request)
    return state


def test_a_move_asks_for_the_cheapest_machine_at_its_listed_price(api):
    dearer = {**TARGETS[1], "price_per_gpu": 2.504, "hourly_price": 2.50}
    tied = {**TARGETS[0], "executor_id": "node-c"}
    api.preview = _Resp({"targets": [dearer, TARGETS[0], tied], "backup_id": api.backup_id})
    lium = Lium(Config(api_key="test"))
    (pod,) = lium.ps()
    assert pod.node_offline is True

    new = lium.move(pod)

    assert (new["id"], new["name"], new["status"], new["ssh_cmd"]) == ("pod-new", "train", "PENDING", None)
    assert api.sent == [{
        "executor_id": "node-a", "expected_price_per_gpu_hour": 2.5, "allow_empty": False,
        "backup_id": "backup-1", "move_on_failed_start": False,
    }]


def test_restore_uses_the_saved_backup_id_from_the_move_preview(api):
    lium = Lium(Config(api_key="test"))
    (old,) = lium.ps()
    backup_id = lium.move_targets(old)["backup_id"]
    lium.move(old, expected_backup_id=backup_id)
    api.pods = [{**POD, "id": RECOVERY_ID, "node_offline": False}]
    owner = Lium(Config(api_key="workspace-owner"))
    (running,) = owner.ps()
    owner.restore(running, backup_id=backup_id, restore_path="/root/recovery")
    assert api.restored["backup_id"] == api.sent[0]["backup_id"] == "backup-1"
    assert api.restore_key == "workspace-owner" and api.restored["restore_path"] == "/root/recovery"


def test_cli_restore_uses_the_destination_uuid_for_restore_and_progress(api):
    api.pods = [{**POD, "pod_name": RECOVERY_ID}, {**POD, "id": RECOVERY_ID, "node_offline": False}]
    args = ["bk", "restore", RECOVERY_ID, "--id", "backup-1", "--yes"]
    restored = CliRunner().invoke(cli, args)
    assert restored.exit_code == 0, restored.output
    assert f"lium bk restore-logs {RECOVERY_ID}" in restored.output

    api.pods.pop()
    missing = CliRunner().invoke(cli, args)
    assert missing.exit_code == EXIT_POD_NOT_FOUND


@pytest.mark.parametrize("workspace_only", [True, False])
def test_cli_restore_from_move_preview_needs_only_an_api_key(api, monkeypatch, tmp_path, workspace_only):
    if workspace_only:
        monkeypatch.delenv("LIUM_API_KEY")
        (tmp_path / ".lium").mkdir()
        (tmp_path / ".lium" / "config.ini").write_text(
            "[workspaces]\nactive = research\n[workspace.research]\nid = ws-1\napi_key = workspace-owner\n"
        )
    monkeypatch.setenv("LIUM_SSH_KEY_PATH", "")
    monkeypatch.setattr("lium.cli.init.actions.SetupSshKeyAction.execute", lambda *_: pytest.fail("SSH setup"))
    api.backup_id = "11111111-1111-4111-8111-111111111111"
    moved = CliRunner().invoke(cli, ["move", "pod-old", "--yes", "--json"])
    assert moved.exit_code == 0, moved.output
    command = next(line for line in moved.stderr.splitlines() if line.startswith("lium bk restore "))
    command = command.replace("$POD_ID", RECOVERY_ID).replace("$RESTORE_PATH", "/root/saved files")
    api.pods = [{**POD, "id": RECOVERY_ID, "node_offline": False}]
    restored = CliRunner().invoke(cli, [*shlex.split(command)[1:], "--yes"])
    assert restored.exit_code == 0, restored.output
    assert api.restore_key == ("workspace-owner" if workspace_only else "test")
    assert api.restored == {"backup_id": api.backup_id, "restore_path": "/root/saved files"}
    logs = CliRunner().invoke(cli, ["bk", "restore-logs", RECOVERY_ID])
    assert logs.exit_code == 0, logs.output


@pytest.mark.parametrize("named_by", ["flag", "environment"])
@pytest.mark.parametrize("interrupted", [False, True])
def test_cli_printed_commands_keep_the_named_workspace(api, monkeypatch, tmp_path, named_by, interrupted):
    def shell(*args, workspace=None):  # each call a fresh shell: the CLI itself exports LIUM_WORKSPACE
        return CliRunner().invoke(cli, args, env={"LIUM_WORKSPACE": workspace})

    def release(self, pod):
        if interrupted:
            raise KeyboardInterrupt

    name = "research team with a name longer than one terminal line of 80 characters"
    api.workspace = {**api.workspace, "name": name}
    monkeypatch.delenv("LIUM_API_KEY")
    monkeypatch.setenv("LIUM_SESSION_TOKEN", "member-session")
    (tmp_path / ".lium").mkdir()
    (tmp_path / ".lium" / "config.ini").write_text(f"[workspace.{name}]\nid = ws-1\napi_key = workspace-owner\n")
    monkeypatch.setattr(Lium, "_release_ssh", release)
    api.answers = [_Resp({**NEW, "id": RECOVERY_ID})]
    if named_by == "flag":
        moved = shell("--workspace", name, "move", "pod-old", "--yes")
    else:
        moved = shell("move", "pod-old", "--yes", workspace=name)
    assert moved.exit_code == (EXIT_API_ERROR if interrupted else 0), moved.output
    run = f"lium --workspace '{name}' "
    lines, text = moved.output.splitlines(), " ".join(moved.output.split())
    assert f"{run}describe pod-old --json" in lines
    assert f'{run}bk restore "$POD_ID" --id backup-1 --to "$RESTORE_PATH"' in lines
    assert f"{run}bk restore-logs {RECOVERY_ID}" in text and f"'{run}ps'" in text

    api.pods = [{**POD, "id": RECOVERY_ID, "node_offline": False}]
    assert shell("bk", "restore-logs", RECOVERY_ID).exit_code == EXIT_CONFIGURATION_ERROR  # no key without the name
    monkeypatch.setenv("LIUM_SSH_KEY_PATH", "")
    monkeypatch.setattr(SetupSshKeyAction, "execute", lambda *_: pytest.fail("ps needs no SSH key"))
    listed = shell(*shlex.split(f"{run}ps")[1:], "--json")
    assert listed.exit_code == 0 and RECOVERY_ID in listed.output, listed.output
    logs = shell(*shlex.split(f"{run}bk restore-logs {RECOVERY_ID}")[1:])
    assert logs.exit_code == 0, logs.output
    for headers in (api.move_headers, api.log_headers):
        assert headers["X-API-KEY"] == "workspace-owner" and "Authorization" not in headers
    restored = shell(*shlex.split(f"{run}bk restore {RECOVERY_ID} --id backup-1 --to /root/saved --yes")[1:])
    assert restored.exit_code == 0 and api.restore_key == "workspace-owner", restored.output
    assert f"{run}bk restore-logs {RECOVERY_ID}" in restored.output.splitlines()


@pytest.mark.parametrize("target, reply, command", [
    ("train", None, "ps --json"),
    ("pod-old", _Resp({"error": {"code": "pod_not_found", "hint": "`lium ps` lists yours"}}, 404), "ps"),
    ("pod-old", _Resp({"error": {"code": "conflict"}}, 409), "ps"),
    ("pod-old", _Resp({"error": {"code": "own_rent_in_progress"}}, 400), "ps"),
    ("pod-old", _Resp({**NEW, "replayed": True}), "ps"),
])
def test_cli_move_refusal_hints_keep_the_named_workspace(api, tmp_path, target, reply, command):
    (tmp_path / ".lium").mkdir()
    (tmp_path / ".lium" / "config.ini").write_text("[workspace.research]\nid = ws-1\napi_key = workspace-owner\n")
    api.answers = [reply]
    args = ["--workspace", "research", "move", target, "--yes", "--json"]
    result = CliRunner().invoke(cli, args, env={"LIUM_WORKSPACE": None})
    error = json.loads(result.stderr.splitlines()[-1])["error"]
    assert f"lium --workspace research {command}" in error["hint"]


def test_cli_describe_checks_the_old_pods_history_by_id(api, monkeypatch):
    old_id = "33333333-3333-4333-8333-333333333333"
    api.pods = [{**POD, "id": "pod-new", "pod_name": old_id, "node_offline": False}]

    def history(self, pod_id):
        assert pod_id == old_id
        return [{"to_status": "DELETED", "reason": "user_initiated"}] if self.config.api_key == "account-read" else []

    monkeypatch.setattr(Lium, "pod_events", history)
    args = ["describe", old_id, "--json"]
    assert CliRunner().invoke(cli, args).exit_code == EXIT_POD_NOT_FOUND
    monkeypatch.setenv("LIUM_API_KEY", "account-read")
    result = CliRunner().invoke(cli, args)
    assert result.exit_code == 0, result.output
    event = json.loads(result.stdout)["last_event"]
    assert (event["to_status"], event["reason"]) == ("DELETED", "user_initiated")


@pytest.mark.parametrize("answer", [{**NEW, "executor_id": "node-b"}, {**NEW, "replayed": True}])
def test_already_moved_names_the_new_pod_and_its_machine(api, answer):
    api.answers = [_Resp(answer)]
    lium = Lium(Config(api_key="test"))
    (pod,) = lium.ps()
    with pytest.raises(LiumError) as moved:
        lium.move(pod, "node-a")
    assert len(api.sent) == 1 and moved.value.code == "already_moved"
    assert moved.value.data == {"id": "pod-new", "executor_id": answer["executor_id"]}


@pytest.mark.parametrize(
    "lost, support", [
        (requests.ConnectionError("reset"), "with pod ID pod-old"),
        (LiumServerError("bad gateway", request_id="req-1"), "with pod ID pod-old and request ID req-1"),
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


@pytest.mark.parametrize("reply, data", [
    (_Resp({"message": "Move in progress", "error": {"code": "rent_outcome_unknown"}}, 409), {"request_id": "req-1"}),
    (_Resp({"id": "pod-new", "executor_id": "node-a"}), {"request_id": "req-1", "id": "pod-new"}),
    (_InterruptedResp(NEW), {"request_id": "req-1"}),
])
def test_cli_an_unconfirmed_move_keeps_the_ids_from_the_api(api, reply, data):
    reply.headers = {"X-Request-Id": "req-1"}
    api.answers = [reply]
    result = CliRunner().invoke(cli, ["move", "pod-old", "--yes", "--json"])
    assert result.exit_code == EXIT_API_ERROR and len(api.sent) == 1
    failure = json.loads(result.stderr.splitlines()[-1])
    assert failure["error"]["code"] == "rent_outcome_unknown" and failure["data"] == data
    assert "Remove no pod and do not move it again" in failure["error"]["hint"]


def test_a_rate_limited_move_is_a_refusal_and_is_not_sent_again(api):
    api.answers = [LiumRateLimitError("Rate limit exceeded"), LiumServerError("bad gateway")]
    lium = Lium(Config(api_key="test"))
    (pod,) = lium.ps()
    with pytest.raises(LiumRateLimitError) as refused:
        lium.move(pod)
    assert len(api.sent) == 1 and "decide again" in refused.value.hint


@pytest.mark.parametrize("status, code, message, shown", [
    (409, "conflict", "The node's price changed. Please retry the rental.", "The node's price changed."),
    (409, "conflict", "This pod is already being deleted.", "This pod is already being deleted."),
    (400, "own_rent_in_progress", "Your earlier request to rent this node is still being processed. Wait for its "
     "result and check your pods before retrying.",
     "Your earlier request to rent this node is still being processed. Wait for its result and check your pods."),
    (400, "node_rent_in_progress", "Another rental is already in progress on this node. Try again later.",
     "Another rental is already in progress on this node."),
    (400, "node_unavailable", "The validator that manages this node is not connected right now. Try again in a minute "
     "or pick another node.", "The validator that manages this node is not connected right now."),
])
def test_a_refused_move_never_says_retry(api, status, code, message, shown):
    api.answers = [_Resp({"message": message, "error": {"code": code, "hint": "Re-read it and retry."}}, status)]
    lium = Lium(Config(api_key="test"))
    (pod,) = lium.ps()
    with pytest.raises(LiumError) as refused:
        lium.move(pod)
    assert str(refused.value) == f"API error {status}: {shown}"
    assert "retry" not in refused.value.hint and "decide again" in refused.value.hint
    assert "lium ps" in refused.value.hint and "not changed" not in refused.value.hint


LOOK_AGAIN = "Look at the current target, price and backup, then decide again"
NEW_DRIVER = "The node's driver is too old for this image; rent a node with a newer driver."


@pytest.mark.parametrize("image", ["example/retry", "retry:latest", "retry"])
def test_a_move_refusal_keeps_the_image_name_but_not_the_retry_advice(api, image):
    message = f"Image {image} not found in its registry."
    error = {"code": "image_not_found", "hint": f"Check the image {image} and retry."}
    api.answers = [_Resp({"message": message, "error": error}, 400)]
    result = CliRunner().invoke(cli, ["move", "pod-old", "--yes", "--json"])
    refused = json.loads(result.stderr.splitlines()[-1])["error"]
    assert refused["message"] == f"API error 400: {message}"
    assert refused["hint"] == f"Check the image {image}. {LOOK_AGAIN}"


@pytest.mark.parametrize("code, message, hint, shown", [
    ("image_registry_credentials_refused", "The registry refused the Docker credential.",
     "The registry refused the saved login; update the registry login (a token may have expired) and rent again.",
     f"The registry refused the saved login; update the registry login (a token may have expired). {LOOK_AGAIN}"),
    ("image_not_found", "The image does not exist.", "Fix the image name or tag and rent again, or pick another template.",
     f"Fix the image name or tag. {LOOK_AGAIN}"),
    ("bad_request", "This pod has no saved SSH key.", "Fix the input and retry.", f"Fix the input. {LOOK_AGAIN}"),
    ("not_known_here", "The move was refused. Try again later.", None, LOOK_AGAIN),
    ("image_needs_newer_driver", "The driver is too old.", NEW_DRIVER, NEW_DRIVER),  # no repeat advice: unchanged
])
def test_any_other_refusal_keeps_its_own_advice_without_the_repeat(api, code, message, hint, shown):
    api.answers = [_Resp({"message": message, "error": {"code": code, "hint": hint}}, 400)]
    lium = Lium(Config(api_key="test"))
    (pod,) = lium.ps()
    with pytest.raises(LiumError) as refused:
        lium.move(pod)
    assert len(api.sent) == 1 and refused.value.code == code and refused.value.hint == shown
    assert "again" not in str(refused.value)


@pytest.mark.parametrize("status, code, funding", [
    (402, "account_unfunded", "Add funds with 'lium topup' or 'lium fund', or on the Billing page"),
    (403, "insufficient_balance", "Ask the billing owner to top up"),
])
def test_cli_an_unfunded_move_needs_a_fresh_preview_and_approval(api, status, code, funding):
    message = "This account has no balance. Top up on the Billing page, then retry."
    refusal = {"code": code, "hint": f"{funding}, then retry.", "request_id": "req-1"}
    api.answers = [_Resp({"message": message, "error": refusal}, status)]
    result = CliRunner().invoke(cli, ["move", "pod-old", "--yes", "--json"])
    assert result.exit_code == EXIT_PERMISSION_DENIED and len(api.sent) == 1
    assert api.sent[0]["backup_id"] == "backup-1"
    failure = json.loads(result.stderr.splitlines()[-1])
    error = failure["error"]
    assert error["code"] == code and failure["data"]["request_id"] == "req-1"
    assert "retry" not in (error["message"] + error["hint"]).lower()
    assert funding in error["hint"]
    assert "target, price and backup without --yes" in error["hint"] and "fresh approval" in error["hint"]


def test_cli_a_changed_target_needs_a_fresh_preview_and_approval(api):
    machine = {**TARGETS[0], "tier": "secure", "price_per_gpu": 2.0, "hourly_price": 2.0}
    api.preview = _Resp({"targets": [machine], "backup_completed_at": api.backup, "backup_id": api.backup_id})
    code = "node_rented_in_other_mode"
    api.answers = [_Resp({"message": "The node is rented in another mode.", "error": {"code": code}}, 409)]
    refused = CliRunner().invoke(cli, ["move", "pod-old", "--yes", "--json"])
    error = json.loads(refused.stderr.splitlines()[-1])["error"]
    assert refused.exit_code == EXIT_API_ERROR and error["code"] == code
    assert "retry" not in error["hint"].lower() and "fresh approval" in error["hint"]
    assert "target, price and backup without --yes" in error["hint"] and len(api.sent) == 1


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


def test_cli_moves_nothing_when_the_tier_changes_during_confirmation(api, monkeypatch):
    def preview(tier):
        return _Resp({"targets": [{**TARGETS[0], "tier": tier}], "backup_completed_at": api.backup, "backup_id": "backup-1"})

    def answer(*args, **kwargs):
        api.preview = preview("spot")
        return True

    api.preview = preview("secure")
    monkeypatch.setattr("lium.cli.ui.confirm", answer)
    result = CliRunner().invoke(cli, ["move", "train", "--json"])
    assert json.loads(result.stderr.splitlines()[-1])["error"]["code"] == "conflict" and not api.sent

    api.preview = preview("secure")
    moved = CliRunner().invoke(cli, ["move", "pod-old", "--yes", "--json"])
    assert moved.exit_code == 0 and api.sent[0]["expected_tier"] == "secure", moved.output


@pytest.mark.parametrize("status, offline, action", [
    ("RUNNING", True, "Replace node if available"),
    ("REBOOT_FAILED", False, "reboot the pod again"),
    ("STOPPED", False, (
        "If the pod stopped for low balance, top up and reboot it during the disk grace period if the node still has enough "
        "free GPUs. Files on its local volume are kept, its other local files are gone."
    )),
])
def test_cli_cluster_member_points_to_portal_recovery(api, status, offline, action):
    api.pods = [{
        **POD, "cluster_id": "cluster-1", "status": status, "node_offline": offline, "node_runtime_down": False,
    }]
    api.preview = _Resp({"message": "Cannot move a cluster member.", "error": {"code": "conflict"}}, 409)
    help_text = " ".join(CliRunner().invoke(cli, ["move", "--help"]).output.split())
    assert "Replace node if available" in help_text and "Reboot" in help_text
    result = CliRunner().invoke(cli, ["move", "pod-old", "--yes", "--json"])
    error = json.loads(result.stderr.splitlines()[-1])["error"]
    assert result.exit_code == EXIT_API_ERROR and error["code"] == "conflict" and not api.sent
    assert action in error["hint"] and "cluster bar" in error["hint"]
    if status == "STOPPED":
        assert error["hint"].startswith(action) and action in help_text


@pytest.mark.parametrize("missing_route", [False, True])
def test_an_unsupported_preview_stops_sdk_and_cli_before_the_move(api, monkeypatch, missing_route):
    request = client_module.requests.request

    def legacy(method, url, **kwargs):
        if url.endswith("/move-targets"):
            if missing_route:
                return _Resp({"detail": "Not Found"}, 404)
            return _Resp({"targets": TARGETS, "backup_completed_at": api.backup})
        return request(method, url, **kwargs)

    monkeypatch.setattr(client_module.requests, "request", legacy)
    lium = Lium(Config(api_key="test"))
    (pod,) = lium.ps()
    with pytest.raises(LiumError) as refused:
        lium.move(pod)
    assert refused.value.code == "move_unavailable"

    result = CliRunner().invoke(cli, ["move", "pod-old", "--yes", "--json"])
    error = json.loads(result.stderr.splitlines()[-1])["error"]
    assert error["code"] == "move_unavailable" and error["exit_code"] == EXIT_API_ERROR
    assert not api.sent


@pytest.mark.parametrize("body, code", [
    ({"detail": "Not Found"}, "move_unavailable"),
    ({"message": "Not Found", "error": {"code": "not_found"}}, "move_unavailable"),
    ({"success": False, "status_code": 404, "message": "Not Found", "request_id": "req-1",
      "error": {"code": "route_not_found", "message": "Not Found", "hint": None, "request_id": "req-1"}},
     "move_unavailable"),
    ({"message": "Not Found.", "error": {"code": "route_not_found"}}, "route_not_found"),
    ({"message": "Not Found", "error": {"code": "pod_not_found"}}, "pod_not_found"),
    ({"detail": "Node not found"}, "not_found"),
    ({"detail": "Template not found"}, "not_found"),
])
def test_cli_only_a_missing_move_route_gives_the_portal_hint(api, body, code):
    missing = _Resp(body, 404)
    missing.headers = {"X-Request-Id": "req-1"}
    api.answers = [missing]
    result = CliRunner().invoke(cli, ["move", "pod-old", "--yes", "--json"])
    assert result.exit_code == EXIT_API_ERROR and len(api.sent) == 1
    failure = json.loads(result.stderr.splitlines()[-1])
    assert failure["error"]["code"] == code and failure["data"]["request_id"] == "req-1"
    assert failure["error"]["hint"].startswith("Move it on its page") == (code == "move_unavailable")
    assert ("bare metal" in failure["error"]["hint"]) == (code == "move_unavailable")
    assert "retry" not in failure["error"]["hint"].lower()
    if code in ("not_found", "route_not_found"):  # no hint from the API: ours, and not the shared "retry"
        assert failure["error"]["hint"] == client_module.MOVE_APPROVAL_HINT


@pytest.mark.parametrize("answer, code", [
    (_Resp({"detail": "Bad move"}, 400), "lium_error"),
    (KeyError("a bug"), "unexpected_error"),
])
def test_cli_a_failed_move_without_a_hint_never_says_run_it_again(api, answer, code):
    api.answers = [answer]
    result = CliRunner().invoke(cli, ["move", "pod-old", "--yes", "--json"])
    error = json.loads(result.stderr.splitlines()[-1])["error"]
    assert error["code"] == code and error["hint"] == client_module.MOVE_APPROVAL_HINT


@pytest.mark.parametrize("when", ["unchecked", "handoff", "ssh", "return", "sdk_return"])
def test_ctrl_c_after_the_answer_names_the_new_pod(api, monkeypatch, when):
    def interrupted(self, pod):
        raise KeyboardInterrupt

    def interrupt_after_validation(frame, event, arg):
        if frame.f_code is Lium.move.__code__ or (when != "return" and frame.f_code.co_name == "submit_move"):
            if when in ("return", "sdk_return"):
                if event == "return" and arg is not None:
                    raise KeyboardInterrupt
            elif event == "line" and frame.f_locals.get("candidate_id" if when == "unchecked" else "confirmed_id"):
                raise KeyboardInterrupt
            return interrupt_after_validation

    # "unchecked": an earlier move's pod on the same machine, before `replayed` was read
    confirmed = _Resp({**NEW, "replayed": when == "unchecked"})
    confirmed.headers = {"X-Request-Id": "req-1"}
    api.answers = [confirmed]
    previous = sys.gettrace()
    try:
        if when != "ssh":
            sys.settrace(interrupt_after_validation)
        else:
            monkeypatch.setattr(Lium, "_release_ssh", interrupted)
        if when == "sdk_return":
            lium = Lium(Config(api_key="test"))
            (pod,) = lium.ps()
            with pytest.raises(KeyboardInterrupt) as stopped:
                lium.move(pod)
            error = stopped.value
            assert isinstance(error, LiumMoveInterruptedError) and error.code == "move_interrupted"
            assert (error.pod_id, error.request_id, error.executor_id) == ("pod-new", "req-1", "node-a")
            assert len(api.sent) == 1
            return
        result = CliRunner().invoke(cli, ["move", "pod-old", "--yes", "--json"])
    finally:
        sys.settrace(previous)
    assert result.exit_code == EXIT_API_ERROR, result.output
    failure = json.loads(result.stderr.splitlines()[-1])
    assert failure["error"]["code"] == ("rent_outcome_unknown" if when == "unchecked" else "move_interrupted")
    assert "pod-new" in failure["error"]["message"]
    assert failure["data"] == {"id": "pod-new", "request_id": "req-1"} and len(api.sent) == 1


def test_sdk_receipt_survives_sigint_at_move_return(api):
    def interrupt(frame, event, arg):
        if frame.f_code is Lium.move.__code__:
            if event == "return" and arg is not None:
                signal.raise_signal(signal.SIGINT)
            return interrupt

    lium = Lium(Config(api_key="test"))
    (pod,) = lium.ps()
    api.answers[0].headers = {"X-Request-Id": "req-1"}
    receipt = {}
    previous = sys.gettrace()
    try:
        sys.settrace(interrupt)
        with pytest.raises(KeyboardInterrupt):
            lium.move(pod, receipt=receipt)
    finally:
        sys.settrace(previous)
    assert len(api.sent) == 1 and receipt == {"pod_id": "pod-new", "request_id": "req-1"}


@pytest.mark.parametrize("flags", [[], ["--json"]])
def test_cli_closed_pipe_after_confirmation_keeps_the_new_pod_id(api, monkeypatch, capsys, flags):
    monkeypatch.setenv("FORCE_COLOR", "1")
    monkeypatch.setenv("TERM", "xterm-256color")
    read, write = os.pipe()
    with os.fdopen(read, "rb") as reader, os.fdopen(write, "wb", buffering=0) as writer:
        monkeypatch.setattr(Lium, "_release_ssh", lambda *_: reader.close())
        with redirect_stdout(TextIOWrapper(writer, write_through=True)), pytest.raises(SystemExit) as stopped:
            cli(["move", "pod-old", "--yes", *flags])
    assert stopped.value.code == EXIT_API_ERROR and len(api.sent) == 1
    error = capsys.readouterr().err
    if flags:
        failure = json.loads(error.splitlines()[-1])
        assert failure["error"]["code"] == "move_interrupted" and failure["data"]["id"] == "pod-new"
    else:
        assert "pod-new" in error and "Do not repeat the move" in error


def test_cli_moves_to_the_named_machine_and_prints_json(api):
    api.answers = [_Resp({**NEW, "executor_id": "node-b"})]
    result = CliRunner().invoke(cli, ["move", "pod-old", "--to", "node-b", "--yes", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["id"] == "pod-new"
    assert api.move_headers["X-Source"] == "cli"  # what `lium audit --source cli` finds
    assert "$3.00/h (this pod: $2.00/h)" in result.stderr
    assert "\nlium describe pod-old --json\n" in result.stderr
    preview = " ".join(result.stderr.split())
    assert "If history is unavailable (including pod_not_found)" in preview
    assert "check with an account-wide read key in the original workspace or ask support before writing" in preview
    assert "a running pod in the original workspace" in preview
    assert "an API key with access to both the backup and the pod" in preview
    assert "Set POD_ID to the destination pod's full ID and RESTORE_PATH to" in preview
    assert "a new or empty directory inside the destination pod's local volume" in preview
    assert '\nlium bk restore "$POD_ID" --id backup-1 --to "$RESTORE_PATH"\n' in result.stderr
    assert api.sent == [{
        "executor_id": "node-b", "expected_price_per_gpu_hour": 3.0, "allow_empty": False,
        "backup_id": "backup-1", "move_on_failed_start": False,
    }]


def test_cli_without_a_backup_needs_empty(api):
    api.backup = None
    refused = CliRunner().invoke(cli, ["move", "pod-old", "--yes"])
    assert refused.exit_code == EXIT_CONFIGURATION_ERROR and "--empty" in refused.output and not api.sent


def test_cli_empty_move_prints_the_new_pod_id_for_cleanup(api, monkeypatch):
    api.backup = None
    replacement = {**NEW, "id": RECOVERY_ID}
    api.answers = [_Resp(replacement)]
    moved = CliRunner().invoke(cli, ["move", "pod-old", "--yes", "--empty"])
    assert moved.exit_code == 0, moved.output
    assert api.sent[0]["allow_empty"] is True
    huid = generate_huid(RECOVERY_ID)
    assert f"{RECOVERY_ID} ({huid})" in moved.stdout
    assert "bk restore-logs" not in moved.stdout

    api.pods = [{**POD, "id": "pod-other", "pod_name": huid}, replacement]
    removed = []
    monkeypatch.setattr(Lium, "rm", lambda self, pod: removed.append(pod.id))
    cleanup = CliRunner().invoke(cli, ["rm", RECOVERY_ID, "--yes"])
    assert cleanup.exit_code == 0 and removed == [RECOVERY_ID], cleanup.output

    # a pod whose name is that ID, listed first: the printed command never takes it, also when the new pod is gone
    assert f"\nlium rm --id {RECOVERY_ID}\n" in moved.stdout
    namesake = {**POD, "id": "pod-other", "pod_name": RECOVERY_ID}
    for pods, gone, code in [([namesake, replacement], [RECOVERY_ID], 0), ([namesake], [], EXIT_POD_NOT_FOUND)]:
        api.pods = pods
        removed.clear()
        cleanup = CliRunner().invoke(cli, ["rm", "--id", RECOVERY_ID, "--yes"])
        assert cleanup.exit_code == code and removed == gone, cleanup.output
    both = CliRunner().invoke(cli, ["rm", "--id", RECOVERY_ID, "--all", "--yes"])
    assert both.exit_code == EXIT_CONFIGURATION_ERROR and removed == []
    by_name = CliRunner().invoke(cli, ["rm", RECOVERY_ID, "--yes"])
    assert by_name.exit_code == 0 and removed == ["pod-other"], by_name.output


def test_agent_cleanup_trap_removes_only_the_moved_pod(api, monkeypatch):
    guide = (Path(__file__).parents[1] / "docs" / "agents.md").read_text()
    (trap,) = {line for line in guide.splitlines() if line.startswith("trap 'lium rm ")}
    replacement = {**NEW, "id": RECOVERY_ID}
    api.answers = [_Resp(replacement)]
    moved = CliRunner().invoke(cli, ["move", "pod-old", "--yes", "--json"])
    assert moved.exit_code == 0, moved.output
    pod_id = json.loads(moved.stdout)["id"]
    api.pods = [{**POD, "id": "pod-other", "pod_name": pod_id}, {**replacement, "status": "RUNNING"}]
    removed = []
    monkeypatch.setattr(Lium, "rm", lambda self, pod: removed.append(pod.id))
    command = shlex.split(trap)[1].split(">")[0].replace("$POD_ID", pod_id)
    cleanup = CliRunner().invoke(cli, shlex.split(command)[1:])
    assert cleanup.exit_code == 0 and removed == [pod_id], cleanup.output


def test_cli_a_pod_without_a_template_is_sent_to_a_new_pod_and_its_backup(api):
    message = "Pod has no template to recreate from. Switch to a valid template before rebooting."
    api.answers = [_Resp({"message": message, "error": {"code": "bad_request"}}, 400)]
    result = CliRunner().invoke(cli, ["move", "pod-old", "--yes", "--json"])
    error = json.loads(result.stderr.splitlines()[-1])["error"]
    assert result.exit_code == EXIT_API_ERROR and len(api.sent) == 1
    assert "Keep it" in error["hint"] and "lium up --dockerfile" in error["hint"] and "lium bk restore" in error["hint"]


def test_cli_an_empty_move_needs_a_fresh_preview_and_approval(api):
    api.pods = [{**POD, "gpu_count": "8"}]
    for hourly_price, flags in [(16.0, ["--yes"]), (20.0, [])]:
        machine = {**TARGETS[0], "gpu_count": 8, "price_per_gpu": hourly_price / 8, "hourly_price": hourly_price}
        api.preview = _Resp({"targets": [machine], "backup_completed_at": None, "backup_id": None})
        result = CliRunner().invoke(cli, ["move", "pod-old", "--json", *flags], env={"LIUM_NONINTERACTIVE": "1"})
        error = json.loads(result.stderr.splitlines()[-1])["error"]
        assert result.exit_code == EXIT_CONFIGURATION_ERROR and error["code"] == "confirmation_required"
        assert f"Price: ${hourly_price:.2f}/h" in result.stderr and not api.sent
        assert "target, price and backup without --yes" in error["hint"]
        assert "fresh approval" in error["hint"] and "--empty" in error["hint"]
        assert "Files outside attached volumes will be lost" in error["hint"]


def test_cli_a_name_of_two_pods_is_refused_and_a_full_id_wins_over_a_name(api):
    api.pods = [{**POD, "id": "pod-other"}, POD]
    refused = CliRunner().invoke(cli, ["move", "train", "--yes"])
    assert refused.exit_code == EXIT_CONFIGURATION_ERROR and not api.sent
    assert "pod-other, pod-old" in " ".join(refused.output.split())

    api.pods = [{**POD, "id": "pod-other", "pod_name": "pod-old"}, POD]
    moved = CliRunner().invoke(cli, ["move", "pod-old", "--yes"])
    assert moved.exit_code == 0 and len(api.sent) == 1, moved.output  # the API double answers only for pod-old


@pytest.mark.parametrize("route, answered", [("/pods", 0), ("/move-targets", 0), ("/move-targets", 1)])
def test_no_answer_to_a_look_asks_for_a_new_preview_not_a_repeat(api, monkeypatch, route, answered):
    answer, looks = client_module.requests.request, []

    def request(method, url, **kwargs):
        if url.endswith(route):
            looks.append(url)
            if len(looks) > answered:  # every later look, the SDK's repeats too, times out
                raise requests.ReadTimeout("no answer")
        return answer(method, url, **kwargs)

    monkeypatch.setattr(client_module.requests, "request", request)
    monkeypatch.setattr(client_module.time, "sleep", lambda _: None)
    refused = CliRunner().invoke(cli, ["move", "pod-old", "--yes", "--json"])
    error = json.loads(refused.stderr.splitlines()[-1])["error"]
    assert refused.exit_code == EXIT_API_ERROR and error["code"] == "api_timeout" and not api.sent
    assert "Nothing was moved" in error["message"] and "retry" not in error["hint"]
    assert "price and backup without --yes" in error["hint"] and "fresh approval" in error["hint"]


@pytest.mark.parametrize("me, code", [
    (requests.ReadTimeout("no answer"), "workspace_unverified"),
    (_Resp({"error": {"code": "rate_limited", "message": "Too many requests. Retry in 5 s."}}, 429), "workspace_unverified"),
    (_Resp({}), "workspace_unverified"),
    (_Resp({"workspace": {"id": "ws-2", "name": "ops", "role": "owner"}}), "workspace_mismatch"),
])
def test_cli_an_unchecked_workspace_asks_for_a_new_preview_not_a_repeat(api, monkeypatch, tmp_path, me, code):
    (tmp_path / ".lium").mkdir()
    (tmp_path / ".lium" / "config.ini").write_text(
        "[workspaces]\nactive = research\n[workspace.research]\nid = ws-1\napi_key = workspace-owner\n"
    )
    monkeypatch.delenv("LIUM_API_KEY")
    answer = client_module.requests.request

    def request(method, url, **kwargs):
        if not url.endswith("/users/me"):
            return answer(method, url, **kwargs)
        if isinstance(me, Exception):
            raise me
        return me

    monkeypatch.setattr(client_module.requests, "request", request)
    monkeypatch.setattr(client_module.time, "sleep", lambda _: None)
    refused = CliRunner().invoke(cli, ["move", "pod-old", "--yes", "--json"])
    error = json.loads(refused.stderr.splitlines()[-1])["error"]
    assert refused.exit_code == EXIT_CONFIGURATION_ERROR and error["code"] == code and not api.sent
    assert "retry" not in (error["message"] + error["hint"]).lower()
    assert error["hint"] == client_module.MOVE_APPROVAL_HINT


@pytest.mark.parametrize("saved_id, named", [("id = ws-1\n", "ops"), ("id = ws-1\n", "research"), ("", "ops")])
@pytest.mark.parametrize("active", [False, True])
def test_sdk_a_saved_key_of_another_workspace_moves_nothing(api, monkeypatch, tmp_path, saved_id, named, active):
    (tmp_path / ".lium").mkdir()
    (tmp_path / ".lium" / "config.ini").write_text(
        "[workspaces]\nactive = research\n" * active + f"[workspace.research]\n{saved_id}api_key = workspace-owner\n"
    )
    monkeypatch.delenv("LIUM_API_KEY")
    api.workspace = {"id": "ws-2", "name": named, "role": "owner"}
    lium = Lium(workspace=None if active else "research")
    (pod,) = lium.ps()
    with pytest.raises(LiumError) as refused:
        lium.move(pod)
    assert refused.value.code == "workspace_mismatch" and not api.sent
    assert refused.value.hint.endswith(client_module.MOVE_APPROVAL_HINT)

    if saved_id:
        api.workspace = {"id": "ws-1", "name": "research", "role": "owner"}
        Lium(workspace=None if active else "research").move(pod)
        assert len(api.sent) == 1


def test_a_saved_key_without_a_workspace_id_changes_nothing(api, tmp_path):
    (tmp_path / ".lium").mkdir()
    config = tmp_path / ".lium" / "config.ini"
    config.write_text("[workspace.research]\napi_key = workspace-owner\n")
    api.workspace = {"id": "ws-2", "name": "research", "role": "owner"}
    lium = Lium(workspace="research")
    (pod,) = lium.ps()
    with pytest.raises(LiumError) as refused:
        lium.move(pod)
    assert refused.value.code == "workspace_unverified" and not api.sent
    assert "`id = ws-2` under [workspace.research]" in str(refused.value)

    args = ["--workspace", "research", "move", "pod-old", "--yes", "--json"]
    result = CliRunner().invoke(cli, args, env={"LIUM_WORKSPACE": None})
    error = json.loads(result.stderr.splitlines()[-1])["error"]
    assert result.exit_code == EXIT_CONFIGURATION_ERROR and error["code"] == "workspace_unverified" and not api.sent
    assert error["hint"] == client_module.MOVE_APPROVAL_HINT

    config.write_text("[workspace.research]\nid = ws-2\napi_key = workspace-owner\n")  # the line the message names
    assert CliRunner().invoke(cli, args, env={"LIUM_WORKSPACE": None}).exit_code == 0 and len(api.sent) == 1


def test_sdk_without_a_saved_id_the_error_has_the_current_workspace_name(api, monkeypatch, tmp_path):
    (tmp_path / ".lium").mkdir()
    (tmp_path / ".lium" / "config.ini").write_text("[workspace.research]\napi_key = workspace-owner\n")
    lium = Lium(workspace="research")
    (pod,) = lium.ps()
    before = {"workspace": {"id": "ws-2", "name": "Research", "role": "owner"}}
    monkeypatch.setattr(lium.workspaces, "_me_payload", lambda: before)  # read before the rename, kept by this client
    api.workspace = {"id": "ws-2", "name": "Ops", "role": "owner"}
    assert lium.workspaces.current().name == "Research"
    with pytest.raises(LiumError) as refused:
        lium.move(pod)
    assert refused.value.code == "workspace_mismatch" and not api.sent
    assert "acts in Ops" in str(refused.value) and "ws-2" not in f"{refused.value} {refused.value.hint}"


@pytest.mark.parametrize("me", [requests.ReadTimeout("no answer"), _Resp({}), _Resp({"message": "Busy"}, 503)])
def test_sdk_a_saved_key_without_a_known_workspace_moves_nothing(api, monkeypatch, tmp_path, me):
    (tmp_path / ".lium").mkdir()
    (tmp_path / ".lium" / "config.ini").write_text("[workspace.research]\nid = ws-1\napi_key = workspace-owner\n")
    answer = client_module.requests.request

    def request(method, url, **kwargs):
        if not url.endswith("/users/me"):
            return answer(method, url, **kwargs)
        if isinstance(me, Exception):
            raise me
        return me

    monkeypatch.setattr(client_module.requests, "request", request)
    monkeypatch.setattr(client_module.time, "sleep", lambda _: None)
    lium = Lium(workspace="research")
    (pod,) = lium.ps()
    with pytest.raises(LiumError) as refused:
        lium.move(pod)
    assert refused.value.code == "workspace_unverified" and not api.sent
    assert refused.value.hint == client_module.MOVE_APPROVAL_HINT


def test_cli_a_no_stops_and_asks_for_a_new_preview_before_a_later_move(api, monkeypatch):
    monkeypatch.setattr("lium.cli.ui.is_interactive", lambda: True)
    refused = CliRunner().invoke(cli, ["move", "pod-old", "--json"], input="n\n")
    error = json.loads(refused.stderr.splitlines()[-1])["error"]
    assert error["code"] == "cancelled" and not api.sent
    assert error["hint"] == f"Stop here. For any later move: {client_module.MOVE_APPROVAL_HINT}"


@pytest.mark.parametrize("target", ["train", generate_huid("pod-old")])
def test_cli_with_yes_takes_only_the_full_id(api, monkeypatch, target):
    refused = CliRunner().invoke(cli, ["move", target, "--yes", "--json"])
    error = json.loads(refused.stderr.splitlines()[-1])["error"]
    assert refused.exit_code == EXIT_CONFIGURATION_ERROR and error["code"] == "invalid_arguments" and not api.sent
    assert "full pod ID" in error["message"]

    monkeypatch.setattr("lium.cli.ui.is_interactive", lambda: True)
    asked = CliRunner().invoke(cli, ["move", target], input="y\n")  # the question names the pod
    assert asked.exit_code == 0 and len(api.sent) == 1, asked.output


def test_a_rental_block_keeps_the_pod_whose_move_failed(api, monkeypatch):
    lium = Lium(Config(api_key="test"))
    (pod,) = lium.ps()
    removed = []
    monkeypatch.setattr(lium, "_rent", lambda **_: {"id": pod.id})
    monkeypatch.setattr(lium, "wait_ready", lambda *_, **__: pod)
    monkeypatch.setattr(lium, "_remove_quietly", removed.append)
    api.answers = [requests.ConnectionError("connection refused")]
    with pytest.raises(LiumRentOutcomeUnknownError):
        with lium.rental(executor_id="node-dead"):
            lium.move(pod)
    assert removed == []


@pytest.mark.parametrize("interrupted", [False, True])
def test_a_rental_block_leaves_a_moved_pod_to_the_api(api, monkeypatch, interrupted):
    lium = Lium(Config(api_key="test"))
    (pod,) = lium.ps()
    monkeypatch.setattr(lium, "_rent", lambda **_: {"id": pod.id})
    monkeypatch.setattr(lium, "wait_ready", lambda *_, **__: pod)
    confirmed = _Resp(NEW)
    confirmed.headers = {"X-Request-Id": "req-1"}
    api.answers = [confirmed]

    def release(_):
        if interrupted:
            raise KeyboardInterrupt

    monkeypatch.setattr(lium, "_release_ssh", release)
    with warnings.catch_warnings():
        warnings.simplefilter("error")  # a warning of a second removal would replace the error with both IDs
        if interrupted:
            with pytest.raises(LiumMoveInterruptedError) as stopped, lium.rental(executor_id="node-dead"):
                lium.move(pod)
            assert (stopped.value.pod_id, stopped.value.request_id) == ("pod-new", "req-1")
        else:
            with lium.rental(executor_id="node-dead"):
                assert lium.move(pod)["id"] == "pod-new"
