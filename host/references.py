"""Fetch public Git references into verified, read-only container snapshots."""

import json
import os
from pathlib import Path
import shutil
import stat
from time import monotonic

from common.identifiers import SHA
from common.serialization import unique_mapping
from host.files import remove_owned_tree
from host.git import git
from host import settings


GIT_OPTIONS = ("-c", "protocol.allow=never", "-c", "protocol.https.allow=always",
               "-c", "submodule.recurse=false", "-c", "filter.lfs.required=false",
               "-c", "filter.lfs.smudge=", "-c", "filter.lfs.process=")


class _Preparation:
    """Carry one preparation deadline through Git and filesystem operations."""

    def __init__(self, limits):
        """Start the shared preparation clock and retain the per-command ceiling."""
        self.deadline = monotonic() + limits["reference_preparation_seconds"]
        self.command_seconds = limits["git_command_seconds"]

    def remaining(self):
        """Fail as soon as the aggregate preparation budget is exhausted."""
        remaining = self.deadline - monotonic()
        if remaining <= 0:
            raise ValueError("reference preparation timed out")
        return remaining

    def git(self, checkout, *args):
        """Bound anonymous Git by both its command ceiling and the remaining budget."""
        timeout = min(self.command_seconds, self.remaining())
        result = git(checkout, *GIT_OPTIONS, *args, anonymous=True, timeout=timeout)
        self.remaining()
        return result


def _revision(checkout, url, requested, preparation):
    """Disambiguate short names without interpreting them as Git expressions."""
    if SHA.fullmatch(requested) or requested.startswith("refs/"):
        return requested
    candidates = {"refs/heads/" + requested, "refs/tags/" + requested}
    advertised = preparation.git(checkout, "ls-remote", "--heads", "--tags", "--", url, *sorted(candidates))
    found = set()
    for line in advertised.splitlines():
        preparation.remaining()
        fields = line.split("\t")
        if len(fields) != 2 or not SHA.fullmatch(fields[0]):
            raise ValueError("invalid reference advertisement")
        if fields[1] in candidates:
            found.add(fields[1])
    if len(found) > 1:
        raise ValueError("ambiguous reference: use refs/heads/ or refs/tags/")
    if not found:
        raise ValueError("reference branch or tag does not exist")
    return found.pop()


def _snapshot(path, preparation):
    """Validate all symlinks and make a completed snapshot readable by container UID 1000."""
    directories = []
    edges = {}
    for current, names, filenames in os.walk(path, followlinks=False):
        preparation.remaining()
        directory = Path(current)
        directories.append(directory)
        edges.setdefault(directory, set())
        for name in names + filenames:
            preparation.remaining()
            child = directory / name
            if name == ".git":
                raise ValueError("Git metadata must not appear in reference snapshots")
            mode = child.lstat().st_mode
            if stat.S_ISLNK(mode):
                target = os.readlink(child)
                if os.path.isabs(target):
                    raise ValueError("absolute reference symlink is not allowed")
                try:
                    resolved = child.resolve(strict=True)
                except (OSError, RuntimeError) as error:
                    raise ValueError("broken or cyclic reference symlink") from error
                # Final resolution alone can hide traversal outside the tree and back in.
                prefix = directory
                for part in Path(target).parts[:-1]:
                    preparation.remaining()
                    prefix /= part
                    confined = prefix.resolve(strict=True)
                    if confined != path and path not in confined.parents:
                        raise ValueError("reference symlink escapes snapshot")
                if resolved != path and path not in resolved.parents:
                    raise ValueError("reference symlink escapes snapshot")
                if resolved.is_dir():
                    edges[directory].add(resolved)
            elif stat.S_ISREG(mode):
                child.chmod(0o555 if mode & 0o111 else 0o444)
            elif stat.S_ISDIR(mode):
                edges[directory].add(child)
            else:
                raise ValueError("unsupported reference file type")
    preparation.remaining()
    _acyclic(edges, preparation)
    for directory in reversed(directories):
        preparation.remaining()
        directory.chmod(0o555)
    preparation.remaining()


def _acyclic(edges, preparation):
    """Reject directory-link cycles without following links during the filesystem walk."""
    complete = set()
    active = set()
    for root in edges:
        preparation.remaining()
        if root in complete:
            continue
        stack = [(root, False)]
        while stack:
            preparation.remaining()
            node, exiting = stack.pop()
            if exiting:
                active.remove(node)
                complete.add(node)
            elif node in active:
                raise ValueError("cyclic reference directory symlink")
            elif node not in complete:
                active.add(node)
                stack.append((node, True))
                stack.extend((child, False) for child in edges.get(node, ()))


