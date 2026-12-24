"""`lium update <pod> --jupyter` without a port takes a port the pod exposes, as `lium up --jupyter` does."""

from types import SimpleNamespace

import pytest
from click.testing import CliRunner

import lium.cli.update.actions as actions
import lium.cli.update.command as command


@pytest.mark.parametrize("args, port", [(["--jupyter"], 51601), (["--jupyter", "51602"], 51602)])
def test_the_port_that_is_asked_for(monkeypatch, args, port):
    pod = SimpleNamespace(id="p1", huid="h", name="n", status="RUNNING",
                          ports={"22": 51697, "51601": 51601, "51602": 51602},
                          jupyter_installation_status="SUCCESS", jupyter_url="http://x/?token=t")
    asked = []
    lium = SimpleNamespace(ps=lambda: [pod],
                           install_jupyter=lambda _, jupyter_internal_port: asked.append(jupyter_internal_port))
    monkeypatch.setattr(command, "Lium", lambda: lium)
    monkeypatch.setattr(actions.time, "sleep", lambda s: None)

    result = CliRunner().invoke(command.update_command, ["n", *args])

    assert result.exit_code == 0, result.output
    assert asked == [port]
