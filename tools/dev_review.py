"""Review an explicitly authorized CSCS-CI PR with candidate code and private intermediates."""

import argparse
from functools import partial
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess

import yaml

from common import limits
from common.github import github_api
from common.identifiers import require_id, require_sha
from host import context, extract, references, run
from host.git import git, worktree_root
from tools.release import require_image_pins
from tools.release_contract import REPOSITORY


class DevelopmentReviewError(ValueError):
    """Report a controlled development-review failure without private exception text."""


def _checkout(destination, head_sha, base_sha, *, token, timeout):
    """Fetch PR head/base history and check out the head without persisted authentication or hooks."""
    destination.mkdir()
    git(destination, *references.GIT_OPTIONS, "init", "--template=", anonymous=True, timeout=timeout)
    git(destination, *references.GIT_OPTIONS, "fetch", "--no-tags", "--no-recurse-submodules", "--",
        f"https://github.com/{REPOSITORY}.git", *dict.fromkeys((head_sha, base_sha)),
        auth=token, timeout=timeout)
    git(destination, *references.GIT_OPTIONS, "checkout", "--detach", head_sha,
        anonymous=True, timeout=timeout)
    if git(destination, "rev-parse", "HEAD", anonymous=True, timeout=timeout).strip() != head_sha:
        raise ValueError("fetched checkout does not match requested revision")


