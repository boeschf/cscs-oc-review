"""Load trusted runtime timing policy from the source checkout, independently of cwd."""

import json
import math
from pathlib import Path

from common.serialization import unique_mapping


DEFAULT_PATH = Path(__file__).resolve().parents[1] / "config/limits.json"
FIELDS = frozenset({
    "inspection_seconds", "finalization_seconds", "execution_overhead_seconds",
    "termination_grace_seconds", "reference_preparation_seconds", "git_command_seconds",
    "provider_header_seconds", "provider_chunk_seconds", "container_command_seconds",
    "github_request_seconds", "progress_report_seconds",
})


def parse(content):
    """Require the complete timing schema with positive finite seconds, without coercion."""
    values = json.loads(content, object_pairs_hook=unique_mapping)
    if not isinstance(values, dict) or set(values) != FIELDS:
        raise ValueError("limits.json must define exactly the shared runtime timing fields")
    for name, value in values.items():
        try:
            valid = type(value) in (int, float) and value > 0 and math.isfinite(value * 1000)
        except OverflowError:
            valid = False
        if not valid:
            raise ValueError(f"limits.json {name} must define positive finite seconds")
    if not math.isfinite(minimum_review_job_seconds(values)):
        raise ValueError("combined runtime timing budgets must be finite")
    return values


def load(path=DEFAULT_PATH):
    """Read and validate one trusted limits snapshot; never use consumer configuration."""
    return parse(Path(path).read_bytes())


def execution_seconds(values):
    """Reserve both review phases, their termination grace, and execution startup overhead."""
    return (values["inspection_seconds"] + values["finalization_seconds"]
            + 2 * values["termination_grace_seconds"] + values["execution_overhead_seconds"])


def minimum_review_job_seconds(values):
    """Reserve preparation, execution, host stopping, progress joining, and container cleanup.

    Cleanup performs two resource listings and at most two removal commands.
    The workflow ceiling must also leave time for checkout, dependency setup, and image pulls.
    """
    return (values["reference_preparation_seconds"] + execution_seconds(values)
            + 3 * values["termination_grace_seconds"] + 4 * values["container_command_seconds"])
