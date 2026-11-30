"""Exercise generic caller generation, literal config paths, and the caller CLI."""

from pathlib import Path
import subprocess
import sys

import pytest
import yaml

from tools import caller


ROOT = Path(__file__).resolve().parents[2]
REVISION = "a" * 40


def test_default_caller_discovers_configuration_without_inputs():
    """Keep default configuration discovery in the reusable workflow."""
    generated = yaml.safe_load(caller.workflow(REVISION))
    job = generated["jobs"]["review"]
    assert job["uses"] == f"eth-cscs/cscs-oc-review/.github/workflows/review.yml@{REVISION}"
    assert "with" not in job
    assert job["secrets"] == {"CSCS_INFERENCE_KEY": "${{ secrets.CSCS_INFERENCE_KEY }}"}


@pytest.mark.parametrize("path", [
    "rules/review config.yml",
    'rules/Review: "don\'t #skip".yml',
    "rules/$(touch should-not-exist).yml",
    r"rules/back\slash.yml",
])
def test_literal_paths_cannot_change_workflow_structure(path):
    """Keep hostile-looking config path text confined to one literal input."""
    generated = yaml.safe_load(caller.workflow(REVISION, config_path=path))
    assert generated["jobs"]["review"]["with"] == {"config-path": path}
    assert set(generated["jobs"]) == {"review"}


@pytest.mark.parametrize("path", [
    "rules/a\nb.yml", "rules/a\rb.yml", "rules/a\tb.yml", "rules/a\x00b.yml",
    "rules/a\x85b.yml", "rules/a\u2028b.yml", "rules/${{ secrets.CSCS_INFERENCE_KEY }}.yml",
    None, True, 123,
])
def test_paths_with_expression_or_line_injection_are_rejected(path):
    """Reject control characters and expressions before rendering caller YAML."""
    with pytest.raises(ValueError, match="printable literal"):
        caller.workflow(REVISION, config_path=path)


@pytest.mark.parametrize("path", ["/absolute.yml", "../outside.yml", "rules/../../outside.yml"])
def test_config_paths_stay_inside_the_consumer_checkout(path):
    """Reject paths that cannot select a confined consumer configuration."""
    with pytest.raises(ValueError, match="checkout-relative"):
        caller.workflow(REVISION, config_path=path)


@pytest.mark.parametrize("path", ["", 'rules/review: "project # rules".yml'])
def test_cli_emits_a_pinned_caller_with_literal_configuration(path):
    """Check the CLI's workflow pin, secret mapping, and optional literal configuration input."""
    arguments = [sys.executable, "-m", "tools.caller", "--revision", REVISION]
    if path:
        arguments.extend(["--config-path", path])
    result = subprocess.run(arguments, cwd=ROOT, check=True, capture_output=True, text=True)
    job = yaml.safe_load(result.stdout)["jobs"]["review"]
    assert job["uses"] == f"eth-cscs/cscs-oc-review/.github/workflows/review.yml@{REVISION}"
    assert job["secrets"] == {"CSCS_INFERENCE_KEY": "${{ secrets.CSCS_INFERENCE_KEY }}"}
    assert job.get("with", {}) == ({"config-path": path} if path else {})


def test_release_version_only_changes_a_comment():
    """Keep executable workflow structure independent of the release comment."""
    plain = caller.workflow(REVISION)
    versioned = caller.workflow(REVISION, release_version="1.2.3")
    assert yaml.safe_load(plain) == yaml.safe_load(versioned)
    assert f"@{REVISION} # v1.2.3" in versioned


@pytest.mark.parametrize("revision", [None, True, 123, "", "a" * 39, "a" * 41, "A" * 40])
def test_revision_requires_a_full_lowercase_sha(revision):
    """Reject noncanonical commit references instead of emitting movable pins."""
    with pytest.raises(ValueError, match="full lowercase"):
        caller.workflow(revision)
