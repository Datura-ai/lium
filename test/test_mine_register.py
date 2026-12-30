"""`lium mine --register <token>`: the node is posted from what the host reports, then watched until listed.

Origin: design/PROVIDER_BARRIER_PROGRAM.md §B.1 PR-1 (account → first node 34 min median, 20.5 min to listed with no
signal), reports/INVALID_EXECUTOR_ROOTCAUSE.md (hand-typed node values), DAH-3075 (SSH_PUBLIC_PORT left in .env).
"""

from __future__ import annotations

import json
import re
import socket
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import jwt as pyjwt
import pytest
from click.testing import CliRunner

from lium.cli.commands import mine
from lium.cli.commands import mine_register as reg
from lium.provider.portal_http import PortalHTTP

HOTKEY = "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY"
POOL_HOTKEY = "5FHneW46xGXgs5mUiveU4sbTyGBzmstUspZC92UhjJM694ty"
"""What a custodied account's nodes report under (lium-platform#294 ``LIUM_POOL_HOTKEYS[0]``)."""
ACCOUNT_ID = "acct_7f3c2a"
"""A custodied account's ``miner_hotkey``: an opaque id, not an SS58 value."""
NOW = 1_800_000_000


def _token(
    exp: int | None = NOW + 3600,
    hotkey: str | None = HOTKEY,
    opt_in: bool | None = True,
    node_hotkey: str | None = None,
    node_claim: str | None = None,
    **extra,
) -> str:
    # the portal's fastapi_jwt layout (lium-platform#291): the miner's to_json() plus "scope" under "subject", exp on top;
    # lium-platform#294 adds "node_hotkey" = the miner's listing_hotkey (its own key, or the pool's when custodied)
    subject = {"id": "acct-1", "opt_in_status": opt_in, "scope": "node:register"}
    if hotkey is not None:
        subject["miner_hotkey"] = hotkey
    if node_hotkey is not None:
        subject["node_hotkey"] = node_hotkey
    if node_claim is not None:
        subject["node_claim"] = node_claim
    claims = {"subject": subject, "type": "access", **extra}
    if exp is not None:
        claims["exp"] = exp
    return pyjwt.encode(
        claims, "not-the-portal-secret-but-long-enough-32b", algorithm="HS256"
    )


_orig_confirm = reg.confirm_register_token


@pytest.fixture(autouse=True)
def _portal_accepts_the_token(monkeypatch):
    """The command's portal check of the token; the test of it below calls the real one."""
    monkeypatch.setattr(reg, "confirm_register_token", lambda http: None)


# --- token -----------------------------------------------------------------------------------------------------------


def test_parse_register_token_reads_account_expiry_and_opt_in() -> None:
    t = reg.parse_register_token(_token(), now=NOW)
    assert (t.miner_hotkey, t.exp, t.opt_in_status) == (HOTKEY, NOW + 3600, True)
    assert t.seconds_left(now=NOW) == 3600


def test_parse_register_token_refuses_an_expired_token_before_any_install() -> None:
    with pytest.raises(reg.RegisterError, match="expired at .*Add Node page"):
        reg.parse_register_token(_token(exp=NOW - 1), now=NOW)


def test_parse_register_token_refuses_garbage_and_a_token_without_an_account() -> None:
    with pytest.raises(reg.RegisterError, match="not one the portal issued"):
        reg.parse_register_token("not.a.jwt", now=NOW)
    with pytest.raises(reg.RegisterError, match="names no account"):
        reg.parse_register_token(_token(hotkey=None), now=NOW)
    with pytest.raises(reg.RegisterError, match="names no account"):
        reg.parse_register_token(_token(hotkey=""), now=NOW)
    # an own-key token whose account value is not SS58: nothing usable for the executor's .env
    with pytest.raises(reg.RegisterError, match="no usable node identity"):
        reg.parse_register_token(_token(hotkey="0xnot-ss58"), now=NOW)


def test_parse_register_token_accepts_flat_claims_and_no_expiry() -> None:
    flat = pyjwt.encode({"miner_hotkey": HOTKEY}, "k" * 32, algorithm="HS256")
    t = reg.parse_register_token(flat, now=NOW)
    assert (
        t.miner_hotkey == HOTKEY
        and t.exp is None
        and t.seconds_left() is None
        and t.opt_in_status is None
    )


def test_parse_register_token_node_identity_is_the_account_key_unless_the_token_names_another() -> (
    None
):
    """lium-platform#294: ``node_hotkey`` is what the executor reports under. An own-key token (with or without
    the claim) keeps the account's key; a custodied token pairs an opaque account id with the pool's key."""
    own_without_claim = reg.parse_register_token(_token(), now=NOW)
    own_with_claim = reg.parse_register_token(_token(node_hotkey=HOTKEY), now=NOW)
    assert (own_without_claim.miner_hotkey, own_without_claim.node_hotkey) == (
        HOTKEY,
        HOTKEY,
    )
    assert (own_with_claim.miner_hotkey, own_with_claim.node_hotkey) == (HOTKEY, HOTKEY)
    custodied = reg.parse_register_token(
        _token(hotkey=ACCOUNT_ID, node_hotkey=POOL_HOTKEY), now=NOW
    )
    assert (custodied.miner_hotkey, custodied.node_hotkey) == (ACCOUNT_ID, POOL_HOTKEY)


def test_parse_register_token_reads_the_node_claim_and_drops_a_non_hex_one() -> None:
    claim = "ab12" * 8
    assert (
        reg.parse_register_token(_token(node_claim=claim), now=NOW).account_claim
        == claim
    )
    assert reg.parse_register_token(_token(), now=NOW).account_claim is None
    # it is written into .env verbatim: a newline must never get there
    assert (
        reg.parse_register_token(
            _token(node_claim="ab12\nSSH_PORT=1"), now=NOW
        ).account_claim
        is None
    )


