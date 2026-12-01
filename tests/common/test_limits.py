"""Check trusted timing configuration, derived budgets, and the workflow safety ceiling."""

import json
import math
from pathlib import Path

import pytest
import yaml

from common import limits


ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("value", [0, -1, True, None, "30", float("inf"), float("nan"), 10 ** 1000])
def test_rejects_invalid_seconds(value):
    """Reject values that disable deadlines, coerce types, or overflow millisecond conversion."""
    values = limits.load()
    values["provider_header_seconds"] = value
    with pytest.raises(ValueError, match="positive finite seconds"):
        limits.parse(json.dumps(values))


@pytest.mark.parametrize("change", ["missing", "unknown", "nonmapping"])
def test_requires_the_complete_timing_schema(change):
    """Fail incomplete or misspelled policy instead of supplying hidden fallback values."""
    values = limits.load()
    if change == "missing":
        del values["git_command_seconds"]
    elif change == "unknown":
        values["git_timeout"] = 120
    else:
        values = []
    with pytest.raises(ValueError, match="shared runtime timing fields"):
        limits.parse(json.dumps(values))


def test_rejects_duplicate_timing_keys():
    """Reject a second valid value that would silently replace the configured phase deadline."""
    content = json.dumps(limits.load())[:-1] + ', "inspection_seconds": 1}'
    with pytest.raises(ValueError, match="duplicate key: inspection_seconds"):
        limits.parse(content)


def test_default_limits_do_not_come_from_the_working_directory(tmp_path, monkeypatch):
    """Ignore a working directory's configuration, including a PR-owned replacement."""
    expected = limits.load()
    (tmp_path / "config").mkdir()
    (tmp_path / "config/limits.json").write_text('{"inspection_seconds": 0}')
    monkeypatch.chdir(tmp_path)
    assert limits.load() == expected


def test_derived_budgets_reserve_execution_and_cleanup():
    """Use configured phase, preparation, termination, and command values in the job reserve."""
    values = limits.load() | {
        "inspection_seconds": 1, "finalization_seconds": 2,
        "execution_overhead_seconds": 3, "termination_grace_seconds": 5,
        "reference_preparation_seconds": 17, "container_command_seconds": 19,
    }
    assert limits.execution_seconds(values) == 16
    assert limits.minimum_review_job_seconds(values) == 124


def test_review_job_ceiling_covers_runtime_and_cleanup():
    """Reject configuration changes that let GitHub cancel review before its runtime budgets expire."""
    worker = yaml.safe_load((ROOT / ".github/workflows/review-worker.yml").read_text())
    minutes = worker["jobs"]["review"]["timeout-minutes"]
    assert type(minutes) in (int, float) and math.isfinite(minutes) and minutes > 0, (
        "the review job needs a static positive finite timeout-minutes ceiling")
    required = limits.minimum_review_job_seconds(limits.load())
    assert minutes * 60 > required, (
        f"review job ceiling ({minutes * 60:g}s) must exceed runtime/cleanup reserve ({required:g}s) "
        "and leave time for checkout, dependency setup, and image pulls")
