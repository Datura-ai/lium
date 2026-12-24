"""`lium ls` and the SDK with the three tiers: secure, flex and spot, and a value a newer API may add."""

from __future__ import annotations

import json

import pytest

from lium.cli.ls import display, filters
from lium.sdk import Config, ExecutorInfo, Lium
from test.test_ls_reliable import _executor_dict, _run_ls


def _node(executor_id: str, tier: str | None) -> ExecutorInfo:
    return Lium(Config(api_key="test-key"))._dict_to_executor_info(_executor_dict(executor_id, tier=tier))


def _fleet() -> list[ExecutorInfo]:
    return [_node("secure-node", "secure"), _node("flex-node", "flex"), _node("spot-node", "spot")]


def test_the_sdk_passes_a_tier_it_does_not_know_through():
    node = _node("newer-node", "gold")

    assert node.tier == "gold"


@pytest.mark.parametrize("tier", ["secure", "flex", "spot"])
def test_ls_tier_lists_only_nodes_of_that_tier(monkeypatch, tier):
    result, _ = _run_ls(monkeypatch, _fleet(), "--tier", tier, "--format", "json")

    assert result.exit_code == 0, result.output
    assert [row["tier"] for row in json.loads(result.output)] == [tier]


def test_a_node_of_an_unknown_tier_is_listed_with_a_dash_and_left_out_of_secure():
    newer = _node("newer-node", "gold")

    assert display._tier_display(newer) == "—"
    assert filters.keep(newer, filters.NodeFilters(tier="secure")) is False


def test_the_table_shows_flex_by_name():
    assert "flex" in display._tier_display(_node("flex-node", "flex"))


def test_ls_shows_the_secure_gpus_of_a_node_its_own_spot_offer_rental_holds(monkeypatch):
    # DAH-7993: a Secure rent ends the Spot-offer rental, so its GPUs are free to a CLI (Secure) renter
    held = _executor_dict("held-node", available_gpu_count=0, spot_offer_only=True, spot_offer_gpu_count=8)
    flex_held = _executor_dict(
        "flex-node", tier="flex", available_gpu_count=0, spot_offer_only=True, spot_offer_gpu_count=8
    )
    fleet = [Lium(Config(api_key="test-key"))._dict_to_executor_info(d) for d in (held, flex_held)]

    result, _ = _run_ls(monkeypatch, fleet, "--format", "json")

    assert result.exit_code == 0, result.output
    free = {row["id"]: row["available_gpu_count"] for row in json.loads(result.output)}
    assert free == {"held-node": 8, "flex-node": 0}
