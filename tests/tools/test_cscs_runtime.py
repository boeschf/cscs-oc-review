"""Exercise development runtime cleanup without Slurm, containers, or privileged mounts."""

import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys

import pytest


ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.skipif(not shutil.which("findmnt"), reason="requires Linux findmnt")


def executable(path, body):
    """Create a private shell fixture replacing one external cleanup operation."""
    path.write_text("#!/bin/bash\nset -euo pipefail\n" + body)
    path.chmod(0o700)


@pytest.mark.parametrize("original", [0, 23])
@pytest.mark.parametrize("failure", ["none", "mounts", "namespace", "reset"])
def test_cleanup_preserves_status_and_namespace_boundary(tmp_path, original, failure):
    """Let Podman remove mapped storage, preserve failures, and retain incomplete resets."""
    private = tmp_path / "private"
    for name in ("graphroot", "runroot", "runtime/netns/fixture", "tmp", "home"):
        directory = private / name
        directory.mkdir(parents=True)
        (directory / "payload").write_text("private data\n")
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    sentinel = unrelated / "keep"
    sentinel.write_text("unrelated data\n")
    table = tmp_path / "mounts"
    targets = [private / "runtime/netns", private / "runtime/netns/fixture", unrelated]
    table.write_text("".join(f"none {target} none defaults 0 0\n" for target in targets))
    unmounted = tmp_path / "unmounted"
    binaries = tmp_path / "bin"
    binaries.mkdir()
    executable(binaries / "podman", '''
if [[ $1 == --root ]]; then
    [[ $2 == "$PRIVATE_ROOT/graphroot" && $3 == --runroot && $4 == "$PRIVATE_ROOT/runroot" ]] || exit 99
    shift 4
    [[ $* == 'system reset --force' ]] || exit 99
    [[ $FAILURE != namespace ]] || exit 7
    # Podman reset can report an error but still exit zero; storage must be checked.
    [[ $FAILURE != reset ]] || exit 0
    IN_NAMESPACE=1 rm -rf -- "$PRIVATE_ROOT/graphroot" "$PRIVATE_ROOT/runroot"
    # Shutdown may recreate ordinary metadata after removing mapped image data.
    mkdir -p "$PRIVATE_ROOT/graphroot" "$PRIVATE_ROOT/runroot"
    echo state > "$PRIVATE_ROOT/graphroot/storage.lock"
    exit 0
fi
if [[ $1 == unshare ]]; then
    [[ $FAILURE != namespace ]] || exit 7
    shift
    status=0
    IN_NAMESPACE=1 "$@" || status=$?
    # Model host-owned state left after the namespace command returns.
    mkdir -p "$PRIVATE_ROOT/runroot" "$PRIVATE_ROOT/runtime/libpod"
    echo state > "$PRIVATE_ROOT/runtime/libpod/state"
    exit "$status"
fi
exit 99
''')
    executable(binaries / "findmnt", '''
[[ $FAILURE != mounts ]] || exit 7
exec "$REAL_FINDMNT" --fstab --tab-file "$MOUNT_TABLE" "$@"
''')
    executable(binaries / "umount", '''
printf '%s\\n' "${@: -1}" >> "$UNMOUNTED"
''')
    executable(binaries / "rm", '''
# Podman must remove mapped image data before host-side workspace deletion.
if [[ ${IN_NAMESPACE:-0} != 1 && -e "$PRIVATE_ROOT/graphroot/payload" ]]; then
    echo 'unsafe host-side storage removal' >&2
    exit 99
fi
exec "$REAL_RM" "$@"
''')
    source = (ROOT / ".cscs/scripts/dev-review.sh").read_text()
    cleanup = re.search(r"^cleanup\(\) \{\n.*?^\}", source, re.M | re.S).group()
    command = cleanup + '''
private_root=$PRIVATE_ROOT
podman_started=1
trap cleanup EXIT
exit "$ORIGINAL"
'''
    result = subprocess.run(["bash", "-c", command], capture_output=True, text=True, env={
        "PATH": str(binaries) + os.pathsep + os.defpath,
        "PRIVATE_ROOT": str(private), "ORIGINAL": str(original), "FAILURE": failure,
        "MOUNT_TABLE": str(table), "UNMOUNTED": str(unmounted),
        "REAL_FINDMNT": shutil.which("findmnt"), "REAL_RM": shutil.which("rm"),
    })
    assert result.returncode == (original or int(failure != "none")), result.stderr
    assert sentinel.read_text() == "unrelated data\n"
    if failure in {"namespace", "reset"}:
        assert (private / "graphroot/payload").read_text() == "private data\n"
        assert "retained private runtime" in result.stderr
    else:
        assert not private.exists(), result.stderr
    if failure in {"none", "reset"}:
        assert unmounted.read_text().splitlines() == [str(target) for target in reversed(targets[:2])]
    else:
        assert not unmounted.exists()


