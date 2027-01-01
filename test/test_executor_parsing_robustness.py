"""_dict_to_executor_info must not crash or misprice on sparse marketplace records,
and `lium config set template.default_id` must call an SDK method that exists."""

import pytest

from lium.sdk import Config, Lium


def _client():
    return Lium(Config(api_key="test"))


def _record(**overrides):
    base = {
        "id": "e1",
        "machine_name": "NVIDIA H100 80GB HBM3",
        "specs": {"gpu": {"count": 8, "details": [{"name": "NVIDIA H100 80GB HBM3"}] * 8}},
        "price_per_gpu": 2.0,
        "location": {},
    }
    base.update(overrides)
    return base


def test_reliability_score_is_read_and_absent_is_none():
    assert _client()._dict_to_executor_info(_record(reliability_score=81.2)).reliability_score == 81.2
    assert _client()._dict_to_executor_info(_record()).reliability_score is None


@pytest.mark.parametrize(
    "fields, expected",
    [
        ({"reliability_score": 99.0}, 99.0),
        ({"reliability_score": 99.0, "node_reliability_pct": None, "node_reliability_new": False}, 99.0),
        ({"reliability_score": 99.0, "node_reliability_pct": 95.0, "node_reliability_new": False}, 95.0),
        ({"reliability_score": 95.0, "node_reliability_pct": 99.0, "node_reliability_new": False}, 99.0),
        ({"reliability_score": 99.0, "node_reliability_pct": None, "node_reliability_new": True}, None),
    ],
    ids=["gate_off", "gate_on_not_established", "node_below_provider", "node_above_provider", "new_node"],
)
def test_reliability_score_is_the_one_lium_io_shows(fields, expected):
    """The per-node gate's score when the API sends it, the provider's otherwise, none for a new node."""
    assert _client()._dict_to_executor_info(_record(**fields)).reliability_score == expected


def test_tesla_v100_is_typed_v100_not_gpu():
    from lium.sdk.utils import extract_gpu_type, gpu_short_matches

    v100 = "NVIDIA Tesla V100 Tensor Core GPU"
    assert extract_gpu_type(v100) == "V100"
    assert _client()._dict_to_executor_info(_record(machine_name=v100, specs={})).gpu_type == "V100"
    assert gpu_short_matches("v100", extract_gpu_type(v100))
    # the names that already resolved keep their type
    for name, want in [("NVIDIA H100 80GB HBM3", "H100"), ("NVIDIA RTX PRO 6000 Blackwell Server Edition", "RTXPRO6000"),
                       ("NVIDIA GeForce RTX 4090", "RTX4090"), ("NVIDIA A100-SXM4-80GB", "A100"), ("Tesla T4", "T4")]:
        assert extract_gpu_type(name) == want


@pytest.mark.parametrize(
    "name", ["NVIDIA GeForce GTX 1660 Ti", "NVIDIA GeForce GTX 1660 SUPER", "NVIDIA GeForce GTX 1660"]
)
def test_a_gtx_card_is_typed_by_its_model_not_its_last_word(name):
    from lium.sdk.utils import extract_gpu_type, gpu_short_matches

    assert extract_gpu_type(name) == "GTX1660"
    assert gpu_short_matches("1660", extract_gpu_type(name)) and gpu_short_matches("gtx1660", extract_gpu_type(name))
    assert extract_gpu_type("NVIDIA GeForce GTX 1080") == "GTX1080"


@pytest.mark.parametrize(
    "name", ["NVIDIA CMP 170HX", "NVIDIA CMP 170HX 40GB", "NVIDIA CMP 170HX 80GB", "NVIDIA CMP170HX 80GB"]
)
def test_a_cmp_card_is_typed_by_its_model_not_its_memory(name):
    from lium.sdk.utils import extract_gpu_type, gpu_short_matches

    assert extract_gpu_type(name) == "CMP170HX"
    assert not gpu_short_matches("a100-converted", extract_gpu_type(name), name)
    assert all(gpu_short_matches(typed, "CMP170HX") for typed in ("cmp 170hx", "170HX"))
    assert not gpu_short_matches("a100", extract_gpu_type(name))
    assert gpu_short_matches("90hx", extract_gpu_type("NVIDIA CMP 90HX"))


