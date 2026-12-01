"""Check strict consumer configuration and trusted file selection without network access."""

import builtins
import subprocess
import sys

import pytest

from host import settings
from tests.host.helpers import TRUSTED_ROOT


URL = "https://github.com/example/library.git"
DEFAULTS = {"allow-web": False, "instructions-path": "", "references": []}


def configuration(tmp_path, content, name=settings.DEFAULT_PATH):
    """Write a consumer configuration at its selected checkout-relative path."""
    checkout = tmp_path / "consumer"
    checkout.mkdir(exist_ok=True)
    path = checkout / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return checkout


def test_normalize_defaults_and_complete_records():
    """Expand explicit empty settings and derive a stable default reference destination."""
    assert settings.normalize({}) == DEFAULTS
    document = {"allow-web": True, "instructions-path": "docs/review.md", "references": [
        {"url": URL, "ref": "release/v1"}]}
    assert settings.normalize(document) == {**document, "references": [
        {"url": URL, "ref": "release/v1", "mount-path": "/references/github.com/example/library"}]}
    assert "mount-path" not in document["references"][0]


@pytest.mark.parametrize("document", [
    None, [], "", True, {"unknown": True}, {1: True},
    {"allow-web": "true"}, {"allow-web": 1}, {"allow-web": None},
    {"instructions-path": None}, {"instructions-path": []},
    {"instructions-path": "/review.md"}, {"instructions-path": "../review.md"},
    {"instructions-path": "docs/../review.md"}, {"instructions-path": "review.txt"},
    {"instructions-path": "review\n.md"}, {"references": None}, {"references": {}},
])
def test_rejects_invalid_settings(document):
    """Reject unknown fields, coercible booleans, unsafe paths, and nonmapping documents."""
    with pytest.raises(ValueError):
        settings.normalize(document)


@pytest.mark.parametrize("entry", [
    None, [], {}, {"url": URL}, {"ref": "main"},
    {"url": URL, "ref": "main", "unknown": True},
    {"url": URL, "ref": "main", "mount-path": None},
])
def test_rejects_invalid_reference_records(entry):
    """Require exact reference record fields instead of accepting partial declarations."""
    with pytest.raises(ValueError):
        settings.normalize({"references": [entry]})


@pytest.mark.parametrize("url", [
    "http://github.com/example/repo", "ssh://github.com/example/repo", "file:///tmp/repo",
    "https://user@github.com/example/repo", "https://user:secret@github.com/example/repo",
    "https:///example/repo", "https://github.com:bad/example/repo",
    "https://github.com:0/example/repo", "https://github.com/example/repo?token=x",
    "https://github.com/example/repo?", "https://github.com/example/repo#fragment",
    "https://github.com/example/repo#", "https://github.com/example/\nrepo",
    "https://github.com/example/repo%0a", "https://github.com/example/repo%7f",
    "https://github.com\\@evil.invalid/repo", "https://github.com/example/a b", None,
])
def test_rejects_nonanonymous_or_malformed_urls(url):
    """Reject credentials, alternate transports, hidden URL components, and controls."""
    with pytest.raises(ValueError):
        settings.normalize({"references": [{"url": url, "ref": "main", "mount-path": "/references/repo"}]})


@pytest.mark.parametrize("ref", [
    "main", "release/v1.2", "v1.2.3", "refs/heads/main", "refs/tags/v1.2.3", "a" * 40,
])
def test_accepts_literal_refs(ref):
    """Accept full lowercase SHAs and both short and qualified branch/tag names."""
    result = settings.normalize({"references": [{"url": URL, "ref": ref}]})
    assert result["references"][0]["ref"] == ref


@pytest.mark.parametrize("ref", [
    None, 123, "", "A" * 40, "HEAD~1", "main^", "main^{commit}", "main:path", "main..other",
    "main@{1}", "-main", "refs/pull/1/head", "refs/heads/", "a//b", "/main", "main/",
    "main.lock", ".hidden", "a/.hidden", "a.", "a b", "a\nb", "a\\b", "a[0]", "*", "@",
])
def test_rejects_git_revision_expressions(ref):
    """Reject revision operators, invalid ref components, and unsupported namespaces."""
    with pytest.raises(ValueError):
        settings.normalize({"references": [{"url": URL, "ref": ref}]})


