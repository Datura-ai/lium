"""`lium reset-gpu` / `Lium.reset_gpu` (DAH-4658)."""

import json
from types import SimpleNamespace

import pytest
import requests
import responses
from click.testing import CliRunner

from lium.cli.cli import cli
from lium.cli.reset_gpu import command as reset_gpu_module
from lium.cli.utils import EXIT_API_ERROR, EXIT_CONFIGURATION_ERROR
from lium.sdk import Config, GpuResetOutcome, GpuResetResult, Lium, LiumError, LiumGpuOperationError, LiumServerError

OK = {
    "pod_id": "pod-uuid-1", "ok": True, "container_restarted": True,
    "gpus": [{"index": 0, "uuid": "GPU-aaa", "result": "reset", "detail": None}],
}
RESULT = GpuResetResult(pod_id="pod-uuid-1", ok=True, container_restarted=True,
                        gpus=[GpuResetOutcome(index=0, uuid="GPU-aaa", result="reset")])
FAILED_GPU = {"index": 0, "uuid": "GPU-aaa", "result": "failed", "detail": "refused"}


class _Resp:
    def __init__(self, status, body):
        self.status_code, self._body, self.headers, self.text = status, body, {}, json.dumps(body)
        self.ok = status < 400

    def json(self):
        return self._body


def test_sdk_posts_indices_once_with_a_long_timeout(monkeypatch):
    calls = []

    def fake(method, url, **kw):
        calls.append((method, url, kw))
        return _Resp(200, OK)

    monkeypatch.setattr("lium.sdk.client.requests.request", fake)
    client = Lium(Config(api_key="test"))
    monkeypatch.setattr(client, "_release_ssh", lambda pod: None)
    pod = SimpleNamespace(id="pod-uuid-1")

    assert client.reset_gpu(pod, [0, 2]) == RESULT
    assert client.reset_gpu(pod) == RESULT
    (m1, u1, kw1), (_, _, kw2) = calls
    assert m1 == "POST" and u1.endswith("/pods/pod-uuid-1/reset-gpu")
    assert kw1["json"] == {"gpu_indices": [0, 2]} and kw2["json"] == {"gpu_indices": None}
    assert kw1["timeout"] >= 90


def test_sdk_409_carries_the_api_code(monkeypatch):
    body = {"detail": {"code": "mig_enabled", "message": "MIG is on", "gpus": []},
            "error": {"code": "mig_enabled", "message": "MIG is on"}}
    monkeypatch.setattr("lium.sdk.client.requests.request", lambda *a, **kw: _Resp(409, body))
    with pytest.raises(LiumError) as exc:
        Lium(Config(api_key="test")).reset_gpu(SimpleNamespace(id="p"))
    assert exc.value.code == "mig_enabled" and not isinstance(exc.value, LiumGpuOperationError)


def test_sdk_failed_gpu_409_keeps_the_gpus_and_releases_ssh(monkeypatch):
    detail = {"code": "reset_not_supported", "message": "GPU 0 failed", "container_restarted": True, "gpus": [FAILED_GPU]}
    body = {"message": detail, "error": {"code": "reset_not_supported", "message": "GPU 0 failed"}}
    monkeypatch.setattr("lium.sdk.client.requests.request", lambda *a, **kw: _Resp(409, body))
    client = Lium(Config(api_key="test"))
    released = []
    monkeypatch.setattr(client, "_release_ssh", released.append)
    pod = SimpleNamespace(id="p")
    with pytest.raises(LiumGpuOperationError) as exc:
        client.reset_gpu(pod)
    assert exc.value.code == "reset_not_supported" and exc.value.container_restarted is True
    assert exc.value.gpus == [GpuResetOutcome(**FAILED_GPU)]
    assert released == [pod]


def _run(monkeypatch, args, outcome=RESULT, executor=None):
    seen = {}

    class _Lium:
        def __init__(self, *a, **kw):
            pass

        def ps(self):
            return [SimpleNamespace(id="pod-uuid-1", huid="eager-wolf-aa", name="my-pod", executor=executor,
                                    created_at="")]

        def reset_gpu(self, pod, gpu_indices=None, on_progress=None):
            seen["gpu_indices"] = gpu_indices
            on_progress(3.0)  # the command always shows progress while the reset runs
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

    monkeypatch.setattr(reset_gpu_module, "Lium", _Lium)
    return CliRunner().invoke(cli, ["reset-gpu", *args]), seen


