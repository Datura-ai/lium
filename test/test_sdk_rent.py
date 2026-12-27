"""DAH-3047: `Lium.rent` — one call to POST /executors/rent-by-spec when the backend has it,
today's list-filter-rent pick when it does not.

Recorded responses: `GET /version` as the backend answers it before and after DAH-3046, the
rent-by-spec 200/409 bodies, and the `GET /executors` rows the client-side path reads.
"""

import json
import uuid

import pytest
import responses

from lium.cli.ls import filters as ls_filters
from lium.sdk import Config, Lium, LiumError, LiumServerError, RentResult, Template
from lium.sdk import client as client_module
from lium.sdk import utils as sdk_utils

BASE = "https://lium.io/api"
KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIUserKeyForTestingPurposesOnly user@test"
GIB_KB = 1024 * 1024


def _node(node_id, machine_name="NVIDIA H100 NVL", price=1.2, gpu_count=1, cpus=32, download=900.0, country="DE"):
    # a row exactly as GET /executors and GET /nodes carry it
    return {
        "id": node_id,
        "machine_name": machine_name,
        "price_per_gpu": price,
        "gpu_count": gpu_count,
        "available_gpu_count": gpu_count,
        "location": {"country": country, "country_code": country},
        "effective_download_speed_mbps": download,
        "effective_upload_speed_mbps": 500.0,
        "specs": {
            "gpu": {"count": gpu_count, "driver": "535.183.06", "details": [{"name": machine_name, "capacity": 81559}]},
            "cpu": {"count": cpus},
            "ram": {"total": 256 * GIB_KB},
            "hard_disk": {"total": 2000 * GIB_KB, "free": 1500 * GIB_KB},
            "available_port_count": 10,
            "sysbox_runtime": False,
        },
    }


RENTED = {
    "success": True,
    "dry_run": False,
    "pod_id": "pod-uuid-1",
    "template_id": "tpl-default",
    "price_per_hour": 1.2,
    "selected_executor": _node("exec-cheap"),
    "candidates": 3,
    "alternatives_considered": [
        {"id": "exec-dear", "machine_name": "NVIDIA H100 80GB HBM3", "gpu_count": 1, "available_gpu_count": 1,
         "price_per_gpu": 1.9, "price_per_hour": 1.9, "download_mbps": 900.0, "country_code": "US"},
    ],
    "attempts": 2,
}

NO_MATCH = {
    "success": False,
    "code": "no_executor_matches_spec",
    "constraint": "min_cpus",
    "message": "min_cpus=64: none of the 12 node(s) matching the earlier constraints satisfies it; the best on offer is 48",
    "candidates_before": 12,
}


@pytest.fixture
def client(monkeypatch):
    registered = []
    monkeypatch.setattr(Lium, "_ensure_ssh_keys_registered", lambda self, keys, name=None: registered.append(list(keys)))
    lium = Lium(Config(api_key="test"))
    lium.registered = registered
    return lium


def _version(features):
    body = {"started_at": "2026-09-06T00:00:00+00:00", "uptime_seconds": 1}
    if features is not None:
        body["features"] = features
    responses.add(responses.GET, f"{BASE}/version", json=body)


# --- capability detection --------------------------------------------------------------------


@responses.activate
def test_features_are_read_once_from_version(client):
    _version(["rent_by_spec"])

    assert client.supports("rent_by_spec") is True
    assert client.supports("rent_by_spec") is True
    assert client.features() == {"rent_by_spec"}
    assert len(responses.calls) == 1


@responses.activate
def test_an_older_backend_advertises_nothing(client):
    _version(None)  # the /version body before DAH-3046

    assert client.features() == set()
    assert client.supports("rent_by_spec") is False


@responses.activate
def test_an_unreachable_version_means_no_features(client):
    responses.add(responses.GET, f"{BASE}/version", status=503)

    assert client.features() == set()


# --- the server path -----------------------------------------------------------------------


@responses.activate
def test_rent_posts_the_spec_once_and_maps_the_pick(client):
    _version(["rent_by_spec"])
    responses.add(responses.GET, f"{BASE}/pods", json=[])  # the snapshot `up` also takes before a rent
    responses.add(responses.POST, f"{BASE}/executors/rent-by-spec", json=RENTED)

    result = client.rent(
        gpu_type="H100", gpu_count=1, name="train-1", min_cpus=16, max_price_per_gpu_hour=2.0,
        country="de", min_download_mbps=100, ssh_keys=[KEY], ports=3,
    )

    sent = json.loads(responses.calls[-1].request.body)
    assert sent == {
        "gpu_type": "H100", "gpu_count": 1, "min_cpus": 16, "max_price_per_gpu_hour": 2.0, "country": "de",
        "min_download_mbps": 100,
        "pod_name": "train-1", "template_id": None, "dockerfile_content": None, "volume_id": None,
        "user_public_key": [KEY], "initial_port_count": 3, "enable_volume_encryption": True,
        "backup_log_id": None, "restore_path": None, "enable_backups": True, "dry_run": False, "enable_jupyter": False,
    }
    assert [c.request.url for c in responses.calls] == [f"{BASE}/version", f"{BASE}/pods", f"{BASE}/executors/rent-by-spec"]
    assert isinstance(result, RentResult) and result.server_side is True and result.gpu_count == 1
    assert result.pod == {"id": "pod-uuid-1", "name": "train-1", "status": "PENDING", "executor_id": "exec-cheap"}
    assert result.executor.id == "exec-cheap" and result.executor.gpu_type == "H100"
    assert result.executor.price_per_gpu == 1.2 and result.price_per_hour == 1.2
    assert result.template_id == "tpl-default"
    assert result.candidates == 3 and result.attempts == 2
    assert [a["id"] for a in result.alternatives] == ["exec-dear"]
    assert client.registered == [[KEY]]  # the keys were registered before the rent, as `up` does
    assert result.backup_notice is None


@responses.activate
def test_rent_hands_back_the_backup_notice(client):
    """DAH-5023: an account that cannot fund backup storage yet rents without one; the answer says so."""
    _version(["rent_by_spec"])
    responses.add(responses.GET, f"{BASE}/pods", json=[])
    responses.add(responses.POST, f"{BASE}/executors/rent-by-spec", json={**RENTED, "backup_notice": "no backup"})

    result = client.rent(gpu_type="H100", gpu_count=1, name="train-1", ssh_keys=[KEY])

    assert result.backup_notice == "no backup"


