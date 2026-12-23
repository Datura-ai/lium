"""DAH-7294: a half-set or out-of-range intro price never reaches the portal."""

from __future__ import annotations

from typing import Any

import pytest

from lium.provider.client import ProviderClient
from lium.provider.errors import ProviderError


class _Portal:
    def __init__(self) -> None:
        self.puts: list[Any] = []

    def put(self, path, *, json_body=None, auth=True):
        self.puts.append((path, json_body))
        return {"success": True}


def _client(fake_signer, tmp_token_store, portal: _Portal) -> ProviderClient:
    return ProviderClient(signer=fake_signer, token_store=tmp_token_store, http=portal)  # type: ignore[arg-type]


def test_set_and_clear_send_the_portal_payload(fake_signer, tmp_token_store) -> None:
    portal = _Portal()
    client = _client(fake_signer, tmp_token_store, portal)

    client.set_node_intro_price("node-1", 1.5, 168)
    client.set_node_intro_price("node-1", None, None)

    assert portal.puts == [
        ("/executors/node-1/intro-price", {"intro_price_per_gpu": 1.5, "intro_hours": 168}),
        ("/executors/node-1/intro-price", {"intro_price_per_gpu": None, "intro_hours": None}),
    ]


@pytest.mark.parametrize("price,hours", [(1.5, None), (None, 48), (0.0, 48), (1.5, 23), (1.5, 721)])
def test_a_half_or_out_of_range_intro_is_refused_before_any_request(
    fake_signer, tmp_token_store, price, hours
) -> None:
    portal = _Portal()
    with pytest.raises(ProviderError) as refused:
        _client(fake_signer, tmp_token_store, portal).set_node_intro_price("node-1", price, hours)
    assert portal.puts == []
    # review 6106547164: the intro's own hint, not the generic gpu_count/port/email one
    assert refused.value.hint is not None
    assert "intro_hours 24 to 720" in refused.value.hint
    assert "gpu_count" not in refused.value.hint