def test_gpu_flags_become_indices(monkeypatch):
    result, seen = _run(monkeypatch, ["my-pod", "--gpu", "0", "--gpu", "2", "--yes"])
    assert result.exit_code == 0, result.output
    assert seen["gpu_indices"] == [0, 2]
    assert "GPU-aaa" in result.output


def test_no_gpu_flag_resets_all_and_json_is_the_response(monkeypatch):
    result, seen = _run(monkeypatch, ["my-pod", "--yes", "--json"])
    assert result.exit_code == 0, result.output
    assert seen["gpu_indices"] is None
    assert json.loads(result.stdout) == OK


def test_negative_gpu_index_is_refused(monkeypatch):
    result, seen = _run(monkeypatch, ["my-pod", "--gpu", "-1", "--yes"])
    assert result.exit_code == 2 and not seen


def test_without_a_terminal_it_asks_for_yes(monkeypatch):
    result, seen = _run(monkeypatch, ["my-pod"])
    assert result.exit_code == EXIT_CONFIGURATION_ERROR and not seen


def test_a_gpu_that_dropped_off_the_host_gets_no_retry_hint(monkeypatch):
    result, _ = _run(monkeypatch, ["my-pod", "--yes", "--json"],
                     LiumError("API error 409: The reset did not start", code="gpus_lost_on_host"))
    error = json.loads(result.stderr)["error"]
    assert result.exit_code == EXIT_API_ERROR and error["code"] == "gpus_lost_on_host"
    assert "Do not reset again" in error["hint"] and not error["hint"].startswith("Retry")


def test_409_exits_non_zero_with_the_code(monkeypatch):
    result, _ = _run(monkeypatch, ["my-pod", "--yes", "--json"],
                     LiumError("API error 409: MIG is on", code="mig_enabled"))
    assert result.exit_code == EXIT_API_ERROR
    assert json.loads(result.stderr)["error"]["code"] == "mig_enabled"


def test_an_invalid_gpu_index_does_not_say_retry(monkeypatch):
    result, _ = _run(monkeypatch, ["my-pod", "--gpu", "5", "--yes", "--json"],
                     LiumError("API error 400: GPU indices must be between 0 and 0", code="invalid_gpu_index"))
    assert "nvidia-smi" in json.loads(result.stderr)["error"]["hint"]


@pytest.mark.parametrize("code", ["gpu_in_use_outside_pod", "reset_not_supported", "container_not_restarted"])
def test_a_refused_reset_names_a_next_step_that_is_not_retry(monkeypatch, code):
    # DAH-6741: a reset the host refuses is not fixed by trying again
    refused = LiumError("GPU reset failed: a process outside the pod holds the GPU open on the host: Xorg (pid 1500)",
                        code=code)

    result, _ = _run(monkeypatch, ["my-pod", "--yes", "--json"], refused)

    hint = json.loads(result.stderr)["error"]["hint"]
    assert result.exit_code == EXIT_API_ERROR and "lium up <node>" in hint and not hint.startswith("Retry")
    assert "other than the one this pod is on" in hint  # a bare 'lium up' can pick the same node again
    assert "stays rented and billing" in hint and "lium rm <pod>" in hint  # renting another node ends nothing


def test_the_outside_holder_hint_does_not_claim_the_process_is_not_the_renters(monkeypatch):
    # DAH-6741 review: the node counts a holder whose cgroup it cannot read as outside, so it may be the renter's own
    result, _ = _run(monkeypatch, ["my-pod", "--yes", "--json"],
                     LiumError("GPU 0 is used outside the pod", code="gpu_in_use_outside_pod"))

    hint = json.loads(result.stderr)["error"]["hint"]
    assert "host PID" in hint and "only if you can tell it is yours from inside the pod" in hint
    assert "only the provider" not in hint and "will not help" not in hint


