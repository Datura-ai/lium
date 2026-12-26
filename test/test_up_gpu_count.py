"""`lium up` must not hand back a pod with fewer GPUs than were requested or billed.

Two failure modes were observed on real rentals: a pod comes up RUNNING with a
smaller GPU count than ``--count`` asked for, and a pod is billed for N GPUs
while ``nvidia-smi`` inside it sees fewer. Both used to exit 0 and connect.

The billed side of the comparison is the pod's own ``gpu_count`` from ``/pods``,
never the host's: for a GPU-split rental the nested executor still describes
the whole machine.
"""

from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from lium.cli.cli import cli
from lium.cli.up import command as up_module
from lium.cli.up.actions import (
    VerifyGpuCountAction,
)
from lium.cli.utils import EXIT_GENERAL_ERROR

NODE_ID = "id-brave-orbit-b9"
WHOLE_HOST = object()   # `free=` default: every GPU of the node is rentable


def _executor(gpu_count: int, free: int | None | object = WHOLE_HOST) -> SimpleNamespace:
    """A node with ``gpu_count`` GPUs; ``free`` GPUs rentable (default all; None: the API sent no count)."""
    return SimpleNamespace(
        id=NODE_ID,
        huid="brave-orbit-b9",
        gpu_type="H200",
        gpu_count=gpu_count,
        available_gpu_count=gpu_count if free == WHOLE_HOST else free,
        price_per_hour=8.0 * gpu_count,
        price_per_gpu=8.0,
        location={"country": "United States", "country_code": "US"},
        specs={"gpu": {"count": gpu_count}},
        download_speed=1000,
        upload_speed=1000,
        available_port_count=5,
        docker_in_docker=False,
        max_cuda_version=12.8,
        tier="secure",
    )


def _pod(billed_gpus: int | None, host_gpus: int = 8) -> SimpleNamespace:
    """A RUNNING pod billed for ``billed_gpus`` (None: the API sent no count) on a ``host_gpus`` node."""
    return SimpleNamespace(
        id="pod-uuid-1234",
        huid="eager-wolf-aa",
        name="brave-orbit-b9",
        status="RUNNING",
        ssh_cmd="ssh root@203.0.113.10 -p 20022",
        ports={"22": 20022},
        executor=_executor(host_gpus),
        gpu_count=billed_gpus,
    )


def _nvidia_smi_output(count: int) -> str:
    return "".join(f"GPU {i}: NVIDIA H200 (UUID: GPU-{i:08d}-0000-0000-0000-000000000000)\n" for i in range(count))


class _FakeLium:
    """Stands in for the SDK: a node, the pod it produced, and what nvidia-smi says."""

    node_gpus = 8
    node_free: int | None | object = WHOLE_HOST
    billed_gpus: int | None = 8
    visible_gpus: int | None = 8   # None: nvidia-smi is not installed in the image
    exec_error: Exception | None = None
    removed: list[str] = []
    exec_commands: list[str] = []
    # a server without workspaces: `up` reads it for its workspace line
    workspaces = SimpleNamespace(current=lambda: None)
    up_kwargs: dict = {}   # what the CLI asked the SDK to rent

    def __init__(self, *args, **kwargs):
        pass

    def supports(self, feature):
        return False  # an older backend: no rent_by_spec, the client picks the node (DAH-3047)

    def get_executor(self, executor_id):
        return _executor(self.node_gpus, free=self.node_free)

    def ls(self, **kwargs):
        return [_executor(self.node_gpus, free=self.node_free)]

    def unknown_gpu_type(self, gpu):
        return None  # H200 is a known type: an empty pick is "No nodes available"

    def default_docker_template(self, executor_id):
        return SimpleNamespace(id="tpl-1", name="pytorch")

    def get_deployment_estimate(self, executor_id, template_id):
        return {}

    def up(self, **kwargs):
        _FakeLium.up_kwargs = dict(kwargs)
        return {"id": "pod-uuid-1234", "name": "brave-orbit-b9"}

    def ps(self):
        return [_pod(self.billed_gpus, host_gpus=self.node_gpus)]

    def wait_ready(self, pod, *, timeout=None, poll_interval=None, on_poll=None):
        # the CLI waits through Lium.wait_ready (DAH-2558); the pod here is ready on the first look
        return self.ps()[0]

    def exec(self, pod, command=None, env=None):
        _FakeLium.exec_commands.append(command)
        if self.exec_error:
            raise self.exec_error
        if self.visible_gpus is None:
            return {"success": False, "exit_code": 127, "stdout": "", "stderr": "bash: nvidia-smi: command not found\n"}
        return {"success": True, "exit_code": 0, "stdout": _nvidia_smi_output(self.visible_gpus), "stderr": ""}

    def rm(self, pod):
        _FakeLium.removed.append(pod.huid)