@pytest.mark.parametrize("confirmed_only", [False, True])
@responses.activate
def test_dry_run_rents_nothing_and_registers_no_key(client, confirmed_only):
    _version(["rent_by_spec"])
    responses.add(
        responses.POST, f"{BASE}/executors/rent-by-spec",
        json={**RENTED, "dry_run": True, "pod_id": None, "attempts": 0},
    )

    result = client.rent(gpu_type="H100", ssh_keys=[KEY], dry_run=True, confirmed_only=confirmed_only)

    assert "confirmed_only" not in json.loads(responses.calls[-1].request.body)
    assert json.loads(responses.calls[-1].request.body)["dry_run"] is True
    assert result.dry_run is True and result.pod is None and result.attempts == 0
    assert result.executor.id == "exec-cheap" and result.price_per_hour == 1.2
    assert client.registered == []


@responses.activate
def test_no_match_raises_with_the_servers_precise_message(client):
    _version(["rent_by_spec"])
    responses.add(responses.POST, f"{BASE}/executors/rent-by-spec", json=NO_MATCH, status=409)

    with pytest.raises(LiumError, match=r"min_cpus=64: none of the 12 node\(s\) .* the best on offer is 48"):
        client.rent(gpu_type="H100", min_cpus=64, ssh_keys=[KEY])


def test_rent_refuses_contradictory_arguments(client):
    with pytest.raises(ValueError, match="either template_id or dockerfile_content"):
        client.rent(gpu_type="H100", template_id="t", dockerfile_content="FROM x", ssh_keys=[KEY])
    with pytest.raises(ValueError, match="backup_id and restore_path"):
        client.rent(gpu_type="H100", backup_id="b", ssh_keys=[KEY])


@responses.activate
def test_a_rent_is_posted_once_even_when_the_server_fails(client, monkeypatch):
    # a lost response may already have rented a node: the billable POST is never repeated
    monkeypatch.setattr(sdk_utils.time, "sleep", lambda seconds: None)
    _version(["rent_by_spec"])
    responses.add(responses.POST, f"{BASE}/executors/rent-by-spec", status=502)
    responses.add(responses.POST, f"{BASE}/executors/rent-by-spec", json=RENTED)

    with pytest.raises(LiumServerError):
        client.rent(gpu_type="H100", ssh_keys=[KEY])

    assert [c.request.url for c in responses.calls].count(f"{BASE}/executors/rent-by-spec") == 1


@responses.activate
def test_rent_reports_the_gpus_rented_not_the_nodes_total(client):
    # a 2-GPU split of an 8-GPU node: price_per_hour is for the 2, and so is gpu_count
    _version(["rent_by_spec"])
    responses.add(
        responses.POST, f"{BASE}/executors/rent-by-spec",
        json={**RENTED, "selected_executor": _node("exec-eight", gpu_count=8), "price_per_hour": 2.4},
    )

    result = client.rent(gpu_type="H100", gpu_count=2, ssh_keys=[KEY])

    assert result.executor.gpu_count == 8
    assert result.gpu_count == 2 and result.price_per_hour == 2.4


def _pod_row(pod_id, name, executor, price):
    # a row as GET /pods carries it: the billed $/h is `price`, the node is nested
    return {"id": pod_id, "pod_name": name, "status": "PENDING", "executor": executor, "price": price,
            "ports_mapping": {}, "created_at": "2026-09-08T05:00:00Z", "updated_at": "2026-09-08T05:00:00Z"}


@responses.activate
def test_a_lost_rent_response_hands_back_the_pod_the_server_created(client, monkeypatch):
    # the POST is not repeated (a second rent-by-spec could pick another node); the pod that
    # appeared under the requested name since the snapshot is the one this call rented
    monkeypatch.setattr(client_module.time, "sleep", lambda seconds: None)
    _version(["rent_by_spec"])
    stale = _pod_row("pod-uuid-old", "train-1", _node("exec-old"), 1.9)
    responses.add(responses.GET, f"{BASE}/pods", json=[stale])                      # the snapshot before the rent
    responses.add(responses.POST, f"{BASE}/executors/rent-by-spec", status=502)
    responses.add(responses.GET, f"{BASE}/pods", json=[stale])                      # first look: not there yet
    responses.add(responses.GET, f"{BASE}/pods", json=[stale, _pod_row("pod-uuid-7", "train-1", _node("exec-cheap"), 1.2)])

    result = client.rent(gpu_type="H100", name="train-1", ssh_keys=[KEY])

    assert [c.request.url for c in responses.calls].count(f"{BASE}/executors/rent-by-spec") == 1
    assert result.pod["id"] == "pod-uuid-7" and result.pod["name"] == "train-1"
    assert result.executor.id == "exec-cheap" and result.price_per_hour == 1.2
    assert result.server_side is True and result.attempts == 1 and result.dry_run is False


@pytest.mark.parametrize("listing_fails", [False, True])
@responses.activate
def test_confirmed_rent_never_takes_a_namesake_after_a_lost_reply(client, monkeypatch, listing_fails):
    import requests

    _version(["rent_by_spec"])
    monkeypatch.setattr(client_module.time, "sleep", lambda _: None)
    url = f"{BASE}/executors/rent-by-spec"
    responses.add(responses.GET, f"{BASE}/pods", status=503 if listing_fails else 200, json=[])
    responses.add(responses.POST, url, body=requests.Timeout("response lost"))
    other = _pod_row("other", "train", _node("different-host"), 3.0)
    responses.add(responses.GET, f"{BASE}/pods", json=[other])

    with pytest.raises(LiumError, match="ps") as err:
        client.rent(gpu_type="H100", name="train", ssh_keys=[KEY], confirmed_only=True)
    assert err.value.code == "rent_outcome_unknown"
    assert [c.request.url for c in responses.calls if c.request.method == "POST"] == [url]
    assert not any(c.request.url == f"{BASE}/pods" for c in responses.calls)


