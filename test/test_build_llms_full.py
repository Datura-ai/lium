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
