"""Exercise artifact-only development reviews with local Git and controlled inference."""

import json
import os
from pathlib import Path
import signal
import subprocess

import pytest
import yaml

from common.limits import load
from host.git import git as hardened_git
from tests.host.helpers import git
from tools import dev_review
from tools.release import PROXY_IMAGE_REPOSITORY, REVIEWER_IMAGE_REPOSITORY
from tools.release_contract import REPOSITORY


ROOT = Path(__file__).resolve().parents[2]
IMAGE = REVIEWER_IMAGE_REPOSITORY + "@sha256:" + "a" * 64
PROXY = PROXY_IMAGE_REPOSITORY + "@sha256:" + "b" * 64


@pytest.fixture
def development(tmp_path, monkeypatch):
    """Build base and candidate histories with conflicting review settings and instructions."""
    source = tmp_path / "candidate"
    source.mkdir()
    git(source, "init", "-b", "main")
    (source / "config").mkdir()
    (source / ".github/workflows").mkdir(parents=True)
    configuration = json.loads((ROOT / "config/opencode.json").read_text())
    configuration["model"] = "cscs/default-model"
    (source / "config/opencode.json").write_text(json.dumps(configuration))
    timing = load()
    timing["progress_report_seconds"] = 17
    (source / "config/limits.json").write_text(json.dumps(timing))
    (source / "config/credential-proxy.json").write_bytes((ROOT / "config/credential-proxy.json").read_bytes())
    worker = {"jobs": {"review": {"env": {
        "OPENCODE_REVIEW_IMAGE": IMAGE, "CREDENTIAL_PROXY_IMAGE": PROXY}}}}
    (source / ".github/workflows/review-worker.yml").write_text(yaml.safe_dump(worker))
    (source / ".github/cscs-review-config.yml").write_text(
        "allow-web: false\ninstructions-path: default-guidance.md\nreferences: []\n")
    (source / "AGENTS.md").write_text("Default general guidance.\n")
    (source / "default-guidance.md").write_text("Default review guidance.\n")
    (source / "change.txt").write_text("old\n")
    git(source, "add", ".")
    git(source, "commit", "-m", "default")
    base = git(source, "rev-parse", "HEAD")
    git(source, "checkout", "-b", "candidate")
    configuration["model"] = "cscs/candidate-model"
    (source / "config/opencode.json").write_text(json.dumps(configuration))
    (source / "AGENTS.md").write_text("Candidate general guidance.\n")
    (source / "candidate-guidance.md").write_text("Candidate review guidance.\n")
    (source / ".github/cscs-review-config.yml").write_text(
        "allow-web: true\ninstructions-path: candidate-guidance.md\nreferences: []\n")
    (source / "change.txt").write_text("new\n")
    git(source, "add", ".")
    git(source, "commit", "-m", "candidate")
    head = git(source, "rev-parse", "HEAD")
    output = tmp_path / "artifacts"
    output.mkdir()
    fixture = {"source": source, "base": base, "head": head, "output": output,
               "work": tmp_path / "private", "calls": [], "pulls": []}
    monkeypatch.setenv("GH_TOKEN", "fixture-github-secret")
    monkeypatch.setenv("CSCS_INFERENCE_KEY", "fixture-inference-secret")
    monkeypatch.setenv("OPENCODE_REVIEW_IMAGE", "prior-adapter-image")

    def api(path, payload=None, *, timeout):
        """Return authoritative PR metadata and complete empty history, without default-branch lookups."""
        fixture["calls"].append(path)
        assert timeout == timing["github_request_seconds"]
        if path == f"/repos/{REPOSITORY}/pulls/5":
            return {"number": 5, "state": "open", "title": "Candidate review", "body": "Untrusted body",
                    "head": {"sha": fixture["head"], "ref": "candidate",
                             "repo": {"full_name": "contributor/cscs-oc-review"}},
                    "base": {"sha": base, "ref": "main", "repo": {"full_name": REPOSITORY}}}
        if path in {f"/repos/{REPOSITORY}/pulls/5/reviews?per_page=100&page=1",
                    f"/repos/{REPOSITORY}/issues/5/comments?per_page=100&page=1"}:
            return []
        if path == "/graphql":
            assert payload["variables"] == {
                "owner": "eth-cscs", "name": "cscs-oc-review", "number": 5, "cursor": None}
            return {"data": {"repository": {"pullRequest": {"reviewThreads": {
                "nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}}}}}}
        pytest.fail(f"unexpected API request: {path}")

    def local_git(checkout, *args, **kwargs):
        """Replace only the fixed upstream transport with the isolated local repository."""
        if "fetch" in args:
            assert kwargs["auth"] == "fixture-github-secret"
            assert "--depth" not in args
            assert "--no-recurse-submodules" in args
            assert "CSCS_INFERENCE_KEY" not in os.environ
            args = tuple(str(source) if arg == f"https://github.com/{REPOSITORY}.git" else arg for arg in args)
            position = args.index("fetch")
            args = (*args[:position], "-c", "protocol.file.allow=always", *args[position:])
        return hardened_git(checkout, *args, **kwargs)

    def pull(command, **kwargs):
        """Validate anonymous pulls without executing any engine or contacting registries."""
        assert command[:2] == ["fixture-engine", "pull"]
        assert kwargs["stdout"] is subprocess.DEVNULL
        assert kwargs["stderr"] is subprocess.DEVNULL
        assert "GH_TOKEN" not in kwargs["env"]
        assert "CSCS_INFERENCE_KEY" not in kwargs["env"]
        assert kwargs["env"]["OPENCODE_REVIEW_IMAGE"] == IMAGE
        fixture["pulls"].append(command[2])
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(dev_review, "github_api", api)
    monkeypatch.setattr(dev_review, "git", local_git)
    monkeypatch.setattr(dev_review.subprocess, "run", pull)
    return fixture


def final_events():
    """Return a complete native two-phase response with private inspection text."""
    return [
        {"type": "review_phase", "phase": "inspection", "state": "start"},
        {"type": "text", "sessionID": "session", "part": {"text": "Private inspection evidence"}},
        {"type": "review_phase", "phase": "inspection", "state": "end", "sessionID": "session"},
        {"type": "review_phase", "phase": "final", "state": "start", "sessionID": "session"},
        {"type": "text", "sessionID": "session", "part": {
            "messageID": "message", "id": "text", "text": "No actionable findings.", "time": {"end": 1}}},
        {"type": "review_phase", "phase": "final", "state": "end", "sessionID": "session"},
    ]


def invoke(fixture):
    """Run the public driver against the explicitly selected trusted candidate fixture."""
    return dev_review.run_development_review(5, "fixture-engine", fixture["work"], fixture["output"],
                                             candidate_root=fixture["source"])


def test_success_uses_complete_candidate_and_final_only(development, monkeypatch):
    """Use candidate settings and instruction files instead of conflicting base-branch policy."""
    fixture = development

    def reviewer(engine, image, checkout, context, events, instructions, config, proxy_image, *, reference_material):
        """Inspect actual staged consumer inputs before emitting controlled native events."""
        assert image == IMAGE and proxy_image == PROXY
        assert engine == "fixture-engine"
        assert os.environ["OPENCODE_REVIEW_IMAGE"] == IMAGE
        assert os.environ["CSCS_INFERENCE_KEY"] == "fixture-inference-secret"
        assert hardened_git(checkout, "rev-parse", "HEAD", timeout=10).strip() == fixture["head"]
        assert hardened_git(checkout, "rev-parse", "--is-shallow-repository", timeout=10).strip() == "false"
        assert "fixture-github-secret" not in (checkout / ".git/config").read_text()
        guidance = instructions.read_text()
        assert "Candidate general guidance." in guidance
        assert "Candidate review guidance." in guidance
        assert "Default general guidance." not in guidance
        assert "Default review guidance." not in guidance
        staged = json.loads((config / "opencode.json").read_text())
        assert staged["model"] == "cscs/candidate-model"
        assert not any(rule["action"] in {"webfetch", "websearch"} and rule["effect"] == "deny"
                       for rule in staged["permissions"])
        assert json.loads((config / "limits.json").read_text())["progress_report_seconds"] == 17
        assert "+new" in context.read_text()
        assert json.loads((reference_material / "metadata.json").read_text()) == []
        events.write_text("".join(json.dumps(event) + "\n" for event in final_events()))
        events.with_suffix(".diagnostics.json").write_text('{"status": "success"}\n')
        events.with_suffix(".stderr.log").write_text("Private stderr fixture-inference-secret")

    monkeypatch.setattr(dev_review.run, "run_review", reviewer)
    result = invoke(fixture)
    assert result == {
        "repository": REPOSITORY, "pr_number": 5, "candidate_sha": fixture["head"],
        "reviewed_sha": fixture["head"], "model": "cscs/candidate-model",
        "reviewer_image": IMAGE, "proxy_image": PROXY, "status": "success", "phase": "complete"}
    assert json.loads((fixture["output"] / "result.json").read_text()) == result
    assert (fixture["output"] / "review.md").read_text() == "No actionable findings.\n"
    assert {path.name for path in fixture["output"].iterdir()} == {"review.md", "diagnostics.json", "result.json"}
    assert fixture["pulls"] == [IMAGE, PROXY]
    assert os.environ["OPENCODE_REVIEW_IMAGE"] == "prior-adapter-image"
    assert os.environ["CSCS_INFERENCE_KEY"] == "fixture-inference-secret"


def test_candidate_mismatch_never_launches_inference(development, monkeypatch):
    """Reject a stale candidate before preparing source, pulling images, or running inference."""
    fixture = development
    fixture["head"] = fixture["base"]

    def forbidden(*args, **kwargs):
        """Fail if a stale candidate reaches the inference runner."""
        pytest.fail("stale candidate launched inference")

    monkeypatch.setattr(dev_review.run, "run_review", forbidden)
    with pytest.raises(dev_review.DevelopmentReviewError, match="candidate HEAD does not match"):
        invoke(fixture)
    result = json.loads((fixture["output"] / "result.json").read_text())
    assert result["candidate_sha"] != result["reviewed_sha"]
    assert result["status"] == "failed" and result["phase"] == "metadata"
    assert not fixture["pulls"] and not fixture["work"].exists()


@pytest.mark.parametrize("failure", ["runner", "extraction"])
def test_failure_exports_sanitized_diagnostics_not_private_streams(development, monkeypatch, capsys, failure):
    """Preserve safe failure evidence without exporting or printing raw provider material."""
    fixture = development

    def reviewer(engine, image, checkout, context, events, instructions, config, proxy_image, *, reference_material):
        """Leave private provider events and a host-sanitized diagnostic before failing."""
        events.write_text('{"type":"error","error":{"message":"fixture-inference-secret private-source"}}\n')
        events.with_suffix(".stderr.log").write_text("fixture-github-secret private-source")
        events.with_suffix(".diagnostics.json").write_text(
            '{"status":"failed","errors":[{"message":"token=[REDACTED]"}]}\n')
        if failure == "runner":
            raise ValueError("fixture-inference-secret raw-provider-exception")

    monkeypatch.setattr(dev_review.run, "run_review", reviewer)
    with pytest.raises(dev_review.DevelopmentReviewError) as error:
        invoke(fixture)
    artifacts = {path.name: path.read_text() for path in fixture["output"].iterdir()}
    assert set(artifacts) == {"diagnostics.json", "result.json"}
    assert json.loads(artifacts["diagnostics.json"])["errors"] == [{"message": "token=[REDACTED]"}]
    result = json.loads(artifacts["result.json"])
    assert result["status"] == "failed"
    assert result["phase"] == ("inference" if failure == "runner" else "extraction")
    assert result["candidate_sha"] == fixture["head"] == result["reviewed_sha"]
    captured = capsys.readouterr()
    public = "".join(artifacts.values()) + captured.out + captured.err + str(error.value)
    for private in ("fixture-inference-secret", "fixture-github-secret", "private-source", "raw-provider-exception"):
        assert private not in public
    assert (fixture["work"] / "events.jsonl").is_file()
    assert (fixture["work"] / "events.stderr.log").is_file()
    assert os.environ["OPENCODE_REVIEW_IMAGE"] == "prior-adapter-image"


def test_cli_termination_preserves_failure_provenance(development, monkeypatch, capsys):
    """Translate SIGTERM into runner interruption rather than killing cleanup and diagnostics."""
    fixture = development

    def reviewer(engine, image, checkout, context, events, instructions, config, proxy_image, *, reference_material):
        """Persist a sanitized interrupted result through the runner cleanup path."""
        try:
            os.kill(os.getpid(), signal.SIGTERM)
        finally:
            events.with_suffix(".diagnostics.json").write_text('{"status":"failed","failure":"interrupted"}\n')

    monkeypatch.setattr(dev_review.run, "run_review", reviewer)
    monkeypatch.setattr(dev_review, "__file__", str(fixture["source"] / "tools/dev_review.py"))
    previous = signal.getsignal(signal.SIGTERM)
    with pytest.raises(SystemExit) as error:
        dev_review.main(["--pr", "5", "--engine", "fixture-engine", "--work", str(fixture["work"]),
                         "--output", str(fixture["output"])])
    assert error.value.code == 130
    assert signal.getsignal(signal.SIGTERM) == previous
    result = json.loads((fixture["output"] / "result.json").read_text())
    assert result["status"] == "failed" and result["phase"] == "interrupted"
    assert json.loads((fixture["output"] / "diagnostics.json").read_text())["failure"] == "interrupted"
    assert "interrupted" in capsys.readouterr().err


@pytest.mark.parametrize("secret", ["GH_TOKEN", "CSCS_INFERENCE_KEY"])
def test_missing_credentials_fail_without_echoing_values(development, monkeypatch, secret):
    """Require both host credentials before any API or engine operation."""
    monkeypatch.delenv(secret)
    with pytest.raises(dev_review.DevelopmentReviewError, match=secret + " is required"):
        invoke(development)
    assert not development["calls"] and not development["pulls"]
    result = json.loads((development["output"] / "result.json").read_text())
    assert result["status"] == "failed" and result["phase"] == "configuration"


@pytest.mark.parametrize("pin", ["OPENCODE_REVIEW_IMAGE", "CREDENTIAL_PROXY_IMAGE"])
def test_candidate_requires_approved_digest_pins_before_network(development, pin):
    """Reject tag-only or foreign worker images before fetching metadata or invoking the engine."""
    fixture = development
    worker_path = fixture["source"] / ".github/workflows/review-worker.yml"
    worker = yaml.safe_load(worker_path.read_text())
    worker["jobs"]["review"]["env"][pin] = "example.invalid/untrusted:latest"
    worker_path.write_text(yaml.safe_dump(worker))
    with pytest.raises(dev_review.DevelopmentReviewError, match="configuration"):
        invoke(fixture)
    assert not fixture["calls"] and not fixture["pulls"]
    assert os.environ["OPENCODE_REVIEW_IMAGE"] == "prior-adapter-image"


def test_image_pull_failure_keeps_provenance_and_hides_subprocess_detail(development, monkeypatch):
    """Suppress private engine output and exception arguments while retaining validated provenance."""
    fixture = development
    monkeypatch.delenv("OPENCODE_REVIEW_IMAGE")

    def fail_pull(command, **kwargs):
        """Fail a registry operation with private exception fields that must never become public."""
        raise subprocess.CalledProcessError(
            1, ["fixture-inference-secret"], output="raw-engine-output", stderr="raw-engine-stderr")

    monkeypatch.setattr(dev_review.subprocess, "run", fail_pull)
    with pytest.raises(dev_review.DevelopmentReviewError, match="images") as error:
        invoke(fixture)
    result = json.loads((fixture["output"] / "result.json").read_text())
    assert result["phase"] == "images" and result["status"] == "failed"
    assert result["reviewer_image"] == IMAGE and result["proxy_image"] == PROXY
    assert result["candidate_sha"] == fixture["head"] == result["reviewed_sha"]
    assert "fixture-inference-secret" not in str(error.value)
    assert "raw-engine" not in str(error.value)
    assert "OPENCODE_REVIEW_IMAGE" not in os.environ
    assert {path.name for path in fixture["output"].iterdir()} == {"result.json"}