@pytest.mark.parametrize("lost", [0, 1, 2], ids=["direct", "replay", "both-lost"])
@responses.activate
def test_confirmed_rent_uses_only_a_response_id_and_the_original_key(client, monkeypatch, lost):
    import requests

    _version(["rent_by_spec", "rent_idempotency"])
    monkeypatch.setattr(client_module.time, "sleep", lambda _: None)
    url = f"{BASE}/executors/rent-by-spec"
    for _ in range(lost):
        responses.add(responses.POST, url, body=requests.Timeout("lost reply"))
    if lost < 2:
        responses.add(responses.POST, url, json=RENTED)
    args = dict(gpu_type="H100", name="train", ssh_keys=[KEY], confirmed_only=True)
    if lost == 2:
        with pytest.raises(LiumError, match="ps") as err:
            client.rent(**args)
        assert err.value.code == "rent_outcome_unknown"
    else:
        assert client.rent(**args).pod["id"] == RENTED["pod_id"]
    posts = [c.request for c in responses.calls if c.request.method == "POST"]
    assert len(posts) == (2 if lost else 1)
    assert len({p.headers["Idempotency-Key"] for p in posts}) == 1
    assert all(p.body == posts[0].body and "confirmed_only" not in json.loads(p.body) for p in posts)
    assert not any(c.request.url == f"{BASE}/pods" for c in responses.calls)


@pytest.mark.parametrize("bad", [
    {"pod_id": None}, {"pod_id": "  "}, {"pod_id": True}, {"selected_executor": None},
    {"selected_executor": {"id": ""}}, {"success": False}, {"dry_run": True}, {"price_per_hour": "unreadable"},
])
@responses.activate
def test_confirmed_rent_ambiguous_success_does_not_create_another_order(client, bad):
    _version(["rent_by_spec", "rent_idempotency"])
    responses.add(responses.POST, f"{BASE}/executors/rent-by-spec", json={**RENTED, **bad})
    with pytest.raises(LiumError, match="ps") as err:
        client.rent(gpu_type="H100", ssh_keys=[KEY], confirmed_only=True)
    assert err.value.code == "rent_outcome_unknown"
    assert sum(c.request.method == "POST" for c in responses.calls) == 1


@responses.activate
def test_a_lost_rent_response_with_no_pod_raises_and_posts_nothing_more(client, monkeypatch):
    monkeypatch.setattr(client_module.time, "sleep", lambda seconds: None)
    _version(["rent_by_spec"])
    responses.add(responses.GET, f"{BASE}/pods", json=[])
    responses.add(responses.POST, f"{BASE}/executors/rent-by-spec", status=502)

    with pytest.raises(LiumServerError):
        client.rent(gpu_type="H100", name="train-1", ssh_keys=[KEY])

    urls = [c.request.url for c in responses.calls]
    assert urls.count(f"{BASE}/executors/rent-by-spec") == 1
    assert urls.count(f"{BASE}/pods") == 1 + 3  # the snapshot, then three looks for the pod


@pytest.mark.parametrize("features", [["rent_by_spec"], ["rent_by_spec", "rent_idempotency"]])
@responses.activate
def test_a_dry_run_rents_nothing_so_a_transient_failure_is_retried(client, monkeypatch, features):
    monkeypatch.setattr(sdk_utils.time, "sleep", lambda seconds: None)
    _version(features)
    responses.add(responses.POST, f"{BASE}/executors/rent-by-spec", status=502)
    responses.add(
        responses.POST, f"{BASE}/executors/rent-by-spec",
        json={**RENTED, "dry_run": True, "pod_id": None, "attempts": 0},
    )

    result = client.rent(gpu_type="H100", ssh_keys=[KEY], dry_run=True)

    assert result.dry_run is True and result.executor.id == "exec-cheap"
    posts = [c.request for c in responses.calls if c.request.method == "POST"]
    assert len(posts) == 2
    # a key would be kept pending by the backend after the 502 and turn the retry into a 409
    assert all("Idempotency-Key" not in p.headers for p in posts)


@responses.activate
def test_a_rent_by_spec_backend_refuses_interconnect_before_any_call(client):
    # RentBySpecRequest has no `interconnect` field (lium-platform test_rent_by_spec.py): the server
    # would ignore it and rent a node without checking it, so the SDK refuses instead
    _version(["rent_by_spec"])

    with pytest.raises(LiumError, match="interconnect is not a constraint this backend's rent-by-spec accepts"):
        client.rent(gpu_type="H100", interconnect="nvlink", ssh_keys=[KEY])

    assert [c.request.url for c in responses.calls] == [f"{BASE}/version"]
    assert client.registered == []


# --- the client-side path (older backend) ------------------------------------------------------


def _template():
    # the template offers no volume encryption: rent() looks it up to decide what to ask for
    responses.add(responses.GET, f"{BASE}/templates/22222222-2222-4222-8222-222222222222", json={"id": "22222222-2222-4222-8222-222222222222", "supports_volume_encryption": False})


def _fleet():
    responses.add(responses.GET, f"{BASE}/machines", json=[{"name": "NVIDIA H100 NVL"}, {"name": "NVIDIA H100 80GB HBM3"}])
    fleet = [
        _node("eight", "NVIDIA H100 80GB HBM3", price=1.0, gpu_count=8),      # cheapest per GPU, wrong size
        _node("dear", "NVIDIA H100 80GB HBM3", price=1.9),
        _node("cheap-slow", "NVIDIA H100 NVL", price=1.2, download=50.0),     # too slow for min_download_mbps
        _node("cheap", "NVIDIA H100 NVL", price=1.2, cpus=48),
        _node("cheap-few-cpus", "NVIDIA H100 NVL", price=1.2, cpus=8),
    ]
    responses.add(responses.GET, f"{BASE}/executors", json=fleet)
    return fleet


