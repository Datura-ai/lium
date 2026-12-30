"""lium.io/llms-full.txt is built from the code, and its hand-written guide names only commands and options that exist."""

import re
import runpy
from pathlib import Path

import click

from lium.cli.cli import cli

ROOT = Path(__file__).resolve().parent.parent
GUIDE = (ROOT / "docs" / "llms-guide.md").read_text()


def test_the_file_has_every_option_of_up_and_the_version():
    text = runpy.run_path(str(ROOT / "scripts" / "build_llms_full.py"))["build"]()
    up = text.split("### lium up\n")[1].split("\n### ")[0]
    for param in cli.commands["up"].params:
        if isinstance(param, click.Option) and not param.hidden:
            assert param.opts[0] in up
    assert "### lium topup card" in text and "- **PodInfo**" in text and "- **LiumAuthError**" in text
    assert "{version}" not in text


def test_the_file_says_what_an_approved_key_may_do_and_leaves_provider_commands_to_help():
    text = runpy.run_path(str(ROOT / "scripts" / "build_llms_full.py"))["build"]()
    account = text.split("## Account and key\n")[1].split("\n## ")[0]
    assert "Ordinary approval, which `lium init` asks for, gives the key the scopes `read`, `rent` and `manage`, never `billing`" in account
    assert "read-only approval grants only `read`" in account and "`missing_scope`" in account
    assert "(`account`)" in account and "(`own`)" in account
    assert "notify-added" not in text
    node = cli.get_command(click.Context(cli), "provider").commands["node"]  # loaded on first use
    assert node.commands["notify-added"].short_help == "Mail the renter that this node fits their request."


def test_topup_scopes_in_guide_and_signup_help():
    text = runpy.run_path(str(ROOT / "scripts" / "build_llms_full.py"))["build"]()
    guide = text.split("## Balance and top-up\n")[1].split("\n## ")[0]
    signup = text.split("### lium signup\n")[1].split("\n### ")[0]
    signup = " ".join(signup.replace("`", "").split())
    assert "a default personal API key works" in guide
    assert "`LIUM_API_KEY` skips the saved billing key from `lium signup --billing-key`" in guide
    assert "already works with lium topup link and lium topup create" in signup
    assert "fund --gamma needs billing on the login key" in signup


def test_reboot_explains_which_files_survive_in_the_guide_help_and_sdk():
    text = runpy.run_path(str(ROOT / "scripts" / "build_llms_full.py"))["build"]()
    guide = text.split("## Lifetime and restart\n")[1].split("\n## ")[0]
    help_text = text.split("### lium reboot\n")[1].split("\n### ")[0]
    sdk = text.split("- `reboot(")[1].split("\n")[0]
    for section in (guide, help_text, sdk):
        words = " ".join(section.replace("`", "").split())
        assert "node still has the old container" in words and "/tmp" in words
        assert "only the pod's volume and /mnt" in words
        assert "images and volumes of Docker inside the pod (/var/lib/docker) survive only if" in words
        # a template switch timed out and the old container is RUNNING again: the next reboot still applies the switch
        assert "last edit or template switch failed or timed out" in words
        assert "even if the old container is running again" in words


def test_the_guide_names_only_commands_and_options_that_exist():
    code = "\n".join(re.findall(r"^```bash\n(.*?)^```", GUIDE, re.M | re.S)).replace("\\\n", " ")
    code = re.sub(r"\"[^\"\n]*\"|'[^'\n]*'", "X", code)  # what stands in quotes runs on the pod
    calls = re.findall(r"\blium ([a-z][^\n|;&)]*)", re.sub(r"\s#.*", "", code))
    assert len(calls) > 80
    unknown = []
    for call in calls:
        words = call.split()
        command, ctx = cli, click.Context(cli)
        while words and isinstance(command, click.Group) and command.get_command(ctx, words[0]):
            command = command.get_command(ctx, words.pop(0))
        known = {opt for param in command.params for opt in (*param.opts, *param.secondary_opts)} | {"--help"}
        if command is cli or any(w.split("=")[0] not in known for w in words if re.match(r"--?[a-z]", w)):
            unknown.append(call)
    assert unknown == []
