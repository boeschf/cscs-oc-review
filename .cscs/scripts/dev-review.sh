#!/bin/bash
# Bootstrap native rootless Podman and run an artifact-only development review.
set +x
if [[ ${1:-} != --clean-environment ]]; then
    # Pass selected secrets through execve's environment, never through command arguments.
    # Native Python is used only for this handoff; runtime code uses managed Python below.
    exec /usr/bin/python3 -I - "$0" "$@" <<'PY'
import os
import pwd
import re
import sys

if len(sys.argv) != 2:
    raise SystemExit("usage: bash .cscs/scripts/dev-review.sh")
user = pwd.getpwuid(os.getuid()).pw_name
environment = {
    "PATH": "/usr/local/bin:/usr/bin:/bin:/usr/local/sbin:/usr/sbin:/sbin",
    "USER": user, "LOGNAME": user, "LANG": "C.UTF-8",
}
for name in ("CSCS_INFERENCE_KEY", "GH_TOKEN", "CI_COMMIT_REF_NAME"):
    value = os.environ.get(name)
    if not value:
        raise SystemExit("development review requires " + name)
    environment[name] = value
# CSCS-CI mirrors PR heads as __CSCSCI__pr<number>; branches and tags are not reviews.
request = re.fullmatch(r"__CSCSCI__pr([1-9][0-9]*)", environment["CI_COMMIT_REF_NAME"])
if request is None:
    raise SystemExit("development review requires a CSCS-CI PR ref (__CSCSCI__pr<number>)")
environment["PR_NUMBER"] = request.group(1)
os.execve("/bin/bash", [
    "/bin/bash", "--noprofile", "--norc", sys.argv[1], "--clean-environment",
], environment)
PY
fi
set -euo pipefail
umask 077

artifact_dir="$(pwd -P)/dev-review"
mkdir -p "$artifact_dir"

fail() {
    # Print an actionable prerequisite failure without dumping the environment.
    printf 'ERROR: %s\n' "$*" >&2
    exit 1
}

download_checked() {
    # Retry from the release URL, not an expired signed redirect; verify bytes afterward.
    curl --fail --silent --show-error --location --proto '=https' --tlsv1.2 \
        --retry 3 --retry-all-errors --retry-delay 2 --retry-max-time 60 \
        --header 'Cache-Control: no-cache' \
        --connect-timeout 20 --max-time 180 "$1" --output "$3"
    printf '%s  %s\n' "$2" "$3" | sha256sum --check
}

cleanup() {
    # Remove only this invocation's storage, including subordinate-ID-owned files.
    local original=$? cleanup_status=0 storage_ready=1
    trap - EXIT INT TERM HUP
    set +e
    if [[ -n ${private_root:-} ]]; then
        if [[ ${podman_started:-0} == 1 ]]; then
            # Rootless Podman can leave netns bind mounts in its mount namespace.
            # Only mounts below our private XDG_RUNTIME_DIR may be detached.
            podman unshare /bin/bash --noprofile --norc -c '
                set -uo pipefail
                root=$1
                status=0
                if mounts=$(findmnt --raw --noheadings --output TARGET | tac); then
                    while IFS= read -r target; do
                        case "$target" in
                            "$root/runtime/netns"|"$root/runtime/netns/"*) umount --lazy -- "$target" || status=1 ;;
                        esac
                    done <<< "$mounts"
                else
                    status=1
                fi
                exit "$status"
            ' runtime-cleanup "$private_root" || cleanup_status=1
            # Reset is the last Podman command: it shuts down the engine before
            # deleting image storage, rather than deleting files beneath a live CLI.
            podman --root "$private_root/graphroot" --runroot "$private_root/runroot" \
                system reset --force || { cleanup_status=1; storage_ready=0; }
        fi
        # Podman shutdown can leave host-owned storage metadata. Test deletion,
        # not directory absence; mapped data left by a failed reset still fails rm.
        if [[ $storage_ready != 1 ]] || ! rm -rf -- "$private_root"; then
            printf 'ERROR: retained private runtime for cleanup: %s\n' "$private_root" >&2
            cleanup_status=1
        fi
    fi
    if (( cleanup_status != 0 )); then
        printf 'ERROR: private Podman cleanup failed; original exit status: %s\n' "$original" >&2
        (( original != 0 )) || original=1
    fi
    printf 'Runtime exit status: %s; cleanup status: %s\n' "$original" "$cleanup_status"
    exit "$original"
}