def _run_up(monkeypatch, *args, node_gpus=8, free=WHOLE_HOST, billed=8, visible=8, exec_error=None, by_node=False, yes=True,
            by_gpu=False):
    """Run `up`. A `-c` selects by --gpu filter (the count as a filter) unless `by_node`, where it is
    the number of the named node's GPUs to rent (DAH-3074). `yes=False` leaves the confirm prompt in."""
    _FakeLium.node_gpus = node_gpus
    _FakeLium.node_free = free
    _FakeLium.billed_gpus = billed
    _FakeLium.visible_gpus = visible
    _FakeLium.exec_error = exec_error
    _FakeLium.removed = []
    _FakeLium.exec_commands = []
    _FakeLium.up_kwargs = {}
    monkeypatch.setattr(up_module, "Lium", _FakeLium)
    monkeypatch.setattr(up_module, "ensure_config", lambda: None)
    target = ["--gpu", "H200"] if by_gpu or (not by_node and "-c" in args) else ["some-node-id"]
    return CliRunner().invoke(cli, ["up", *target, *(["-y"] if yes else []), "--no-ssh", *args])


def test_up_gpu_without_count_rents_one_gpu_when_the_server_advertises_no_rent_by_spec(monkeypatch):
    """DAH-8559: an unreadable or older /version must not turn the published one-GPU order into the whole host."""
    result = _run_up(monkeypatch, node_gpus=8, billed=1, visible=1, by_gpu=True)

    assert result.exit_code == 0, result.output
    assert _FakeLium.up_kwargs.get("gpu_count") == 1
    assert "(1×H200" in result.output and "$8.00/h" in result.output  # the pick names one card and its price


def test_up_gpu_with_count_one_takes_a_host_with_more_free_and_sends_the_count(monkeypatch):
    """DAH-8559: -c 1 kept only hosts with exactly one free and then sent no count (more could free up)."""
    result = _run_up(monkeypatch, "-c", "1", node_gpus=8, billed=1, visible=1)

    assert result.exit_code == 0, result.output
    assert _FakeLium.up_kwargs.get("gpu_count") == 1


@pytest.mark.parametrize("args, ssh_min, jupyter_min, refused", [
    (["-c", "1"], 4, 4, True),                 # below the known minimum: refused before the prompt
    (["-c", "1", "--jupyter"], 1, 4, True),    # a Jupyter rent takes the Jupyter minimum, not the SSH-only one
    (["-c", "1", "--jupyter", "--budget", "50"], 1, 4, True),  # lium#524 review: refused before the budget line
    (["-c", "1", "--budget", "50"], 1, 4, False),              # the SSH-only control still rents one
    (["-c", "1"], 1, 4, False),                # SSH-only allows one
    (["-c", "4"], 4, 4, False),                # at the minimum: sent as asked
    (["-c", "1"], None, None, False),          # unknown minimum: left to the API, as before
])
def test_up_node_refuses_a_count_below_its_known_minimum(monkeypatch, args, ssh_min, jupyter_min, refused):
    """Growth 21 Dec: `lium up <node> -c 1` showed a one-card confirmation on a node that rents at least four."""
    plain = _executor

    def with_minimum(*a, **kw):
        executor = plain(*a, **kw)
        executor.whole_host_only = executor.whole_host_only_ssh_only = False
        executor.min_gpu_count, executor.min_gpu_count_ssh_only = jupyter_min, ssh_min
        return executor

    monkeypatch.setitem(globals(), "_executor", with_minimum)
    count = int(args[1])
    result = _run_up(monkeypatch, *args, node_gpus=8, billed=count, visible=count, by_node=True)

    if refused:
        assert result.exit_code != 0 and "at least 4" in result.output, result.output
        assert "$" not in result.output and "Est. deploy" not in result.output, result.output  # no price or quote first
        assert _FakeLium.up_kwargs == {}  # nothing rented, never raised to the minimum
    else:
        assert _FakeLium.up_kwargs.get("gpu_count") == count, result.output