@pytest.fixture
def handoff():
    """Extract the shipped environment handoff without starting tools, containers, or inference."""
    source = (ROOT / ".cscs/scripts/dev-review.sh").read_text()
    return re.search(r"<<'PY'\n(.*?)\nPY\n", source, re.S).group(1)


@pytest.mark.parametrize("ref,number", [("__CSCSCI__pr5", "5"), ("__CSCSCI__pr123", "123")])
def test_environment_handoff_keeps_credentials_out_of_arguments(tmp_path, handoff, ref, number):
    """Derive the PR from its CI ref, ignoring supplied PR numbers and unrelated credentials."""
    startup = tmp_path / "startup"
    sentinel = tmp_path / "unexpected-startup"
    startup.write_text(f"touch {shlex.quote(str(sentinel))}\n")
    probe = tmp_path / "probe.sh"
    probe.write_text(
        f"exec {shlex.quote(sys.executable)} -I - \"$@\" <<'PY'\n"
        "import json, os, sys\n"
        "print(json.dumps({'arguments': sys.argv[1:], 'environment': dict(os.environ)}))\n"
        "PY\n"
    )
    credentials = {"CSCS_INFERENCE_KEY": "fixture-inference-key",
                   "GH_TOKEN": "fixture-github-token"}
    unwanted = {"GITHUB_TOKEN": "fixture-unrelated-token", "CI_JOB_TOKEN": "fixture-ci-token",
                "BASH_ENV": str(startup), "PYTHONPATH": str(tmp_path)}
    result = subprocess.run(
        [sys.executable, "-I", "-", str(probe)], input=handoff,
        env={**os.environ, **credentials, **unwanted, "CI_COMMIT_REF_NAME": ref, "PR_NUMBER": "999"},
        capture_output=True, text=True, check=True,
    )
    observation = json.loads(result.stdout)
    assert observation["arguments"] == ["--clean-environment"]
    assert not sentinel.exists()
    assert not unwanted.keys() & observation["environment"].keys()
    assert observation["environment"]["CI_COMMIT_REF_NAME"] == ref
    assert observation["environment"]["PR_NUMBER"] == number
    for name, value in credentials.items():
        assert observation["environment"][name] == value


@pytest.mark.parametrize("ref", [None, "main", "__CSCSCI__pr0", "__CSCSCI__pr5\n", "__CSCSCI__pr５"])
def test_environment_handoff_rejects_non_pr_refs(tmp_path, handoff, ref):
    """Reject missing or malformed PR context before starting the runtime, without a number fallback."""
    probe = tmp_path / "unexpected.sh"
    sentinel = tmp_path / "started"
    probe.write_text(f"touch {shlex.quote(str(sentinel))}\n")
    environment = {key: value for key, value in os.environ.items() if key != "CI_COMMIT_REF_NAME"}
    environment.update(CSCS_INFERENCE_KEY="fixture-inference-key",
                       GH_TOKEN="fixture-github-token", PR_NUMBER="5")
    if ref is not None:
        environment["CI_COMMIT_REF_NAME"] = ref
    result = subprocess.run(
        [sys.executable, "-I", "-", str(probe)], input=handoff, env=environment,
        capture_output=True, text=True,
    )
    assert result.returncode == 1
    assert "development review requires" in result.stderr
    assert not sentinel.exists()