def stage(entries, output, *, limits):
    """Stage normalized references as exclusive, shallow, commit-pinned public snapshots."""
    preparation = _Preparation(limits)
    output = Path(output)
    output = output.parent.resolve(strict=True) / output.name
    preparation.remaining()
    output.mkdir()
    try:
        preparation.remaining()
        files = output / "files"
        files.mkdir(mode=0o755)
        metadata = []
        for index, entry in enumerate(entries):
            preparation.remaining()
            checkout = output / f".fetch-{index}"
            checkout.mkdir()
            preparation.git(checkout, "init", "--template=", "--quiet")
            revision = _revision(checkout, entry["url"], entry["ref"], preparation)
            preparation.git(checkout, "fetch", "--depth=1", "--no-tags", "--no-recurse-submodules",
                            "--", entry["url"], revision)
            commit = preparation.git(checkout, "rev-parse", "--verify", "FETCH_HEAD^{commit}").strip()
            if not SHA.fullmatch(commit):
                raise ValueError("reference did not resolve to a commit")
            if SHA.fullmatch(entry["ref"]) and commit != entry["ref"]:
                raise ValueError("fetched reference commit does not match requested SHA")
            preparation.git(checkout, "checkout", "--quiet", "--detach", "--force", commit)
            if preparation.git(checkout, "rev-parse", "--verify", "HEAD").strip() != commit:
                raise ValueError("reference checkout commit mismatch")
            shutil.rmtree(checkout / ".git")
            preparation.remaining()
            destination = files / entry["mount-path"].removeprefix(settings.REFERENCE_ROOT + "/")
            destination.parent.mkdir(parents=True, exist_ok=True)
            checkout.rename(destination)
            # Moving a directory updates its parent entry; seal it only at its final location.
            _snapshot(destination, preparation)
            metadata.append({**entry, "commit": commit})
        # Intermediate mount directories also need traversal access under a restrictive umask.
        for current, _, _ in os.walk(files, followlinks=False):
            preparation.remaining()
            Path(current).chmod(0o555)
        preparation.remaining()
        (output / "metadata.json").write_text(json.dumps(metadata) + "\n", encoding="utf-8")
        (output / "metadata.json").chmod(0o444)
        output.chmod(0o755)
        preparation.remaining()
        return metadata
    except BaseException:
        remove_owned_tree(output)
        raise


def load(bundle):
    """Validate bundle metadata and directory boundaries without rescanning snapshot contents."""
    bundle = Path(bundle)
    if bundle.is_symlink() or not bundle.is_dir():
        raise ValueError("reference bundle must be a directory, not a symlink")
    root = bundle.resolve(strict=True)
    files = root / "files"
    if files.is_symlink() or not files.is_dir():
        raise ValueError("reference bundle files must be a directory, not a symlink")
    metadata_path = root / "metadata.json"
    if metadata_path.is_symlink() or not metadata_path.is_file():
        raise ValueError("reference metadata must be a regular file")
    document = json.loads(metadata_path.read_text(encoding="utf-8"), object_pairs_hook=unique_mapping)
    if not isinstance(document, list):
        raise ValueError("reference metadata must be a list")
    entries = []
    for record in document:
        settings.require_mapping(record, {"url", "ref", "commit", "mount-path"}, "reference metadata")
        if set(record) != {"url", "ref", "commit", "mount-path"}:
            raise ValueError("reference metadata is incomplete")
        if not isinstance(record["commit"], str) or not SHA.fullmatch(record["commit"]):
            raise ValueError("reference metadata requires a verified commit SHA")
        entries.append({key: record[key] for key in ("url", "ref", "mount-path")})
    normalized = settings.normalize_references(entries)
    for entry, record in zip(normalized, document):
        if SHA.fullmatch(entry["ref"]) and entry["ref"] != record["commit"]:
            raise ValueError("reference metadata commit does not match requested SHA")
        destination = files / entry["mount-path"].removeprefix(settings.REFERENCE_ROOT + "/")
        # Check every mount ancestor without traversing the snapshot's file tree.
        current = files
        for part in destination.relative_to(files).parts:
            current /= part
            if current.is_symlink() or not current.is_dir():
                raise ValueError("reference snapshot must be a confined directory")
    return [{**entry, "commit": record["commit"]} for entry, record in zip(normalized, document)]


def _display(value):
    """Escape inline Markdown so repository-controlled display strings remain factual text."""
    return "".join("\\" + character if character in "\\`*_{}[]<>()!|" else character for character in value)


def describe(entries):
    """Describe supplied reference provenance without treating it as review instructions."""
    if not entries:
        return ""
    lines = ["## Supplied reference material", ""]
    for entry in entries:
        lines.append(f"- URL: {_display(entry['url'])}; requested ref: {_display(entry['ref'])}; "
                     f"verified commit: {_display(entry['commit'])}; container path: {_display(entry['mount-path'])}.")
    return "\n".join(lines) + "\n"