@pytest.mark.parametrize("code", ["gpu_in_use_outside_pod", "reset_not_supported", "container_not_restarted"])
def test_a_reset_that_sends_the_renter_elsewhere_names_the_pods_node(monkeypatch, code):
    # DAH-6741 review: 'lium ls' lists a split node while it has free GPUs, and 'lium ps' shows pod names, not nodes
    node = SimpleNamespace(id="exec-uuid-9", huid="brave-raven-a1")

    result, _ = _run(monkeypatch, ["my-pod", "--yes", "--json"], LiumError("GPU reset failed", code=code), node)

    error = json.loads(result.stderr)["error"]
    assert json.loads(result.stderr)["data"]["node"] == {"id": "exec-uuid-9", "huid": "brave-raven-a1"}
    assert "on node brave-raven-a1 (exec-uuid-9)" in error["message"]


def test_a_container_that_did_not_start_has_a_next_step_without_claiming_one_stopped(monkeypatch):
    # DAH-6741 review: an older backend sends reset_not_supported for a reset whose container did not start again
    result, _ = _run(monkeypatch, ["my-pod", "--yes", "--json"], LiumError("x", code="reset_not_supported"))

    hint = json.loads(result.stderr)["error"]["hint"]
    assert "If it says the container is not running, did not start or was not started, contact support with the pod name" in hint


@pytest.mark.parametrize("stopped", [False, True])
def test_the_outside_holder_hint_covers_a_refusal_before_the_stop_and_a_container_that_did_not_start(
        monkeypatch, stopped):
    # DAH-6741 review: a holder that appears after the stop comes with the same code and a container that is down
    message = ("GPU 0 is used outside the pod. The GPUs were not reset and the pod was not stopped" if not stopped else
               "GPU 0 is used outside the pod; the container did not start again")

    result, _ = _run(monkeypatch, ["my-pod", "--yes", "--json"], LiumError(message, code="gpu_in_use_outside_pod"))

    error = json.loads(result.stderr)["error"]
    assert "If it says the container is not running, did not start or was not started, contact support with the pod name" in error["hint"]
    assert ("did not start again" in error["message"]) == stopped
    assert error["hint"].index("contact support") < error["hint"].index("Otherwise stop it")


def test_a_stopped_container_the_node_could_not_start_gets_the_support_step(monkeypatch):
    # DAH-6741 review: the node's words when a container found stopped would not start
    message = "GPU reset failed: the container is not running; it did not start: no such device"

    result, _ = _run(monkeypatch, ["my-pod", "--yes", "--json"], LiumError(message, code="reset_not_supported"))

    hint = json.loads(result.stderr)["error"]["hint"]
    assert "did not start or was not started, contact support with the pod name" in hint
    assert "lium reboot <pod>" in hint and "still runs" not in hint
    assert "if the node no longer has the old container" in hint and "only the pod's volume and /mnt" in hint
    assert "/var/lib/docker" not in hint  # DAH-9207: a reboot keeps it
    assert "is not running" in message and "did not start" in message


@pytest.mark.parametrize("error", [LiumError, LiumGpuOperationError])
def test_a_reset_that_still_runs_says_only_to_wait(monkeypatch, error):
    # DAH-6741 review: the node's words when its host reset unit hangs; the pod is stopped and a retry would overlap
    message = "GPU reset failed: the container was not started again while the GPU reset still runs"

    result, _ = _run(monkeypatch, ["my-pod", "--yes", "--json"], error(message, code="reset_not_supported"))

    hint = json.loads(result.stderr)["error"]["hint"]
    assert hint.startswith("Wait for the GPU reset to finish; do not reset again or reboot")
    assert "lium reboot" not in hint and "lium up" not in hint


def test_a_refusal_before_the_pod_stopped_says_nothing_about_the_container(monkeypatch):
    # DAH-6741 review: such a refusal carries container_restarted false and no GPU results; the pod still runs
    refused = LiumError("GPU reset failed: a process outside the pod holds the GPU open on the host: Xorg (pid 1500)."
                        " The GPUs were not reset and the pod was not stopped", code="gpu_in_use_outside_pod")

    result, _ = _run(monkeypatch, ["my-pod", "--yes"], refused)

    assert "the pod was not stopped" in result.output and "did not start the container" not in result.output


