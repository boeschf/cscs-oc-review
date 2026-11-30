"""Exercise central Git limits and authentication isolation with native Git."""

import base64
import os
from pathlib import Path
import subprocess

import pytest

import host.git as git_module


@pytest.mark.parametrize("anonymous", [False, True])
def test_native_git_preserves_authentication_boundaries(tmp_path, monkeypatch, anonymous):
    """Keep ambient credentials out of Git and all unrelated secrets out of anonymous transports."""
    token = "private-review-token"
    for name, value in {
        "GH_TOKEN": "ambient-gh-token", "GITHUB_TOKEN": "ambient-github-token",
        "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "credential.helper",
        "GIT_CONFIG_VALUE_0": "ambient-credential-helper", "GIT_SSH_COMMAND": "ambient-ssh",
        "REVIEW_PRIVATE_VALUE": "unrelated-private-value", "HOME": str(tmp_path / "ambient-home"),
    }.items():
        monkeypatch.setenv(name, value)
    calls = []
    real_popen = subprocess.Popen

    def observed_popen(command, **kwargs):
        """Capture actual native Git environment and its live private-home boundary."""
        if anonymous:
            assert Path(kwargs["env"]["HOME"]).is_dir()
        calls.append((command, kwargs))
        return real_popen(command, **kwargs)

    monkeypatch.setattr(git_module.subprocess, "Popen", observed_popen)
    assert git_module.git(tmp_path, "--version", anonymous=anonymous,
                          auth=None if anonymous else token, timeout=2).startswith("git version ")
    command, options = calls[0]
    environment = options["env"]
    assert options["start_new_session"] is True
    assert "GH_TOKEN" not in environment and "GITHUB_TOKEN" not in environment
    assert "GIT_SSH_COMMAND" not in environment
    assert environment["GIT_CONFIG_NOSYSTEM"] == "1"
    assert environment["GIT_CONFIG_GLOBAL"] == os.devnull
    assert environment["GIT_TERMINAL_PROMPT"] == "0"
    assert "credential.helper=" in command and "core.askPass=" in command
    if anonymous:
        assert "REVIEW_PRIVATE_VALUE" not in environment
        assert "GIT_CONFIG_COUNT" not in environment
        assert "GIT_CONFIG_KEY_0" not in environment and "GIT_CONFIG_VALUE_0" not in environment
        assert environment["HOME"] == environment["XDG_CONFIG_HOME"]
        assert not Path(environment["HOME"]).exists()
        assert "http.extraHeader=" in command
    else:
        assert environment["REVIEW_PRIVATE_VALUE"] == "unrelated-private-value"
        assert environment["HOME"] == str(tmp_path / "ambient-home")
        assert environment["GIT_CONFIG_COUNT"] == "1"
        assert environment["GIT_CONFIG_KEY_0"] == "http.https://github.com/.extraheader"
        assert environment["GIT_CONFIG_VALUE_0"] == "AUTHORIZATION: basic " + base64.b64encode(
            ("x-access-token:" + token).encode()).decode()


def test_anonymous_git_rejects_authentication(tmp_path):
    """Reject mixed public and authenticated operation before starting any Git command."""
    with pytest.raises(ValueError, match="anonymous Git must not receive authentication"):
        git_module.git(tmp_path, "--version", anonymous=True, auth="private-token", timeout=1)


def test_native_git_failure_does_not_expose_command_or_stderr(tmp_path):
    """Report a failed native command without disclosing credential-bearing input or Git diagnostics."""
    secret_url = "https://user:private-secret@example.invalid/private.git"
    with pytest.raises(ValueError) as error:
        git_module.git(tmp_path, "rev-parse", "--verify", secret_url, auth="private-token", timeout=2)
    assert str(error.value).startswith("git rev-parse failed (exit ")
    assert "private" not in str(error.value)
    assert "fatal" not in str(error.value)
