"""`Lium.run_job`: the budget and the auto-stop reach the server, and a failed rent removes no other pod."""
from datetime import datetime, timezone
from unittest.mock import Mock

import pytest
import requests

from lium.sdk import Config, Lium, LiumError, RentResult
from lium.sdk import bounded_job
from lium.sdk.models import ExecutorInfo, PodInfo


def _executor():
    return ExecutorInfo(
        id="exec-1", huid="node-1", machine_name="NVIDIA H100", gpu_type="H100", gpu_count=1,
        price_per_gpu=2.0, price_per_hour=2.0, location={}, specs={}, status="available",
        docker_in_docker=False, ip="1.2.3.4",
    )


def _pod(name, id="pod-1", status="RUNNING"):
    return PodInfo(
        id=id, name=name, status=status, huid="pod-huid", ssh_cmd="ssh root@1.2.3.4 -p 22",
        ports={}, created_at="", updated_at="", executor=_executor(), template={},
        removal_scheduled_at=None, jupyter_installation_status=None, jupyter_url=None,
    )


def _write(local):
    with open(local, "w") as f:
        f.write("out")


@pytest.fixture
def lium(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)  # downloads land in the working directory
    client = Lium(Config(api_key="test"))
    calls = {"deletes": [], "schedules": [], "execs": [], "downloads": [], "uploads": [], "delete_fails": 0}
    client.calls = calls

    def rent(**kwargs):
        calls["rent"] = kwargs
        return RentResult(executor=_executor(), price_per_hour=2.0, pod={"id": "pod-1", "name": kwargs["name"]})

    def request(method, path, **kwargs):
        assert method == "DELETE"
        if calls["delete_fails"]:
            calls["delete_fails"] -= 1
            raise LiumError("Can't remove rent for pod because pod is not running.")
        calls["deletes"].append(path)

    monkeypatch.setattr(client, "rent", rent)
    monkeypatch.setattr(client, "_request", request)
    monkeypatch.setattr(client, "schedule_termination",
                        lambda pod, termination_time: calls["schedules"].append((pod, termination_time)))
    monkeypatch.setattr(client, "wait_ready", lambda pod, timeout: _pod(pod["name"]))
    monkeypatch.setattr(client, "upload", lambda pod, local, remote, **_: calls["uploads"].append((local, remote)))
    monkeypatch.setattr(client, "download", lambda pod, remote, local, **kw: _write(local) or calls["downloads"].append((remote, local, kw)))
    monkeypatch.setattr(client, "exec", lambda pod, command, env=None, timeout=None, **_: (
        calls["execs"].append((command, timeout)) or {"exit_code": 0, "stdout": "done\n", "stderr": "", "success": True}
    ))
    monkeypatch.setattr(client, "billing_statement", lambda **kw: {"pods": [{"pod_id": "pod-1", "total": 0.0421}]})
    monkeypatch.setattr(client, "ps", lambda: [])
    monkeypatch.setattr(bounded_job.time, "sleep", lambda s: None)
    return client


def _scheduled_at(lium):
    # set before boot, and again once booted (the server's termination_hours replaces it then)
    first, again = lium.calls["schedules"]
    assert first == again
    pod_id, when = first
    assert pod_id == "pod-1"
    return datetime.fromisoformat(when.replace("Z", "+00:00"))


@pytest.mark.parametrize("deadline_s, hours", [(600, 1), (3601, 2), (10**7, 720)])
def test_run_job_sends_a_server_side_removal_with_the_rent(lium, deadline_s, hours):
    lium.run_job(command="true", gpu_type="H100", max_cost_usd=5, deadline_s=deadline_s)
    assert lium.calls["rent"]["termination_hours"] == hours
    assert lium.calls["rent"]["confirmed_only"] is True


def test_rent_by_spec_and_up_send_termination_hours(monkeypatch):
    client = Lium(Config(api_key="test"))
    monkeypatch.setattr(client, "get_executor", lambda executor_id: Mock(id=executor_id))
    sent = []
    monkeypatch.setattr(client, "supports", lambda feature: True)
    monkeypatch.setattr(client, "_ensure_ssh_keys_registered", lambda *a, **k: None)
    monkeypatch.setattr(client, "_pod_ids_before_rent", frozenset)
    monkeypatch.setattr(client, "_template_offers_volume_encryption", lambda *a: False)

    def request(method, path, json=None, **kwargs):
        sent.append(json)
        raise LiumError("stop here")

    monkeypatch.setattr(client, "_request", request)
    with pytest.raises(LiumError):
        client.rent(gpu_type="H100", ssh_keys=["ssh-ed25519 AAAA k"], termination_hours=3)
    with pytest.raises(LiumError):
        client.up(executor_id="e1", template_id="t1", ssh_keys=["ssh-ed25519 AAAA k"], termination_hours=4)
    assert [body["termination_hours"] for body in sent] == [3, 4]


def test_run_job_schedules_removal_when_the_budget_is_spent_and_reports_budget_exhausted(lium, monkeypatch):
    monkeypatch.setattr(lium, "exec", _exec_raises(TimeoutError("exec timed out")))
    before = datetime.now(timezone.utc)

    # $1 at $2/h lasts 30 minutes, before the 2-hour deadline
    result = lium.run_job(command="sleep 9999", gpu_type="H100", max_cost_usd=1, deadline_s=7200)

    assert abs((_scheduled_at(lium) - before).total_seconds() - 1800) < 5
    assert result.status == "budget_exhausted" and result.cleanup == "removed"


def _exec_raises(exc):
    def exec_(pod, command, env=None, timeout=None, **_):
        raise exc

    return exec_


@pytest.mark.parametrize("error,cleanup", [
    (requests.ReadTimeout("response lost"), "unknown"),
    (LiumError("no match"), "not_rented"),
])
def test_failed_job_never_deletes_even_an_exact_name_match(lium, monkeypatch, error, cleanup):
    def rent(**kwargs):
        lium.calls["rent"] = kwargs
        raise error

    monkeypatch.setattr(lium, "rent", rent)
    monkeypatch.setattr(lium, "ps", lambda: [_pod(lium.calls["rent"]["name"], id="other")]
                        if not lium.calls["deletes"] else [])
    result = lium.run_job(command="true", gpu_type="H100", max_cost_usd=5, deadline_s=600)
    assert result.status == "rent_failed" and result.cleanup == cleanup and result.pod_id is None
    assert not lium.calls["deletes"] and not lium.calls["execs"] and not lium.calls["schedules"]
    assert ("ps()" in result.error) == (cleanup == "unknown")


def test_run_job_rent_failure_leaves_a_pre_existing_pod_with_the_same_name(lium, monkeypatch):
    monkeypatch.setattr(lium, "rent", Mock(side_effect=LiumError("no node matches")))
    monkeypatch.setattr(lium, "ps", lambda: [_pod("train")])

    result = lium.run_job(command="true", gpu_type="H100", max_cost_usd=5, deadline_s=600, name="train")

    assert lium.calls["deletes"] == [] and result.cleanup == "not_rented"
    assert result.name.startswith("train-") and result.name != "train"