def test_a_failed_gpu_shows_the_gpus_and_exits_non_zero(monkeypatch):
    failed = LiumGpuOperationError("API error 409: GPU 0 failed", code="reset_not_supported",
                                   container_restarted=True, gpus=[GpuResetOutcome(**FAILED_GPU)])
    result, _ = _run(monkeypatch, ["my-pod", "--yes"], failed)
    assert result.exit_code == EXIT_API_ERROR
    assert "refused" in result.output and "did not start the container" not in result.output

    failed.container_restarted = False
    result, _ = _run(monkeypatch, ["my-pod", "--yes"], failed)
    assert "did not start the container of" in result.output
    failed.container_restarted = True

    result, _ = _run(monkeypatch, ["my-pod", "--yes", "--json"], failed)
    envelope = json.loads(result.stderr)
    assert result.exit_code == EXIT_API_ERROR and envelope["error"]["code"] == "reset_not_supported"
    assert envelope["data"]["gpus"] == [FAILED_GPU] and envelope["data"]["container_restarted"] is True


# -- async API: POST answers 202 with a request_id, GET polls it

API = "https://lium.io/api"
POD_ID = "pod-uuid-1"
POST_URL = f"{API}/pods/{POD_ID}/reset-gpu"
GET_URL = f"{POST_URL}/req-1"
RUNNING = {"pod_id": POD_ID, "request_id": "req-1", "status": "running", "ok": None,
           "container_restarted": None, "gpus": [], "error": None}
DONE = {**RUNNING, "status": "done", "ok": True, "container_restarted": True, "gpus": OK["gpus"]}


@pytest.fixture
def clock(monkeypatch):
    """A fake clock: sleep moves time.monotonic forward, so a deadline test does not wait."""
    now = [1000.0]
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds

    monkeypatch.setattr("lium.sdk.client.time.sleep", sleep)
    monkeypatch.setattr("lium.sdk.client.time.monotonic", lambda: now[0])
    return sleeps


def _client(monkeypatch):
    client = Lium(Config(api_key="test"))
    monkeypatch.setattr(client, "_release_ssh", lambda pod: None)
    return client


@responses.activate
def test_sdk_polls_a_running_reset_until_done(monkeypatch, clock):
    responses.post(POST_URL, status=202, json=RUNNING)
    responses.get(GET_URL, json=RUNNING)
    responses.get(GET_URL, json=DONE)
    progress = []

    result = _client(monkeypatch).reset_gpu(SimpleNamespace(id=POD_ID), [0], on_progress=progress.append)

    assert result == RESULT
    assert [c.request.method for c in responses.calls] == ["POST", "GET", "GET"]
    assert clock == [3, 3] and len(progress) == 2


@responses.activate
def test_sdk_failed_status_raises_the_backend_code(monkeypatch, clock):
    failed = {**RUNNING, "status": "failed", "ok": False, "container_restarted": True, "gpus": [FAILED_GPU],
              "error": {"code": "gpu_in_use_outside_pod", "message": "GPU 0 is used outside the pod"}}
    responses.post(POST_URL, status=202, json=RUNNING)
    responses.get(GET_URL, json=failed)

    with pytest.raises(LiumGpuOperationError) as exc:
        _client(monkeypatch).reset_gpu(SimpleNamespace(id=POD_ID))

    assert exc.value.code == "gpu_in_use_outside_pod" and exc.value.container_restarted is True
    assert exc.value.gpus == [GpuResetOutcome(**FAILED_GPU)]


@responses.activate
def test_sdk_failed_status_without_gpus_is_a_plain_error(monkeypatch, clock):
    failed = {**RUNNING, "status": "failed", "ok": False, "error": {"code": "mig_enabled", "message": "MIG is on"}}
    responses.post(POST_URL, status=202, json=RUNNING)
    responses.get(GET_URL, json=failed)

    with pytest.raises(LiumError) as exc:
        _client(monkeypatch).reset_gpu(SimpleNamespace(id=POD_ID))

    assert exc.value.code == "mig_enabled" and not isinstance(exc.value, LiumGpuOperationError)


@responses.activate
def test_sdk_server_timeout_status_says_the_reset_may_still_finish(monkeypatch, clock):
    timeout = {**RUNNING, "status": "timeout",
               "error": {"code": "gpu_reset_unavailable", "message": "The validator did not answer in time"}}
    responses.post(POST_URL, status=202, json=RUNNING)
    responses.get(GET_URL, json=timeout)

    with pytest.raises(LiumServerError) as exc:
        _client(monkeypatch).reset_gpu(SimpleNamespace(id=POD_ID))

    assert exc.value.code == "gpu_reset_unavailable" and "still" in exc.value.hint