run_runtime() {
    # Install pinned tools and private storage before invoking the development driver.
    trap cleanup EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM
    trap 'exit 129' HUP
    private_root=
    podman_started=0
    [[ $(uname -m) == x86_64 ]] || fail 'This runtime requires native x86_64 nodes for the pinned reviewer image.'
    (( EUID != 0 )) || fail 'Run as an ordinary Slurm user; rootful Podman is not supported.'
    [[ -f tools/podman.py && -f .github/workflows/review-worker.yml ]] \
        || fail 'Invoke bash .cscs/scripts/dev-review.sh from the repository root.'
    local tool
    for tool in podman git curl sha256sum tar findmnt umount slirp4netns newuidmap newgidmap; do
        command -v "$tool" >/dev/null || fail "Missing native $tool on PATH. Ask the cluster administrator to provide it; no privileged or copied ARM fallback is supported."
    done
    case $(findmnt --noheadings --output FSTYPE --target /tmp) in
        tmpfs|xfs|ext4|btrfs) ;;
        *) fail '/tmp must be node-local tmpfs, XFS, ext4, or Btrfs for private VFS storage.' ;;
    esac
    private_root=$(mktemp -d /tmp/review-runtime.XXXXXXXX)
    export HOME="$private_root/home"
    export XDG_CONFIG_HOME="$private_root/config" XDG_DATA_HOME="$private_root/data"
    export XDG_CACHE_HOME="$private_root/cache" XDG_RUNTIME_DIR="$private_root/runtime"
    export TMPDIR="$private_root/tmp"
    export UV_CACHE_DIR="$private_root/uv-cache" UV_PYTHON_INSTALL_DIR="$private_root/python"
    export UV_PYTHON_PREFERENCE=only-managed UV_NO_PROGRESS=1 UV_NO_CONFIG=1
    export PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1
    export GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null GIT_TERMINAL_PROMPT=0
    mkdir -p "$HOME" "$XDG_CONFIG_HOME/containers" "$XDG_DATA_HOME" "$XDG_CACHE_HOME" \
        "$XDG_RUNTIME_DIR" "$TMPDIR" "$private_root/bin" "$private_root/runroot" \
        "$private_root/graphroot" "$private_root/hooks"
    export PATH="$private_root/bin:$PATH"
    # Install the pinned AMD64 no-systemd build without changing the host.
    download_checked \
        https://github.com/containers/crun/releases/download/1.29.1/crun-1.29.1-linux-amd64-disable-systemd \
        867487e89459b27fdd4d344a0e063da463374a757302db087cb932a4a521672c \
        "$private_root/bin/crun"
    chmod 0700 "$private_root/bin/crun"
    export CONTAINERS_CONF="$XDG_CONFIG_HOME/containers/containers.conf"
    export CONTAINERS_STORAGE_CONF="$XDG_CONFIG_HOME/containers/storage.conf"
    export CONTAINERS_REGISTRIES_CONF="$XDG_CONFIG_HOME/containers/registries.conf"
    export REGISTRY_AUTH_FILE="$XDG_CONFIG_HOME/containers/auth.json"
    printf '{"auths":{}}\n' > "$REGISTRY_AUTH_FILE"
    printf 'unqualified-search-registries = []\n' > "$CONTAINERS_REGISTRIES_CONF"
    cat > "$CONTAINERS_STORAGE_CONF" <<EOF
[storage]
driver = "vfs"
graphroot = "$private_root/graphroot"
runroot = "$private_root/runroot"
EOF
    cat > "$CONTAINERS_CONF" <<EOF
