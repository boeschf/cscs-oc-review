"""Exercise reference snapshots with native Git and a controlled local-only transport."""

import json
import os
from pathlib import Path
import shutil
import stat
import sys
import time

import pytest

import host.git as git_module
from common.limits import load as load_limits
from host import references, settings
from host.git import git as native_git
from tests.host.helpers import commit, git


URL = "https://example.invalid/team/library.git"
LIMITS = load_limits()


@pytest.fixture
def repository(tmp_path):
    """Create real branch, lightweight-tag, annotated-tag, and SHA fixture revisions."""
    source = tmp_path / "source"
    source.mkdir()
    git(source, "init", "--initial-branch=main")
    first = commit(source, "text.txt", "first revision\n")
    git(source, "tag", "lightweight", first)
    git(source, "branch", "topic", first)
    git(source, "branch", "collision", first)
    (source / "link.txt").symlink_to("text.txt")
    (source / "script.sh").write_bytes(b"#!/bin/sh\nprintf fixture\\n\n")
    (source / "script.sh").chmod(0o755)
    (source / "binary.bin").write_bytes(b"\x00\xff\x01\n")
    git(source, "add", "--", "link.txt", "script.sh", "binary.bin")
    git(source, "commit", "-m", "snapshot files")
    second = commit(source, "text.txt", "second revision\n")
    git(source, "tag", "-a", "annotated", "-m", "annotated fixture", second)
    git(source, "tag", "collision", second)
    return {"source": source, "first": first, "second": second}


@pytest.fixture
def transport(monkeypatch, repository):
    """Replace only the validated fixture HTTPS transport while retaining real hardened Git."""
    calls = []
    source = repository["source"].as_uri()

    def local_git(checkout, *args, **kwargs):
        """Route only the fixture URL to native local Git without inherited credentials."""
        assert set(kwargs) == {"anonymous", "timeout"}
        assert kwargs["anonymous"] is True
        assert 0 < kwargs["timeout"] <= LIMITS["git_command_seconds"]
        calls.append((Path(checkout), args))
        rewritten = [source if argument == URL else argument for argument in args]
        return native_git(checkout, "-c", "protocol.file.allow=always", *rewritten, **kwargs)

    monkeypatch.setattr(references, "git", local_git)
    return calls


def entry(ref="main", mount=None):
    """Normalize a public-looking fixture reference with an optional explicit mount."""
    record = {"url": URL, "ref": ref}
    if mount is not None:
        record["mount-path"] = mount
    return settings.normalize_references([record])[0]


def snapshot(bundle, mount="/references/example.invalid/team/library"):
    """Resolve the snapshot tree mounted below /references."""
    return bundle / "files" / mount.removeprefix("/references/")


@pytest.mark.parametrize("ref,expected", [
    ("main", "second"), ("refs/heads/main", "second"), ("topic", "first"),
    ("lightweight", "first"), ("refs/tags/lightweight", "first"),
    ("annotated", "second"), ("refs/tags/annotated", "second"),
    ("refs/heads/collision", "first"), ("refs/tags/collision", "second"),
])
def test_stage_real_branches_and_tags(tmp_path, repository, transport, ref, expected):
    """Fetch depth-one snapshots and peel both tag types to the recorded detached commit."""
    output = tmp_path / "bundle"
    metadata = references.stage([entry(ref)], output, limits=LIMITS)
    expected_commit = repository[expected]
    expected_record = {"url": URL, "ref": ref, "commit": expected_commit,
                       "mount-path": "/references/example.invalid/team/library"}
    assert metadata == [expected_record]
    assert references.load(output) == metadata
    assert json.loads((output / "metadata.json").read_text()) == metadata
    tree = snapshot(output)
    assert (tree / "text.txt").read_bytes() == f"{expected} revision\n".encode()
    assert not list(output.rglob(".git"))
    assert set(path.name for path in output.iterdir()) == {"files", "metadata.json"}
    fetches = [args for _, args in transport if "fetch" in args]
    assert fetches and all("--depth=1" in args and "--no-tags" in args
                           and "--no-recurse-submodules" in args for args in fetches)
    checkouts = [args for _, args in transport if "checkout" in args]
    assert checkouts and all("--detach" in args and args[-1] == expected_commit for args in checkouts)


