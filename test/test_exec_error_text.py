import pytest

from lium.cli.commands import exec as exec_module


@pytest.mark.parametrize("show", [
    lambda error: exec_module.print_execution_for_a_human(exec_module.PodExecution("eager-wolf-aa", "", "", 1, error), False),
    lambda error: exec_module.report_detached_executions([exec_module.DetachedExecution("eager-wolf-aa", None, "/tmp/x.log", error)], False),
], ids=["finished", "detached"])
def test_pod_text_in_exec_error_lines_is_shown_literally(monkeypatch, show):
    error = "path" + "\\" * 3
    with exec_module.console.capture() as output:
        show(error)
    assert output.get().rstrip("\n").endswith(error)

    shown = []
    monkeypatch.setattr(exec_module.console, "error", lambda text, **_: shown.append(text))

    show("[bold red]boom[/]\x1b\x07\r\x9b\tnext\nline")

    assert shown[0].plain.endswith(": [bold red]boom[/]\tnext\nline")
