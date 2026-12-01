"""Git operations without inherited configuration or persisted authentication."""

import base64
from contextlib import nullcontext
import os
from pathlib import Path
import signal
import subprocess
import tempfile


def git(checkout, *args, timeout, auth=None, anonymous=False):
    """Run hardened Git; anonymous fetches use a private home and no inherited credentials."""
    if anonymous and auth:
        raise ValueError("anonymous Git must not receive authentication")
    home = tempfile.TemporaryDirectory(prefix="review-git-") if anonymous else nullcontext(None)
    with home as private_home:
        if anonymous:
            environment = {key: os.environ[key] for key in (
                "PATH", "LD_LIBRARY_PATH", "SSL_CERT_FILE", "SSL_CERT_DIR", "CURL_CA_BUNDLE"
            ) if key in os.environ}
            environment.update(HOME=private_home, XDG_CONFIG_HOME=private_home)
        else:
            environment = {key: value for key, value in os.environ.items()
                           if not key.startswith("GIT_") and key not in {"GH_TOKEN", "GITHUB_TOKEN"}}
        environment.update({"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                            "GIT_TERMINAL_PROMPT": "0", "GIT_NO_REPLACE_OBJECTS": "1",
                            "GIT_OPTIONAL_LOCKS": "0"})
        if auth:
            environment.update({"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
                                "GIT_CONFIG_VALUE_0": "AUTHORIZATION: basic " + base64.b64encode(
                                    ("x-access-token:" + auth).encode()).decode()})
        command = ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
                   "-c", "credential.helper=", "-c", "core.askPass=", "-c", "http.followRedirects=false"]
        if anonymous:
            command.extend(["-c", "http.extraHeader="])
        command.extend(["-C", str(checkout), *args])
        with subprocess.Popen(command, env=environment, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, start_new_session=True) as process:
            try:
                stdout, _ = process.communicate(timeout=timeout)
            except BaseException as error:
                # Stop Git transports before propagating timeout or workflow cancellation.
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.communicate()
                if isinstance(error, subprocess.TimeoutExpired):
                    raise ValueError(f"git {args[0]} timed out") from None
                raise
            if process.returncode:
                # Never expose Git stderr: it can include headers or credential-bearing URLs.
                raise ValueError(f"git {args[0]} failed (exit {process.returncode})")
            return stdout.decode("utf-8", errors="replace")


def worktree_root(checkout, *, timeout):
    """Resolve and require the exact worktree root, not a nested directory."""
    checkout = Path(checkout).resolve(strict=True)
    root = Path(git(checkout, "rev-parse", "--show-toplevel", timeout=timeout).strip()).resolve()
    if root != checkout:
        raise ValueError("checkout must be a Git worktree root")
    return checkout