@responses.activate
def test_older_backend_lists_filters_picks_the_cheapest_and_rents_by_id(client):
    _version(None)
    _template()
    _fleet()
    responses.add(responses.POST, f"{BASE}/executors/cheap/rent", json={"id": "pod-uuid-9", "name": "train-1"})

    result = client.rent(
        gpu_type="H100", gpu_count=1, name="train-1", template_id="22222222-2222-4222-8222-222222222222", min_cpus=16, min_download_mbps=100,
        ssh_keys=[KEY],
    )

    assert result.server_side is False and result.attempts == 1
    assert result.executor.id == "cheap" and result.price_per_hour == 1.2
    assert result.candidates == 2 and [a["id"] for a in result.alternatives] == ["dear"]
    assert result.pod == {"id": "pod-uuid-9", "name": "train-1"}
    assert responses.calls[-1].request.url == f"{BASE}/executors/cheap/rent"
    assert json.loads(responses.calls[-1].request.body)["template_id"] == "22222222-2222-4222-8222-222222222222"
    assert json.loads(responses.calls[-1].request.body)["enable_backups"] is True


@responses.activate
def test_confirmed_rent_on_older_backend_never_looks_a_pod_up_by_name(client, monkeypatch):
    _version(None)
    _template()
    _fleet()
    sleeps = []
    monkeypatch.setattr(client_module.time, "sleep", sleeps.append)
    responses.add(responses.GET, f"{BASE}/pods", json=[])
    responses.add(responses.POST, f"{BASE}/executors/cheap/rent", status=502)
    responses.add(responses.GET, f"{BASE}/pods", json=[_pod_row("other", "train", _node("cheap"), 1.2)])

    with pytest.raises(client_module.LiumRentOutcomeUnknownError, match="ps") as err:
        client.rent(gpu_type="H100", name="train", ssh_keys=[KEY], confirmed_only=True,
                    template_id="22222222-2222-4222-8222-222222222222")
    assert err.value.candidates == []
    after_post = [c.request for c in responses.calls][
        [c.request.method for c in responses.calls].index("POST"):]
    assert [r.method for r in after_post] == ["POST"]
    assert sleeps == []


@responses.activate
def test_confirmed_rent_answered_without_a_pod_id_never_looks_a_pod_up_by_name(client, monkeypatch):
    _version(["rent_idempotency"])
    _template()
    _fleet()
    sleeps = []
    monkeypatch.setattr(client_module.time, "sleep", sleeps.append)
    responses.add(responses.GET, f"{BASE}/pods", json=[])
    responses.add(responses.POST, f"{BASE}/executors/cheap/rent", json={"name": "train"})
    responses.add(responses.GET, f"{BASE}/pods", json=[_pod_row("other", "train", _node("cheap"), 1.2)])

    with pytest.raises(client_module.LiumRentOutcomeUnknownError, match="ps") as err:
        client.rent(gpu_type="H100", name="train", ssh_keys=[KEY], confirmed_only=True,
                    template_id="22222222-2222-4222-8222-222222222222")
    assert err.value.candidates == []
    methods = [c.request.method for c in responses.calls]
    assert methods[methods.index("POST"):] == ["POST"]
    assert sleeps == []


@pytest.mark.parametrize("replay", [False, True])
@responses.activate
def test_confirmed_rent_by_id_repeats_only_with_idempotency(client, monkeypatch, replay):
    _version(["rent_idempotency"] if replay else [])
    _template()
    _fleet()
    monkeypatch.setattr(client_module.time, "sleep", lambda _: None)
    responses.add(responses.GET, f"{BASE}/pods", json=[])
    url = f"{BASE}/executors/cheap/rent"
    responses.add(responses.POST, url, status=502)
    responses.add(responses.POST, url, json={"id": "returned", "name": "train"})
    args = dict(gpu_type="H100", name="train", ssh_keys=[KEY], confirmed_only=True,
                template_id="22222222-2222-4222-8222-222222222222")
    if replay:
        assert client.rent(**args).pod["id"] == "returned"
    else:
        with pytest.raises(client_module.LiumRentOutcomeUnknownError, match="ps"):
            client.rent(**args)
    posts = [c.request for c in responses.calls if c.request.method == "POST"]
    assert len(posts) == (2 if replay else 1)
    assert len({p.headers["Idempotency-Key"] for p in posts}) == 1
    assert all(p.body == posts[0].body and "confirmed_only" not in json.loads(p.body) for p in posts)


@pytest.mark.parametrize("status", [400, 502])
@responses.activate
def test_rental_context_never_enters_or_removes_a_concurrent_namesake(client, monkeypatch, status):
    _template()
    _fleet()
    monkeypatch.setattr(client_module.time, "sleep", lambda _: None)
    monkeypatch.setattr(client, "wait_ready", lambda *a, **kw: pytest.fail("used another caller's pod"))
    other = _pod_row("other", "train", _node("cheap"), 1.2)

    def listed(_request):
        # The other client's pod appears during the POST, on the same node, with the exact name.
        posted = any(c.request.method == "POST" for c in responses.calls)
        return 200, {}, json.dumps([other] if posted else [])

    responses.add_callback(responses.GET, f"{BASE}/pods", callback=listed)
    responses.add(responses.POST, f"{BASE}/executors/cheap/rent", status=status, json={"detail": "failure"})
    responses.add(responses.DELETE, f"{BASE}/pods/other", status=204)
    with pytest.raises(LiumError):
        with client.rental(executor_id="cheap", name="train", ssh_keys=[KEY],
                           template_id="22222222-2222-4222-8222-222222222222"):
            pytest.fail("ran on a guessed pod")
    assert [c.request.method for c in responses.calls if c.request.method != "GET"] == ["POST"]


@responses.activate
def test_rental_replays_a_lost_rent_before_a_namesake_and_removes_its_own_pod(client, monkeypatch):
    # lium#519 review: a namesake listed after a lost reply must not stop the same-key replay that names our pod
    _version(["rent_idempotency"])
    _template()
    _fleet()
    monkeypatch.setattr(client_module.time, "sleep", lambda _: None)
    monkeypatch.setattr(client, "wait_ready", lambda pod, timeout: pod)
    other = _pod_row("other", "train", _node("cheap"), 1.2)

    def listed(_request):
        posted = any(c.request.method == "POST" for c in responses.calls)
        return 200, {}, json.dumps([other] if posted else [])

    responses.add_callback(responses.GET, f"{BASE}/pods", callback=listed)
    url = f"{BASE}/executors/cheap/rent"
    responses.add(responses.POST, url, status=502)
    responses.add(responses.POST, url, json={"id": "mine", "name": "train"})
    responses.add(responses.DELETE, f"{BASE}/pods/mine", status=204)
    with client.rental(executor_id="cheap", name="train", ssh_keys=[KEY],
                       template_id="22222222-2222-4222-8222-222222222222") as pod:
        assert pod["id"] == "mine"
    sent = [(c.request.method, c.request.url) for c in responses.calls if c.request.method != "GET"]
    assert sent == [("POST", url), ("POST", url), ("DELETE", f"{BASE}/pods/mine")]