def test_listing_json_carries_the_minimum_and_whole_host_policy():
    """Growth 21 Dec: five different rent policies gave identical `ls --format json` rows."""
    from lium.cli.ls.display import compact_executor

    node = _executor(8)
    node.link = node.nvlink = node.p2p = node.interconnect = None
    node.whole_host_only, node.whole_host_only_ssh_only = False, False
    node.min_gpu_count, node.min_gpu_count_ssh_only = 4, 1
    row = compact_executor(node, False, 1)
    assert (row["min_gpu_count"], row["min_gpu_count_ssh_only"]) == (4, 1)
    assert (row["whole_host_only"], row["whole_host_only_ssh_only"]) == (False, False)
    unknown = _executor(8)
    unknown.link = unknown.nvlink = unknown.p2p = unknown.interconnect = None
    assert compact_executor(unknown, False, 1)["whole_host_only"] is None  # unknown stays unknown, not "whole"


def test_up_gpu_without_count_skips_a_whole_host_only_node(monkeypatch):
    """DAH-8559: a node that rents whole only cannot serve one GPU, so nothing is rented on it."""
    plain = _executor

    def whole_host_only(*args, **kwargs):
        executor = plain(*args, **kwargs)
        executor.whole_host_only = executor.whole_host_only_ssh_only = True
        return executor

    monkeypatch.setitem(globals(), "_executor", whole_host_only)
    result = _run_up(monkeypatch, node_gpus=8, by_gpu=True)

    assert result.exit_code != 0
    assert "No nodes available" in result.output
    assert "lium request H200 -n 1 --auto-rent --max-price" in " ".join(result.output.split())
    assert _FakeLium.up_kwargs == {}

    # an order that rents by itself knows no country, so this search only names the one that asks
    result = _run_up(monkeypatch, "--country", "FR", node_gpus=8, by_gpu=True)
    assert "lium request H200" in " ".join(result.output.split()) and "--auto-rent" not in result.output


@pytest.mark.parametrize("gpu, count, jupyter", [("H200", None, False), ("H200", 2, False), ("H200", 2, True),
                                                 (None, 1, False)])
def test_the_listing_pick_skips_a_node_whose_minimum_is_above_the_count(gpu, count, jupyter):
    """lium#520 review: a cheaper node with a four-GPU minimum was picked for one or two GPUs; the API refused."""
    from lium.cli.up.actions import ResolveExecutorAction

    cheap, fitting = _executor(8), _executor(8)
    cheap.id, cheap.price_per_gpu, fitting.id, fitting.price_per_gpu = "cheap", 0.30, "fitting", 0.50
    for node, minimum in ((cheap, 4), (fitting, 1)):
        node.whole_host_only = node.whole_host_only_ssh_only = False
        node.min_gpu_count = node.min_gpu_count_ssh_only = minimum
    if jupyter:
        cheap.min_gpu_count_ssh_only = 1  # only the Jupyter rent's own minimum applies to a Jupyter rent
    lium = SimpleNamespace(supports=lambda feature: False, ls=lambda **kwargs: [cheap, fitting])

    result = ResolveExecutorAction().execute({"lium": lium, "gpu": gpu, "count": count, "jupyter": jupyter})

    assert result.ok and result.data["executor"].id == "fitting"
    assert result.data["requested_gpu_count"] == (count or 1)


def test_up_fails_on_a_silent_gpu_downgrade(monkeypatch):
    """Requested 8, billed 1: the pod is named, both numbers are shown, exit is non-zero."""
    result = _run_up(monkeypatch, "-c", "8", node_gpus=8, billed=1)

    assert result.exit_code == EXIT_GENERAL_ERROR
    assert "requested 8" in result.output
    assert "billed for 1" in result.output
    assert NODE_ID in result.output
    assert "eager-wolf-aa" in result.output
    # Without --strict-gpus the pod is left for the caller to inspect or remove.
    assert _FakeLium.removed == []


