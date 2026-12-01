"""Render subscriber workflow YAML pinned to a full upstream commit SHA.

The optional source version is a comment, not the executable reference.
Generation does not install files or call GitHub.
"""

import argparse
import json
from common.identifiers import require_sha
from common.paths import relative_path

from . import release_contract as contract


def workflow(
    revision: str,
    *,
    release_version: str | None = None,
    config_path: str = "",
) -> str:
    """Return a SHA-pinned caller with an optional literal configuration path."""
    require_sha(revision, field="revision")
    if not isinstance(config_path, str) or (
        config_path and (not config_path.isprintable() or "${{" in config_path)
    ):
        raise ValueError("config path must be a printable literal without GitHub expressions")
    if config_path:
        relative_path(config_path, field="config path")
    version_comment = "" if release_version is None else " # " + contract.version_tag(release_version)
    lines = [
        "name: CSCS review",
        "",
        "on:",
        "  # Conversation commands run the default branch's workflow, including for fork PRs.",
        "  issue_comment:",
        "    types: [created]",
        "",
        "permissions:",
        "  contents: read",
        "  pull-requests: write",
        "",
        "jobs:",
        "  review:",
        "    # Central authorization runs before per-PR cancellation or inference.",
        f"    uses: {contract.REVIEW_WORKFLOW}@{revision}{version_comment}",
    ]
    if config_path:
        lines.extend([
            "    with:",
            "      # Select configuration from the consumer default branch, not the PR head.",
            "      config-path: " + json.dumps(config_path, ensure_ascii=False),
        ])
    lines.extend([
        "    # Do not forward other repository or organization secrets.",
        "    secrets:",
        "      CSCS_INFERENCE_KEY: ${{ secrets.CSCS_INFERENCE_KEY }}",
    ])
    return "\n".join(lines) + "\n"


def main():
    """Print caller YAML to stdout; report invalid arguments through argparse."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--revision", required=True, help="published cscs-oc-review commit SHA")
    parser.add_argument("--release-version", help="source release version for the SHA reference comment")
    parser.add_argument(
        "--config-path",
        default="",
        help="required default-branch YAML config; omitted discovers optional .github/cscs-review-config.yml",
    )
    args = parser.parse_args()
    try:
        print(workflow(
            args.revision,
            release_version=args.release_version,
            config_path=args.config_path,
        ), end="")
    except ValueError as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
