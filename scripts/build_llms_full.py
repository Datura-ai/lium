"""Print lium.io/llms-full.txt: docs/llms-guide.md, then every command, exit code and SDK name read from the code.

The release workflow attaches the output to the GitHub release; lium.io serves the latest one.
"""

import inspect
from dataclasses import fields, is_dataclass
from pathlib import Path

import click

import lium.sdk as sdk
from lium.cli.cli import cli, get_version

DOCS = Path(__file__).resolve().parent.parent / "docs"
# For owners of servers, or about the terminal itself: `lium <command> --help` has them.
# So `provider node notify-added` is in that help and docs/reference.md, not in llms-full.txt.
SKIP = {"provider", "mine", "gpu-splitting", "theme", "completion", "mcp"}


def commands(group: click.Group, parent: click.Context):
    for name in group.list_commands(parent):
        if parent.parent is None and name in SKIP:
            continue
        command = group.get_command(parent, name)
        if command.hidden:
            continue
        ctx = click.Context(command, info_name=name, parent=parent, terminal_width=120, max_content_width=120)
        yield f"### {ctx.command_path}\n\n```\n{command.get_help(ctx)}\n```\n"
        if isinstance(command, click.Group):
            yield from commands(command, ctx)


def summary(obj) -> str:
    return (inspect.getdoc(obj) or "").split("\n\n")[0].replace("\n", " ")


def sdk_names():
    for name, method in inspect.getmembers(sdk.Lium, inspect.isfunction):
        if not name.startswith("_"):
            signature = str(inspect.signature(method)).replace("lium.sdk.models.", "").replace("typing.", "")
            yield f"- `{name}{signature.replace('(self, ', '(').replace('(self)', '()')}`: {summary(method)}"
    yield "\n## Python SDK: objects and exceptions\n"
    for name in sdk.__all__:
        obj = getattr(sdk, name)
        if is_dataclass(obj):
            names = [f.name for f in fields(obj)] + [n for n, _ in inspect.getmembers(obj, lambda m: isinstance(m, property))]
            yield f"- **{name}**: " + ", ".join(f"`{n}`" for n in names)
        elif isinstance(obj, type) and issubclass(obj, BaseException):
            yield f"- **{name}** ({obj.__base__.__name__}): {summary(obj)}"


def build() -> str:
    return "\n".join([
        (DOCS / "llms-guide.md").read_text().replace("{version}", get_version()),
        "## Commands\n", *commands(cli, click.Context(cli, info_name="lium")),
        (DOCS / "exit-codes.md").read_text(),
        "## Python SDK: methods of `Lium`\n", *sdk_names(),
    ])


if __name__ == "__main__":
    print(build())
