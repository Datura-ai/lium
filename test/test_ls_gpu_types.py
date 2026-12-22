"""`lium ls` opens with one row per GPU type, and an unknown `--gpu` name is a coded failure."""

import json

import pytest

from test_ls_reliable import _executor_dict, _map, _run_ls
from lium.cli.ls import command as ls_command_module


def _node(node_id: str, gpu: str, price: float):
    node = _map(_executor_dict(node_id, price_per_gpu=price))
    node.gpu_type, node.price_per_gpu = gpu, price
    return node


FLEET = [_node("h200-dear", "H200", 3.0), _node("h100", "H100", 2.5), _node("h200-cheap", "H200", 2.0)]


def _ls(monkeypatch, *args):
    monkeypatch.setenv("COLUMNS", "200")
    result, _ = _run_ls(monkeypatch, FLEET, *args)
    return result


def _stored_rows(monkeypatch, *args):
    """The ids `lium up <index>` would rent after this listing."""
    from click.testing import CliRunner
    from lium.cli.cli import cli

    _run_ls(monkeypatch, FLEET)  # installs the fake client
    stored = []
    monkeypatch.setattr(ls_command_module, "store_executor_selection", lambda executors: stored.extend(executors))
    assert CliRunner().invoke(cli, ["ls", *args]).exit_code == 0
    return [node.id for node in stored]


def test_plain_ls_has_one_row_per_type_and_up_rents_its_cheapest_node(monkeypatch):
    output = _ls(monkeypatch).output

    rows = [line.split() for line in output.splitlines() if line.strip()[:2] in ("1 ", "2 ")]
    assert [(row[1], row[3], row[4]) for row in rows] == [("H200", "2", "2.00"), ("H100", "1", "2.50")]
    assert _stored_rows(monkeypatch) == ["h200-cheap", "h100"]


@pytest.mark.parametrize("args", [("--sort", "price_gpu"), ("--limit", "9"), ("--format", "json")])
def test_any_option_lists_every_node(monkeypatch, args):
    assert _stored_rows(monkeypatch, *args) == ["h200-cheap", "h100", "h200-dear"]


@pytest.mark.parametrize("args", [(), ("--format", "json"), ("--max-price", "9")])
def test_unknown_gpu_name_exits_2_and_names_the_known_types(monkeypatch, args):
    result = _ls(monkeypatch, "--gpu", "H1000", *args)

    assert result.exit_code == 2, result.output
    assert "No GPU type matches 'H1000'" in result.output and "H100, H200" in result.output


def test_unknown_gpu_name_is_a_coded_json_error(monkeypatch):
    result = _ls(monkeypatch, "--gpu", "H1000", "--format", "json")

    assert result.stdout == ""
    failure = json.loads(result.stderr)
    assert failure["error"]["code"] == "unknown_gpu_type"
    assert failure["data"]["known_gpu_types"] == ["H100", "H200"]
