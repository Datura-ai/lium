from lium.cli.provider import _blocking

SYSBOX_OUTDATED = {
    "code": "SYSBOX_OUTDATED",
    "kind": "advisory",
    "title": "Sysbox 0.6.6 is older than 0.7.1",
    "message": "Some renter images (those with many layers) cannot start on Sysbox 0.6.6, so those rentals fail.",
    "measured": "0.6.6",
    "required": "0.7.1 or newer",
    "fix": "When the node has no rental, re-run the installer here.",
    "fix_command": "curl -fsSL https://example.invalid/nvidia_docker_sysbox_setup.sh | sudo bash",
    "requires": ["sudo", "no_rentals"],
    "verify_command": "sysbox-runc --version",
    "docs_url": "https://docs.lium.io/providers/nodes/sysbox",
    "gating": False,
}


def test_an_advisory_is_a_notice_not_a_block():
    row = {"id": "node-1", "blocking_reasons": [dict(SYSBOX_OUTDATED)]}
    _blocking.attach([row])
    assert _blocking.node_reasons(row) == []
    assert _blocking.not_eligible_reasons(row) == []
    assert _blocking.blocked_count([row]) == 0
    assert _blocking.blocking_panel(row) is None
    assert row["blocking_reasons"][0]["kind"] == "advisory"  # --json keeps it


def test_an_advisory_keeps_a_port_limited_remainder_partial():
    partial = {
        "code": "port_limited_remainder",
        "kind": "idle_pay",
        "title": "Too few free ports for the free GPUs",
        "measured": "5 free ports",
        "required": "at least 7 free ports",
        "gating": True,
    }
    row = {"id": "node-1", "blocking_reasons": [partial, dict(SYSBOX_OUTDATED)]}
    assert _blocking.node_reasons(row) == []
    assert _blocking.blocked_count([row]) == 0
    assert [r["partial"] for r in _blocking._all_reasons(row)] == [True, False]