@responses.activate
def test_a_rent_by_id_can_turn_the_automatic_backup_off(client):
    _version(None)
    _template()
    _fleet()
    responses.add(responses.POST, f"{BASE}/executors/cheap/rent", json={"id": "pod-uuid-9", "name": "train-1"})

    client.rent(
        gpu_type="H100", gpu_count=1, name="train-1", template_id="22222222-2222-4222-8222-222222222222", min_cpus=16, min_download_mbps=100,
        ssh_keys=[KEY], enable_backups=False,
    )

    assert json.loads(responses.calls[-1].request.body)["enable_backups"] is False


@responses.activate
def test_older_backend_dry_run_only_lists(client):
    _version(None)
    _template()
    _fleet()

    result = client.rent(gpu_type="H100", template_id="22222222-2222-4222-8222-222222222222", ssh_keys=[KEY], dry_run=True)

    assert result.dry_run is True and result.pod is None and result.attempts == 0
    # no floors asked: the three $1.20 nodes tie on price, 900 Mbps beats 50, then the id decides
    assert result.executor.id == "cheap"
    assert not any(c.request.method == "POST" for c in responses.calls)


@responses.activate
def test_older_backend_no_match_names_the_spec_and_what_exists(client):
    _version(None)
    _fleet()

    with pytest.raises(LiumError, match=r"No node matches gpu_type=H100, gpu_count=2\. Available: 1xH100 \$1\.20/h, 1xH100 \$1\.90/h, 8xH100 \$8\.00/h\."):
        client.rent(gpu_type="H100", gpu_count=2, ssh_keys=[KEY])


@responses.activate
def test_older_backend_reads_interconnect_from_the_node_specs(client):
    # the one constraint the server path refuses is checked here: a node that does not report
    # NVLink does not qualify, so the dearer node that does is the pick
    _version(None)
    _template()
    responses.add(responses.GET, f"{BASE}/machines", json=[{"name": "NVIDIA H100 NVL"}])
    linked = _node("linked", price=1.5)
    linked["specs"]["interconnect"] = {"nvlink": True}
    responses.add(responses.GET, f"{BASE}/executors", json=[_node("plain", price=1.2), linked])

    result = client.rent(gpu_type="H100", interconnect="nvlink", template_id="22222222-2222-4222-8222-222222222222", ssh_keys=[KEY], dry_run=True)

    assert result.executor.id == "linked" and result.candidates == 1


@responses.activate
def test_older_backend_reads_the_nvlink_verdict_off_a_summary_row(client):
    # `ls()` asks for `view=summary`, whose rows carry the verdict at the top level and no `specs.interconnect`
    # (lium-platform#522); a check that read only specs.interconnect matched no node on that view
    _version(None)
    _template()
    responses.add(responses.GET, f"{BASE}/machines", json=[{"name": "NVIDIA H100 NVL"}])
    linked = _node("linked", price=1.5)
    linked["nvlink"] = True
    linked["interconnect"] = {"nvlink": True, "nvlink_links": 18, "p2p": True}
    plain = _node("plain", price=1.2)
    plain["nvlink"] = False
    responses.add(responses.GET, f"{BASE}/executors", json=[plain, linked])

    result = client.rent(gpu_type="H100", interconnect="nvlink", template_id="22222222-2222-4222-8222-222222222222", ssh_keys=[KEY], dry_run=True)

    assert result.executor.id == "linked" and result.candidates == 1
    assert "interconnect" not in linked["specs"]


@pytest.mark.parametrize("reserve_gib, should_match", [(None, True), (4, False)])
def test_the_client_side_ram_floor_counts_the_host_reserve_like_the_server(reserve_gib, should_match):
    # DAH-4487: rent-by-spec compares the RAM a pod gets (host total less the published reserve);
    # the client-side pick for older backends reads the same figure, so 254 GiB fails on 256 - 4
    from types import SimpleNamespace

    row = _node("exec-1")
    row["specs"]["ram"]["pod_reserve"] = None if reserve_gib is None else reserve_gib * GIB_KB
    executor = SimpleNamespace(
        specs=row["specs"], gpu_count=1, effective_download_speed_mbps=900.0, available_port_count=10,
        price_per_gpu=1.2, location=row["location"], docker_in_docker=False, nvlink=None,
    )

    assert client_module._satisfies_spec(executor, {"gpu_count": 1, "min_ram_gb": 254}) is should_match


@pytest.mark.parametrize(
    "capacity, floor, should_match", [(24564, 24, True), (24564, 25, False), (143771, 141, True), (143771, 142, False)]
)
def test_a_card_passes_the_floor_it_is_sold_as(capacity, floor, should_match):
    from types import SimpleNamespace

    executor = SimpleNamespace(
        specs={"gpu": {"details": [{"capacity": capacity}]}}, gpu_count=1, effective_download_speed_mbps=None,
        available_port_count=None, price_per_gpu=0.3, location={}, docker_in_docker=False, nvlink=None,
    )

    assert client_module._satisfies_spec(executor, {"gpu_count": 1, "min_vram_gb": floor}) is should_match
    assert ls_filters.keep(executor, ls_filters.NodeFilters(min_vram_gb=floor)) is should_match


@responses.activate
def test_rent_by_spec_with_a_dockerfile_does_not_request_encryption(client):
    _version(["rent_by_spec"])
    responses.add(responses.GET, f"{BASE}/pods", json=[])
    responses.add(responses.POST, f"{BASE}/executors/rent-by-spec", json=RENTED)

    client.rent(gpu_type="H100", name="train-1", dockerfile_content="FROM busybox", ssh_keys=[KEY])

    assert json.loads(responses.calls[-1].request.body)["enable_volume_encryption"] is False