def test_up_without_count_on_a_split_host_still_catches_a_downgrade(monkeypatch):
    """2 free, billed for 1: fewer than the rent could take is still a mismatch."""
    result = _run_up(monkeypatch, node_gpus=8, free=2, billed=1)

    assert result.exit_code == EXIT_GENERAL_ERROR
    assert "requested 2" in result.output
    assert "billed for 1" in result.output


def test_strict_gpus_removes_a_downgraded_pod(monkeypatch):
    result = _run_up(monkeypatch, "-c", "8", "--strict-gpus", node_gpus=8, billed=1)

    assert result.exit_code == EXIT_GENERAL_ERROR
    assert _FakeLium.removed == ["eager-wolf-aa"]
    assert "removed" in result.output


def test_strict_gpus_removes_a_pod_with_phantom_gpus(monkeypatch):
    result = _run_up(
        monkeypatch, "-c", "4", "--verify-gpus", "--strict-gpus", node_gpus=4, billed=4, visible=2
    )

    assert result.exit_code == EXIT_GENERAL_ERROR
    assert _FakeLium.removed == ["eager-wolf-aa"]


def test_strict_gpus_keeps_a_pod_it_could_not_check(monkeypatch):
    """An SSH failure is not evidence of a bad pod; strict mode must not remove it."""
    result = _run_up(
        monkeypatch,
        "-c", "4", "--verify-gpus", "--strict-gpus",
        node_gpus=4, billed=4, exec_error=RuntimeError("no SSH key configured"),
    )

    assert result.exit_code == EXIT_GENERAL_ERROR
    assert "Could not verify GPU count" in result.output
    assert _FakeLium.removed == []


# --- the billed side is the pod's count, not the host's -----------------------------------------


def test_split_rental_matches_when_the_pod_has_what_was_asked():
    result = VerifyGpuCountAction().execute({
        "lium": None, "pod": _pod(2, host_gpus=8), "expected_count": 2, "executor_id": NODE_ID,
    })

    assert result.ok is True, result.error
    assert result.data["billed"] == 2


def test_split_rental_fewer_than_asked_is_a_mismatch():
    result = VerifyGpuCountAction().execute({
        "lium": None, "pod": _pod(2, host_gpus=8), "expected_count": 8, "executor_id": NODE_ID,
    })

    assert result.ok is False
    assert result.data["mismatch"] is True
    assert "requested 8, pod is billed for 2" in result.error


# --- nvidia-smi -L is read by exit code and GPU lines, not by counting output lines -------------


# --- sshd may not be listening yet when the pod turns RUNNING ------------------------------------


# `lium up <node> -c N` rents N GPUs of a splittable node (DAH-3074). Before, `-c` was only a filter
# for auto-selection and was rejected next to a node id, so a renter could not ask for 1 GPU of a
# 3×RTX 3090 node from the CLI although the API allows it. These check that --count is allowed with a
# node id, that the SDK sends `gpu_count` only when one was asked for, and that the rent action threads it.




def test_up_partial_count_on_a_whole_host_only_node_is_refused_before_renting(monkeypatch):
    """Listing min_gpu_count_for_rental null = whole host only: -c 2 of 8 fails with the full count."""
    plain = _executor

    def whole_host_only(*args, **kwargs):
        executor = plain(*args, **kwargs)
        executor.whole_host_only = executor.whole_host_only_ssh_only = True
        return executor

    monkeypatch.setitem(globals(), "_executor", whole_host_only)
    result = _run_up(monkeypatch, "-c", "2", node_gpus=8, by_node=True)

    assert result.exit_code != 0
    assert "rents whole only. Request all 8 GPUs." in result.output
    assert _FakeLium.up_kwargs == {}


@pytest.mark.parametrize("jupyter, refused", [((), False), (("--jupyter",), True)])
def test_up_partial_count_uses_the_ssh_only_minimum_without_jupyter(monkeypatch, jupyter, refused):
    """A node whole-only for a Jupyter rent but splittable SSH-only (DAH-5806): -c 2 rents without --jupyter."""
    plain = _executor

    def ssh_only_split(*args, **kwargs):
        executor = plain(*args, **kwargs)
        executor.whole_host_only, executor.whole_host_only_ssh_only = True, False
        return executor

    monkeypatch.setitem(globals(), "_executor", ssh_only_split)
    result = _run_up(monkeypatch, "-c", "2", *jupyter, node_gpus=8, billed=2, visible=2, by_node=True)

    assert ("rents whole only. Request all 8 GPUs." in result.output) is refused
    assert (_FakeLium.up_kwargs.get("gpu_count") == 2) is not refused


