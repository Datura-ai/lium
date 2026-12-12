"""`lium gpu-clocks` / `Lium.lock_gpu_clocks` / `Lium.reset_gpu_clocks` (DAH-4663)."""

import json
from types import SimpleNamespace

import pytest
import requests
from click.testing import CliRunner

from lium.cli.cli import cli
from lium.cli.gpu_clocks import command as gpu_clocks_module
from lium.cli.utils import EXIT_API_ERROR, EXIT_CONFIGURATION_ERROR, EXIT_POD_NOT_FOUND
from lium.sdk.client import GPU_CLOCKS_MAY_HAVE_CHANGED
from lium.sdk import (
    Config, GpuClockOutcome, GpuClockResult, Lium, LiumError, LiumGpuOperationError, LiumServerError,
)

OK = {
    "pod_id": "pod-uuid-1", "ok": True,
    "gpus": [{"index": 0, "uuid": "GPU-aaa", "result": "locked",
              "applied_min_mhz": 1400, "applied_max_mhz": 1800, "detail": None}],
}
RESULT = GpuClockResult(pod_id="pod-uuid-1", ok=True, gpus=[
    GpuClockOutcome(index=0, uuid="GPU-aaa", result="locked", applied_min_mhz=1400, applied_max_mhz=1800)])
LOCKED = {"index": 0, "uuid": "GPU-aaa", "result": "locked", "applied_min_mhz": 1400, "applied_max_mhz": 1800,
          "detail": None}
FAILED = {"index": 1, "uuid": "GPU-bbb", "result": "failed", "applied_min_mhz": None, "applied_max_mhz": None,
          "detail": "refused"}


class _Resp:
    def __init__(self, status, body):
        self.status_code, self._body, self.headers, self.text = status, body, {}, json.dumps(body)
        self.ok = status < 400

    def json(self):
        return self._body


def test_sdk_lock_and_reset_post_once_with_a_long_timeout(monkeypatch):
    calls = []

    def fake(method, url, **kw):
        calls.append((method, url, kw))
        return _Resp(200, OK)

    monkeypatch.setattr("lium.sdk.client.requests.request", fake)
    client = Lium(Config(api_key="test"))
    pod = SimpleNamespace(id="pod-uuid-1")

    assert client.lock_gpu_clocks(pod, 1400, 1800, [0, 2]) == RESULT
    assert client.reset_gpu_clocks(pod) == RESULT
    assert len(calls) == 2
    (m1, u1, kw1), (_, u2, kw2) = calls
    assert m1 == "POST" and u1.endswith("/pods/pod-uuid-1/gpu-clocks") and u2 == u1
    assert kw1["json"] == {"gpu_indices": [0, 2], "min_mhz": 1400, "max_mhz": 1800}
    assert kw2["json"] == {"gpu_indices": None, "reset": True}
    assert kw1["timeout"] >= 90


@pytest.mark.parametrize("reset", [False, True])
@pytest.mark.parametrize("status,code", [
    (409, "clock_lock_not_supported"), (502, None), (503, "gpu_clocks_unavailable"), (504, None)])
def test_sdk_refusal_carries_the_api_code(monkeypatch, status, code, reset):
    # an uncoded gateway 502/504 is reported as gpu_clocks_unavailable, as docs/exit-codes.md says
    body = {"detail": {"code": code, "message": "no"}, "error": {"code": code, "message": "no"}} if code else {}
    calls = []
    monkeypatch.setattr("lium.sdk.client.requests.request", lambda *a, **kw: calls.append(1) or _Resp(status, body))
    client, pod = Lium(Config(api_key="test")), SimpleNamespace(id="p")
    with pytest.raises(LiumError) as exc:
        client.reset_gpu_clocks(pod) if reset else client.lock_gpu_clocks(pod, 1400, 1800)
    assert exc.value.code == (code or "gpu_clocks_unavailable") and len(calls) == 1
    assert not isinstance(exc.value, LiumGpuOperationError)
    # a 5xx can come after the change was applied: say so instead of the generic retry hint
    assert (exc.value.hint == GPU_CLOCKS_MAY_HAVE_CHANGED) == (status >= 500)


def test_sdk_lost_answer_is_gpu_clocks_unavailable_sent_once(monkeypatch):
    calls = []

    def fake(*a, **kw):
        calls.append(1)
        raise requests.ConnectionError("reset by peer")

    monkeypatch.setattr("lium.sdk.client.requests.request", fake)
    with pytest.raises(LiumServerError) as exc:
        Lium(Config(api_key="test")).reset_gpu_clocks(SimpleNamespace(id="p"))
    assert exc.value.code == "gpu_clocks_unavailable" and "nvidia-smi" in exc.value.hint and len(calls) == 1