def test_stage_full_sha_and_preserve_snapshot_bytes(tmp_path, repository, transport):
    """Pin a requested SHA and preserve binary, executable, symlink, and source-checkout state."""
    output = tmp_path / "bundle"
    source = repository["source"]
    (source / "text.txt").chmod(0o600)
    before = {name: (source / name).read_bytes() for name in ("text.txt", "binary.bin", "script.sh")}
    metadata = references.stage([entry(repository["second"], "/references/sdk")], output, limits=LIMITS)
    tree = snapshot(output, "/references/sdk")
    assert metadata[0]["commit"] == repository["second"]
    for name, content in before.items():
        assert (tree / name).read_bytes() == content
        assert (source / name).read_bytes() == content
        assert stat.S_IMODE((tree / name).stat().st_mode) == (0o555 if name == "script.sh" else 0o444)
    assert stat.S_IMODE((source / "text.txt").stat().st_mode) == 0o600
    assert (tree / "link.txt").is_symlink()
    assert os.readlink(tree / "link.txt") == "text.txt"
    assert (tree / "link.txt").read_bytes() == before["text.txt"]
    assert all(stat.S_IMODE(path.stat().st_mode) == 0o555
               for path in (output / "files", tree.parent, tree))
    assert references.load(output) == metadata
    assert not any("ls-remote" in args for _, args in transport)


def test_short_branch_tag_ambiguity_cleans_output(tmp_path, repository, transport):
    """Require qualified names rather than picking a branch or tag with the same short name."""
    output = tmp_path / "bundle"
    with pytest.raises(ValueError, match="ambiguous.*refs/heads/.*refs/tags/"):
        references.stage([entry("collision")], output, limits=LIMITS)
    assert not output.exists()
    assert not any("fetch" in args for _, args in transport)


@pytest.mark.parametrize("ref", ["missing", "refs/heads/missing", "b" * 40])
def test_missing_reference_cleans_output(tmp_path, repository, transport, ref):
    """Remove partial state for missing advertised names and unavailable commit IDs."""
    output = tmp_path / "bundle"
    with pytest.raises(ValueError):
        references.stage([entry(ref)], output, limits=LIMITS)
    assert not output.exists()


@pytest.mark.parametrize("kind", ["absolute", "escape", "broken", "cycle", "directory-cycle", "git-metadata"])
def test_unsafe_symlinks_clean_all_snapshots(tmp_path, repository, transport, kind):
    """Reject unsafe links and remove even previously completed read-only snapshots on failure."""
    source = repository["source"]
    outside = tmp_path / "outside.txt"
    outside.write_text("outside\n")
    git(source, "checkout", "-b", "unsafe")
    if kind == "absolute":
        (source / "unsafe").symlink_to(outside)
    elif kind == "escape":
        (source / "unsafe").symlink_to("../../outside.txt")
    elif kind == "broken":
        (source / "unsafe").symlink_to("missing")
    elif kind == "cycle":
        (source / "unsafe").symlink_to("unsafe-other")
        (source / "unsafe-other").symlink_to("unsafe")
    elif kind == "directory-cycle":
        (source / "unsafe").symlink_to(".")
    else:
        (source / "unsafe").symlink_to(".git/config")
    git(source, "add", "--", "unsafe")
    if kind == "cycle":
        git(source, "add", "--", "unsafe-other")
    git(source, "commit", "-m", "unsafe link")
    output = tmp_path / "bundle"
    with pytest.raises(ValueError, match="symlink"):
        references.stage([entry("main", "/references/first"), entry("unsafe", "/references/second")],
                         output, limits=LIMITS)
    assert not output.exists()
    assert outside.read_text() == "outside\n"
    assert (source / ".git").is_dir()


def test_valid_directory_symlink(tmp_path, repository, transport):
    """Preserve a confined noncyclic directory symlink without copying its target contents."""
    source = repository["source"]
    (source / "docs").mkdir()
    commit(source, "docs/guide.md", "fixture guide\n")
    (source / "guide").symlink_to("docs", target_is_directory=True)
    git(source, "add", "--", "guide")
    git(source, "commit", "-m", "directory symlink")
    output = tmp_path / "bundle"
    references.stage([entry()], output, limits=LIMITS)
    tree = snapshot(output)
    assert (tree / "guide").is_symlink()
    assert (tree / "guide/guide.md").read_text() == "fixture guide\n"


