import pytest
from pydantic import ValidationError

from orchestra.schemas.checks import CheckResult, CheckSpec, ChecksReport


def _result(name: str, *, passed: bool) -> CheckResult:
    return CheckResult(name=name, passed=passed, exit_code=0 if passed else 1, duration_ms=5)


def test_check_spec_defaults_expect_exit_to_zero() -> None:
    spec = CheckSpec(name="unit", cmd="pytest -q", timeout_s=60)
    assert spec.expect_exit == 0


@pytest.mark.parametrize(
    "fields",
    [
        {"name": "has space", "cmd": "x", "timeout_s": 1},
        {"name": "ok", "cmd": "", "timeout_s": 1},
        {"name": "ok", "cmd": "x", "timeout_s": 0},
        {"name": "ok", "cmd": "x", "timeout_s": 1, "extra": True},
    ],
)
def test_check_spec_rejects_bad_fields(fields: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        CheckSpec.model_validate(fields)


def test_report_passes_only_when_every_check_passed() -> None:
    ok = ChecksReport(task="T-0001", results=(_result("a", passed=True), _result("b", passed=True)))
    bad = ChecksReport(
        task="T-0001", results=(_result("a", passed=True), _result("b", passed=False))
    )
    assert ok.passed
    assert not bad.passed


def test_report_with_no_checks_is_not_passed() -> None:
    assert not ChecksReport(task="T-0001", results=()).passed