def test_sdk_partly_failed_lock_keeps_every_gpu_on_the_error(monkeypatch):
    detail = {"code": "clock_lock_not_supported", "message": "GPU 1 failed", "gpus": [LOCKED, FAILED]}
    body = {"message": detail, "error": {"code": "clock_lock_not_supported", "message": "GPU 1 failed"}}
    # no resp.url: the parser comes from the clocks call, not from the URL text
    monkeypatch.setattr("lium.sdk.client.requests.request", lambda *a, **kw: _Resp(409, body))
    with pytest.raises(LiumGpuOperationError) as exc:
        Lium(Config(api_key="test")).lock_gpu_clocks(SimpleNamespace(id="p"), 1400, 1800)
    assert exc.value.code == "clock_lock_not_supported"
    assert exc.value.gpus == [GpuClockOutcome(**LOCKED), GpuClockOutcome(**FAILED)]
    assert exc.value.container_restarted is None


def _run(monkeypatch, args, outcome=RESULT):
    seen = {}

    class _Lium:
        def __init__(self, *a, **kw):
            pass

        def ps(self):
            return [SimpleNamespace(id="pod-uuid-1", huid="eager-wolf-aa", name="my-pod", executor=None, created_at="")]

        def lock_gpu_clocks(self, pod, min_mhz, max_mhz, gpu_indices=None):
            seen.update(lock=(min_mhz, max_mhz), gpu_indices=gpu_indices)
            return self._out()

        def reset_gpu_clocks(self, pod, gpu_indices=None):
            seen.update(reset=True, gpu_indices=gpu_indices)
            return self._out()

        def _out(self):
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

    monkeypatch.setattr(gpu_clocks_module, "Lium", _Lium)
    return CliRunner().invoke(cli, ["gpu-clocks", *args]), seen


def test_lock_prints_the_applied_clocks_without_asking(monkeypatch):
    result, seen = _run(monkeypatch, ["my-pod", "--lock", "1400,1800", "--gpu", "0", "--gpu", "2"])
    assert result.exit_code == 0, result.output
    assert seen == {"lock": (1400, 1800), "gpu_indices": [0, 2]}
    assert "1400" in result.output and "1800" in result.output and "GPU-aaa" in result.output


def test_reset_all_and_json_is_the_response(monkeypatch):
    result, seen = _run(monkeypatch, ["my-pod", "--reset", "--json"])
    assert result.exit_code == 0, result.output
    assert seen == {"reset": True, "gpu_indices": None}
    assert json.loads(result.stdout) == OK


@pytest.mark.parametrize("args", [["my-pod"], ["my-pod", "--reset", "--lock", "1,2"]])
def test_exactly_one_of_lock_or_reset(monkeypatch, args):
    result, seen = _run(monkeypatch, args)
    assert result.exit_code == EXIT_CONFIGURATION_ERROR and not seen


@pytest.mark.parametrize("value", ["1800", "1800,1400", "a,b", "0,100"])
def test_bad_lock_range_is_a_usage_error(monkeypatch, value):
    result, seen = _run(monkeypatch, ["my-pod", "--lock", value])
    assert result.exit_code == 2 and not seen


def test_missing_pod_fails_before_any_call(monkeypatch):
    result, seen = _run(monkeypatch, ["no-such-pod-zz", "--reset"])
    assert result.exit_code == EXIT_POD_NOT_FOUND and not seen


def test_409_exits_3_with_the_code(monkeypatch):
    result, _ = _run(monkeypatch, ["my-pod", "--lock", "1400,1800", "--json"],
                     LiumError("API error 409: MIG is on", code="mig_enabled"))
    assert result.exit_code == EXIT_API_ERROR
    assert json.loads(result.stderr)["error"]["code"] == "mig_enabled"


def test_a_partly_failed_lock_prints_the_locked_gpus_and_exits_non_zero(monkeypatch):
    failed = LiumGpuOperationError("API error 409: GPU 1 failed", code="clock_lock_not_supported",
                                   gpus=[GpuClockOutcome(**LOCKED), GpuClockOutcome(**FAILED)])
    result, _ = _run(monkeypatch, ["my-pod", "--lock", "1400,1800"], failed)
    assert result.exit_code == EXIT_API_ERROR
    assert "GPU-aaa" in result.output and "locked" in result.output and "refused" in result.output

    result, _ = _run(monkeypatch, ["my-pod", "--lock", "1400,1800", "--json"], failed)
    envelope = json.loads(result.stderr)
    assert result.exit_code == EXIT_API_ERROR and envelope["error"]["code"] == "clock_lock_not_supported"
    assert envelope["data"]["gpus"] == [LOCKED, FAILED]
