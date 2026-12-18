from typer.testing import CliRunner

from orchestra import __version__
from orchestra.cli.main import app
from orchestra.kernel.clock import SystemClock

runner = CliRunner()


def test_version_flag() -> None:
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert result.output.strip() == f"orchestra {__version__}"


def test_doctor_placeholder_runs() -> None:
    assert runner.invoke(app, ["doctor"]).exit_code == 0


def test_system_clock_is_timezone_aware() -> None:
    assert SystemClock().now().tzinfo is not None