@pytest.mark.parametrize("directory", ["", "nested"])
def test_leave_and_reenter_symlinks_rejected_before_relocation(tmp_path, repository, transport, directory):
    """Reject host-only leave/reentry links while preserving relocatable confined links."""
    source = repository["source"]
    parent = source / directory
    parent.mkdir(exist_ok=True)
    link = parent / "relative"
    link.symlink_to(("../" if directory else "") + "../sdk/text.txt")
    git(source, "add", "--", str(link.relative_to(source)))
    git(source, "commit", "-m", "leave and reenter snapshot")
    output = tmp_path / "bundle"
    with pytest.raises(ValueError, match="symlink escapes snapshot"):
        references.stage([entry(mount="/references/sdk")], output, limits=LIMITS)
    assert not output.exists()

    link.unlink()
    target = "../text.txt" if directory else "text.txt"
    link.symlink_to(target)
    git(source, "add", "--", str(link.relative_to(source)))
    git(source, "commit", "-m", "confined relative link")
    references.stage([entry(mount="/references/sdk")], output, limits=LIMITS)
    tree = snapshot(output, "/references/sdk")
    assert (tree / directory / "relative").read_text() == "second revision\n"
    relocated = tmp_path / "relocated"
    shutil.copytree(tree, relocated, symlinks=True)
    assert os.readlink(relocated / directory / "relative") == target
    assert (relocated / directory / "relative").read_text() == "second revision\n"


def test_exclusive_output_preserves_existing_state(tmp_path, repository, transport):
    """Never overwrite or clean a preexisting bundle path, including a symlink."""
    output = tmp_path / "bundle"
    output.mkdir()
    (output / "keep").write_text("keep\n")
    with pytest.raises(FileExistsError):
        references.stage([entry()], output, limits=LIMITS)
    assert (output / "keep").read_text() == "keep\n"
    link = tmp_path / "bundle-link"
    link.symlink_to(output, target_is_directory=True)
    with pytest.raises(FileExistsError):
        references.stage([entry()], link, limits=LIMITS)
    assert link.is_symlink() and (output / "keep").read_text() == "keep\n"
    assert not transport


def test_empty_bundle(tmp_path):
    """Stage a real empty metadata list and files directory without any Git operation."""
    output = tmp_path / "bundle"
    assert references.stage([], output, limits=LIMITS) == []
    assert references.load(output) == []
    assert (output / "files").is_dir()
    assert json.loads((output / "metadata.json").read_text()) == []
    assert references.describe([]) == ""


@pytest.mark.parametrize("document", [
    {}, [{}], [{"url": URL, "ref": "main", "mount-path": "/references/repo"}],
    [{"url": URL, "ref": 1, "commit": "a" * 40, "mount-path": "/references/repo"}],
    [{"url": URL, "ref": "main", "commit": "A" * 40, "mount-path": "/references/repo"}],
    [{"url": URL, "ref": "a" * 40, "commit": "b" * 40, "mount-path": "/references/repo"}],
    [{"url": URL, "ref": "main", "commit": "a" * 40, "mount-path": "/references/../escape"}],
])
def test_load_rejects_malformed_metadata(tmp_path, document):
    """Revalidate metadata shape, identifiers, and destinations at bundle consumption time."""
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    (bundle / "files").mkdir()
    (bundle / "metadata.json").write_text(json.dumps(document))
    with pytest.raises(ValueError):
        references.load(bundle)


@pytest.mark.parametrize("boundary", ["root", "files", "metadata", "mount", "ancestor", "missing"])
def test_load_rejects_symlinked_or_missing_boundaries(tmp_path, boundary):
    """Require real bundle, files, metadata, and mount directories without ancestor links."""
    bundle = tmp_path / "bundle"
    tree = bundle / "files/team/repo"
    tree.mkdir(parents=True)
    record = {"url": URL, "ref": "main", "commit": "a" * 40, "mount-path": "/references/team/repo"}
    metadata = bundle / "metadata.json"
    metadata.write_text(json.dumps([record]))
    outside = tmp_path / "outside"
    outside.mkdir()
    if boundary == "root":
        link = tmp_path / "link"
        link.symlink_to(bundle, target_is_directory=True)
        bundle = link
    elif boundary == "files":
        tree.rmdir()
        tree.parent.rmdir()
        (bundle / "files").rmdir()
        (bundle / "files").symlink_to(outside, target_is_directory=True)
    elif boundary == "metadata":
        target = outside / "metadata.json"
        metadata.rename(target)
        metadata.symlink_to(target)
    elif boundary == "mount":
        tree.rmdir()
        tree.symlink_to(outside, target_is_directory=True)
    elif boundary == "ancestor":
        tree.rmdir()
        tree.parent.rmdir()
        tree.parent.symlink_to(outside, target_is_directory=True)
    else:
        tree.rmdir()
    with pytest.raises(ValueError):
        references.load(bundle)