@responses.activate
def test_sdk_waits_for_the_server_answer_with_no_clock_of_its_own(monkeypatch, clock):
    responses.post(POST_URL, status=202, json=RUNNING)
    for _ in range(200):  # 600 s of `running`, past the 330 s the client used to give up at
        responses.get(GET_URL, json=RUNNING)
    responses.get(GET_URL, json=DONE)

    assert _client(monkeypatch).reset_gpu(SimpleNamespace(id=POD_ID)) == RESULT
    assert sum(clock) == 603


@responses.activate
def test_sdk_expired_reset_ends_with_the_server_404(monkeypatch, clock):
    responses.post(POST_URL, status=202, json=RUNNING)
    responses.get(GET_URL, status=404, json={"error": {"code": "gpu_reset_not_found", "message": "No GPU reset"}})

    with pytest.raises(LiumError) as exc:
        _client(monkeypatch).reset_gpu(SimpleNamespace(id=POD_ID))

    assert not isinstance(exc.value, LiumServerError) and "still" in exc.value.hint


@responses.activate
def test_sdk_poll_failure_for_as_long_as_the_server_keeps_the_reset_says_it_may_still_run(monkeypatch, clock):
    responses.post(POST_URL, status=202, json=RUNNING)
    responses.get(GET_URL, status=503, json={"detail": "unavailable"})

    with pytest.raises(LiumServerError) as exc:
        _client(monkeypatch).reset_gpu(SimpleNamespace(id=POD_ID))

    assert exc.value.code == "gpu_reset_timeout" and "still" in exc.value.hint
    assert 3600 < sum(clock) <= 3603


@responses.activate
def test_sdk_each_server_answer_restarts_the_no_answer_clock(monkeypatch, clock):
    responses.post(POST_URL, status=202, json=RUNNING)
    for _ in range(2):
        for _ in range(1100):  # 3300 s unanswered, under the hour the server keeps the reset
            responses.get(GET_URL, status=503, json={"detail": "unavailable"})
        responses.get(GET_URL, json=RUNNING)
    responses.get(GET_URL, json=DONE)

    assert _client(monkeypatch).reset_gpu(SimpleNamespace(id=POD_ID)) == RESULT


@responses.activate
def test_sdk_legacy_200_is_the_result_without_polling(monkeypatch, clock):
    responses.post(POST_URL, json=OK)

    assert _client(monkeypatch).reset_gpu(SimpleNamespace(id=POD_ID)) == RESULT
    assert len(responses.calls) == 1 and clock == []