@responses.activate
def test_rent_by_spec_can_turn_the_automatic_backup_off(client):
    _version(["rent_by_spec"])
    responses.add(responses.GET, f"{BASE}/pods", json=[])
    responses.add(responses.POST, f"{BASE}/executors/rent-by-spec", json=RENTED)

    client.rent(gpu_type="H100", name="train-1", ssh_keys=[KEY], enable_backups=False)

    assert json.loads(responses.calls[-1].request.body)["enable_backups"] is False


@pytest.mark.parametrize("server_side", [True, False])
@pytest.mark.parametrize("template_supports", [True, False])
@pytest.mark.parametrize("asked", [None, True, False])
@responses.activate
def test_rent_without_a_template_asks_for_encryption_only_where_it_can_get_it(
    client, monkeypatch, server_side, template_supports, asked
):
    # The server picks Lium's recommended template, which supports it; the client-side path
    # leaves the choice to up(), which reads the default template it picks for the node.
    monkeypatch.setattr(
        Lium, "default_docker_template",
        lambda self, executor_id: Template(
            id="tpl-default", name="default", huid="d", docker_image="img", docker_image_tag="t",
            category="", status="READY", supports_volume_encryption=template_supports,
        ),
    )
    if server_side:
        _version(["rent_by_spec"])
        responses.add(responses.GET, f"{BASE}/pods", json=[])
        responses.add(responses.POST, f"{BASE}/executors/rent-by-spec", json=RENTED)
        expected = True if asked is None else asked
    else:
        _version(None)
        _fleet()
        responses.add(responses.POST, f"{BASE}/executors/cheap/rent", json={"id": "pod-uuid-9", "name": "train-1"})
        expected = template_supports if asked is None else asked

    client.rent(
        gpu_type="H100", name="train-1", min_cpus=16, min_download_mbps=100, ssh_keys=[KEY],
        enable_volume_encryption=asked,
    )

    assert responses.calls[-1].request.method == "POST"
    assert json.loads(responses.calls[-1].request.body)["enable_volume_encryption"] is expected