@pytest.mark.parametrize("mount", [
    "", "/references", "/references/", "/other/repo", "references/repo", "/references2/repo",
    "/references/../escape", "/references/./repo", "/references/a//b", "/references/a/",
    "/references/a\\b", "/references/a\nb", "/references/a b",
])
def test_rejects_unsafe_mount_paths(mount):
    """Require canonical, portable POSIX paths strictly below /references."""
    with pytest.raises(ValueError):
        settings.normalize({"references": [{"url": URL, "ref": "main", "mount-path": mount}]})


@pytest.mark.parametrize("paths", [
    ("/references/repo", "/references/repo"),
    ("/references/repo", "/references/repo/nested"),
    ("/references/repo/nested", "/references/repo"),
])
def test_rejects_duplicate_and_nested_mount_paths(paths):
    """Prevent mount collisions independently of declaration order."""
    with pytest.raises(ValueError, match="overlap"):
        settings.normalize({"references": [{"url": URL, "ref": "main", "mount-path": path} for path in paths]})


def test_sibling_mounts_and_explicit_destination():
    """Allow sibling mounts; require an explicit portable destination for a decoded space in the URL path."""
    entries = [{"url": URL, "ref": "main", "mount-path": path}
               for path in ("/references/repo", "/references/repository")]
    assert settings.normalize({"references": entries})["references"] == entries
    entry = {"url": "https://example.invalid/a%20b.git", "ref": "main", "mount-path": "/references/custom"}
    assert settings.normalize({"references": [entry]})["references"] == [entry]
    with pytest.raises(ValueError):
        settings.normalize({"references": [{"url": entry["url"], "ref": entry["ref"]}]})
    with pytest.raises(ValueError):
        settings.normalize({"references": [{"url": "https://example.invalid/../repo.git", "ref": "main"}]})


def test_optional_default_and_explicit_required_config(tmp_path):
    """Only an absent implicit default selects defaults; explicit missing paths fail."""
    assert settings.load(tmp_path) == DEFAULTS
    with pytest.raises(ValueError, match="missing"):
        settings.load(tmp_path, settings.DEFAULT_PATH)
    checkout = configuration(tmp_path, "{}\n")
    assert settings.load(checkout) == DEFAULTS
    configuration(tmp_path, "allow-web: true\ninstructions-path: docs/review.md\n", "custom.yml")
    assert settings.load(checkout, "custom.yml") == {**DEFAULTS, "allow-web": True, "instructions-path": "docs/review.md"}


@pytest.mark.parametrize("content", [
    "", "# empty document\n", "null\n", "[]\n", "allow-web: [\n",
    "allow-web: true\nallow-web: false\n",
    "references:\n  - url: https://example.invalid/repo.git\n    ref: main\n    ref: other\n",
    "allow-web: 'true'\n", "unknown: value\n", "? [a, b]\n: value\n",
])
def test_yaml_rejects_empty_invalid_and_duplicate_documents(tmp_path, content):
    """Reject invalid YAML shape and duplicate keys before defaults can hide mistakes."""
    checkout = configuration(tmp_path, content)
    with pytest.raises(ValueError):
        settings.load(checkout)


def test_config_file_confinement_and_utf8(tmp_path):
    """Apply the shared reader's confined regular-file and UTF-8 policy to settings."""
    checkout = configuration(tmp_path, "{}\n")
    path = checkout / settings.DEFAULT_PATH
    path.unlink()
    outside = tmp_path / "outside.yml"
    outside.write_text("{}\n")
    path.symlink_to(outside)
    with pytest.raises(ValueError):
        settings.load(checkout)
    path.unlink()
    path.symlink_to("missing.yml")
    with pytest.raises(ValueError):
        settings.load(checkout)
    path.unlink()
    path.write_bytes(b"\xff")
    with pytest.raises(ValueError, match="UTF-8"):
        settings.load(checkout)
    path.unlink()
    path.mkdir()
    with pytest.raises(ValueError, match="regular"):
        settings.load(checkout)


def test_missing_default_and_authorization_imports_do_not_require_yaml(tmp_path, monkeypatch):
    """Keep absent-default loading and authorization imports independent of PyYAML."""
    original = builtins.__import__

    def without_yaml(name, *args, **kwargs):
        """Reject YAML imports while preserving standard-library dependency loading."""
        if name == "yaml" or name.startswith("yaml."):
            raise AssertionError("unexpected YAML dependency")
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", without_yaml)
    assert settings.load(tmp_path) == DEFAULTS
    code = "import sys; sys.modules['yaml'] = None; import host.settings, host.references, host.context"
    subprocess.run([sys.executable, "-c", code], cwd=TRUSTED_ROOT, check=True, capture_output=True)