def test_cli_progress_stays_off_stdout_under_json(monkeypatch):
    result, _ = _run(monkeypatch, ["my-pod", "--yes", "--json"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == OK


def test_cli_client_timeout_says_the_reset_may_still_run(monkeypatch):
    timeout = LiumServerError("GPU reset req-1: the server did not answer for 3600 s", code="gpu_reset_timeout")
    result, _ = _run(monkeypatch, ["my-pod", "--yes", "--json"], timeout)

    envelope = json.loads(result.stderr.strip().splitlines()[-1])
    assert result.exit_code == EXIT_API_ERROR and envelope["error"]["code"] == "gpu_reset_timeout"
    hint = envelope["error"]["hint"]
    assert "still" in hint and "eager-wolf-aa" in hint and "Retry" not in hint


@responses.activate
def test_sdk_keeps_polling_through_5xx_and_network_errors(monkeypatch, clock):
    responses.post(POST_URL, status=202, json=RUNNING)
    responses.get(GET_URL, status=503, json={"detail": "unavailable"})
    responses.get(GET_URL, body=requests.ConnectionError("connection reset"))
    responses.get(GET_URL, json=DONE)

    result = _client(monkeypatch).reset_gpu(SimpleNamespace(id=POD_ID))

    assert result == RESULT
    assert [c.request.method for c in responses.calls] == ["POST", "GET", "GET", "GET"]
    assert clock == [3, 3, 3]


@responses.activate
def test_sdk_each_poll_waits_at_most_30_s(monkeypatch, clock):
    responses.post(POST_URL, status=202, json=RUNNING)
    responses.get(GET_URL, json=RUNNING)
    responses.get(GET_URL, json=DONE)

    _client(monkeypatch).reset_gpu(SimpleNamespace(id=POD_ID))

    assert [c.request.req_kwargs["timeout"] for c in responses.calls[1:]] == [30, 30]


@responses.activate
def test_sdk_network_error_on_post_says_the_reset_may_still_run(monkeypatch, clock):
    responses.post(POST_URL, body=requests.ConnectionError("connection reset"))

    with pytest.raises(LiumServerError) as exc:
        _client(monkeypatch).reset_gpu(SimpleNamespace(id=POD_ID))

    assert exc.value.code == "gpu_reset_timeout" and "still" in exc.value.hint
    assert len(responses.calls) == 1


@responses.activate
def test_sdk_read_timeouts_on_every_poll_end_in_a_timeout_error(monkeypatch, clock):
    responses.post(POST_URL, status=202, json=RUNNING)
    responses.get(GET_URL, body=requests.ReadTimeout("read timed out"))

    with pytest.raises(LiumServerError) as exc:
        _client(monkeypatch).reset_gpu(SimpleNamespace(id=POD_ID))

    assert exc.value.code == "gpu_reset_timeout" and "still" in exc.value.hint


def _run_real_sdk(monkeypatch):
    pod = SimpleNamespace(id=POD_ID, huid="eager-wolf-aa", name="my-pod", executor=None, created_at="")

    class _Lium(Lium):
        def __init__(self, *a, **kw):
            super().__init__(Config(api_key="test"))

        def ps(self):
            return [pod]

        def _release_ssh(self, pod):
            pass

    monkeypatch.setattr(reset_gpu_module, "Lium", _Lium)
    result = CliRunner().invoke(cli, ["reset-gpu", "my-pod", "--yes", "--json"])
    return result, json.loads(result.stderr.strip().splitlines()[-1])


@responses.activate
def test_cli_network_error_on_post_says_the_reset_may_still_run(monkeypatch, clock):
    responses.post(POST_URL, body=requests.ConnectionError("connection reset"))

    result, envelope = _run_real_sdk(monkeypatch)

    assert result.exit_code == EXIT_API_ERROR and envelope["error"]["code"] == "gpu_reset_timeout"
    assert "still" in envelope["error"]["hint"] and "eager-wolf-aa" in envelope["error"]["hint"]


@responses.activate
def test_cli_read_timeout_on_polls_says_the_reset_may_still_run(monkeypatch, clock):
    responses.post(POST_URL, status=202, json=RUNNING)
    responses.get(GET_URL, body=requests.ReadTimeout("read timed out"))

    result, envelope = _run_real_sdk(monkeypatch)

    assert result.exit_code == EXIT_API_ERROR and envelope["error"]["code"] == "gpu_reset_timeout"
    assert "still" in envelope["error"]["hint"] and "eager-wolf-aa" in envelope["error"]["hint"]


@responses.activate
def test_sdk_legacy_200_with_ok_false_raises_like_a_failed_status(monkeypatch, clock):
    legacy = {**OK, "ok": False, "gpus": [FAILED_GPU]}
    responses.post(POST_URL, json=legacy)

    with pytest.raises(LiumGpuOperationError) as exc:
        _client(monkeypatch).reset_gpu(SimpleNamespace(id=POD_ID))

    assert exc.value.code == "reset_not_supported" and exc.value.gpus == [GpuResetOutcome(**FAILED_GPU)]


@responses.activate
def test_sdk_legacy_200_with_ok_false_and_no_gpus_is_a_plain_error(monkeypatch, clock):
    responses.post(POST_URL, json={**OK, "ok": False, "gpus": []})

    with pytest.raises(LiumError) as exc:
        _client(monkeypatch).reset_gpu(SimpleNamespace(id=POD_ID))

    assert exc.value.code == "reset_not_supported" and not isinstance(exc.value, LiumGpuOperationError)


@responses.activate
def test_cli_legacy_200_with_ok_false_fails_like_a_failed_status(monkeypatch, clock):
    responses.post(POST_URL, json={**OK, "ok": False, "gpus": [FAILED_GPU]})

    result, envelope = _run_real_sdk(monkeypatch)

    assert result.exit_code == EXIT_API_ERROR and envelope["error"]["code"] == "reset_not_supported"
    assert envelope["data"]["gpus"] == [FAILED_GPU]
