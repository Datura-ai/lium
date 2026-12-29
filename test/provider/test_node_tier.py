"""DAH-8952: ``node add --tier`` and ``node set-tier`` send the tier the portal takes."""

from __future__ import annotations

from typing import Any

import pytest
from click.testing import CliRunner

from lium.cli.provider.command import provider_command
from lium.provider.client import ProviderClient
from lium.provider.errors import ProviderError

ADD = ["node", "add", "--gpu-type", "H200", "--gpu-count", "8", "--ip", "203.0.113.42", "--price", "1.85"]
SENT = {"gpu_type": "H200", "gpu_count": 8, "ip_address": "203.0.113.42", "port": 8080, "price_per_gpu": 1.85}


class _Portal:
    def __init__(self) -> None:
        self.posts: list[Any] = []

    def post(self, path, *, json_body=None, auth=True):
        self.posts.append((path, json_body))
        return {"success": True}


@pytest.fixture
def portal(monkeypatch, fake_signer, tmp_token_store) -> _Portal:
    portal = _Portal()
    client = ProviderClient(signer=fake_signer, token_store=tmp_token_store, http=portal)  # type: ignore[arg-type]
    monkeypatch.setattr("lium.cli.provider.node.build_client", lambda *_: client)
    return portal


def _run(*args: str):
    return CliRunner().invoke(provider_command, ["-y", "--hotkey", "hk1", *args])


# no --tier sends no tier at all: the portal then keeps the old tier of a node re-added within 7 days
@pytest.mark.parametrize("extra,tier", [([], {}), (["--tier", "Secure"], {"tier": "secure"})])
def test_add_sends_a_tier_only_when_one_was_picked(portal, extra, tier) -> None:
    result = _run(*ADD, *extra)

    assert result.exit_code == 0, result.output
    assert portal.posts == [("/executors", SENT | tier)]


def test_set_tier_posts_the_tier(portal) -> None:
    result = _run("node", "set-tier", "node-1", "flex")

    assert result.exit_code == 0, result.output
    assert portal.posts == [("/executors/node-1/update-tier", {"tier": "flex"})]


@pytest.mark.parametrize("args", [[*ADD, "--tier", "gold"], ["node", "set-tier", "node-1", "gold"]])
def test_an_unknown_tier_is_refused_before_any_request(portal, args) -> None:
    assert _run(*args).exit_code == 2
    assert portal.posts == []


def test_the_sdk_refuses_an_unknown_tier(portal, fake_signer, tmp_token_store) -> None:
    client = ProviderClient(signer=fake_signer, token_store=tmp_token_store, http=portal)  # type: ignore[arg-type]
    with pytest.raises(ProviderError):
        client.set_node_tier("node-1", "gold")
    assert portal.posts == []


@pytest.mark.parametrize("args", [[*ADD, "--tier", "secure"], ["node", "set-tier", "node-1", "secure"]])
def test_dry_run_shows_the_tier_and_sends_nothing(portal, args) -> None:
    result = _run("--dry-run", *args)

    assert result.exit_code == 0, result.output
    assert "tier='secure'" in result.output
    assert portal.posts == []


def test_permanent_help_counts_the_7_days_from_the_end_of_the_notice() -> None:
    result = _run("node", "notice-period", "set", "--help")

    assert result.exit_code == 0, result.output
    assert "7 days after the notice ends, the node is deleted for good" in " ".join(result.output.split())
