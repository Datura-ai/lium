"""`lium mine` bring-up: a failed start explains itself, and only --register recreates a running executor (DAH-4375)."""

from __future__ import annotations

import socket
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from lium.cli.commands import mine


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _plain_bind_fails(port: int) -> bool:
    """e7d0770's probe: a bind without SO_REUSEADDR, which TIME_WAIT sockets refuse too."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind(("0.0.0.0", port))
        except OSError:
            return True
    return False


def _leave_only_time_wait_on(port_holder: socket.socket) -> int:
    """Serve one connection and close the server side first, so the port keeps a TIME_WAIT socket and nothing else."""
    port_holder.listen(1)
    port = port_holder.getsockname()[1]
    client = socket.create_connection(("127.0.0.1", port))
    served, _ = port_holder.accept()
    served.close()          # the active closer is the side that ends in TIME_WAIT
    client.close()
    port_holder.close()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not _plain_bind_fails(port):
        time.sleep(0.05)    # the FIN exchange on loopback is quick but not synchronous with close()
    return port


def test_start_executor_timeout_includes_compose_diagnostics(monkeypatch, tmp_path: Path) -> None:
    calls: list[str] = []

    def fake_run(cmd, check=True, capture=True, cwd=None):
        calls.append(cmd)
        if cmd.startswith("docker compose up"):
            return "", ""
        if "ps -q executor" in cmd:
            return "abc123\n", ""
        if cmd.startswith("docker inspect"):
            return "unhealthy\n", ""
        if cmd == "docker compose ps -a":
            return "executor-executor-runner-1  Restarting (1)\n", ""
        if cmd == "docker compose -f docker-compose.app.yml ps -a":
            return "executor-executor-1  Created\n", ""
        if cmd == "docker compose logs --no-color --tail 30 executor-runner":
            return "failed to bind host port 0.0.0.0:8080/tcp: address already in use\n", ""
        if cmd == "docker compose -f docker-compose.app.yml logs --no-color --tail 30 executor":
            return "", "executor-executor-1 exited with code 1\n"
        if cmd.startswith("docker compose") and "logs" in cmd:
            return "", f"no such service: {cmd.split()[-1]}\n"   # what compose says for a service the file lacks
        return "", ""

    monkeypatch.setattr(mine, "_run", fake_run)
    monkeypatch.setattr(mine.time, "sleep", lambda s: None)
    # Make the wait loop run exactly once, then time out.
    ticks = iter([0.0, 0.0, 10.0, 10.0])
    monkeypatch.setattr(mine.time, "time", lambda: next(ticks))

    with pytest.raises(Exception) as exc:
        mine._start_executor(tmp_path, wait_secs=5, recreate=True)
    msg = str(exc.value)
    assert "timed out after 5s" in msg
    assert "Restarting (1)" in msg and "Created" in msg
    assert "address already in use" in msg and "exited with code 1" in msg
    assert "no such service" not in msg
    # the old container ID is read first, so the wait can tell the new container from it
    ups = [i for i, c in enumerate(calls) if c.startswith("docker compose up")]
    assert [calls[i] for i in ups] == ["docker compose up -d --force-recreate"]
    assert calls.index("docker compose -f docker-compose.app.yml ps -q executor") < ups[0]
    # each compose file is asked for the service it declares (`executor` lives in docker-compose.app.yml)
    assert [c for c in calls if "logs" in c] == [
        "docker compose logs --no-color --tail 30 executor-runner",
        "docker compose -f docker-compose.app.yml logs --no-color --tail 30 executor",
    ]
    assert [c for c in calls if c.endswith("ps -a")] == ["docker compose ps -a", "docker compose -f docker-compose.app.yml ps -a"]


class _FakePreflight:
    """Stands in for the `docker run … preflight` process: debug log on stderr, verdict on stdout."""

    last_cmd: str | None = None

    def __init__(self, cmd, **kwargs):
        _FakePreflight.last_cmd = cmd
        self.stderr = iter(
            [
                "2026-09-06 08:00:29,011 - __main__ - DEBUG - Starting preflight validation checks...\n",
                "2026-09-06 08:00:29,011 - __main__ - DEBUG - Running check: GPU Configuration\n",
                "2026-09-06 08:00:29,046 - __main__ - DEBUG - Running check: GPU Matrix Multiplication\n",
                "2026-09-06 08:00:45,216 - __main__ - DEBUG - Running check: VerifyX (RAM/Storage/Network)\n",
            ]
        )
        self.stdout = _Out(self.verdict)
        self.returncode = 0

    verdict = '{\n  "passed": true\n}\n'

    def wait(self):
        return self.returncode


class _Out:
    def __init__(self, text):
        self._text = text

    def read(self):
        return self._text


RUNNER = "daturaai/compute-subnet-executor-runner:latest"
EXECUTOR = "daturaai/compute-subnet-executor@sha256:aa"
BAKED_COMPOSE = f"services:\n  executor:\n    image: {EXECUTOR}\n  autoheal:\n    image: willfarrell/autoheal\n"
CURRENT_NODE_IMAGES = {RUNNER, "daturaai/lium-watchtower:1.1.1", EXECUTOR, "willfarrell/autoheal", mine.PREFLIGHT_IMAGE}


def _disk(monkeypatch, free_bytes: float, available_images: set = frozenset()) -> list:
    calls = []

    def fake_run(cmd, check=True, capture=True, cwd=None):
        calls.append(cmd)
        if "DockerRootDir" in cmd:
            return "/var/lib/docker\n", ""
        if "config --images" in cmd:
            # the unrendered app template is never asked: it needs EXECUTOR_IMAGE_SHA256, which only the runner sets
            assert "app.yml" not in cmd
            return f"{RUNNER}\ndaturaai/lium-watchtower:1.1.1\n", ""
        if cmd.startswith("docker run"):
            # a real docker run would pull a missing image; the check must never get here without the runner local
            assert RUNNER in available_images
            assert "--pull" not in cmd  # Docker before 20.10 has no --pull on docker run
            return BAKED_COMPOSE, ""
        if cmd.split()[-1].strip("'") not in available_images:  # docker image inspect <ref>
            raise RuntimeError(f"Command failed (1): {cmd}")
        return "[]", ""

    monkeypatch.setattr(mine, "_run", fake_run)
    monkeypatch.setattr(mine.shutil, "disk_usage", lambda path: SimpleNamespace(free=free_bytes))
    return calls


# 139e9 bytes is 129.5 GiB: under the 130 GiB the validator's GiB floor plus the image reserve needs; a stale
# executor image or a missing runner image leaves the current images to pull


def test_start_executor_without_a_register_token_does_not_recreate_a_running_executor(monkeypatch, tmp_path: Path) -> None:
    calls: list[str] = []

    def fake_run(cmd, check=True, capture=True, cwd=None):
        calls.append(cmd)
        if "ps -q executor" in cmd:
            return "abc123\n", ""
        if cmd.startswith("docker inspect"):
            return "healthy\n", ""
        return "", ""

    monkeypatch.setattr(mine, "_run", fake_run)
    monkeypatch.setattr(mine.time, "sleep", lambda s: None)

    mine._start_executor(tmp_path)

    assert [c for c in calls if c.startswith("docker compose up")] == ["docker compose up -d"]


def test_rental_pods_counts_every_pod_that_still_has_a_renter(monkeypatch) -> None:
    states = {"pod_new": "created", "pod_up": "running", "pod_loop": "restarting", "pod_gone": "exited", "filler_1": "running"}
    monkeypatch.setattr(mine, "_run", lambda cmd, check=True: (
        "\n".join(name for name, state in states.items() if f"--filter status={state} " in cmd), ""))

    assert mine._rental_pods() == ["pod_new", "pod_up", "pod_loop"]


def test_start_executor_does_not_recreate_under_running_rentals(monkeypatch, tmp_path: Path) -> None:
    calls: list[str] = []
    warnings: list[str] = []

    def fake_run(cmd, check=True, capture=True, cwd=None):
        calls.append(cmd)
        if cmd.startswith("docker ps --filter status=created --filter status=running "):
            return "filler_1\npod_abc\nexecutor-executor-1\n", ""
        if "ps -q executor" in cmd:
            return "abc123\n", ""
        if cmd.startswith("docker inspect"):
            return "healthy\n", ""
        return "", ""

    monkeypatch.setattr(mine, "_run", fake_run)
    monkeypatch.setattr(mine.time, "sleep", lambda s: None)
    monkeypatch.setattr(mine.console, "warning", warnings.append)

    mine._start_executor(tmp_path, recreate=True)

    assert [c for c in calls if c.startswith("docker compose up")] == ["docker compose up -d --no-recreate"]
    assert warnings and "1 rental(s) running" in warnings[0]


def test_start_executor_keeps_a_running_runner_under_rentals(monkeypatch, tmp_path: Path) -> None:
    """A plain `up -d` recreates a runner whose config changed, and the runner force-recreates the executor."""
    calls: list[str] = []

    def fake_run(cmd, check=True, capture=True, cwd=None):
        calls.append(cmd)
        if cmd.startswith("docker ps --filter status=created --filter status=running "):
            return "pod_abc\n", ""
        if "ps -q --status running executor-runner" in cmd or "ps -q executor" in cmd:
            return "abc123\n", ""
        if cmd.startswith("docker inspect"):
            return "healthy\n", ""
        return "", ""

    monkeypatch.setattr(mine, "_run", fake_run)
    monkeypatch.setattr(mine.time, "sleep", lambda s: None)

    mine._start_executor(tmp_path)

    assert [c for c in calls if c.startswith("docker compose up")] == ["docker compose up -d --no-recreate"]


def test_start_executor_does_not_recreate_containers_under_rentals_when_starting_a_stopped_runner(monkeypatch, tmp_path: Path) -> None:
    """With the runner down, `up -d` starts it, but a changed config must not recreate the executor under rentals."""
    calls: list[str] = []

    def fake_run(cmd, check=True, capture=True, cwd=None):
        calls.append(cmd)
        if cmd.startswith("docker ps --filter status=created --filter status=running "):
            return "pod_abc\n", ""
        if "ps -q executor" in cmd:
            return "abc123\n", ""
        if cmd.startswith("docker inspect"):
            return "healthy\n", ""
        return "", ""

    monkeypatch.setattr(mine, "_run", fake_run)
    monkeypatch.setattr(mine.time, "sleep", lambda s: None)

    mine._start_executor(tmp_path)

    assert [c for c in calls if c.startswith("docker compose up")] == ["docker compose up -d --no-recreate"]


def test_failed_preflight_pull_stops_with_its_error() -> None:
    import subprocess

    pull = subprocess.Popen("echo 'toomanyrequests: rate limit' >&2; exit 1", shell=True, text=True, stderr=subprocess.PIPE)
    with pytest.raises(Exception, match="toomanyrequests: rate limit"):
        mine._finish_preflight_pull(pull)
    mine._finish_preflight_pull(subprocess.Popen("true", shell=True, text=True, stderr=subprocess.PIPE))


def test_a_stray_word_in_the_command_stops_before_the_install(monkeypatch) -> None:
    from click.testing import CliRunner

    monkeypatch.setattr(mine, "_validate_executor", lambda *a, **k: pytest.fail("reached the node check"))

    result = CliRunner().invoke(mine.mine_command, ["--auto", "-k", "hk", "--gpu-utilization-limit", "100", "12"])

    assert result.exit_code == 2
    assert "Unexpected '12'" in result.output


def test_a_word_after_the_debug_flag_stops_before_the_install(monkeypatch) -> None:
    from click.testing import CliRunner

    monkeypatch.setattr(mine, "_validate_executor", lambda *a, **k: pytest.fail("reached the node check"))

    result = CliRunner().invoke(mine.mine_command, ["--auto", "-k", "hk", "--debug", "12"])

    assert result.exit_code == 2
    assert "Unexpected '12'" in result.output


def _serve_version(status: int):
    import http.server
    import threading

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(status)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def _no_healthcheck_run(cmd, check=True, capture=True, cwd=None):
    if "ps -q executor" in cmd:
        return "abc123\n", ""
    if cmd.startswith("docker inspect"):
        assert check is False  # a container without a healthcheck fails this inspect
        return "", "nil pointer evaluating *types.Health.Status"
    return "", ""


@pytest.mark.parametrize("status", [200, 500])
def test_start_executor_without_a_healthcheck_returns_once_the_api_answers(monkeypatch, tmp_path: Path, status) -> None:
    """lium-io DAH-7125: the executor has no Docker healthcheck; any answer of its API is the start signal."""
    server = _serve_version(status)
    try:
        (tmp_path / ".env").write_text(f"EXTERNAL_PORT={server.server_address[1]}\n")
        monkeypatch.setattr(mine, "_run", _no_healthcheck_run)
        monkeypatch.setattr(mine, "_rental_pods", lambda: [])

        mine._start_executor(tmp_path, wait_secs=5)
    finally:
        server.shutdown()
        server.server_close()


def test_start_executor_without_a_healthcheck_times_out_while_the_api_is_silent(monkeypatch, tmp_path: Path) -> None:
    server = _serve_version(200)
    port = server.server_address[1]
    server.shutdown()
    server.server_close()
    (tmp_path / ".env").write_text(f"EXTERNAL_PORT={port}\n")
    monkeypatch.setattr(mine, "_run", _no_healthcheck_run)
    monkeypatch.setattr(mine, "_rental_pods", lambda: [])
    monkeypatch.setattr(mine, "_compose_diagnostics", lambda d: "")
    monkeypatch.setattr(mine.time, "sleep", lambda s: None)
    ticks = iter([0.0, 0.0, 10.0, 10.0])
    monkeypatch.setattr(mine.time, "time", lambda: next(ticks))

    with pytest.raises(Exception, match="timed out after 5s"):
        mine._start_executor(tmp_path, wait_secs=5)


def test_start_executor_without_a_healthcheck_ignores_an_environment_proxy(monkeypatch, tmp_path: Path) -> None:
    """Review on #475: a proxy in http_proxy answered 500 for the silent executor and the wait reported it started."""
    proxy = _serve_version(500)
    silent = _serve_version(200)
    port = silent.server_address[1]
    silent.shutdown()
    silent.server_close()
    try:
        (tmp_path / ".env").write_text(f"EXTERNAL_PORT={port}\n")
        monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{proxy.server_address[1]}")
        monkeypatch.setenv("no_proxy", "")
        monkeypatch.setattr(mine, "_run", _no_healthcheck_run)
        monkeypatch.setattr(mine, "_rental_pods", lambda: [])
        monkeypatch.setattr(mine, "_compose_diagnostics", lambda d: "")
        monkeypatch.setattr(mine.time, "sleep", lambda s: None)
        ticks = iter([0.0, 0.0, 10.0, 10.0])
        monkeypatch.setattr(mine.time, "time", lambda: next(ticks))

        with pytest.raises(Exception, match="timed out after 5s"):
            mine._start_executor(tmp_path, wait_secs=5)
    finally:
        proxy.shutdown()
        proxy.server_close()