def test_load_does_not_rescan_snapshot_contents(tmp_path, repository, transport, monkeypatch):
    """Validate only stable metadata and directory boundaries when a bundle is consumed repeatedly."""
    output = tmp_path / "bundle"
    expected = references.stage([entry()], output, limits=LIMITS)

    def no_walk(*args, **kwargs):
        raise AssertionError("unexpected snapshot tree rescan")

    monkeypatch.setattr(references.os, "walk", no_walk)
    assert references.load(output) == expected
    assert references.load(output) == expected


def test_describe_records_factual_provenance():
    """Report URL, requested ref, verified commit, and container path without instruction text."""
    record = {"url": URL, "ref": "refs/tags/v1", "commit": "a" * 40, "mount-path": "/references/sdk"}
    description = references.describe([record])
    assert description.startswith("## Supplied reference material\n")
    for value in record.values():
        assert value in description
    assert "requested ref:" in description and "verified commit:" in description
    assert "container path:" in description


def test_aggregate_deadline_spans_completed_snapshots(tmp_path, repository, transport, monkeypatch):
    """Charge successful native Git commands across references against one shared deadline."""
    clock = [0.0]
    monkeypatch.setattr(references, "monotonic", lambda: clock[0])
    local_git = references.git
    timeouts = []
    output = tmp_path / "bundle"

    def advancing_git(checkout, *args, **kwargs):
        """Advance deterministic elapsed time only after each real Git command completes."""
        if Path(checkout) == output / ".fetch-1":
            assert snapshot(output, "/references/first").is_dir()
        timeouts.append(kwargs["timeout"])
        assert kwargs["timeout"] == min(limits["git_command_seconds"],
                                        limits["reference_preparation_seconds"] - clock[0])
        result = local_git(checkout, *args, **kwargs)
        clock[0] += 1
        return result

    monkeypatch.setattr(references, "git", advancing_git)
    limits = {**LIMITS, "reference_preparation_seconds": 8, "git_command_seconds": 7}
    with pytest.raises(ValueError, match="reference preparation timed out"):
        references.stage([entry("main", "/references/first"), entry("topic", "/references/second")],
                         output, limits=limits)
    assert timeouts and min(timeouts) < limits["git_command_seconds"]
    assert not output.exists()
    assert (repository["source"] / ".git").is_dir()


@pytest.mark.parametrize("phase", ["walk", "symlink", "graph", "permissions", "metadata", "finalization"])
def test_deadline_includes_filesystem_processing(tmp_path, repository, transport, monkeypatch, phase):
    """Enforce preparation expiry during native snapshot walking, validation, and final sealing."""
    clock = [0.0]
    monkeypatch.setattr(references, "monotonic", lambda: clock[0])
    output = tmp_path / "bundle"
    tree = snapshot(output)
    expired = []

    def expire():
        """Exhaust the preparation budget at the selected real filesystem operation."""
        clock[0] = 10
        expired.append(phase)

    if phase == "walk":
        original = references.os.walk

        def walk(path, *args, **kwargs):
            """Keep the native walk while expiring as snapshot enumeration begins."""
            for item in original(path, *args, **kwargs):
                if Path(path) == tree and not expired:
                    expire()
                yield item

        monkeypatch.setattr(references.os, "walk", walk)
    elif phase == "symlink":
        original = Path.resolve

        def resolve(path, *args, **kwargs):
            """Expire while resolving the real confined snapshot symlink."""
            result = original(path, *args, **kwargs)
            if path == tree / "link.txt":
                expire()
            return result

        monkeypatch.setattr(Path, "resolve", resolve)
    elif phase == "graph":
        original = references._acyclic

        def acyclic(edges, preparation):
            """Finish real directory-cycle validation before exhausting the budget."""
            original(edges, preparation)
            expire()

        monkeypatch.setattr(references, "_acyclic", acyclic)
    elif phase == "metadata":
        original = Path.write_text

        def write_text(path, *args, **kwargs):
            """Expire while writing the real completed metadata document."""
            result = original(path, *args, **kwargs)
            if path == output / "metadata.json":
                expire()
            return result

        monkeypatch.setattr(Path, "write_text", write_text)
    else:
        original = Path.chmod
        target = tree if phase == "permissions" else output
        mode = 0o555 if phase == "permissions" else 0o755

        def chmod(path, permissions, *args, **kwargs):
            """Expire after the real snapshot or final bundle permission change."""
            result = original(path, permissions, *args, **kwargs)
            if path == target and permissions == mode:
                expire()
            return result

        monkeypatch.setattr(Path, "chmod", chmod)

    limits = {**LIMITS, "reference_preparation_seconds": 10, "git_command_seconds": 9}
    with pytest.raises(ValueError, match="reference preparation timed out"):
        references.stage([entry()], output, limits=limits)
    assert expired
    assert not output.exists()
    assert (repository["source"] / ".git").is_dir()