@responses.activate
def test_rent_sends_a_fresh_idempotency_key_and_still_posts_once(client, monkeypatch):
    monkeypatch.setattr(client_module.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(sdk_utils.time, "sleep", lambda seconds: None)
    _version(["rent_by_spec"])
    responses.add(responses.GET, f"{BASE}/pods", json=[])
    responses.add(responses.POST, f"{BASE}/executors/rent-by-spec", status=502)

    with pytest.raises(LiumServerError):
        client.rent(gpu_type="H100", name="train-1", ssh_keys=[KEY])
    responses.replace(responses.POST, f"{BASE}/executors/rent-by-spec", json=RENTED)
    client.rent(gpu_type="H100", name="train-2", ssh_keys=[KEY])

    posts = [c.request for c in responses.calls if c.request.method == "POST"]
    assert len(posts) == 2  # the 502 was not resent: a server that ignores the key would rent again
    keys = [uuid.UUID(p.headers["Idempotency-Key"]) for p in posts]
    assert keys[0] != keys[1]
    assert posts[0].headers["X-API-KEY"] == "test"


@pytest.mark.parametrize(
    "resend", ["replay", "timeout", 502, 429, 401, 403, "idempotency_in_progress", "idempotency_outcome_unknown"]
)
@responses.activate
def test_a_lost_rent_response_is_resent_once_with_the_same_key_when_the_backend_honours_it(
    client, monkeypatch, resend
):
    import requests

    monkeypatch.setattr(client_module.time, "sleep", lambda seconds: None)
    _version(["rent_by_spec", "rent_idempotency"])
    for _ in range(4):  # the snapshot and three looks before the resend
        responses.add(responses.GET, f"{BASE}/pods", json=[])
    # an ambiguous resend may have created the pod: it is looked for again, never POSTed a third time
    responses.add(responses.GET, f"{BASE}/pods", json=[_pod_row("pod-uuid-1", "train-1", _node("exec-cheap"), 1.2)])
    url = f"{BASE}/executors/rent-by-spec"
    responses.add(responses.POST, url, body=requests.Timeout("first attempt"))
    if resend == "replay":
        responses.add(responses.POST, url, json=RENTED)
    elif resend == "timeout":
        responses.add(responses.POST, url, body=requests.Timeout("after commit"))
    elif isinstance(resend, int):
        responses.add(responses.POST, url, status=resend)
    else:
        responses.add(responses.POST, url, status=409, json={"error": {"code": resend, "message": "pending"}})

    result = client.rent(gpu_type="H100", name="train-1", ssh_keys=[KEY])

    posts = [c.request for c in responses.calls if c.request.method == "POST"]
    assert len(posts) == 2
    assert posts[0].headers["Idempotency-Key"] == posts[1].headers["Idempotency-Key"]
    assert posts[0].body == posts[1].body
    assert result.pod["id"] == "pod-uuid-1"


@pytest.mark.parametrize("listing", ["empty", "failed"])
@pytest.mark.parametrize(
    "resend", ["timeout", 502, 429, 401, 403, "idempotency_in_progress", "idempotency_outcome_unknown"]
)
@responses.activate
def test_an_unresolved_resend_keeps_the_rent_outcome_unknown(client, monkeypatch, resend, listing):
    # lium#328 r4285561625, r4286119800: when the resend does not settle the first rent and no pod
    # is listed, either POST may have rented, so the error must keep the warning against a fresh
    # rent (a bare 502/429 would get the CLI's "Retry", and a re-run sends a new key)
    import requests

    monkeypatch.setattr(client_module.time, "sleep", lambda seconds: None)
    _version(["rent_by_spec", "rent_idempotency"])
    responses.add(responses.GET, f"{BASE}/pods", json=[])  # the snapshot before the rent
    if listing == "failed":
        responses.add(responses.GET, f"{BASE}/pods", status=503)
    url = f"{BASE}/executors/rent-by-spec"
    responses.add(responses.POST, url, body=requests.Timeout("first attempt"))
    if resend == "timeout":
        responses.add(responses.POST, url, body=requests.Timeout("resend"))
    elif isinstance(resend, int):
        responses.add(responses.POST, url, status=resend, json={"error": {"code": "refused", "message": "no"}})
    else:
        responses.add(responses.POST, url, status=409, json={"error": {"code": resend, "message": "pending"}})

    with pytest.raises(LiumError) as raised:
        client.rent(gpu_type="H100", name="train-1", ssh_keys=[KEY])

    assert raised.value.code == "rent_outcome_unknown" and "may be rented" in str(raised.value)
    assert [c.request.url for c in responses.calls].count(url) == 2  # never a third POST


IN_PROGRESS = dict(status=409, json={"error": {"code": "idempotency_in_progress", "message": "pending"}})


@pytest.mark.parametrize("route", ["by-spec", "by-id"])
@responses.activate
def test_a_confirmed_resend_answered_in_progress_keeps_one_resend_and_the_outcome_unknown(client, monkeypatch, route):
    # lium#519 QA: confirmed-only keeps the same limit as rent()/up(): one first POST plus one same-key resend
    import requests

    sleeps = []
    monkeypatch.setattr(client_module.time, "sleep", sleeps.append)
    _version(["rent_by_spec", "rent_idempotency"] if route == "by-spec" else ["rent_idempotency"])
    if route == "by-spec":
        url, args = f"{BASE}/executors/rent-by-spec", dict(gpu_type="H100", name="train")
    else:
        _template()
        _fleet()
        responses.add(responses.GET, f"{BASE}/pods", json=[])
        url, args = f"{BASE}/executors/cheap/rent", dict(
            gpu_type="H100", name="train", template_id="22222222-2222-4222-8222-222222222222")
    responses.add(responses.POST, url, body=requests.Timeout("lost reply"))
    responses.add(responses.POST, url, headers={"Retry-After": "1"}, **IN_PROGRESS)  # repeats while asked

    with pytest.raises(LiumError, match="ps") as raised:
        client.rent(ssh_keys=[KEY], confirmed_only=True, **args)
    assert raised.value.code == "rent_outcome_unknown"
    posts = [c.request for c in responses.calls if c.request.method == "POST"]
    assert len(posts) == 2 and len({p.headers["Idempotency-Key"] for p in posts}) == 1
    assert len({p.body for p in posts}) == 1
    # lium#519 review: the one resend waits out a rent slower than the 30 s request timeout before asking
    assert sleeps == [client_module.RENT_CONFIRMED_RESEND_DELAY_S] and client_module.RENT_CONFIRMED_RESEND_DELAY_S >= 60


@pytest.mark.parametrize("route", ["by-spec", "by-id"])
@responses.activate
def test_a_confirmed_rent_refused_429_is_resent_after_one_second(client, monkeypatch, route):
    # a 429 leaves no first rent running, so the 60 s wait for one does not apply (lium#519 MCP review)
    sleeps = []
    monkeypatch.setattr(client_module.time, "sleep", sleeps.append)
    _version(["rent_by_spec", "rent_idempotency"] if route == "by-spec" else ["rent_idempotency"])
    if route == "by-spec":
        url, args = f"{BASE}/executors/rent-by-spec", dict(gpu_type="H100", name="train")
    else:
        _template()
        _fleet()
        responses.add(responses.GET, f"{BASE}/pods", json=[])
        url, args = f"{BASE}/executors/cheap/rent", dict(
            gpu_type="H100", name="train", template_id="22222222-2222-4222-8222-222222222222")
    responses.add(responses.POST, url, status=429, json={"error": {"code": "rate_limited", "message": "slow"}})
    responses.add(responses.POST, url, headers={"Retry-After": "1"}, **IN_PROGRESS)

    with pytest.raises(LiumError):
        client.rent(ssh_keys=[KEY], confirmed_only=True, **args)
    assert sleeps == [1]


@responses.activate
def test_rental_sends_termination_hours_so_an_unconfirmed_pod_still_ends(client, monkeypatch):
    # lium#519 review: when the rent cannot be confirmed nothing removes the pod, so its timer rides on the rent
    import requests

    monkeypatch.setattr(client_module.time, "sleep", lambda _: None)
    _version(["rent_idempotency"])
    _template()
    _fleet()
    responses.add(responses.GET, f"{BASE}/pods", json=[])
    url = f"{BASE}/executors/cheap/rent"
    responses.add(responses.POST, url, body=requests.Timeout("lost reply"))
    responses.add(responses.POST, url, status=409,
                  json={"error": {"code": "idempotency_outcome_unknown", "message": "not recorded"}})
    with pytest.raises(client_module.LiumRentOutcomeUnknownError):
        with client.rental(executor_id="cheap", name="train", ssh_keys=[KEY], termination_hours=3,
                           template_id="22222222-2222-4222-8222-222222222222"):
            pytest.fail("ran on an unconfirmed pod")
    posts = [json.loads(c.request.body) for c in responses.calls if c.request.method == "POST"]
    assert len(posts) == 2 and all(p["termination_hours"] == 3 for p in posts)


@responses.activate
def test_a_default_rent_by_id_keeps_its_single_resend_when_the_first_call_is_in_progress(client, monkeypatch):
    # lium#519 QA: an in-progress answer to the resend is not waited out; rent()/up()/lium up keep two POSTs
    import requests

    sleeps = []
    monkeypatch.setattr(client_module.time, "sleep", sleeps.append)
    _version(["rent_idempotency"])
    _template()
    _fleet()
    responses.add(responses.GET, f"{BASE}/pods", json=[])
    url = f"{BASE}/executors/cheap/rent"
    responses.add(responses.POST, url, body=requests.Timeout("lost reply"))
    responses.add(responses.POST, url, headers={"Retry-After": "1"}, **IN_PROGRESS)  # repeats while asked

    with pytest.raises(LiumError) as raised:
        client.rent(gpu_type="H100", name="train", ssh_keys=[KEY],
                    template_id="22222222-2222-4222-8222-222222222222")
    assert raised.value.code == "rent_outcome_unknown"
    assert [c.request.url for c in responses.calls].count(url) == 2
    assert sleeps == [3, 3, 3, 1]  # the listing looks and the 1 s before the resend; no Retry-After wait


@responses.activate
def test_a_definite_refusal_of_the_resend_propagates_without_another_look(client, monkeypatch):
    monkeypatch.setattr(client_module.time, "sleep", lambda seconds: None)
    _version(["rent_by_spec", "rent_idempotency"])
    responses.add(responses.GET, f"{BASE}/pods", json=[])
    responses.add(responses.POST, f"{BASE}/executors/rent-by-spec", status=502)
    responses.add(
        responses.POST, f"{BASE}/executors/rent-by-spec", status=409,
        json={"error": {"code": "no_matching_node", "message": "nothing fits"}},
    )

    with pytest.raises(LiumError):
        client.rent(gpu_type="H100", name="train-1", ssh_keys=[KEY])

    urls = [c.request.url for c in responses.calls]
    assert urls.count(f"{BASE}/executors/rent-by-spec") == 2
    assert urls.count(f"{BASE}/pods") == 1 + 3


@responses.activate
def test_rent_by_spec_asks_the_server_for_jupyter_only_when_wanted(client):
    """DAH-3698: a tight split node gives a pod the SSH port only unless the rent says Jupyter, which holds its port."""
    _version(["rent_by_spec"])
    responses.add(responses.GET, f"{BASE}/pods", json=[])
    responses.add(responses.POST, f"{BASE}/executors/rent-by-spec", json=RENTED)
    responses.add(responses.POST, f"{BASE}/executors/rent-by-spec", json=RENTED)

    client.rent(gpu_type="H100", name="train-1", ssh_keys=[KEY], enable_jupyter=True)
    assert json.loads(responses.calls[-1].request.body)["enable_jupyter"] is True
    client.rent(gpu_type="H100", name="train-1", ssh_keys=[KEY])
    assert json.loads(responses.calls[-1].request.body)["enable_jupyter"] is False


@responses.activate
def test_a_rent_by_id_asks_the_server_for_jupyter(client):
    _version(None)
    _template()
    _fleet()
    responses.add(responses.POST, f"{BASE}/executors/cheap/rent", json={"id": "pod-uuid-9", "name": "train-1"})

    client.rent(
        gpu_type="H100", gpu_count=1, name="train-1", template_id="22222222-2222-4222-8222-222222222222", min_cpus=16, min_download_mbps=100,
        ssh_keys=[KEY], enable_jupyter=True,
    )

    assert json.loads(responses.calls[-1].request.body)["enable_jupyter"] is True


# --- whole-host-only nodes --------------------------------------------------------------------


@pytest.mark.parametrize("minimum, gpu_count, posted", [(None, 1, False), (None, 2, True), (None, None, True), (1, 1, True)])
@responses.activate
def test_up_refuses_a_partial_count_on_a_whole_host_only_node_before_posting(client, minimum, gpu_count, posted):
    # 28 Oct 2026: an SDK script looped up(executor_id=..., gpu_count=1) over 2-GPU nodes the listing
    # marks whole-host-only (min_gpu_count_for_rental null) and got a rent 400 from each one
    node = {**_node("two", gpu_count=2), "min_gpu_count_for_rental": minimum}
    responses.add(responses.GET, f"{BASE}/executors", json=[node])
    _template()
    responses.add(responses.POST, f"{BASE}/executors/two/rent", json={"id": "pod-uuid-9", "name": "p"})

    call = lambda: client.up(  # noqa: E731
        executor_id="two", name="p", template_id="22222222-2222-4222-8222-222222222222", ssh_keys=[KEY], gpu_count=gpu_count
    )
    if posted:
        call()
        assert responses.calls[-1].request.url == f"{BASE}/executors/two/rent"
    else:
        with pytest.raises(ValueError, match="rents whole only. Request all 2 GPUs"):
            call()
        assert not any(c.request.method == "POST" for c in responses.calls)


# What the API lists for an 8-GPU node with provider minimum 1 (DAH-5806), the same table as the website's
# gpuCountFilter test: a rent with Jupyter holds SSH + Jupyter, one without only SSH.
SPLIT_TABLE = [
    # free GPUs, min_gpu_count_for_rental, min_gpu_count_for_ssh_only_rental
    (5, 5, 5), (5, 5, 1), (5, 1, 1), (8, None, None), (8, None, 1), (8, 1, 1),
]


@pytest.mark.parametrize("free, default_min, ssh_min", SPLIT_TABLE)
def test_whole_host_only_is_read_per_rent_shape(client, free, default_min, ssh_min):
    node = {**_node("n", gpu_count=8), "available_gpu_count": free,
            "min_gpu_count_for_rental": default_min, "min_gpu_count_for_ssh_only_rental": ssh_min}
    info = client._dict_to_executor_info(node)
    assert info.whole_host_only is (default_min is None)
    assert info.whole_host_only_ssh_only is (ssh_min is None)
    assert (info.min_gpu_count, info.min_gpu_count_ssh_only) == (default_min, ssh_min)


def test_an_api_without_the_ssh_only_minimum_falls_back_to_the_default_one(client):
    node = {**_node("n", gpu_count=8), "min_gpu_count_for_rental": None}
    assert client._dict_to_executor_info(node).whole_host_only_ssh_only is True
    assert client._dict_to_executor_info(_node("n", gpu_count=8)).whole_host_only_ssh_only is None
    node = {**_node("n", gpu_count=8), "min_gpu_count_for_rental": 4}
    assert client._dict_to_executor_info(node).min_gpu_count_ssh_only == 4


@pytest.mark.parametrize("enable_jupyter, posted", [(False, True), (True, False)])
@responses.activate
def test_a_node_that_splits_only_without_jupyter_rents_part_ssh_only(client, enable_jupyter, posted):
    node = {**_node("two", gpu_count=8), "min_gpu_count_for_rental": None, "min_gpu_count_for_ssh_only_rental": 1}
    responses.add(responses.GET, f"{BASE}/executors", json=[node])
    _template()
    responses.add(responses.POST, f"{BASE}/executors/two/rent", json={"id": "pod-uuid-9", "name": "p"})

    call = lambda: client.up(  # noqa: E731
        executor_id="two", name="p", template_id="22222222-2222-4222-8222-222222222222", ssh_keys=[KEY],
        gpu_count=1, enable_jupyter=enable_jupyter,
    )
    if posted:
        call()
        assert responses.calls[-1].request.url == f"{BASE}/executors/two/rent"
    else:
        with pytest.raises(ValueError, match="rents whole only. Request all 8 GPUs"):
            call()
        assert not any(c.request.method == "POST" for c in responses.calls)
