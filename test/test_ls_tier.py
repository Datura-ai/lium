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


def _offers_fleet() -> list[ExecutorInfo]:
    rows = [
        # its Spot offer, 6 GPUs free to Spot, 2 more held by a Spot rental a Secure rent would end
        _executor_dict("offer", spot_price_per_gpu=2.0, available_gpu_count=6, spot_offer_only=True,
                       spot_offer_gpu_count=2, intro_price_per_gpu=1.0, intro_hours=24),
        _executor_dict("offer-taken", spot_price_per_gpu=2.0, available_gpu_count=0, spot_offer_only=True,
                       spot_offer_gpu_count=8),
        _executor_dict("secure-only", spot_price_per_gpu=None, available_gpu_count=8),
        _executor_dict("spot-node", tier="spot", price_per_gpu=2.5, available_gpu_count=8),
    ]
    return [Lium(Config(api_key="test-key"))._dict_to_executor_info(row) for row in rows]


def test_ls_tier_spot_lists_the_spot_offer_of_a_secure_node(monkeypatch):
    result, _ = _run_ls(monkeypatch, _offers_fleet(), "--tier", "spot", "--format", "json")

    rows = json.loads(result.output)
    assert [(r["id"], r["tier"], r["price_per_gpu_hour"], r["available_gpu_count"]) for r in rows] == [
        ("offer:spot", "spot", 2.0, 6), ("spot-node", "spot", 2.5, 8),
    ]
    assert rows[0]["huid"].endswith(":spot") and rows[0]["intro_price_per_gpu"] is None


@pytest.mark.parametrize(("args", "ids"), [
    (["--max-price", "2.2"], ["offer:spot"]),  # judged on the Spot price
    (["--count", "8"], ["spot-node"]),  # the API counts the 2 held GPUs, which a Spot rent does not get
])
def test_ls_tier_spot_filters_the_offer_by_its_own_price_and_gpus(monkeypatch, args, ids):
    result, _ = _run_ls(monkeypatch, _offers_fleet(), "--tier", "spot", *args, "--format", "json")

    assert [row["id"] for row in json.loads(result.output)] == ids


def test_ls_without_a_tier_keeps_the_secure_row_only(monkeypatch):
    result, _ = _run_ls(monkeypatch, _offers_fleet(), "--format", "json")

    assert {row["id"]: row["price_per_gpu_hour"] for row in json.loads(result.output)} == {
        "offer": 3.25, "offer-taken": 3.25, "secure-only": 3.25, "spot-node": 2.5,
    }