def run_development_review(pr_number, engine, work, output, *, candidate_root=None):
    """Run a trusted CSCS-CI request and export only final text, sanitized diagnostics, and provenance.

    The CSCS-CI caller must authorize the explicit PR request before invoking this function.
    Candidate host code is trusted with credentials; consumer settings and instructions use the PR snapshot.
    The caller owns removal of the private work directory after success, failure, or interruption.
    """
    result = {
        "repository": REPOSITORY, "pr_number": require_id(pr_number, field="pull request number"),
        "candidate_sha": None, "reviewed_sha": None,
        "model": None, "reviewer_image": None, "proxy_image": None,
        "status": "failed", "phase": "configuration",
    }
    output = Path(output).resolve(strict=True)
    if not output.is_dir():
        raise DevelopmentReviewError("development review output must be an existing directory")
    artifacts = [output / name for name in ("review.md", "diagnostics.json", "result.json")]
    if any(path.exists() or path.is_symlink() for path in artifacts):
        raise DevelopmentReviewError("development review artifacts must not already exist")
    events = None
    previous_image = os.environ.get("OPENCODE_REVIEW_IMAGE")
    inference_key = os.environ.pop("CSCS_INFERENCE_KEY", None)
    try:
        if not os.environ.get("GH_TOKEN"):
            raise DevelopmentReviewError("GH_TOKEN is required")
        if not inference_key:
            raise DevelopmentReviewError("CSCS_INFERENCE_KEY is required")
        candidate = Path(candidate_root) if candidate_root is not None else Path(__file__).resolve().parents[1]
        candidate = candidate.resolve(strict=True)
        timing = limits.load(candidate / "config/limits.json")
        timeout = timing["git_command_seconds"]
        candidate = worktree_root(candidate, timeout=timeout)
        result["candidate_sha"] = require_sha(git(candidate, "rev-parse", "HEAD", timeout=timeout).strip())
        configuration = context.mapping(json.loads((candidate / "config/opencode.json").read_text()))
        model = configuration.get("model")
        if not isinstance(model, str) or not model:
            raise ValueError("candidate configuration must define a model")
        result["model"] = model
        worker = yaml.safe_load((candidate / ".github/workflows/review-worker.yml").read_text())
        environment = worker["jobs"]["review"]["env"]
        image, proxy_image = environment.get("OPENCODE_REVIEW_IMAGE"), environment.get("CREDENTIAL_PROXY_IMAGE")
        require_image_pins(image, proxy_image)
        result.update(reviewer_image=image, proxy_image=proxy_image)
        result["phase"] = "metadata"
        print("development review: validating PR and candidate revision", flush=True)
        api = partial(github_api, timeout=timing["github_request_seconds"])
        metadata = context.pull_request_metadata(REPOSITORY, pr_number, {"event_name": "cscs_ci"}, api)
        result["reviewed_sha"] = metadata["head_sha"]
        if result["candidate_sha"] != metadata["head_sha"]:
            raise DevelopmentReviewError("candidate HEAD does not match the current pull request head")
        result["phase"] = "preparation"
        work = Path(work)
        if work.exists() or work.is_symlink():
            raise ValueError("development review work directory must be fresh")
        work = work.resolve()
        if (work == candidate or candidate in work.parents or work in candidate.parents
                or work == output or output in work.parents or work in output.parents):
            raise ValueError("development review work directory must be separate from source and artifacts")
        work.mkdir(mode=0o700, parents=True)
        events = work / "events.jsonl"
        print("development review: preparing immutable candidate source and consumer inputs", flush=True)
        checkout = work / "pr"
        _checkout(checkout, metadata["head_sha"], metadata["base_sha"],
                  token=os.environ["GH_TOKEN"], timeout=timeout)
        inputs = work / "inputs"
        context.prepare_inputs(checkout, checkout, metadata, inputs, config_path="", timing=timing,
                               config_source=candidate / "config")
        result["phase"] = "images"
        os.environ["OPENCODE_REVIEW_IMAGE"] = image
        pull_environment = {key: value for key, value in os.environ.items()
                            if key not in {"GH_TOKEN", "GITHUB_TOKEN", "CSCS_INFERENCE_KEY"}}
        print("development review: pulling validated public image pins", flush=True)
        # Layer transfer/extraction needs the startup budget, not the short control-command timeout.
        for pin in (image, proxy_image):
            subprocess.run([engine, "pull", pin], check=True, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, env=pull_environment,
                           timeout=timing["execution_overhead_seconds"])
        result["phase"] = "inference"
        os.environ["CSCS_INFERENCE_KEY"] = inference_key
        run.run_review(engine, image, checkout, inputs / "context.md", events, inputs / "AGENTS.md",
                       inputs / "config", proxy_image, reference_material=inputs / "reference-material")
        result["phase"] = "extraction"
        with events.open(encoding="utf-8") as stream:
            review = extract.extract_review(stream)
        (output / "review.md").write_text(review, encoding="utf-8")
        result.update(status="success", phase="complete")
        print("development review: final review and provenance ready", flush=True)
        return result
    except DevelopmentReviewError:
        raise
    except (ValueError, OSError, KeyError, TypeError, subprocess.SubprocessError, yaml.YAMLError):
        raise DevelopmentReviewError(f"development review failed during {result['phase']}; inspect result.json"
                                     " and sanitized diagnostics.json when available") from None
    except KeyboardInterrupt:
        result["phase"] = "interrupted"
        raise
    finally:
        if inference_key is not None:
            os.environ["CSCS_INFERENCE_KEY"] = inference_key
        if previous_image is None:
            os.environ.pop("OPENCODE_REVIEW_IMAGE", None)
        else:
            os.environ["OPENCODE_REVIEW_IMAGE"] = previous_image
        try:
            if events is not None and events.with_suffix(".diagnostics.json").is_file():
                shutil.copyfile(events.with_suffix(".diagnostics.json"), output / "diagnostics.json")
        finally:
            (output / "result.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")


def main(argv=None):
    """Run the artifact-only development CLI with fixed errors and cleanup-aware termination."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pr", required=True, type=int)
    parser.add_argument("--engine", required=True)
    parser.add_argument("--work", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args(argv)

    def interrupted(signum, frame):
        """Route termination through runner cleanup and provenance persistence."""
        raise KeyboardInterrupt

    previous_handler = signal.signal(signal.SIGTERM, interrupted)
    try:
        run_development_review(args.pr, args.engine, args.work, args.output)
    except DevelopmentReviewError as error:
        parser.exit(1, f"development review: {error}\n")
    except (ValueError, OSError):
        parser.exit(1, "development review: failed; inspect result.json and sanitized diagnostics.json when available\n")
    except KeyboardInterrupt:
        parser.exit(130, "development review: interrupted\n")
    finally:
        signal.signal(signal.SIGTERM, previous_handler)


if __name__ == "__main__":
    main()