[containers]
cgroups = "disabled"
http_proxy = false
[engine]
runtime = "crun"
cgroup_manager = "cgroupfs"
events_logger = "file"
static_dir = "$private_root/graphroot/libpod"
tmp_dir = "$private_root/runtime/libpod"
volume_path = "$private_root/graphroot/volumes"
hooks_dir = ["$private_root/hooks"]
[engine.runtimes]
crun = ["$(command -v crun)"]
EOF
    printf 'Host architecture: %s; uid: %s; storage: private node-local VFS\n' "$(uname -m)" "$(id -u)"
    podman --version
    crun --version
    git --version

    # Release checksum: https://github.com/astral-sh/uv/releases/download/0.9.11/uv-x86_64-unknown-linux-gnu.tar.gz.sha256
    download_checked \
        https://github.com/astral-sh/uv/releases/download/0.9.11/uv-x86_64-unknown-linux-gnu.tar.gz \
        817c0722b437b4b45b9a7e0231616a09db76bab1b8d178ba7a9680c690db19f0 \
        "$TMPDIR/uv.tar.gz"
    tar -xzf "$TMPDIR/uv.tar.gz" --directory "$private_root/bin" --strip-components=1 \
        uv-x86_64-unknown-linux-gnu/uv
    uv --version
    # This uv release embeds and verifies the 20251120 CPython 3.12.12 build checksum.
    uv python install 3.12.12
    uv venv --python 3.12.12 "$private_root/venv"
    uv pip install --python "$private_root/venv/bin/python" \
        --requirement tools/requirements.txt
    export PATH="$private_root/venv/bin:$PATH"
    python --version

    podman_started=1
    podman info --format json > "$TMPDIR/podman-info.json" \
        || fail 'Native rootless Podman initialization failed. Check unprivileged user namespaces, /etc/subuid, /etc/subgid, newuidmap/newgidmap and native crun.'
    python - "$TMPDIR/podman-info.json" "$artifact_dir/runtime.json" "$private_root" <<'PY'
import json
from pathlib import Path
import sys

info = json.loads(Path(sys.argv[1]).read_text())
host, store = info["host"], info["store"]
metadata = {
    "architecture": host["arch"],
    "rootless": host["security"]["rootless"],
    "runtime": host["ociRuntime"]["name"],
    "runtime_version": host["ociRuntime"].get("version", ""),
    "storage_driver": store["graphDriverName"],
    "graphroot": store["graphRoot"],
    "runroot": store["runRoot"],
    "container_cgroups": "disabled",
}
Path(sys.argv[2]).write_text(json.dumps(metadata, indent=2) + "\n")
print(json.dumps(metadata, indent=2))
assert metadata["architecture"] == "amd64", "Podman must be native AMD64"
assert metadata["rootless"] is True, "Podman must be rootless"
assert metadata["runtime"] == "crun", "Podman must select native crun"
assert metadata["storage_driver"] == "vfs", "Podman must use private VFS storage"
assert metadata["graphroot"] == sys.argv[3] + "/graphroot", "unexpected graphroot"
assert metadata["runroot"] == sys.argv[3] + "/runroot", "unexpected runroot"
PY
    cat > "$private_root/bin/review-engine" <<EOF
#!/bin/bash
exec "$private_root/venv/bin/python" -m tools.podman "\$@"
EOF
    chmod 0700 "$private_root/bin/review-engine"
    # Real engine streams can contain model output; delete them with private storage.
    export OPENCODE_REVIEW_ENGINE_LOG="$private_root/podman.log"
    python -m tools.dev_review --pr "$PR_NUMBER" --engine "$private_root/bin/review-engine" \
        --work "$private_root/review" --output "$artifact_dir"
}

# Retain controlled setup/task/cleanup output and preserve either pipeline failure.
set +e
( set -e; run_runtime ) 2>&1 | tee "$artifact_dir/review.log"
statuses=("${PIPESTATUS[@]}")
status=${statuses[0]}
(( status != 0 )) || status=${statuses[1]}
if (( status == 0 )); then
    printf '<testsuite name="runtime-bootstrap" tests="1" failures="0"><testcase name="bootstrap-and-cleanup"/></testsuite>\n' \
        > "$artifact_dir/bootstrap.xml"
else
    printf '<testsuite name="runtime-bootstrap" tests="1" failures="1"><testcase name="bootstrap-and-cleanup"><failure message="Runtime exited with status %s; see review.log"/></testcase></testsuite>\n' \
        "$status" > "$artifact_dir/bootstrap.xml"
fi
exit "$status"
