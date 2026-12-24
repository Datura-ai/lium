"""A node the API hides from the default listing is still found, and rented, by its id (DAH-7945)."""

from lium.sdk import Config, Lium
from test.test_ls_reliable import _executor_dict, _Response

NODE = "3f2b9c1e-8a4d-4b6e-9f10-2c3d4e5f6a7b"


def test_a_hidden_node_is_not_listed_but_is_rented_by_its_id(monkeypatch):
    # Arrange
    client = Lium(Config(api_key="test-key"))
    rents = []

    def request(method, path, **kwargs):
        if (method, path) == ("GET", "/executors"):
            shown = (kwargs.get("params") or {}).get("include_unreliable") == "true"
            return _Response([_executor_dict(NODE)] if shown else [])
        if method == "POST" and path == f"/executors/{NODE}/rent":
            rents.append(path)
            return _Response({"id": "pod-1", "pod_name": "job", "status": "PENDING"})
        return _Response([])

    monkeypatch.setattr(client, "_request", request)

    # Act
    listed, found = client.ls(), client.get_executor(NODE)
    client.up(
        executor_id=NODE,
        name="job",
        template_id="tpl-1",
        ssh_keys=["ssh-ed25519 AAAA test"],
        enable_volume_encryption=False,
    )

    # Assert
    assert listed == []
    assert found.id == NODE
    assert len(rents) == 1
