"""`lium ls --count N` lists every node that rents N, and `lium up` on a listed one rents N, never the whole node."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from lium.cli.cli import cli
from lium.cli.ls import command as ls_command_module
from lium.sdk import Config, Lium

SPLITS, WHOLE_ONLY, MINIMUM_TWO, ONE_FREE = "splits", "whole-only", "minimum-two", "one-free"


def _row(node_id: str, free: int, minimum: int | None) -> dict:
    return {
        "id": node_id,
        "machine_name": "NVIDIA H100 8x",
        "price_per_gpu": 2.0,
        "location": {"country": "United States", "country_code": "US"},
        "specs": {"gpu": {"count": 8, "details": [{"name": "H100", "capacity": 81559}]}},
        "tier": "secure",
        "available_gpu_count": free,
        "min_gpu_count_for_rental": minimum,
    }


def _use_api(monkeypatch, rows: list[dict]) -> Lium:
    """A client whose API compares the count filters with the free GPUs, as the server does."""
    client = Lium(Config(api_key="test-key"))

    def request(method, endpoint, params=None, **kwargs):
        low, high = params.get("gpu_count_gte", 0), params.get("gpu_count_lte", 99)
        found = [r for r in rows if low <= r["available_gpu_count"] <= high]
        return SimpleNamespace(json=lambda: found)

    client._request = request  # type: ignore[method-assign]
    client.workspaces = SimpleNamespace(current=lambda: None)
    monkeypatch.setattr(ls_command_module, "browsing_client", lambda _: (client, False))
    monkeypatch.setattr(ls_command_module, "store_executor_selection", lambda executors, count=None: None)
    return client


def _split_rows() -> list[dict]:
    return [_row(SPLITS, 7, 1), _row(WHOLE_ONLY, 8, None), _row(MINIMUM_TWO, 4, 2)]


def test_include_split_adds_only_nodes_that_rent_the_count(monkeypatch):
    client = _use_api(monkeypatch, [*_split_rows(), _row(ONE_FREE, 1, None)])

    assert [e.id for e in client.ls(gpu_count=1)] == [ONE_FREE]
    assert [e.id for e in client.ls(gpu_count=1, include_split=True)] == [SPLITS, ONE_FREE]


def test_count_lists_larger_nodes_with_the_price_of_the_count(monkeypatch):
    _use_api(monkeypatch, [*_split_rows(), _row(ONE_FREE, 1, None)])

    result = CliRunner().invoke(cli, ["ls", "--count", "1", "--format", "json"])

    rows = {row["id"]: row["price_per_hour_for_count"] for row in json.loads(result.stdout)}
    assert rows == {SPLITS: 2.0, ONE_FREE: 2.0}


def test_up_on_a_listed_node_rents_the_listed_count(monkeypatch, tmp_path):
    from lium.cli import utils
    from lium.cli.settings import config

    monkeypatch.setattr(config, "config_dir", tmp_path)
    node = _use_api(monkeypatch, _split_rows()).ls(gpu_count=1, include_split=True)[0]

    utils.store_executor_selection([node], 1)
    assert [utils.last_listed_count(name) for name in (SPLITS, node.huid, "1", "another-node")] == [1, 1, 1, None]
    utils.store_executor_selection([node])  # a later `ls` without --count
    assert utils.last_listed_count(SPLITS) is None


@pytest.mark.parametrize(("later", "rents"), [(None, 7), (4, 4)])
def test_up_yes_after_another_listing_never_rents_more_than_the_listed_count(monkeypatch, tmp_path, later, rents):
    from lium.cli import utils
    from lium.cli.settings import config
    from lium.cli.up import command as up_module

    monkeypatch.setattr(config, "config_dir", tmp_path)
    monkeypatch.setattr(up_module, "ensure_config", lambda: None)
    client = _use_api(monkeypatch, _split_rows())
    node = client.ls(gpu_count=1, include_split=True)[0]
    rented = []

    class Rented(Exception):
        pass

    def rent(**kwargs):
        rented.append(kwargs["gpu_count"])
        raise Rented

    client.default_docker_template = lambda _: SimpleNamespace(id="tpl")
    client.up = rent
    monkeypatch.setattr(up_module, "Lium", lambda **kwargs: client)
    utils.store_executor_selection([node], 1)
    utils.store_executor_selection([node], later)

    for target in (node.id, node.huid, "1"):
        refused = CliRunner().invoke(cli, ["up", target, "--yes", "--json", "--no-backup"])
        assert refused.exit_code == utils.EXIT_CONFIGURATION_ERROR
        assert f"Pass -c 1 or -c {rents}." in json.loads(refused.stderr.splitlines()[-1])["error"]["message"]
    assert rented == []

    for count in (1, rents):
        CliRunner().invoke(cli, ["up", node.id, "-c", str(count), "--yes", "--json", "--no-backup"])
    assert rented == [1, rents]
