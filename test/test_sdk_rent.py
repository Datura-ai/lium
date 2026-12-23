"""DAH-3047: `Lium.rent` through POST /executors/rent-by-spec sends one order with its own key."""
import uuid

import pytest
import responses

from lium.sdk import Config, Lium, LiumServerError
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