def test_a_converted_card_says_so_and_is_never_found_by_a100():
    from types import SimpleNamespace

    from lium.sdk.utils import extract_gpu_type, gpu_name_matches

    name, a100 = "NVIDIA A100 80GB (converted CMP 170HX)", "NVIDIA A100-SXM4-80GB"
    assert (extract_gpu_type(name), extract_gpu_type(a100)) == ("A100-CONVERTED", "A100")
    for typed in ("a100-converted", "170HX", "CMP 170HX", name, name.removeprefix("NVIDIA ")):
        assert gpu_name_matches(typed, name), typed
    for typed in ("A100", "a100 80gb", "NVIDIA A100", "100", "80GB", a100):
        assert not gpu_name_matches(typed, name), typed

    client = _client()
    client._request = lambda *args, **kwargs: SimpleNamespace(json=lambda: [{"name": name}, {"name": a100}])
    assert client.unknown_gpu_type("nope") == client.gpu_short_types() == ["A100", "A100-CONVERTED"]


@pytest.mark.parametrize("selector", ["80GB", "80"])
def test_ls_resolves_the_old_cmp_capacity_to_its_full_catalog_name(monkeypatch, selector):
    from types import SimpleNamespace

    cmp80 = "NVIDIA CMP 170HX 80GB"
    names = ["NVIDIA H100 80GB HBM3", cmp80, "NVIDIA CMP 170HX 40GB"]

    def request(method, path, params=None):
        if path == "/machines":
            return SimpleNamespace(json=lambda: [{"name": name} for name in names])
        assert params["machine_names"] == (",".join(names[:2]) if selector == "80GB" else cmp80)
        return SimpleNamespace(json=lambda: [_record(machine_name=cmp80, specs={})])

    client = _client()
    monkeypatch.setattr(client, "_request", request)
    assert client.ls(gpu_type=selector)[0].gpu_type == "CMP170HX"
    assert client.unknown_gpu_type(selector) is None


@pytest.mark.parametrize(
    "name, want",
    [
        ("NVIDIA GB10", "GB10"),
        ("NVIDIA GB200", "GB200"),
        ("NVIDIA GB300", "GB300"),
        ("NVIDIA GH200 480GB", "GH200"),
        ("NVIDIA B200", "B200"),
        ("NVIDIA H200", "H200"),
    ],
)
def test_a_grace_card_is_typed_by_its_full_name_not_the_x86_card_inside_it(name, want):
    from lium.sdk.utils import extract_gpu_type, gpu_short_matches

    assert extract_gpu_type(name) == want
    assert gpu_short_matches(want.lower(), extract_gpu_type(name))


@pytest.mark.parametrize(
    "gpu, name, found",
    [
        ("B300 SXM6 AC", "NVIDIA B300 SXM6 AC", True),  # the names the public feed prints
        ("RTX 5070 Ti", "NVIDIA GeForce RTX 5070 Ti", True),
        ("RTX 5070 Ti", "NVIDIA GeForce RTX 5070", False),
        ("H200", "NVIDIA GH200 480GB", False),
    ],
)
def test_a_gpu_is_found_by_its_full_name(gpu, name, found):
    from lium.sdk.utils import gpu_name_matches

    assert gpu_name_matches(gpu, name) is found


def test_an_x86_card_name_does_not_find_its_grace_relative():
    from lium.sdk.utils import extract_gpu_type, gpu_short_matches

    assert not gpu_short_matches("b200", extract_gpu_type("NVIDIA GB200"))
    assert not gpu_short_matches("h200", extract_gpu_type("NVIDIA GH200 480GB"))