def test_register_path_writes_the_account_claim_to_env(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("MINER_HOTKEY_SS58_ADDRESS=x\n")
    mine._apply_env_overrides(
        tmp_path, "8080", "8080", "2200", "", "", account_claim="ab12" * 8
    )
    assert (
        "MINER_ACCOUNT_CLAIM=" + "ab12" * 8
        in (tmp_path / ".env").read_text().splitlines()
    )


def test_rerun_without_register_keeps_the_account_claim(tmp_path: Path) -> None:
    """A later `lium mine` without --register rebuilds .env from the template; the claim must survive it."""
    (tmp_path / ".env.template").write_text(
        "MINER_HOTKEY_SS58_ADDRESS=\nMINER_ACCOUNT_CLAIM=\nSSH_PORT=2200\n"
    )
    (tmp_path / ".env").write_text(
        "MINER_HOTKEY_SS58_ADDRESS=x\nMINER_ACCOUNT_CLAIM=" + "ab12" * 8 + "\n"
    )
    mine._setup_executor_env(tmp_path, hotkey=HOTKEY)
    mine._apply_env_overrides(
        tmp_path, "8080", "8080", "2200", "", "", account_claim=None
    )
    assert (
        "MINER_ACCOUNT_CLAIM=" + "ab12" * 8
        in (tmp_path / ".env").read_text().splitlines()
    )
    # a template without the key still gets it
    (tmp_path / ".env.template").write_text("MINER_HOTKEY_SS58_ADDRESS=\n")
    mine._setup_executor_env(tmp_path, hotkey=HOTKEY)
    assert (
        "MINER_ACCOUNT_CLAIM=" + "ab12" * 8
        in (tmp_path / ".env").read_text().splitlines()
    )


def test_recreate_waits_for_a_new_healthy_container(
    tmp_path: Path, monkeypatch
) -> None:
    """After --force-recreate the old container can still read healthy; the wait must not return on it."""
    ps = iter(
        ["old\n", "old\n", "new\n"]
    )  # before up, then the old container lingers once, then the new one
    inspected = []

    def fake_run(cmd, check=True, capture=True, cwd=None):
        if "ps -q" in cmd:
            return next(ps), ""
        if cmd.startswith("docker inspect"):
            inspected.append(cmd.split()[-1])
            return "healthy", ""
        return "", ""

    monkeypatch.setattr(mine, "_run", fake_run)
    monkeypatch.setattr(mine.time, "sleep", lambda s: None)
    mine._start_executor(tmp_path, recreate=True)
    assert inspected == ["new"]


def test_parse_register_token_refuses_a_custodied_token_without_a_usable_node_identity() -> (
    None
):
    """Negative control: an opaque account id with no ``node_hotkey`` (or a non-SS58 one) cannot fill the .env."""
    for claim in (None, "", "0xnot-ss58"):
        with pytest.raises(reg.RegisterError, match="no usable node identity"):
            reg.parse_register_token(
                _token(hotkey=ACCOUNT_ID, node_hotkey=claim), now=NOW
            )


# --- host facts ------------------------------------------------------------------------------------------------------


# --- price -----------------------------------------------------------------------------------------------------------


class _Snapshot:
    machine_prices = {
        "NVIDIA L4": 0.11,
        "NVIDIA A10 Tensor Core GPU": 0.2,
        "NVIDIA GeForce RTX 4090": 0.3,
    }


# --- portal calls ----------------------------------------------------------------------------------------------------


class _Resp:
    def __init__(self, status: int, body) -> None:
        self.status_code = status
        self._body = body
        self.text = json.dumps(body)

    def json(self):
        return self._body


class _Portal:
    """A scripted portal: every request is recorded; responses come from a per-(method, path) queue."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.queues: dict[tuple[str, str], list[_Resp]] = {}

    def on(self, method: str, path: str, *responses: _Resp) -> None:
        self.queues.setdefault((method, path), []).extend(responses)

    def request(self, **kw):
        self.calls.append(kw)
        path = kw["url"].split("https://portal.example", 1)[1]
        queue = self.queues[(kw["method"], path)]
        return queue.pop(0) if len(queue) > 1 else queue[0]


def _http(portal: _Portal) -> PortalHTTP:
    return PortalHTTP(
        base_url="https://portal.example",
        token_provider=lambda: "TOKEN",
        session=portal,
    )  # type: ignore[arg-type]


def _listing(
    node_id: str = "node-1", ip: str = "203.0.113.7", port: int = 8080
) -> _Resp:
    return _Resp(
        200,
        {
            "success": True,
            "data": [
                {
                    "id": node_id,
                    "executor_ip_address": ip,
                    "executor_ip_port": str(port),
                },
            ],
            "total": 1,
        },
    )


def test_register_node_posts_and_finds_the_id_with_the_token() -> None:
    portal = _Portal()
    portal.on(
        "POST",
        "/executors",
        _Resp(200, {"success": True, "data": {"message": "queued"}}),
    )
    portal.on("GET", "/executors", _listing())
    record = reg.register_node(
        _http(portal),
        miner_hotkey=HOTKEY,
        gpu_type="NVIDIA L4",
        gpu_count=1,
        ip_address="203.0.113.7",
        port=8080,
        price_per_gpu=0.11,
    )
    assert record == reg.NodeRecord(node_id="node-1", already_registered=False)
    post, get = portal.calls
    assert post["headers"]["Authorization"] == "Bearer TOKEN"
    assert post["json"] == {
        "gpu_type": "NVIDIA L4",
        "ip_address": "203.0.113.7",
        "port": 8080,
        "price_per_gpu": 0.11,
        "gpu_count": 1,
    }
    assert (
        get["headers"]["Authorization"] == "Bearer TOKEN"
    )  # the portal shows the address to the owner only
    assert get["params"] == {"miner_hotkey": HOTKEY, "page": 1, "limit": 100}


def test_register_without_a_price_says_so_and_reports_the_price_the_portal_gave() -> None:
    portal = _Portal()
    portal.on("POST", "/executors", _Resp(200, {"success": True, "data": {"message": "queued"}}))
    row = {
        "id": "node-1", "executor_ip_address": "203.0.113.7", "executor_ip_port": "8080", "price_per_gpu": 0.09,
    }
    portal.on("GET", "/executors", _Resp(200, {"data": [row], "total": 1}))
    record = reg.register_node(
        _http(portal), miner_hotkey=HOTKEY, gpu_type="NVIDIA L4", gpu_count=1,
        ip_address="203.0.113.7", port=8080, price_per_gpu=0.11, price_is_default=True,
    )
    assert portal.calls[0]["json"]["price_is_default"] is True
    assert record.price_per_gpu == 0.09


def test_register_node_keeps_the_portals_outside_port_check() -> None:
    # the portal dials ip:port from outside when the node is added; mine shows a failure at once, not after the wait
    check = {"reachable": False, "message": "203.0.113.7:8080 did not answer; open it in the firewall."}
    portal = _Portal()
    portal.on("POST", "/executors", _Resp(200, {"success": True, "data": {"message": "queued", "port_check": check}}))
    portal.on("GET", "/executors", _listing())
    record = reg.register_node(
        _http(portal), miner_hotkey=HOTKEY, gpu_type="NVIDIA L4", gpu_count=1,
        ip_address="203.0.113.7", port=8080, price_per_gpu=0.11,
    )
    assert record == reg.NodeRecord(node_id="node-1", already_registered=False, port_check=check)


def _status(status: str, message: str = "", last_error: dict | None = None) -> _Resp:
    computed = {"status": status, "message": message, "last_error": last_error}
    return _Resp(200, {"id": "node-1", "computed_status": computed})


# --- the command -----------------------------------------------------------------------------------------------------


_TEMPLATE = "MINER_HOTKEY_SS58_ADDRESS=\nINTERNAL_PORT=8080\nEXTERNAL_PORT=8080\nSSH_PORT=2200\nSSH_PUBLIC_PORT=2200\n"


def _stub_host(
    monkeypatch, tmp_path: Path, *, nvidia_smi: str = "NVIDIA L4, 23034\n"
) -> tuple[Path, Path]:
    """Steps 1–6 with every host action stubbed: the clone drops an executor ``.env.template``, install/prereqs/start/
    validate/port checks are no-ops, ``nvidia-smi`` answers ``nvidia_smi``, the public IP is TEST-NET. Returns
    ``(target, executor_dir)``; the portal is the caller's."""
    target = tmp_path / "compute-subnet"
    executor_dir = target / "neurons" / "executor"

    def fake_clone(target_dir: Path, branch: str) -> None:
        executor_dir.mkdir(parents=True, exist_ok=True)
        (executor_dir / ".env.template").write_text(_TEMPLATE)

    monkeypatch.setattr(mine, "_clone_or_update_repo", fake_clone)
    for name in (
        "_check_gpu_driver",
        "_install_executor_tools",
        "_check_prereqs",
        "_check_free_disk",
        "_start_executor",
        "_validate_executor",
        "_check_ports_free",
    ):
        monkeypatch.setattr(mine, name, lambda *a, **k: None)
    monkeypatch.setattr(mine, "_docker_storage_limited", lambda: True)

    class _Pull:
        def poll(self):
            return 0

        def wait(self):
            return 0

    monkeypatch.setattr(mine, "_start_preflight_pull", lambda: _Pull())
    monkeypatch.setattr(
        mine,
        "_run",
        lambda cmd, **k: (nvidia_smi, "") if "nvidia-smi" in cmd else (":INPUT DROP [0:0]" if "iptables" in cmd else "", ""),
    )
    monkeypatch.setattr(mine, "_get_public_ip", lambda: "203.0.113.7")
    monkeypatch.setattr(reg, "port_reachable", lambda http, ip, port: None)   # the port check gets no answer
    monkeypatch.setattr(reg, "fetch_shared_config", _Snapshot)
    return target, executor_dir


_INPUT_CHAIN = "table {} {{\n\tchain {} {{\n\t\ttype {} hook input priority 0; policy {};\n{}\t}}\n}}\n"
_RULE = "\t\ttcp dport { 22, 80 } drop\n"


@pytest.mark.parametrize("policy, nft, lookups", [
    ("DROP", "", 0),
    ("ACCEPT", "", 1),
    ("timeout", "", 0),
    ("ACCEPT", "timeout", 0),
    ("ACCEPT", _INPUT_CHAIN.format("inet filter", "input", "filter", "accept", _RULE), 0),
    ("ACCEPT", _INPUT_CHAIN.format("inet filter", "input", "filter", "drop", ""), 0),
    ("ACCEPT", _INPUT_CHAIN.format("ip hostfw", "host input", "filter", "drop", ""), 0),
    ("ACCEPT", _INPUT_CHAIN.format("ip hostfw", "input", "filter", "accept", '\t\tcomment "host traffic"\n'), 1),
    ("ACCEPT", _INPUT_CHAIN.format("ip hostfw", "INPUT", "filter", "accept", _RULE), 0),   # iptables -S does not read this table
    ("ACCEPT", _INPUT_CHAIN.format("ip nat", "INPUT", "nat", "accept", _RULE), 0),
    ("ACCEPT", _INPUT_CHAIN.format("ip filter", "INPUT", "filter", "accept", "")
     + _INPUT_CHAIN.format("ip nat", "INPUT", "nat", "accept", "")   # empty: stops nothing
     + _INPUT_CHAIN.format("ip6 filter", "INPUT", "filter", "drop", _RULE), 1),
])
def test_ip_services_that_do_not_answer_at_the_start_only_skip_the_port_check(monkeypatch, policy, nft, lookups) -> None:
    asked = []

    def run(cmd, **k):
        answer = nft if "nft list ruleset" in cmd else policy
        if answer == "timeout":
            raise RuntimeError("firewall check timed out")
        return (nft if "nft list ruleset" in cmd else f":INPUT {policy} [0:0]\n"), ""

    monkeypatch.setattr(mine, "_run", run)
    monkeypatch.setattr(mine, "_get_public_ip", lambda: asked.append(1) or "Unable to determine")
    monkeypatch.setattr(reg, "port_reachable", lambda *a: pytest.fail("no address to check"))
    mine._warn_closed_ports(None, None, 8080, 2200, 2200)
    assert len(asked) == lookups


@pytest.mark.parametrize("uid", [0, 1000])
@pytest.mark.parametrize("rules, lookups", [
    (_INPUT_CHAIN.format("inet filter", "input", "filter", "accept", "\t\ttcp dport 8080 drop\n"), 0),
    (None, 0),
    ("", 1),
])
def test_early_check_reads_nft_on_path_or_skips_an_unreadable_ruleset(monkeypatch, tmp_path, uid, rules, lookups) -> None:
    asked = []
    sbin = tmp_path / "usr/local/sbin"
    sbin.mkdir(parents=True)
    nft = "exit 1" if rules is None else f"echo '{rules}'"
    for name, body in (("iptables-save", "echo ':INPUT ACCEPT [0:0]'"), ("nft", nft)):
        tool = sbin / name
        tool.write_text(f"#!/bin/sh\n{body}\n")
        tool.chmod(0o755)
    if uid:
        sudo = tmp_path / "sudo"
        sudo.write_text('#!/bin/sh\nshift\nexport PATH="${0%/*}/usr/local/sbin:$PATH"\nexec "$@"\n')
        sudo.chmod(0o755)
        monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
        run = mine._run
        monkeypatch.setattr(mine, "_run", lambda cmd, **kw: run(cmd.replace("/usr/sbin/nft", "/dev/null/nft"), **kw))
    else:
        monkeypatch.setenv("PATH", str(sbin), prepend=":")
    monkeypatch.setattr(mine.os, "geteuid", lambda: uid)
    monkeypatch.setattr(mine, "_get_public_ip", lambda: asked.append(1) or "Unable to determine")
    mine._warn_closed_ports(None, None, 8080, 2200, 2200)
    assert len(asked) == lookups


def test_no_early_warning_for_a_port_the_user_cannot_bind(monkeypatch) -> None:
    def deny(listener, address):
        raise PermissionError(mine.errno.EACCES, "Permission denied")

    monkeypatch.setattr(mine.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(mine, "_run", lambda cmd, **kw: (":INPUT ACCEPT [0:0]\n", ""))
    monkeypatch.setattr(socket.socket, "bind", deny)
    monkeypatch.setattr(reg, "port_reachable", lambda *args: pytest.fail("no listener"))
    assert mine._warn_closed_ports(None, "203.0.113.7", 443, 22, 22) is None


@pytest.mark.parametrize("override, timeout", [(None, False), ("198.51.100.8", False), (None, True)])
def test_only_a_detected_address_gets_the_cgnat_diagnosis(monkeypatch, override, timeout) -> None:
    def run(cmd, **kwargs):
        if cmd.startswith("ping"):
            if timeout:
                raise RuntimeError("ping did not finish in 60s and was stopped.")
            return "Time to live exceeded", ""
        return ":INPUT ACCEPT [0:0]\n", ""

    warnings = []
    monkeypatch.setattr(mine.console, "warning", warnings.append)
    monkeypatch.setattr(mine, "_get_public_ip", lambda: "203.0.113.7")
    monkeypatch.setattr(mine, "_run", run)
    monkeypatch.setattr(reg, "port_reachable", lambda http, ip, port: port != 8080)
    ip = override or "203.0.113.7"
    assert mine._warn_closed_ports(None, override, 8080, 2200, 2200) == f"{ip}:8080"
    assert "can't reach TCP port 8080" in warnings[0] and ip in warnings[0]
    assert ("CGNAT" in warnings[0]) == (override is None and not timeout)


def test_a_name_lookup_that_hangs_does_not_stop_the_install_at_the_early_port_check(monkeypatch) -> None:
    lookup, answered = threading.Event(), []
    monkeypatch.setattr(mine, "_run", lambda cmd, **k: (":INPUT ACCEPT [0:0]\n", ""))
    monkeypatch.setattr(mine, "_EARLY_PORT_CHECK_SECS", 0.2)
    monkeypatch.setattr(reg, "port_reachable", lambda *a: lookup.wait(9) or answered.append(1))
    mine._warn_closed_ports(None, "203.0.113.7", 18080, 12200, 12200)
    assert not answered   # both ports together: back before the first lookup ends
    lookup.set()


def test_a_closed_port_is_named_before_the_downloads_and_the_node_added_once_it_is_open(monkeypatch, tmp_path) -> None:
    """Owners read "port 8080 can't be reached" only after the whole install, as the portal's refusal of the node."""
    target, _ = _stub_host(monkeypatch, tmp_path)
    plain = mine._run
    monkeypatch.setattr(mine, "_run", lambda cmd, **k: (":INPUT ACCEPT [0:0]\n", "") if "iptables" in cmd else plain(cmd, **k))
    warnings: list[tuple[str, bool]] = []
    monkeypatch.setattr(mine.console, "warning", lambda text: warnings.append((text, target.exists())))
    monkeypatch.setattr(mine.time, "sleep", lambda s: None)
    listening = []

    def reachable(http, ip, port):
        with socket.socket() as probe:
            listening.append((port, probe.connect_ex(("127.0.0.1", port)) == 0))
        return port != 18080 or len(listening) > 4   # the owner opens 18080 while step 7 waits

    monkeypatch.setattr(reg, "port_reachable", reachable)
    portal = _Portal()
    portal.on("POST", "/executors", _Resp(200, {"success": True, "data": {}}))
    portal.on("GET", "/executors", _Resp(200, {"data": []}), _listing(port=18080))
    portal.on("GET", "/executors/node-1", _status("AVAILABLE"))
    monkeypatch.setattr(reg, "build_http", lambda url, token: _http(portal))
    monkeypatch.setattr(reg, "confirm_register_token", lambda http: None)
    monkeypatch.setattr(reg, "wait_until_listed", _wait_no_sleep)

    result = CliRunner().invoke(mine.mine_command, [
        "--register", _token(exp=int(time.time()) + 3600), "--dir", str(target), "--wait", "5",
        "--internal-port", "18080", "--external-port", "18080", "--ssh-port", "12200"])

    assert result.exit_code == 0, result.output
    text, cloned = warnings[0]
    assert "can't reach TCP port 18080 of this machine at 203.0.113.7" in text and "12200" not in text and not cloned
    assert listening[:2] == [(18080, True), (12200, True)]   # something answered while the portal dialled
    assert [port for port, _ in listening[2:]] == [18080] * 3 and portal.calls[1]["method"] == "POST"


@pytest.mark.parametrize("rule", ["", "-A INPUT -p tcp -m tcp --dport 8080 -j DROP\n",
                                  "# Table `filter' is incompatible, use 'nft' tool.\n"])
def test_a_502_after_setup_keeps_the_early_service_port_result(monkeypatch, tmp_path, rule) -> None:
    probe = reg.port_reachable
    target, _ = _stub_host(monkeypatch, tmp_path)
    plain = mine._run
    tables = f"*filter\n:INPUT ACCEPT [0:0]\nCOMMIT\n*mangle\n:INPUT ACCEPT [0:0]\n{rule}COMMIT\n"
    monkeypatch.setattr(mine, "_run", lambda cmd, **kw: (tables, "") if "iptables-save" in cmd else plain(cmd, **kw))
    monkeypatch.setattr(reg, "port_reachable", probe)
    slept = []
    monkeypatch.setattr(mine, "time", SimpleNamespace(monotonic=lambda: sum(slept), sleep=slept.append))
    portal = _Portal()
    early = [] if rule else [_Resp(200, {"reachable": False}), _Resp(200, {"reachable": True})]
    portal.on("POST", "/executors/port-check", *early, _Resp(502, {}), _Resp(200, {"reachable": True}))
    portal.on("GET", "/executors", _listing() if rule else _Resp(200, {"data": []}), _listing())
    portal.on("POST", "/executors", _Resp(200, {"success": True, "data": {}}))
    portal.on("GET", "/executors/node-1", _status("AVAILABLE"))
    monkeypatch.setattr(reg, "build_http", lambda url, token: _http(portal))

    result = CliRunner().invoke(mine.mine_command, ["--register", _token(exp=int(time.time()) + 3600), "--dir", str(target)])

    assert result.exit_code == 0 and slept == ([] if rule else [15]), result.output
    ports = [call["json"]["port"] for call in portal.calls if call["method"] == "POST"]
    assert ports == ([8080, 8080] if rule else [8080, 2200, 8080, 8080, 8080])


@pytest.mark.parametrize("seconds_left, retry_after, probe_secs, start_secs, methods", [
    (60, None, 0, 0, ["POST", "GET", "POST", "GET"]),
    (5, "7", 0, 0, ["POST", "GET", "POST", "GET"]),
    (5, None, 2, 0, ["POST", "POST", "GET", "GET"]),   # the port check used up the wait: the one read is left for the add
    (5, None, 0.997, 0.002, ["POST", "POST", "GET", "GET"]),   # it left 1 ms, and the next thread starts after that
])
def test_a_port_check_does_not_cost_a_rerun_its_node_url(
        monkeypatch, tmp_path, seconds_left, retry_after, probe_secs, start_secs, methods) -> None:
    port_reachable, passed = reg.port_reachable, []

    class SlowThread(threading.Thread):
        def start(self):
            passed.append(start_secs)
            super().start()

    def probe(*args):
        try:
            return port_reachable(*args)
        finally:
            passed.append(probe_secs)

    target, _ = _stub_host(monkeypatch, tmp_path)
    monkeypatch.setattr(threading, "Thread", SlowThread)
    monkeypatch.setattr(reg, "port_reachable", probe)
    clock = SimpleNamespace(time=lambda: NOW, monotonic=lambda: sum(passed), sleep=lambda secs: secs and pytest.fail("waited for port"))
    monkeypatch.setattr(mine, "time", clock)
    monkeypatch.setattr(reg, "time", clock)
    portal = _Portal()
    portal.on("POST", "/executors/port-check",
              _rate_limited(retry_after) if retry_after else _Resp(200, {"reachable": False}))
    portal.on("GET", "/executors", _listing_with_gpus("NVIDIA L4", 1), _rate_limited())   # one read left in the rate window
    portal.on("POST", "/executors", _Resp(400, {"detail": reg._ALREADY_EXISTS}))
    portal.on("GET", "/executors/node-1", _status("AVAILABLE"))
    monkeypatch.setattr(reg, "build_http", lambda url, token: _http(portal))

    result = CliRunner().invoke(mine.mine_command, [
        "--register", _token(exp=NOW + seconds_left), "--dir", str(target), "--wait", "5"])

    assert result.exit_code == 0 and "/nodes/node-1" in result.output, result.output
    assert [call["method"] for call in portal.calls] == methods


@pytest.mark.parametrize("seconds_left, answers, list_limit, waits", [
    (3600, [False, "7", True], None, [15, 7]),
    # the add goes out 4 s before the token ends at the latest, also without another check
    (5, ["15"], None, [1]),
    (19, [False], "15", [15]),   # only the node list is rate limited, open at second 10
    (20, [False, "1"], None, [15, 1]),   # still closed at second 15, open at second 16
    (8, [False], None, [4]),   # nothing rate limited, open at second 4
    (3600, [False, 502, True], None, [15, 15]),   # one failed request while the owner's router restarts
    (3600, [False, 401], None, [15]),   # a refused token is not waited out
    (3600, [False, 404], None, [15]),   # the portal went back to a version without the port check
    (3600, [False, 405], None, [15]),   # that version answers 405: the path matches its /executors/{id}
    (3600, [404], None, []),
])
def test_a_rate_limited_port_check_is_retried_after_retry_after(
        monkeypatch, tmp_path, seconds_left, answers, list_limit, waits):
    probe = reg.port_reachable
    target, _ = _stub_host(monkeypatch, tmp_path)
    monkeypatch.setattr(reg, "port_reachable", probe)
    slept = []
    clock = SimpleNamespace(time=lambda: NOW + sum(slept), monotonic=lambda: sum(slept), sleep=slept.append)
    monkeypatch.setattr(mine, "time", clock)
    monkeypatch.setattr(reg, "time", clock)
    portal = _Portal()
    portal.on("POST", "/executors/port-check",
              *(_rate_limited(a) if isinstance(a, str) else _Resp(200, {"reachable": a}) if isinstance(a, bool)
                else _Resp(a, {}) for a in answers))
    portal.on("GET", "/executors", _rate_limited(list_limit) if list_limit else _Resp(200, {"data": []}), _listing())
    portal.on("POST", "/executors", _Resp(200, {"success": True, "data": {}}))
    portal.on("GET", "/executors/node-1", _status("AVAILABLE"))
    monkeypatch.setattr(reg, "build_http", lambda url, token: _http(portal))

    result = CliRunner().invoke(mine.mine_command, [
        "--register", _token(exp=NOW + seconds_left), "--dir", str(target), "--wait", "1"])

    assert result.exit_code == 0 and slept == waits, result.output
    posts = [call["url"].rsplit("/", 1)[1] for call in portal.calls if call["method"] == "POST"]
    assert posts == ["port-check"] * len(answers) + ["executors"]


@pytest.mark.parametrize("wait, seconds_left", [("0", 3600), ("1", 4)])
def test_wait_help_and_add_when_there_is_no_time_to_wait_for_a_closed_port(monkeypatch, tmp_path, wait, seconds_left):
    runner = CliRunner()
    help_text = " ".join(runner.invoke(mine.mine_command, ["--help"]).output.split())
    assert "service port to open" in help_text and "last 4 seconds for the add" in help_text
    assert "0 skips both waits" in help_text
    target, _ = _stub_host(monkeypatch, tmp_path)
    monkeypatch.setattr(mine, "_warn_closed_ports", lambda *args: "203.0.113.7:8080")
    monkeypatch.setattr(reg, "time", SimpleNamespace(time=lambda: NOW))
    monkeypatch.setattr(mine, "_answer_by", lambda *args: pytest.fail("unexpected port wait"))
    portal = _Portal()
    portal.on("POST", "/executors", _Resp(200, {"success": True, "data": {}}))
    portal.on("GET", "/executors", _listing())
    portal.on("GET", "/executors/node-1", _status("AVAILABLE"))
    monkeypatch.setattr(reg, "build_http", lambda url, token: _http(portal))

    result = runner.invoke(mine.mine_command, [
        "--register", _token(exp=NOW + seconds_left), "--dir", str(target), "--wait", wait])

    assert result.exit_code == 0, result.output
    assert [call["method"] for call in portal.calls] == (["POST", "GET"] if wait == "0" else ["POST", "GET", "GET"])


def test_a_slow_nvlink_query_does_not_use_the_time_kept_for_the_add(monkeypatch, tmp_path) -> None:
    """8 s left, the port opens at second 4, `nvidia-smi topo -m` takes 5 s: the add goes out at second 5, not 9."""
    target, _ = _stub_host(monkeypatch, tmp_path)
    spent, added = [], []
    clock = SimpleNamespace(time=lambda: NOW + sum(spent), monotonic=lambda: sum(spent), sleep=spent.append)
    monkeypatch.setattr(mine, "time", clock)
    monkeypatch.setattr(reg, "time", clock)
    monkeypatch.setattr(reg, "port_reachable", lambda *a: sum(spent) >= 4)
    monkeypatch.setattr(reg, "find_node", lambda *a, **k: None)
    monkeypatch.setattr(reg, "read_nvlink_pairs", lambda run: spent.append(5))
    monkeypatch.setattr(reg, "register_node", lambda *a, **k: added.append(sum(spent)) or reg.NodeRecord(None, False))

    result = CliRunner().invoke(mine.mine_command, [
        "--register", _token(exp=NOW + 8), "--dir", str(target), "--wait", "1"])

    assert result.exit_code == 2 and added == [5], result.output   # 2: added, not in the node list yet


def test_a_token_that_ends_during_the_setup_does_not_wait_for_the_port(monkeypatch, tmp_path) -> None:
    """Port 8080 was closed at the start, the setup outlasts the token, the portal answers 502: the add goes out at once."""
    probe = reg.port_reachable
    target, _ = _stub_host(monkeypatch, tmp_path)
    spent, portal = [], _Portal()
    clock = SimpleNamespace(time=lambda: NOW + sum(spent), monotonic=lambda: sum(spent), sleep=spent.append)
    monkeypatch.setattr(mine, "time", clock)
    monkeypatch.setattr(reg, "time", clock)
    monkeypatch.setattr(reg, "port_reachable", probe)
    monkeypatch.setattr(mine, "_warn_closed_ports", lambda *a: "203.0.113.7:8080")
    monkeypatch.setattr(mine, "_start_executor", lambda *a, **k: spent.append(1000))
    portal.on("POST", "/executors/port-check", _Resp(502, {}))
    portal.on("GET", "/executors", _Resp(200, {"data": []}))
    portal.on("POST", "/executors", _Resp(401, {"detail": "Invalid or expired token"}))
    monkeypatch.setattr(reg, "build_http", lambda url, token: _http(portal))

    result = CliRunner().invoke(mine.mine_command, ["--register", _token(exp=NOW + 960), "--dir", str(target)])

    assert result.exit_code == 1 and spent == [1000], result.output
    assert [call["url"].rsplit("/", 1)[1] for call in portal.calls] == ["executors"]
    assert "Open the Add Node page again" in " ".join(result.output.split())


def test_a_short_token_skips_the_early_port_check(monkeypatch, tmp_path) -> None:
    """20 s left on a rerun and an early check that stalls for 30 s: the add still goes out with a valid token."""
    target, _ = _stub_host(monkeypatch, tmp_path)
    spent, added = [], []
    clock = SimpleNamespace(time=lambda: NOW + sum(spent), monotonic=lambda: sum(spent), sleep=spent.append)
    monkeypatch.setattr(mine, "time", clock)
    monkeypatch.setattr(reg, "time", clock)
    monkeypatch.setattr(mine, "_warn_closed_ports", lambda *a: spent.append(30))
    monkeypatch.setattr(reg, "port_reachable", lambda *a: True)
    monkeypatch.setattr(reg, "register_node", lambda *a, **k: added.append(sum(spent)) or reg.NodeRecord(None, False))
    monkeypatch.setattr(reg, "find_node", lambda *a, **k: None)

    CliRunner().invoke(mine.mine_command, ["--register", _token(exp=NOW + 20), "--dir", str(target), "--wait", "1"])

    assert added == [0]


@pytest.mark.parametrize("slow", ["port_reachable", "find_node"])
def test_a_portal_that_answers_late_does_not_use_the_time_kept_for_the_add(monkeypatch, tmp_path, slow) -> None:
    """5 s left on the token are 1 s for the wait, and one answer of the portal takes 9 s: the add goes out without it."""
    target, _ = _stub_host(monkeypatch, tmp_path)
    clock = SimpleNamespace(time=lambda: NOW, monotonic=time.monotonic, sleep=lambda secs: None)
    monkeypatch.setattr(mine, "time", clock)
    monkeypatch.setattr(reg, "time", clock)
    added, waited_out = threading.Event(), []
    monkeypatch.setattr(reg, "port_reachable", lambda *a: False)
    monkeypatch.setattr(reg, "find_node", lambda *a, **k: None)
    monkeypatch.setattr(reg, slow, lambda *a, **k: added.wait(9) or waited_out.append(slow))
    monkeypatch.setattr(reg, "register_node", lambda *a, **k: added.set() or reg.NodeRecord(None, False))

    result = CliRunner().invoke(mine.mine_command, [
        "--register", _token(exp=NOW + 5), "--dir", str(target), "--wait", "1"])

    assert result.exit_code == 2 and added.is_set() and not waited_out, result.output


@pytest.mark.parametrize("answer, expected", [
    (_Resp(200, {"success": True, "data": {"reachable": False}}), False),
    (_Resp(502, {}), None),
])
def test_port_reachable_reads_the_portals_answer(answer, expected) -> None:
    portal = _Portal()
    portal.on("POST", "/executors/port-check", answer)
    assert reg.port_reachable(_http(portal), "203.0.113.7", 8080) is expected
    assert portal.calls[0]["json"] == {"ip_address": "203.0.113.7", "port": 8080}


def test_mine_register_never_formats_a_disk_for_the_storage_limit(
    monkeypatch, tmp_path: Path
) -> None:
    """--register implies --auto, and the portal's command runs unattended: on a host whose Docker cannot cap a
    container's disk it prints the manual setup command and installs on, it never plans or runs the disk setup."""
    import lium.cli.mine.gpu_splitting as gs

    target, executor_dir = _stub_host(monkeypatch, tmp_path)
    monkeypatch.setattr(mine, "_docker_storage_limited", lambda: False)
    touched: list[str] = []
    monkeypatch.setattr(gs, "_preflight", lambda: touched.append("preflight"))
    monkeypatch.setattr(gs, "_execute_setup", lambda plan: touched.append("execute"))
    portal = _Portal()
    portal.on(
        "POST",
        "/executors",
        _Resp(200, {"success": True, "data": {"message": "queued"}}),
    )
    portal.on("GET", "/executors", _listing())
    portal.on("GET", "/executors/node-1", _status("AVAILABLE"))
    monkeypatch.setattr(reg, "build_http", lambda url, token: _http(portal))
    monkeypatch.setattr(reg, "wait_until_listed", _wait_no_sleep)

    result = CliRunner().invoke(
        mine.mine_command,
        [
            "--register",
            _token(exp=int(time.time()) + 3600),
            "--dir",
            str(target),
            "--portal-url",
            "https://provider-api.example",
            "--wait",
            "5",
        ],
    )
    assert result.exit_code == 0, result.output
    assert touched == []
    assert "gpu-splitting setup --device" in " ".join(result.output.split())   # wrapped at 80 columns


@pytest.mark.parametrize("rentals, portal_args, floor", [
    ([], [], 50), (["pod_1"], ["--portal-url", "https://provider-api.example"], 1)])   # its listing limit isn't known
def test_mine_register_rechecks_the_disk_after_the_pull_only_with_local_validation(
        monkeypatch, tmp_path, rentals, portal_args, floor):
    target, _ = _stub_host(monkeypatch, tmp_path)
    portal, steps = _Portal(), []
    portal.on("POST", "/executors", _Resp(200, {"success": True, "data": {}}))
    portal.on("GET", "/executors", _listing())
    pull = SimpleNamespace(poll=lambda: None, wait=lambda: steps.append("images") or 0)

    def check(executor_dir, pulled=False, listing_gib=None):
        assert listing_gib == floor
        free = 49.6 if "images" in steps else 50.5
        steps.append((pulled, free))
        if free < 50:
            raise Exception(f"Not enough free disk: {free} GiB free on /content")

    monkeypatch.setattr(mine, "_rental_pods", lambda: rentals)
    monkeypatch.setattr(mine, "_start_preflight_pull", lambda: steps.append("pull") or pull)
    monkeypatch.setattr(mine, "_check_free_disk", check)
    monkeypatch.setattr(mine, "_runner_cleaned_up", lambda d, timeout: True)
    monkeypatch.setattr(reg, "build_http", lambda url, token: _http(portal))
    monkeypatch.setattr(mine, "_blocked_downloads", lambda: "")
    result = CliRunner().invoke(mine.mine_command, ["--register", _token(exp=int(time.time()) + 3600), "--dir", str(target), "--wait", "0",
                                                    *portal_args])
    if rentals:
        assert result.exit_code == 0 and portal.calls[0]["method"] == "POST"
        assert steps == [(False, 50.5), (True, 50.5)]   # no node check, so its image is not pulled
    else:
        assert result.exit_code == 1 and "49.6 GiB free on /content" in result.output
        assert steps == [(False, 50.5), "pull", "images", (True, 49.6), (True, 49.6)] and not portal.calls


def test_mine_register_continues_when_setup_advice_times_out(monkeypatch, tmp_path):
    real_run = mine._run
    target, executor_dir = _stub_host(monkeypatch, tmp_path)
    executor_dir.mkdir(parents=True)
    script = executor_dir / "nvidia_docker_sysbox_setup.sh"
    script.write_text("check_nvidia_driver() { exit 124; }\n")  # 90s check timed out
    host_run = mine._run

    def run(cmd, **kw):
        runner = real_run if "SYSBOX_SETUP_LIB=1" in cmd else host_run
        return runner(cmd, **kw)

    def terminal():  # CliRunner has replaced stdin by the time setup starts.
        monkeypatch.setattr("sys.stdin.isatty", lambda: True)

    monkeypatch.setattr(mine, "_run", run)
    monkeypatch.setattr(mine, "_settle_sudo", terminal)
    monkeypatch.setattr(mine, "_docker_storage_limited", lambda: False)
    monkeypatch.setattr("lium.cli.mine.gpu_splitting._container_kind", lambda: None)
    monkeypatch.setattr(mine, "_says_yes_in_time", lambda question: False)
    portal = _Portal()
    portal.on("POST", "/executors", _Resp(200, {"success": True, "data": {}}))
    portal.on("GET", "/executors", _listing())
    monkeypatch.setattr(reg, "build_http", lambda url, token: _http(portal))

    token = _token(exp=int(time.time()) + 3600)
    args = ["--register", token, "--dir", str(target), "--wait", "0"]
    result = CliRunner().invoke(mine.mine_command, args)
    assert result.exit_code == 0, result.output
    assert "Skipped." in result.output and "Driver and disk checks timed out after 60s" in result.output
    assert portal.calls[0]["method"] == "POST"


def test_mine_register_repeated_with_the_same_claim_does_not_recreate_the_executor(
    monkeypatch, tmp_path: Path
) -> None:
    """A recreate restarts the executor under its rentals; only a claim the executor does not already run with needs
    one, so a rerun after a restart skipped under rentals still recreates though .env already holds the claim."""
    target, _ = _stub_host(monkeypatch, tmp_path)
    recreates: list[bool] = []
    executor = {"claim": None, "rentals": False}

    def start(d, recreate=False):
        recreates.append(recreate)
        if executor["claim"] is None or (recreate and not executor["rentals"]):
            executor["claim"] = mine._env_value(d / ".env", "MINER_ACCOUNT_CLAIM")

    monkeypatch.setattr(mine, "_start_executor", start)
    monkeypatch.setattr(
        mine,
        "_executor_env_value",
        lambda d, key: (
            executor["claim"]
            if key == "MINER_ACCOUNT_CLAIM" or executor["claim"] is None
            else mine._env_value(d / ".env", key)
        ),
    )
    portal = _Portal()
    portal.on(
        "POST",
        "/executors",
        _Resp(200, {"success": True, "data": {"message": "queued"}}),
    )
    portal.on("GET", "/executors", _listing())
    portal.on("GET", "/executors/node-1", _status("AVAILABLE"))
    monkeypatch.setattr(reg, "build_http", lambda url, token: _http(portal))
    monkeypatch.setattr(reg, "wait_until_listed", _wait_no_sleep)

    for claim, rentals in (
        ("ab12" * 8, False),
        ("ab12" * 8, False),
        ("cd34" * 8, True),
        ("cd34" * 8, False),
        ("cd34" * 8, False),
    ):
        executor["rentals"] = rentals
        result = CliRunner().invoke(
            mine.mine_command,
            [
                "--register",
                _token(exp=int(time.time()) + 3600, node_claim=claim),
                "--dir",
                str(target),
                "--portal-url",
                "https://provider-api.example",
                "--wait",
                "5",
            ],
        )
        assert result.exit_code == 0, result.output
    assert recreates == [False, False, True, True, False]


def _wait_no_sleep(http, node_id, **kw):
    """The real wait loop on a fake clock: every sleep advances it by the interval, so OFFLINE_CONFIRM_S elapses in no time."""
    now = {"t": 0.0}
    kw.setdefault("sleep", lambda secs: now.__setitem__("t", now["t"] + secs))
    kw.setdefault("clock", lambda: now["t"])
    return _orig_wait(http, node_id, **kw)


_orig_wait = reg.wait_until_listed


_PROBE = "/executors/00000000-0000-0000-0000-000000000000"


@pytest.mark.parametrize(
    "resp, refused",
    [
        (_Resp(404, {"detail": "Not found node"}), None),
        (
            _Resp(
                404, {"detail": {"message": "Not found node", "code": "node_not_found"}}
            ),
            None,
        ),
        (_Resp(404, {"detail": {"code": "node_not_found"}}), None),
        (_Resp(404, {"detail": {"message": "Not found node"}}), None),
        (
            _Resp(404, {"detail": {"message": "Not Found", "code": "route_not_found"}}),
            "did not answer as the portal",
        ),
        (
            _Resp(401, {"detail": "Invalid or expired token"}),
            "The portal refused the register token (Invalid or expired token)",
        ),
        (_Resp(404, {"detail": "Not Found"}), "did not answer as the portal"),
        (_Resp(200, {"id": "x"}), "did not answer as the portal"),
    ],
)
def test_confirm_register_token_asks_the_portal_with_the_token(resp, refused) -> None:
    portal = _Portal()
    portal.on("GET", _PROBE, resp)
    if refused is None:
        _orig_confirm(_http(portal))
    else:
        with pytest.raises(reg.RegisterError, match=re.escape(refused)):
            _orig_confirm(_http(portal))
    assert portal.calls[0]["headers"]["Authorization"] == "Bearer TOKEN"


def test_mine_register_refuses_a_token_the_portal_rejects_before_touching_the_host(
    monkeypatch,
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(
        mine, "_clone_or_update_repo", lambda *a, **k: calls.append("clone")
    )
    monkeypatch.setattr(reg, "confirm_register_token", _orig_confirm)
    portal = _Portal()
    portal.on("GET", _PROBE, _Resp(401, {"detail": "Invalid or expired token"}))
    monkeypatch.setattr(reg, "build_http", lambda url, token: _http(portal))
    result = CliRunner().invoke(
        mine.mine_command, ["--register", _token(exp=int(time.time()) + 3600)]
    )
    assert (
        result.exit_code == 1
        and "refused the register token" in result.output
        and calls == []
    )


def _rate_limited(retry_after: str = "7") -> _Resp:
    resp = _Resp(429, {"detail": "rate_limited"})
    resp.headers = {"Retry-After": retry_after}
    return resp


def test_a_429_on_the_node_list_is_rate_limiting_not_a_missing_node() -> None:
    portal = _Portal()
    portal.on("GET", "/executors", _rate_limited())
    slept: list[float] = []
    with pytest.raises(reg.ProviderError, match=r"rate limit, retry in 7 s") as err:
        reg.find_node_after_add(
            _http(portal),
            miner_hotkey=HOTKEY,
            ip_address="203.0.113.7",
            port=8080,
            sleep=slept.append,
        )
    assert err.value.code == "PORTAL_RATE_LIMIT"
    assert slept == [7.0] * (
        reg.FIND_NODE_ATTEMPTS - 1
    )  # waits out Retry-After (>= the 5 s default) between tries


def test_a_429_then_the_listing_finds_the_node() -> None:
    portal = _Portal()
    portal.on("GET", "/executors", _rate_limited("120"), _listing())
    slept: list[float] = []
    assert (
        reg.find_node_after_add(
            _http(portal),
            miner_hotkey=HOTKEY,
            ip_address="203.0.113.7",
            port=8080,
            sleep=slept.append,
        )["id"]
        == "node-1"
    )
    assert slept == [reg.FIND_NODE_MAX_WAIT_S]  # a long Retry-After is bounded


def test_an_already_registered_node_behind_a_429_is_not_reported_as_another_accounts(
    monkeypatch,
) -> None:
    monkeypatch.setattr(reg, "FIND_NODE_ATTEMPTS", 1)
    portal = _Portal()
    portal.on("POST", "/executors", _Resp(400, {"detail": reg._ALREADY_EXISTS}))
    portal.on("GET", "/executors", _rate_limited())
    with pytest.raises(reg.ProviderError, match="rate limit"):
        reg.register_node(
            _http(portal),
            miner_hotkey=HOTKEY,
            gpu_type="NVIDIA L4",
            gpu_count=1,
            ip_address="203.0.113.7",
            port=8080,
            price_per_gpu=0.11,
        )
    portal.queues[("POST", "/executors")] = [
        _Resp(200, {"success": True, "data": {"message": "queued"}})
    ]
    record = reg.register_node(
        _http(portal),
        miner_hotkey=HOTKEY,
        gpu_type="NVIDIA L4",
        gpu_count=1,
        ip_address="203.0.113.7",
        port=8080,
        price_per_gpu=0.11,
    )
    assert record == reg.NodeRecord(
        node_id=None, already_registered=False
    )  # added; the list read is what failed


def test_an_unknown_nvidia_model_without_price_asks_for_price_and_keeps_its_name(
    monkeypatch,
):
    monkeypatch.setattr(
        reg,
        "fetch_shared_config",
        lambda: type("S", (), {"machine_prices": {"NVIDIA A100 80GB PCIe": 1.0}})(),
    )

    with pytest.raises(reg.RegisterError) as e:
        reg.resolve_price("NVIDIA A100-SXM4-40GB", None)

    assert "--price" in str(e.value) and "--gpu-type" not in str(e.value)


def test_an_unknown_nvidia_model_with_price_resolves_to_it():
    assert reg.resolve_price("NVIDIA A100-SXM4-40GB", 0.30) == 0.30


def test_parse_register_token_reads_a_dev_stack_and_its_central_miner() -> None:
    """DAH-6051: a staging/dev portal's token names the dev runner and that stack's central miner (SS58 only)."""
    central = "5E9mXBKNan8FbRGs71LnXaP8dAVkCVViDvkhbuNsfLwBzLsi"  # gitleaks:allow (public ss58 address)

    def tok(**sub):
        subject = {"miner_hotkey": HOTKEY, "scope": "node:register", **sub}
        return pyjwt.encode({"subject": subject, "exp": NOW + 3600}, "k" * 32, algorithm="HS256")

    t = reg.parse_register_token(tok(dev_stack=True, central_miner_hotkey=central), now=NOW)
    assert t.dev_stack is True and t.central_miner_hotkey == central
    assert reg.parse_register_token(tok(dev_stack=True, central_miner_hotkey="x; rm -rf /"), now=NOW).central_miner_hotkey is None
    prod = reg.parse_register_token(tok(), now=NOW)
    assert prod.dev_stack is False and prod.central_miner_hotkey is None


def test_a_dev_stack_token_starts_the_dev_runner_and_a_plain_rerun_keeps_it(monkeypatch, tmp_path: Path) -> None:
    """DAH-6051: a staging/dev portal's token puts the runner commands on docker-compose.dev.yml, and a rerun with
    no token still does (the choice is read back from .env)."""
    central = "5E9mXBKNan8FbRGs71LnXaP8dAVkCVViDvkhbuNsfLwBzLsi"  # gitleaks:allow (public ss58 address)
    target, _ = _stub_host(monkeypatch, tmp_path)
    monkeypatch.setattr(mine, "_RUNNER_FILE_OPT", "")   # restored after the test; the command sets it
    started: list[str] = []
    floors: list[int] = []   # GiB, two checks a run: staging's 15; the rerun names no portal, so its limit isn't known
    monkeypatch.setattr(mine, "_check_free_disk", lambda d, pulled=False, listing_gib=50: floors.append(listing_gib))
    monkeypatch.setattr(mine, "_start_executor", lambda d, recreate=False: started.append(mine._RUNNER_FILE_OPT))
    portal = _Portal()
    portal.on("POST", "/executors", _Resp(200, {"success": True, "data": {"message": "queued"}}))
    portal.on("GET", "/executors", _listing())
    portal.on("GET", "/executors/node-1", _status("AVAILABLE"))
    monkeypatch.setattr(reg, "build_http", lambda url, token: _http(portal))
    monkeypatch.setattr(reg, "wait_until_listed", _wait_no_sleep)
    subject = {"miner_hotkey": HOTKEY, "opt_in_status": True, "scope": "node:register", "dev_stack": True,
               "central_miner_hotkey": central}
    token = pyjwt.encode({"subject": subject, "exp": int(time.time()) + 3600}, "k" * 32, algorithm="HS256")

    result = CliRunner().invoke(mine.mine_command, ["--register", token, "--dir", str(target),
                                                    "--portal-url", "https://provider-api.staging.lium.io", "--wait", "5"])
    assert result.exit_code == 0, result.output
    result = CliRunner().invoke(mine.mine_command, ["--auto", "-k", HOTKEY, "--dir", str(target)])
    assert result.exit_code == 0, result.output
    # a production host: LIUM_PORTAL_URL is set for `lium provider`, and without --register production's 50 stays
    (target / "neurons" / "executor" / ".env").unlink()
    result = CliRunner().invoke(mine.mine_command, ["--auto", "-k", HOTKEY, "--dir", str(target)],
                                env={"LIUM_PORTAL_URL": "https://provider-api.staging.lium.io"})
    assert result.exit_code == 0, result.output
    assert started == ["-f docker-compose.dev.yml "] * 2 + [""]
    assert floors == [15, 15, 1, 1, 50, 50]


def _listing_with_gpus(gpu_type: str, gpu_count: int) -> _Resp:
    return _Resp(
        200,
        {
            "success": True,
            "data": [
                {
                    "id": "node-1",
                    "executor_ip_address": "203.0.113.7",
                    "executor_ip_port": "8080",
                    "gpu_type": gpu_type,
                    "gpu_count": gpu_count,
                },
            ],
            "total": 1,
        },
    )


@pytest.mark.parametrize(
    "fields",
    [
        {"gpu_type": "NVIDIA GeForce RTX 5060 Ti", "gpu_count": 1},
        {
            "gpu_type": None,
            "gpu_count": None,
            "executor_info": {"machine_name": "NVIDIA L4", "gpu_count": 1},
        },
        {"gpu_type": None, "gpu_count": 1},
    ],
)
def test_a_second_machine_on_the_first_ones_address_is_refused_with_the_port_flags(
    fields,
) -> None:
    portal = _Portal()
    portal.on(
        "POST",
        "/executors",
        _Resp(
            400,
            {
                "detail": {
                    "message": f"Node node-1 {reg._ALREADY_EXISTS} on your account"
                }
            },
        ),
    )
    portal.on(
        "GET",
        "/executors",
        _Resp(
            200,
            {
                "data": [
                    {
                        "id": "node-1",
                        "executor_ip_address": "203.0.113.7",
                        "executor_ip_port": "8080",
                        **fields,
                    },
                ]
            },
        ),
    )
    with pytest.raises(reg.RegisterError) as err:
        reg.register_node(
            _http(portal),
            miner_hotkey=HOTKEY,
            gpu_type="NVIDIA GeForce RTX 5060",
            gpu_count=2,
            ip_address="203.0.113.7",
            port=8080,
            price_per_gpu=0.11,
        )
    assert all(
        flag in str(err.value)
        for flag in ("--external-port", "--ssh-port", "--renting-port-range")
    )
    assert "not registered" in str(err.value)


def test_a_rerun_on_the_same_host_is_still_already_registered() -> None:
    portal = _Portal()
    portal.on("POST", "/executors", _Resp(400, {"detail": reg._ALREADY_EXISTS}))
    portal.on("GET", "/executors", _listing_with_gpus("NVIDIA L4", 1))
    record = reg.register_node(
        _http(portal),
        miner_hotkey=HOTKEY,
        gpu_type="NVIDIA L4",
        gpu_count=1,
        ip_address="203.0.113.7",
        port=8080,
        price_per_gpu=0.11,
    )
    assert record == reg.NodeRecord(node_id="node-1", already_registered=True)


@pytest.mark.parametrize(
    ("fields", "host_type", "host_count", "another"),
    [
        (
            {"gpu_type": "NVIDIA A10 Tensor Core GPU", "gpu_count": 1},
            "NVIDIA A10",
            1,
            False,
        ),  # declared alias
        (
            {
                "gpu_type": None,
                "gpu_count": None,
                "executor_info": {
                    "machine_name": "NVIDIA A10 Tensor Core GPU",
                    "gpu_count": 1,
                },
            },
            "NVIDIA A10",
            1,
            False,
        ),  # measured alias
        (
            {"gpu_type": "NVIDIA H100 PCIe", "gpu_count": 8},
            "NVIDIA H100 80GB HBM3",
            8,
            True,
        ),  # SXM and PCIe H100 differ
        (
            {"gpu_type": "NVIDIA A10 Tensor Core GPU", "gpu_count": 1},
            "NVIDIA L4",
            1,
            True,
        ),  # another model
        (
            {"gpu_type": "NVIDIA A10 Tensor Core GPU", "gpu_count": 1},
            "NVIDIA A10",
            2,
            True,
        ),  # another count
        (
            {"gpu_type": None, "gpu_count": None},
            "NVIDIA L4",
            1,
            False,
        ),  # nothing known: a re-run
        (
            {"gpu_type": "NVIDIA H100 PCIe", "gpu_count": 8},
            "NVIDIA H100",
            8,
            False,
        ),  # the bare NVML H100 name the validator lists as H100 PCIe (DAH-6459)
    ],
)
def test_another_host_compares_gpu_names_through_the_validator_aliases(
    fields, host_type, host_count, another
) -> None:
    assert (
        reg._is_another_host(fields, gpu_type=host_type, gpu_count=host_count)
        is another
    )


@pytest.mark.parametrize(
    ("fields", "host_count", "another"),
    [
        (
            {"gpu_count": 4, "executor_info": {"gpu_count": 8}},
            8,
            False,
        ),  # declared edit, measured matches
        (
            {"gpu_count": 4, "executor_info": {"gpu_count": 8}},
            4,
            True,
        ),  # measured conflicts
        (
            {"gpu_count": 4, "executor_info": {}},
            4,
            False,
        ),  # no measurement: declared governs
        (
            {"gpu_count": None, "executor_info": {"gpu_count": 8}},
            8,
            False,
        ),  # no declaration
        ({"gpu_count": None, "executor_info": {}}, 2, False),  # neither known
    ],
)
def test_measured_gpu_count_governs_over_a_declared_edit(
    fields, host_count, another
) -> None:
    row = {"gpu_type": "NVIDIA L4", **fields}
    assert (
        reg._is_another_host(row, gpu_type="NVIDIA L4", gpu_count=host_count) is another
    )


_TOPO_ADAPTER = (
    "\tGPU0\tGPU1\tCPU Affinity\nGPU0\t X \tPIX\t0-31\nGPU1\tPIX\t X \t0-31\n"
)
_TOPO_HGX = "\tGPU0\tGPU1\tCPU Affinity\nGPU0\t X \tNV18\t0-31\nGPU1\tNV18\t X \t0-31\n"


def test_read_nvlink_pairs_counts_nv_cells_once_per_pair() -> None:
    assert reg.read_nvlink_pairs(lambda c: (_TOPO_ADAPTER, "")) == 0
    assert reg.read_nvlink_pairs(lambda c: (_TOPO_HGX, "")) == 1
    assert reg.read_nvlink_pairs(lambda c: ("", "")) is None

    def boom(c):
        raise RuntimeError("nvidia-smi failed")

    assert reg.read_nvlink_pairs(boom) is None


@pytest.mark.parametrize(
    ("node_type", "nvlink_pairs", "refused"),
    [
        ("NVIDIA H100 PCIe", 0, False),  # adapter host re-run: listed as PCIe, matches
        ("NVIDIA H100 PCIe", 4, True),  # a real SXM (HGX) host against a PCIe node
        ("NVIDIA H100 PCIe", None, True),  # no NVLink reading: no relabel
        ("NVIDIA H100 80GB HBM3", 4, False),  # HGX re-run keeps its name
        (
            "NVIDIA H100 80GB HBM3",
            0,
            False,
        ),  # adapter host re-run before its first validation: still the raw name
        ("NVIDIA A100 80GB PCIe", 0, True),  # another model is another host
    ],
)
def test_h100_adapter_host_is_compared_as_the_pcie_card_it_is_listed_as(
    node_type, nvlink_pairs, refused
) -> None:
    portal = _Portal()
    portal.on("POST", "/executors", _Resp(400, {"detail": reg._ALREADY_EXISTS}))
    portal.on("GET", "/executors", _listing_with_gpus(node_type, 8))

    def call():
        return reg.register_node(
            _http(portal),
            miner_hotkey=HOTKEY,
            gpu_type="NVIDIA H100 80GB HBM3",
            gpu_count=8,
            ip_address="203.0.113.7",
            port=8080,
            price_per_gpu=0.11,
            nvlink_pairs=nvlink_pairs,
        )

    if refused:
        with pytest.raises(reg.RegisterError, match="not registered"):
            call()
    else:
        assert call() == reg.NodeRecord(node_id="node-1", already_registered=True)


@pytest.mark.parametrize(
    ("node_type", "vram_mib", "refused"),
    [
        (
            "NVIDIA GeForce RTX 4090 48GB",
            44237,
            False,
        ),  # validated 48 GB host re-run: listed as the 48GB model
        (
            "NVIDIA GeForce RTX 4090",
            49140,
            False,
        ),  # not validated yet, or the flag off: the raw name
        (
            "NVIDIA GeForce RTX 4090 48GB",
            24564,
            True,
        ),  # a 24 GB card is not the 48 GB node
        ("NVIDIA GeForce RTX 4090 48GB", None, True),  # no VRAM reading: no relabel
    ],
)
def test_rtx_4090_48gb_host_is_compared_as_the_model_it_is_listed_as(
    node_type, vram_mib, refused
) -> None:
    portal = _Portal()
    portal.on("POST", "/executors", _Resp(400, {"detail": reg._ALREADY_EXISTS}))
    portal.on("GET", "/executors", _listing_with_gpus(node_type, 2))

    def call():
        return reg.register_node(
            _http(portal),
            miner_hotkey=HOTKEY,
            gpu_type="NVIDIA GeForce RTX 4090",
            gpu_count=2,
            ip_address="203.0.113.7",
            port=8080,
            price_per_gpu=0.11,
            vram_mib=vram_mib,
        )

    if refused:
        with pytest.raises(reg.RegisterError, match="not registered"):
            call()
    else:
        assert call() == reg.NodeRecord(node_id="node-1", already_registered=True)


@pytest.mark.parametrize(
    ("node_type", "label", "refused"),
    [
        ("NVIDIA L4", "NVIDIA L4", False),  # pending, label = hardware
        (
            "NVIDIA L4",
            "NVIDIA A10 Tensor Core GPU",
            False,
        ),  # same host re-run with a wrong label
        (
            "NVIDIA A10 Tensor Core GPU",
            "NVIDIA A10",
            True,
        ),  # aliased label of the other node, L4 hardware
        (
            "NVIDIA A10 Tensor Core GPU",
            "NVIDIA A10 Tensor Core GPU",
            True,
        ),  # conflicting: label matches, hardware not
        (
            "NVIDIA H100 PCIe",
            "NVIDIA H100 PCIe",
            False,
        ),  # validated adapter host listed under its listed name
    ],
)
def test_a_gpu_type_label_cannot_hide_another_machine(
    node_type, label, refused
) -> None:
    portal = _Portal()
    portal.on("POST", "/executors", _Resp(400, {"detail": reg._ALREADY_EXISTS}))
    portal.on(
        "GET",
        "/executors",
        _listing_with_gpus(node_type, 1 if "H100" not in node_type else 4),
    )
    hw = "NVIDIA H100 80GB HBM3" if "H100" in node_type else "NVIDIA L4"

    def call():
        return reg.register_node(
            _http(portal),
            miner_hotkey=HOTKEY,
            gpu_type=label,
            gpu_count=4 if "H100" in hw else 1,
            ip_address="203.0.113.7",
            port=8080,
            price_per_gpu=0.11,
            nvlink_pairs=0,
            detected_gpu_type=hw,
        )

    if refused:
        with pytest.raises(reg.RegisterError, match="not registered"):
            call()
    else:
        assert call() == reg.NodeRecord(node_id="node-1", already_registered=True)


def test_a_48gb_rtx_4090_at_the_low_window_edge_is_listed_as_48gb() -> None:
    inv = reg.parse_nvidia_smi("NVIDIA GeForce RTX 4090, 44237\n")
    assert inv.vram_gb == 43  # rounded, below 43.2 GiB: the MiB reading decides
    assert (
        reg._listed_gpu_model(inv.gpu_type, 1, None, inv.vram_mib)
        == "NVIDIA GeForce RTX 4090 48GB"
    )
    assert (
        reg._listed_gpu_model(inv.gpu_type, 1, None, 25805) == "NVIDIA GeForce RTX 4090"
    )
    assert (
        reg._listed_gpu_model(inv.gpu_type, 1, None, 44000)
        == "NVIDIA GeForce RTX 4090 48GB"
    )


@pytest.mark.parametrize(
    ("raw", "vram_mib", "listed"),
    [
        ("NVIDIA GeForce RTX 4080", 32607, "NVIDIA GeForce RTX 4080 32GB"),
        ("NVIDIA GeForce RTX 4080 SUPER", 32607, "NVIDIA GeForce RTX 4080 SUPER 32GB"),
        ("NVIDIA GeForce RTX 4090 D", 49140, "NVIDIA GeForce RTX 4090 D 48GB"),
        ("NVIDIA GeForce RTX 4090 D", 24564, "NVIDIA GeForce RTX 4090 D"),  # factory 24 GB card
        ("NVIDIA GeForce RTX 3080", 20470, "NVIDIA GeForce RTX 3080 20GB"),
        ("NVIDIA GeForce RTX 3080", 12288, "NVIDIA GeForce RTX 3080"),  # factory 12 GB card
        ("NVIDIA GeForce RTX 2080 Ti", 22528, "NVIDIA GeForce RTX 2080 Ti 22GB"),
        ("NVIDIA GeForce RTX 2080 Ti", 11264, "NVIDIA GeForce RTX 2080 Ti"),  # factory 11 GB card
        (
            "NVIDIA GeForce RTX 4080",
            16376,
            "NVIDIA GeForce RTX 4080",
        ),  # factory 16 GB card
        (
            "NVIDIA GeForce RTX 4080 SUPER",
            None,
            "NVIDIA GeForce RTX 4080 SUPER",
        ),  # no reading: no relabel
    ],
)
def test_a_modded_card_is_listed_by_its_vram(raw, vram_mib, listed) -> None:
    assert reg._listed_gpu_model(raw, 1, None, vram_mib) == listed


def _measured_row(machine_name: str | None, count: int = 8) -> dict:
    row = {
        "id": "node-1",
        "executor_ip_address": "203.0.113.7",
        "executor_ip_port": "8080",
        "gpu_type": "NVIDIA H100 80GB HBM3",  # the raw name the first host sent
        "gpu_count": count,
    }
    if machine_name:
        row["executor_info"] = {"machine_name": machine_name, "gpu_count": count}
    return row


@pytest.mark.parametrize(
    ("measured", "nvlink_pairs", "refused"),
    [
        ("NVIDIA H100 80GB HBM3", 0, True),  # adapter host vs validated HGX node
        ("NVIDIA H100 PCIe", 4, True),  # HGX host vs validated adapter node
        ("NVIDIA H100 80GB HBM3", 4, False),  # validated HGX re-run
        ("NVIDIA H100 PCIe", 0, False),  # validated adapter re-run
        (None, 0, False),  # pending: raw-name fallback
        (None, 4, False),
    ],
)
def test_h100_adapter_and_hgx_hosts_are_told_apart_once_measured(
    measured, nvlink_pairs, refused
) -> None:
    portal = _Portal()
    portal.on("POST", "/executors", _Resp(400, {"detail": reg._ALREADY_EXISTS}))
    portal.on(
        "GET",
        "/executors",
        _Resp(200, {"success": True, "data": [_measured_row(measured)]}),
    )

    def call():
        return reg.register_node(
            _http(portal),
            miner_hotkey=HOTKEY,
            gpu_type="NVIDIA H100 80GB HBM3",
            gpu_count=8,
            ip_address="203.0.113.7",
            port=8080,
            price_per_gpu=0.11,
            nvlink_pairs=nvlink_pairs,
        )

    if refused:
        with pytest.raises(reg.RegisterError, match="not registered"):
            call()
    else:
        assert call() == reg.NodeRecord(node_id="node-1", already_registered=True)


def test_a_validated_node_without_a_measured_count_keeps_its_declared_count() -> None:
    row = _measured_row("NVIDIA H100 80GB HBM3", count=8)
    del row["executor_info"]["gpu_count"]
    portal = _Portal()
    portal.on("POST", "/executors", _Resp(400, {"detail": reg._ALREADY_EXISTS}))
    portal.on("GET", "/executors", _Resp(200, {"success": True, "data": [row]}))
    with pytest.raises(reg.RegisterError, match="not registered"):
        reg.register_node(
            _http(portal),
            miner_hotkey=HOTKEY,
            gpu_type="NVIDIA H100 80GB HBM3",
            gpu_count=4,
            ip_address="203.0.113.7",
            port=8080,
            price_per_gpu=0.11,
            nvlink_pairs=2,
        )


@pytest.mark.parametrize("code, holder", [("NODE_REGISTERED_ELSEWHERE", None), ("NODE_ALREADY_ON_YOUR_ACCOUNT", "node-2")])
def test_a_node_listed_before_the_add_is_not_used_once_another_one_holds_the_address(monkeypatch, code, holder) -> None:
    portal = _Portal()
    portal.on("POST", "/executors", _Resp(400, {"detail": {
        "code": code, "message": f"A node {reg._ALREADY_EXISTS}.", "executor_id": holder}}))
    monkeypatch.setattr(reg, "find_node_after_add", lambda *a, **k: None)
    with pytest.raises(reg.RegisterError, match="not in this account's node list"):
        reg.register_node(
            _http(portal), miner_hotkey=HOTKEY, gpu_type="NVIDIA L4", gpu_count=1, ip_address="203.0.113.7", port=8080,
            price_per_gpu=0.11, listed_node={"id": "node-1", "gpu_type": "NVIDIA L4", "gpu_count": 1})


def test_a_validated_48gb_rtx_4090_rerun_is_accepted_below_the_cli_window() -> None:
    row = {
        "id": "node-1",
        "executor_ip_address": "203.0.113.7",
        "executor_ip_port": "8080",
        "gpu_type": "NVIDIA GeForce RTX 4090",
        "gpu_count": 1,
        "executor_info": {
            "machine_name": "NVIDIA GeForce RTX 4090 48GB",
            "gpu_count": 1,
        },
    }
    portal = _Portal()
    portal.on("POST", "/executors", _Resp(400, {"detail": reg._ALREADY_EXISTS}))
    portal.on("GET", "/executors", _Resp(200, {"success": True, "data": [row]}))
    for mib, ok in ((44000, True), (24564, False)):
        call = lambda: reg.register_node(  # noqa: E731
            _http(portal),
            miner_hotkey=HOTKEY,
            gpu_type="NVIDIA GeForce RTX 4090",
            gpu_count=1,
            ip_address="203.0.113.7",
            port=8080,
            price_per_gpu=0.11,
            vram_mib=mib,
        )
        if ok:
            assert call() == reg.NodeRecord(node_id="node-1", already_registered=True)
        else:
            with pytest.raises(reg.RegisterError, match="not registered"):
                call()


@pytest.mark.parametrize(
    ("machine_name", "mib", "ok"),
    [
        (
            "NVIDIA GeForce RTX 4090",
            49140,
            True,
        ),  # validated with the flag off: plain name, 48 GB card
        ("NVIDIA GeForce RTX 4090", 32000, True),  # odd size the validator keeps plain
        ("NVIDIA GeForce RTX 4090", 24564, True),
        ("NVIDIA GeForce RTX 4090 48GB", 49140, True),
        (
            "NVIDIA GeForce RTX 4090 48GB",
            24564,
            False,
        ),  # a 24 GB card is not the 48 GB node
    ],
)
def test_a_validated_rtx_4090_rerun_matches_either_listed_name(
    machine_name, mib, ok
) -> None:
    row = {
        "id": "node-1",
        "executor_ip_address": "203.0.113.7",
        "executor_ip_port": "8080",
        "gpu_type": "NVIDIA GeForce RTX 4090",
        "gpu_count": 1,
        "executor_info": {"machine_name": machine_name, "gpu_count": 1},
    }
    portal = _Portal()
    portal.on("POST", "/executors", _Resp(400, {"detail": reg._ALREADY_EXISTS}))
    portal.on("GET", "/executors", _Resp(200, {"success": True, "data": [row]}))

    def call():
        return reg.register_node(
            _http(portal),
            miner_hotkey=HOTKEY,
            gpu_type="NVIDIA GeForce RTX 4090",
            gpu_count=1,
            ip_address="203.0.113.7",
            port=8080,
            price_per_gpu=0.11,
            vram_mib=mib,
        )

    if ok:
        assert call() == reg.NodeRecord(node_id="node-1", already_registered=True)
    else:
        with pytest.raises(reg.RegisterError, match="not registered"):
            call()


@pytest.mark.parametrize(
    "raw", ["NVIDIA GeForce RTX 4080", "NVIDIA GeForce RTX 4080 SUPER"]
)
@pytest.mark.parametrize(
    ("machine_name", "mib", "ok"),
    [
        (None, 32760, True),  # not validated yet: the raw name this host sent
        ("{raw} 32GB", 32760, True),  # validated 32 GB host re-run
        ("{raw}", 32760, True),  # validated before the modded name shipped
        ("{raw}", 16376, True),  # factory 16 GB card, factory name
        ("{raw} 32GB", 16376, False),  # a 16 GB card is not the 32 GB node
    ],
)
def test_a_32gb_rtx_4080_rerun_is_compared_as_the_model_it_is_listed_as(
    raw, machine_name, mib, ok
) -> None:
    row = {
        "id": "node-1",
        "executor_ip_address": "203.0.113.7",
        "executor_ip_port": "8080",
        "gpu_type": raw,
        "gpu_count": 1,
    }
    if machine_name is not None:
        row["executor_info"] = {
            "machine_name": machine_name.format(raw=raw),
            "gpu_count": 1,
        }
    portal = _Portal()
    portal.on("POST", "/executors", _Resp(400, {"detail": reg._ALREADY_EXISTS}))
    portal.on("GET", "/executors", _Resp(200, {"success": True, "data": [row]}))

    def call():
        return reg.register_node(
            _http(portal),
            miner_hotkey=HOTKEY,
            gpu_type=raw,
            gpu_count=1,
            ip_address="203.0.113.7",
            port=8080,
            price_per_gpu=0.11,
            vram_mib=mib,
        )

    if ok:
        assert call() == reg.NodeRecord(node_id="node-1", already_registered=True)
    else:
        with pytest.raises(reg.RegisterError, match="not registered"):
            call()


_PRICED = {
    "NVIDIA Tesla V100 Tensor Core GPU": 0.25,
    "NVIDIA Tesla P100": 0.1,
    "NVIDIA T4 Tensor Core GPU": 0.08,
    "NVIDIA A10 Tensor Core GPU": 0.2,
    "NVIDIA L4": 0.11,
}


@pytest.mark.parametrize(
    ("reported", "portal"),
    [
        # khanboy1432, 29 Nov: an 8x V100 SXM2 32GB host was refused as an unlisted model
        ("Tesla V100-SXM2-32GB", "NVIDIA Tesla V100 Tensor Core GPU"),
        ("Tesla V100-PCIE-16GB", "NVIDIA Tesla V100 Tensor Core GPU"),
        ("Tesla V100S-PCIE-32GB", "NVIDIA Tesla V100 Tensor Core GPU"),  # cub.ea, 27 Dec: refused as unsupported
        ("Tesla V100-DGXS-32GB", "NVIDIA Tesla V100 Tensor Core GPU"),
        ("Tesla P100-PCIE-16GB", "NVIDIA Tesla P100"),
        ("Tesla T4", "NVIDIA T4 Tensor Core GPU"),
        ("NVIDIA A10G", "NVIDIA A10 Tensor Core GPU"),
        ("NVIDIA L4", "NVIDIA L4"),
        ("Tesla K80", "Tesla K80"),  # no priced family: passes through, the portal's own message applies
    ],
)
def test_the_reported_name_maps_to_the_portal_family_name(reported, portal):
    assert reg.portal_gpu_model(reported, lambda: _PRICED) == portal


@pytest.mark.parametrize("reported", ["NVIDIA L4", "Tesla V100-SXM2-32GB", "Tesla T4", "Tesla P100-PCIE-16GB"])
def test_an_explicit_price_registers_with_the_catalog_down(monkeypatch, reported):
    # arhangel66 on lium#480: --price 0.17 with a 503 catalog must still register, as it did before the mapping
    def down():
        raise reg.ProviderError("shared-config: HTTP 503")

    monkeypatch.setattr(reg, "fetch_shared_config", down)

    gpu_type = reg.portal_gpu_type(reported)

    assert gpu_type == reg.portal_gpu_model(reported, lambda: ()) and reg.resolve_price(gpu_type, 0.17) == 0.17


def test_a_v100_board_name_registers_at_the_family_price(monkeypatch):
    monkeypatch.setattr(reg, "fetch_shared_config", lambda: type("S", (), {"machine_prices": _PRICED})())

    gpu_type = reg.portal_gpu_type("Tesla V100-SXM2-32GB")

    assert (gpu_type, reg.resolve_price(gpu_type, None)) == ("NVIDIA Tesla V100 Tensor Core GPU", 0.25)


@pytest.mark.parametrize(
    ("reported", "family"),
    [
        ("Tesla P100-PCIE-16GB", "NVIDIA Tesla P100"),
        ("Tesla V100-DGXS-32GB", "NVIDIA Tesla V100 Tensor Core GPU"),
        ("Tesla V100-PCIE-32GB-LS", "NVIDIA Tesla V100 Tensor Core GPU"),
    ],
)
@pytest.mark.parametrize("node_name", ["family", "reported"])  # this CLI's first run, or an older CLI's raw name
@pytest.mark.parametrize("validated", [False, True])
@pytest.mark.parametrize("catalog_up", [True, False])
def test_a_tesla_rerun_on_the_same_host_is_still_already_registered(
    monkeypatch, reported, family, node_name, validated, catalog_up
):
    # arhangel66 on lium#480: the first run registers the family name, and the re-run compared the board name with it
    def catalog():
        if not catalog_up:
            raise reg.ProviderError("shared-config: HTTP 503")
        return type("S", (), {"machine_prices": _PRICED})()

    monkeypatch.setattr(reg, "fetch_shared_config", catalog)
    listed = family if node_name == "family" else reported
    row = (
        {"gpu_type": None, "gpu_count": None, "executor_info": {"machine_name": family, "gpu_count": 8}}
        if validated
        else {"gpu_type": listed, "gpu_count": 8}
    )
    portal = _Portal()
    portal.on("POST", "/executors", _Resp(400, {"detail": reg._ALREADY_EXISTS}))
    portal.on(
        "GET",
        "/executors",
        _Resp(
            200,
            {
                "success": True,
                "data": [{"id": "node-1", "executor_ip_address": "203.0.113.7", "executor_ip_port": "8080", **row}],
                "total": 1,
            },
        ),
    )

    record = reg.register_node(
        _http(portal),
        miner_hotkey=HOTKEY,
        gpu_type=reg.portal_gpu_type(reported),  # as mine.py passes them
        gpu_count=8,
        ip_address="203.0.113.7",
        port=8080,
        price_per_gpu=0.17,
        detected_gpu_type=reported,
    )

    assert record == reg.NodeRecord(node_id="node-1", already_registered=True)


def test_a_tesla_board_is_still_another_host_beside_another_family():
    assert reg._is_another_host({"gpu_type": "NVIDIA Tesla V100 Tensor Core GPU", "gpu_count": 8}, gpu_type="Tesla P100-PCIE-16GB", gpu_count=8)


def test_the_bare_nvml_h100_name_registers_as_the_model_the_validator_lists():
    # review question: "NVIDIA H100" with --price registers as "NVIDIA H100 PCIe", the name the validator lists it under
    assert reg.portal_gpu_model("NVIDIA H100", lambda: ()) == "NVIDIA H100 PCIe"
