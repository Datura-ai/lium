from lium.cli.provider._blocking import fallback_reasons


def test_security_block_fallback_title():
    (reason,) = fallback_reasons({}, [{"code": "banned_network_abuse"}])
    assert reason["title"] == "Blocked by the Lium security team"
