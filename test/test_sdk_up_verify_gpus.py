"""Tests for opt-in ``verify_gpus`` in ``Lium.up(wait=True)``."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from lium.sdk.client import Lium
from lium.sdk.exceptions import LiumError


def _fake_pod(billed_gpus: int | None, host_gpus: int = 8) -> SimpleNamespace:
    return SimpleNamespace(
        id="pod-123",
        name="test-pod",
        status="RUNNING",
        gpu_count=billed_gpus,
        executor=SimpleNamespace(id="exec-1", gpu_count=host_gpus),
        backup_notice=None,
    )


def _client_with(pod: SimpleNamespace) -> Lium:
    client = Lium.__new__(Lium)
    client._rent = lambda **_: {"id": pod.id, "name": pod.name}
    client.wait_ready = lambda *_, **__: pod
    return client


def test_up_default_does_not_verify_gpus():
    pod = _fake_pod(billed_gpus=1)
    client = _client_with(pod)
    called = []
    client.exec = lambda *_, **__: called.append(True) or {"exit_code": 0, "stdout": ""}

    result = client.up(executor_id="exec-1", gpu_count=2, wait=True)
    assert result is pod
    assert called == []


def test_up_verify_gpus_raises_on_billed_mismatch():
    pod = _fake_pod(billed_gpus=1)
    client = _client_with(pod)

    with pytest.raises(LiumError, match=r"pod-123.*mismatch.*still billing"):
        client.up(executor_id="exec-1", gpu_count=2, wait=True, verify_gpus=True)


def test_up_verify_gpus_passes_when_billed_and_visible_match():
    pod = _fake_pod(billed_gpus=2)
    client = _client_with(pod)
    client.exec = lambda *_, **__: {
        "exit_code": 0,
        "stdout": "GPU 0: NVIDIA H200 (UUID: GPU-0)\nGPU 1: NVIDIA H200 (UUID: GPU-1)\n",
    }

    assert client.up(executor_id="exec-1", gpu_count=2, wait=True, verify_gpus=True) is pod


def test_up_verify_gpus_distinguishes_unavailable_check():
    pod = _fake_pod(billed_gpus=2)
    client = _client_with(pod)
    client.exec = lambda *_, **__: {"exit_code": 127, "stderr": "nvidia-smi: command not found"}

    with patch("time.sleep"):
        with pytest.raises(LiumError, match=r"pod-123.*verification failed.*still billing"):
            client.up(executor_id="exec-1", gpu_count=2, wait=True, verify_gpus=True)