@pytest.mark.parametrize("existing", [False, True])
def test_deadline_expires_before_output(tmp_path, transport, monkeypatch, existing):
    """Reject expiry before claiming output and preserve any preexisting directory."""
    clock = [0.0]
    monkeypatch.setattr(references, "monotonic", lambda: clock[0])
    original = Path.resolve

    def resolve(path, *args, **kwargs):
        result = original(path, *args, **kwargs)
        if path == tmp_path:
            clock[0] = 1
        return result

    monkeypatch.setattr(Path, "resolve", resolve)
    output = tmp_path / "bundle"
    if existing:
        output.mkdir()
        (output / "keep").write_text("keep\n")
    limits = {**LIMITS, "reference_preparation_seconds": 1}
    with pytest.raises(ValueError, match="reference preparation timed out"):
        references.stage([entry()], output, limits=limits)
    assert not transport
    if existing:
        assert (output / "keep").read_text() == "keep\n"
    else:
        assert not output.exists()


@pytest.mark.parametrize("interrupt", [False, True])
def test_native_transport_stops_descendants_before_cleanup(tmp_path, repository, monkeypatch, interrupt):
    """Stop real Git descendants before cleanup after timeout or workflow cancellation."""
    binary_directory = tmp_path / "bin"
    binary_directory.mkdir()
    record = tmp_path / "transport.json"
    helper = binary_directory / "git-remote-stall"
    helper.write_text(
        f"#!{sys.executable}\n"
        "import json, os, subprocess, sys, time\n"
        "from pathlib import Path\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"Path({str(record)!r}).write_text(json.dumps("
        "{'parent': os.getpid(), 'child': child.pid, 'home': os.environ['HOME']}))\n"
        "time.sleep(60)\n"
    )
    helper.chmod(0o755)
    monkeypatch.setenv("PATH", str(binary_directory) + os.pathsep + os.environ["PATH"])

    def stalled_git(checkout, *args, **kwargs):
        """Keep hardened native Git and replace only the controlled fixture transport."""
        rewritten = ["stall::fixture" if argument == URL else argument for argument in args]
        return native_git(checkout, "-c", "protocol.stall.allow=always", *rewritten, **kwargs)

    monkeypatch.setattr(references, "git", stalled_git)
    if interrupt:
        real_popen = git_module.subprocess.Popen

        class InterruptedProcess(real_popen):
            """Inject cancellation only after the real transport and its child have started."""

            def communicate(self, *args, **kwargs):
                """Interrupt the active transport once; allow the cleanup call to reap it."""
                if "ls-remote" in self.args and not getattr(self, "interrupted", False):
                    self.interrupted = True
                    deadline = time.monotonic() + 5
                    while True:
                        try:
                            json.loads(record.read_text())
                            break
                        except (FileNotFoundError, json.JSONDecodeError):
                            assert time.monotonic() < deadline, "native transport did not start"
                            time.sleep(0.01)
                    raise KeyboardInterrupt
                return super().communicate(*args, **kwargs)

        monkeypatch.setattr(git_module.subprocess, "Popen", InterruptedProcess)
    remove = references.remove_owned_tree
    cleaned = []

    def checked_remove(path):
        """Require both transport generations and their private home to be gone before cleanup."""
        processes = json.loads(record.read_text())
        for key in ("parent", "child"):
            deadline = time.monotonic() + 5
            while True:
                try:
                    state = next(line for line in Path(f"/proc/{processes[key]}/status").read_text().splitlines()
                                 if line.startswith("State:"))
                except (FileNotFoundError, ProcessLookupError):
                    # Exit can remove the procfs entry before open or during read.
                    break
                if state.split()[1] == "Z":
                    break
                assert time.monotonic() < deadline, state
                time.sleep(0.01)
        assert not Path(processes["home"]).exists()
        cleaned.append(path)
        remove(path)

    monkeypatch.setattr(references, "remove_owned_tree", checked_remove)
    output = tmp_path / "bundle"
    limits = {**LIMITS, "reference_preparation_seconds": 3, "git_command_seconds": 1}
    try:
        error = KeyboardInterrupt if interrupt else ValueError
        with pytest.raises(error, match=None if interrupt else "git .* timed out"):
            references.stage([entry()], output, limits=limits)
        assert cleaned == [output]
        assert not output.exists()
        assert (repository["source"] / ".git").is_dir()
    finally:
        if record.exists():
            for key in ("parent", "child"):
                try:
                    os.kill(json.loads(record.read_text())[key], 9)
                except ProcessLookupError:
                    pass
