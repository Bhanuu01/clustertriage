"""The statistics behind the published comparisons."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from bench.harness.stats import METRICS, by_case, compare, gpualert_group, main


def result(case: str, right: bool, status: str = "AWAITING_APPROVAL", predicted: str = "x") -> dict[str, object]:
    return {"case_id": case, "correct_top1": right, "status": status, "predicted": predicted}


def test_a_clear_difference_is_found() -> None:
    a = {f"C-{i}": [result(f"C-{i}", True)] * 3 for i in range(30)}
    b = {f"C-{i}": [result(f"C-{i}", i % 2 == 0)] * 3 for i in range(30)}
    out = compare(a, b, METRICS["right"], samples=2000)
    assert out.difference == 50.0 and out.low > 0 and out.p_value < 0.01
    assert (out.units, out.a_better, out.b_better) == (30, 15, 0)


def test_no_difference_is_not_significant() -> None:
    a = {f"C-{i}": [result(f"C-{i}", i % 2 == 0)] for i in range(20)}
    out = compare(a, a, METRICS["right"], samples=2000)
    assert out.difference == 0.0 and out.p_value == 1.0


def test_unknown_and_escalated_answers_are_not_passed_on_wrong() -> None:
    passed_wrong = METRICS["passed_wrong"]
    assert passed_wrong(result("C", False))
    assert not passed_wrong(result("C", False, status="ESCALATED"))
    assert not passed_wrong(result("C", False, predicted="unknown"))
    assert not passed_wrong(result("C", True))


def test_outside_logs_group_by_failure_type() -> None:
    assert gpualert_group("EXT-001") == gpualert_group("EXT-010") != gpualert_group("EXT-011")
    assert gpualert_group("OOM-01") == "OOM-01"


def test_command_line(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    for name, flag in (("a", True), ("b", False)):
        rows = [result(f"C-{i}", flag) for i in range(5)]
        (tmp_path / f"{name}.json").write_text(json.dumps({"results": rows}))
    assert set(by_case(tmp_path / "a.json")) == {f"C-{i}" for i in range(5)}
    main([str(tmp_path / "a.json"), str(tmp_path / "b.json"), "--samples", "500"])
    assert "A - B = +100.0 points" in capsys.readouterr().out
