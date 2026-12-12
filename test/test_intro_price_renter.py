"""DAH-7294: a renter sees a node's intro price in the SDK, `lium ls` and the `lium up` quote."""

from lium.cli.ls.display import build_executors_table, compact_executor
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


def test_lium_ls_marks_the_node_and_lists_its_intro_price_and_hours():
    intro, plain = _map(intro_price_per_gpu=1.5, intro_hours=24), _map(id="n2", price_per_gpu=1.8)

    _, rows, _, tip = build_executors_table([intro, plain], show_pareto=False)

    # sorting stays by the normal price: the $1.80 node comes before the $2.00 one with a $1.50 intro
    assert [r.id for r in rows] == ["n2", "n1"]
    assert "% 2: $1.50/GPU·h for the first 24 h, then $2.00, on your first rental of this node" in tip
    assert "% 1:" not in tip
    assert compact_executor(intro, False, 2)["intro_price_per_gpu"] == 1.5
    assert compact_executor(intro, False, 2)["intro_hours"] == 24
    assert compact_executor(plain, False, 1)["intro_price_per_gpu"] is None


def test_no_intro_rows_add_no_tip_line():
    _, _, _, tip = build_executors_table([_map()], show_pareto=False)
    assert "first rental of this node" not in tip