# what libdmcompverify prints for a check that ends without a UUID (its real output, cipher shortened)
_CIPHER_OUT = "Encrypted result (in hex):\n72 6e 16 68\nRaw cipher text:rn\x16h\ufffd'v\ufffd1\nCipher text str:726e1668\n"
_NO_UUID = "GPU matrix computation completed but failed to extract UUID"


@pytest.mark.parametrize("library_line, shown", [
    ("Failed to allocate d_A: CUDA driver version is insufficient for CUDA runtime version", "too old: while no rental runs"),
    ("Failed to allocate d_A: system not yet initialized", "Start NVIDIA Fabric Manager"),
    ("Failed to allocate d_C: out of memory", "not a Lium pod (`pod_*`) or `filler_*` container"),
    ("Failed to allocate d_A: system has unsupported display driver / cuda driver combination", "match: while no rental runs"),
    ("cudaMemcpy Error: unknown error", "cudaMemcpy Error: unknown error"),
    ("Execution of Decrypt Cipher Text: 0.1", "Full output: docker run --rm --gpus all"),
])
@pytest.mark.parametrize("stream", ["out", "err"])
def test_failed_verdict_shows_the_gpu_library_error(monkeypatch, library_line, shown, stream) -> None:
    class Failed(_FakePreflight):
        verdict = _CIPHER_OUT + (f"{library_line}\n" if stream == "out" else "") + (
            f'{{\n  "passed": false,\n  "message": "GPU Matrix Multiplication: {_NO_UUID}"\n}}\n'
        )

        def __init__(self, cmd, **kwargs):
            super().__init__(cmd, **kwargs)
            self.stderr = iter([
                *self.stderr,
                *([f"{library_line}\n"] if stream == "err" else []),
                f"2026-12-25 08:00:45,216 - preflight - ERROR - Matrix validation failed: {_NO_UUID}\n",
                "Traceback (most recent call last):\n",
                f'    raise ExecuteError("{_NO_UUID}")\n',
            ])

    monkeypatch.setattr("subprocess.Popen", Failed)
    with pytest.raises(Exception) as failed:
        mine._validate_executor()
    text = str(failed.value)
    assert text.startswith(f"GPU Matrix Multiplication: {_NO_UUID}\n") and shown in text
    assert text.count(_NO_UUID) == 1 and "ipher" not in text and "\ufffd" not in text
    assert (library_line in text) is ("Execution" not in library_line)