def test_up_whole_host_only_without_a_partial_count_leaves_the_count_to_the_backend(monkeypatch):
    """Listed gpu_count can differ from the GPU rows the API counts: no refusal, no count sent."""
    plain = _executor

    def whole_host_only(*args, **kwargs):
        executor = plain(*args, **kwargs)
        executor.whole_host_only = executor.whole_host_only_ssh_only = True
        return executor

    monkeypatch.setitem(globals(), "_executor", whole_host_only)
    _run_up(monkeypatch, node_gpus=8, free=7, billed=7, visible=7, by_node=True)

    assert "rents whole only" not in str(_FakeLium.up_kwargs)
    assert _FakeLium.up_kwargs.get("gpu_count") is None
    assert _FakeLium.up_kwargs


def test_up_whole_host_only_explicit_count_is_sent_as_given(monkeypatch):
    """An explicit -c is never dropped: the API refuses it rather than billing a bigger rental."""
    plain = _executor

    def whole_host_only(*args, **kwargs):
        executor = plain(*args, **kwargs)
        executor.whole_host_only = executor.whole_host_only_ssh_only = True
        return executor

    monkeypatch.setitem(globals(), "_executor", whole_host_only)
    _run_up(monkeypatch, "-c", "8", node_gpus=8, free=7, billed=8, visible=8, by_node=True)

    assert _FakeLium.up_kwargs.get("gpu_count") == 8


def test_up_quotes_the_named_nodes_intro_price(monkeypatch):
    """DAH-7294: the quote says 'first N h at $X/h, then $Y/h on your first rental of this node'."""
    plain = _executor

    def with_intro(*args, **kwargs):
        executor = plain(*args, **kwargs)
        executor.intro_price_per_gpu, executor.intro_hours = 6.0, 24
        return executor

    monkeypatch.setitem(globals(), "_executor", with_intro)
    result = _run_up(monkeypatch, by_node=True)

    # the console wraps the line: compare with the whitespace collapsed
    assert "first 24 h at $48.00/h, then $64.00/h on your first rental of this node" in " ".join(result.output.split())


def _with_intro(monkeypatch, price=6.0, hours=24):
    plain = _executor

    def with_intro(*args, **kwargs):
        executor = plain(*args, **kwargs)
        executor.intro_price_per_gpu, executor.intro_hours = price, hours
        return executor

    monkeypatch.setitem(globals(), "_executor", with_intro)


def test_up_sends_the_intro_price_it_quoted(monkeypatch):
    """DAH-7662: the rent carries the quoted intro, so the server refuses it rather than bill the full price."""
    _with_intro(monkeypatch)
    _run_up(monkeypatch, by_node=True)

    assert _FakeLium.up_kwargs.get("expected_intro_price_per_gpu_hour") == 6.0


def test_up_without_an_intro_sends_no_intro_quote(monkeypatch):
    _run_up(monkeypatch, by_node=True)

    assert "expected_intro_price_per_gpu_hour" not in _FakeLium.up_kwargs


def test_up_refused_with_price_changed_is_not_reported_as_rented(monkeypatch):
    """DAH-7662: the intro was removed after the prompt; the 409 exits non-zero with the server's message."""
    from lium.sdk import LiumError

    message = "The intro price of $6.00/GPU/hr shown for this node no longer applies"

    def refused(self, **kwargs):
        _FakeLium.up_kwargs = dict(kwargs)
        raise LiumError(message, code="price_changed")

    _with_intro(monkeypatch)
    monkeypatch.setattr(_FakeLium, "up", refused)
    result = _run_up(monkeypatch, by_node=True)

    output = " ".join(result.output.split())
    assert result.exit_code != 0
    assert message in output and "lium up' again" in output
    assert "created; waiting" not in output and _FakeLium.exec_commands == []
