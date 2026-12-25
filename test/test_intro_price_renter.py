"""DAH-7294: the SDK reads a node's intro price, which `lium up` quotes and sends with the rent."""

from lium.sdk import Config, Lium


def _map(**extra):
    executor = {
        "id": "n1",
        "machine_name": "NVIDIA H200 8x",
        "executor_ip_address": "203.0.113.4",
        "price_per_gpu": 2.0,
        "status": "available",
        "location": {},
        "specs": {"gpu": {"count": 8, "details": [{"name": "H200", "capacity": 143771}]}},
        **extra,
    }
    return Lium(Config(api_key="test-key"))._dict_to_executor_info(executor)


def test_the_intro_price_is_read_off_the_listing():
    node = _map(intro_price_per_gpu=1.5, intro_hours=24)
    assert (node.intro_price_per_gpu, node.intro_hours) == (1.5, 24)
    assert (_map().intro_price_per_gpu, _map().intro_hours) == (None, None)
    assert _map(intro_price_per_gpu=None, intro_hours=None).intro_price_per_gpu is None
