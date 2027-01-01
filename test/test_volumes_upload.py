"""DAH-8926: `lium volumes upload` sends files straight to the volume's storage, without a pod."""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from lium.cli.volumes.upload.command import volumes_upload_command
from lium.sdk import Lium
from lium.sdk.exceptions import LiumError


@pytest.fixture
def storage():
    """A stand-in for S3 on localhost: keeps each request, answers PUT with an ETag; `fail` lists statuses to send first."""
    state = SimpleNamespace(requests=[], fail=[], complete_body=b"<CompleteMultipartUploadResult/>")

    class Handler(BaseHTTPRequestHandler):
        def _answer(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            status = state.fail.pop(0) if state.fail else 200
            state.requests.append((self.command, self.path, body, status))
            self.send_response(status)
            self.send_header("ETag", f'"etag-{len(state.requests)}"')
            answer = state.complete_body if self.command == "POST" else b""
            self.send_header("Content-Length", str(len(answer)))
            self.end_headers()
            self.wfile.write(answer)

        do_PUT = do_POST = _answer

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    state.url = f"http://127.0.0.1:{server.server_port}"
    yield state
    server.shutdown()
    server.server_close()


@pytest.fixture
def client(storage, monkeypatch):
    lium = Lium.__new__(Lium)
    lium.asked = []

    def _request(method, endpoint, json):
        lium.asked.append((method, endpoint, json))
        parts = max(1, -(-json["size_bytes"] // 4))
        plan = {
            "path": json["path"],
            "part_size_bytes": 4,
            "part_urls": [f"{storage.url}/{n + 1}" for n in range(parts)],
            "complete_url": f"{storage.url}/complete" if parts > 1 else None,
        }
        return SimpleNamespace(json=lambda: plan)

    lium._request = _request
    monkeypatch.setattr("lium.sdk.utils.time.sleep", lambda _seconds: None)
    return lium


@pytest.mark.parametrize("content", [b"", b"abcd"])
def test_a_small_file_is_one_put(client, storage, tmp_path, content):
    (tmp_path / "a.bin").write_bytes(content)

    assert client.volume_upload("vol", tmp_path / "a.bin") == "a.bin"
    assert client.asked == [("POST", "/volumes/vol/uploads", {"path": "a.bin", "size_bytes": len(content)})]
    assert storage.requests == [("PUT", "/1", content, 200)]


def test_a_large_file_goes_up_in_parts_and_a_failed_part_is_sent_again_whole(client, storage, tmp_path):
    (tmp_path / "a.bin").write_bytes(b"abcdefghi")
    storage.fail = [200, 503]

    client.volume_upload("vol", tmp_path / "a.bin", "data/a.bin")

    assert storage.requests[:4] == [
        ("PUT", "/1", b"abcd", 200),
        ("PUT", "/2", b"efgh", 503),
        ("PUT", "/2", b"efgh", 200),
        ("PUT", "/3", b"i", 200),
    ]
    method, path, body, _status = storage.requests[4]
    assert (method, path) == ("POST", "/complete")
    assert b'<PartNumber>2</PartNumber><ETag>"etag-3"</ETag>' in body  # the answer to the second try
    assert b'<Part><PartNumber>3</PartNumber><ETag>"etag-4"</ETag></Part></CompleteMultipartUpload>' in body


@pytest.mark.parametrize("fail, complete_body", [
    ([403], b""),
    ([200, 200, 307], b""),
    ([], b"<Error><Code>InternalError</Code></Error>"),
])
def test_a_refused_upload_fails_without_showing_the_url(client, storage, tmp_path, fail, complete_body):
    (tmp_path / "a.bin").write_bytes(b"abcdef")
    storage.fail, storage.complete_body = fail, complete_body

    with pytest.raises(LiumError) as error:
        client.volume_upload("vol", tmp_path / "a.bin")
    assert storage.url not in str(error.value)


def _cli(monkeypatch, args, volumes):
    sent = []
    fake = SimpleNamespace(
        volumes=lambda: volumes, volume_upload=lambda vid, file, path: sent.append((vid, file.read_bytes(), path))
    )
    monkeypatch.setattr("lium.cli.volumes.upload.command.ensure_config", lambda: None)
    monkeypatch.setattr("lium.cli.volumes.upload.command.Lium", lambda: fake)
    return CliRunner().invoke(volumes_upload_command, args), sent


VOLUME = SimpleNamespace(id="uuid-1", huid="brave-fox-1a", name="data")


def test_the_command_uploads_a_folder_under_its_own_name(monkeypatch, tmp_path):
    (tmp_path / "set" / "raw").mkdir(parents=True)
    (tmp_path / "set" / "a").write_bytes(b"1")
    (tmp_path / "set" / "raw" / "b").write_bytes(b"2")

    result, sent = _cli(monkeypatch, ["data", str(tmp_path / "set"), "--to", "/in/"], [VOLUME])

    assert result.exit_code == 0, result.output
    assert sent == [("uuid-1", b"1", "in/set/a"), ("uuid-1", b"2", "in/set/raw/b")]
    assert "/mnt/in/set" in result.output.replace("\n", "")


@pytest.mark.parametrize("volumes", [[], [VOLUME, SimpleNamespace(id="uuid-2", huid="calm-owl-2b", name="data")]])
def test_the_command_uploads_nothing_when_the_volume_is_not_clear(monkeypatch, tmp_path, volumes):
    (tmp_path / "a").write_bytes(b"1")

    result, sent = _cli(monkeypatch, ["data", str(tmp_path / "a")], volumes)

    assert result.exit_code != 0
    assert sent == []
