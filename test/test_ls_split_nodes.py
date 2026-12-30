"""`lium ls --count N` with no exact match names the larger nodes that rent N, always with `-c N`."""

from __future__ import annotations

import json
from types import SimpleNamespace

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
    monkeypatch.setattr(ls_command_module, "store_executor_selection", lambda executors: None)
    return client


def _split_rows() -> list[dict]:
    return [_row(SPLITS, 7, 1), _row(WHOLE_ONLY, 8, None), _row(MINIMUM_TWO, 4, 2)]


def test_include_split_adds_only_nodes_that_rent_the_count(monkeypatch):
    client = _use_api(monkeypatch, [*_split_rows(), _row(ONE_FREE, 1, None)])

    assert [e.id for e in client.ls(gpu_count=1)] == [ONE_FREE]
    assert [e.id for e in client.ls(gpu_count=1, include_split=True)] == [SPLITS, ONE_FREE]


def test_table_prints_the_rent_command_with_the_count(monkeypatch):
    split = _use_api(monkeypatch, _split_rows()).ls(gpu_count=1, include_split=True)[0]

    result = CliRunner().invoke(cli, ["ls", "--count", "1"])

    assert result.exit_code == 0, result.output
    assert f"lium up {SPLITS} -c 1  # {split.huid}, 7/8×H100, $2.00/h, secure, United States" in result.output
    assert result.output.count("lium up ") == 1


def test_json_stays_empty_so_a_script_cannot_rent_the_whole_node(monkeypatch):
    _use_api(monkeypatch, _split_rows())

    result = CliRunner().invoke(cli, ["ls", "--count", "1", "--format", "json"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == []
    assert "-c 1" in result.stderr


def test_an_exact_match_is_listed_as_before(monkeypatch):
    _use_api(monkeypatch, [*_split_rows(), _row(ONE_FREE, 1, None)])

    result = CliRunner().invoke(cli, ["ls", "--count", "1", "--format", "json"])

    assert [node["id"] for node in json.loads(result.stdout)] == [ONE_FREE]
    assert "larger nodes" not in result.stderr


def test_sdk_ls_is_cheapest_per_gpu_first_and_unpriced_last(monkeypatch):
    rows = [{**_row(node_id, 8, 1), "price_per_gpu": price} for node_id, price in (("dear", 9.0), ("unpriced", 0), ("cheap", 2.0))]

    assert [e.id for e in _use_api(monkeypatch, rows).ls()] == ["cheap", "dear", "unpriced"]
