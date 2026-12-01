"""Run the reviewer's Docker-style engine commands through native rootless Podman.

Invoke with ``python -m tools.podman ARGS...`` from the repository root.
The caller provides private Podman configuration and OPENCODE_REVIEW_IMAGE for pod
infra. OPENCODE_REVIEW_ENGINE_LOG optionally retains commands and stderr; real
reviews must keep this file private because model output can contain credentials.
"""

import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys


# Separate-value flags used by the reviewer; stop translating at the image.
_RUN_VALUES = {
    "--name", "--label", "--volume", "--entrypoint", "--env", "--workdir",
    "--tmpfs", "--cap-drop", "--security-opt", "--pull", "--hostname",
    "--add-host", "--mount", "-e", "-v", "-w", "-l",
}


def _record(path, command):
    """Append the engine command without mixing it into stdout."""
    if path is not None:
        with path.open("a", encoding="utf-8") as log:
            log.write(f"$ {shlex.join(command)}\n")


def _run_arguments(arguments):
    """Join the per-review pod and normalize its mapped user, preserving image args."""
    translated = ["run"]
    index = 1
    while index < len(arguments):
        argument = arguments[index]
        if argument == "--" or not argument.startswith("-"):
            translated.extend(arguments[index:])
            break
        option, separator, value = argument.partition("=")
        # Consume and drop --network-alias; pod creation supplies credential-proxy on loopback.
        if option in {"--network", "--network-alias", "--user"}:
            if not separator:
                index += 1
                if index == len(arguments):
                    raise ValueError(f"{option} requires a value")
                value = arguments[index]
            if option == "--network":
                translated.extend(["--pod", value])
            elif option == "--user":
                # keep-id maps the real host owner to the reviewer's required UID.
                translated.append("--user=1000:1000")
        else:
            translated.append(argument)
            if not separator and option in _RUN_VALUES:
                index += 1
                if index == len(arguments):
                    raise ValueError(f"{option} requires a value")
                translated.append(arguments[index])
        index += 1
    return translated


def _removal_commands(engine, arguments, log):
    """Remove selected infra containers via their owning pods, not unrelated pods."""
    if any(value.startswith("-") and value not in {"--force", "-f"}
           for value in arguments[1:]):
        return [arguments]
    identifiers = [value for value in arguments[1:] if not value.startswith("-")]
    if not identifiers:
        return [arguments]
    inspect = [engine, "container", "inspect", *identifiers]
    _record(log, inspect)
    containers = json.loads(subprocess.run(
        inspect, check=True, stdout=subprocess.PIPE, text=True,
    ).stdout)
    pods = sorted({container["Pod"] for container in containers if container["IsInfra"]})
    if not pods:
        return [arguments]
    if "" in pods:
        raise ValueError("selected infra container has no owning pod")
    remaining = [container["Id"] for container in containers if container["Pod"] not in pods]
    commands = [["pod", "rm", "--force", *pods]]
    if remaining:
        flags = [value for value in arguments[1:] if value.startswith("-")]
        commands.append(["rm", *flags, *remaining])
    return commands


def _commands(engine, arguments, log):
    """Translate the review runtime's isolated network into a rootless Podman pod."""
    if arguments[:2] == ["network", "create"]:
        image = os.environ.get("OPENCODE_REVIEW_IMAGE")
        if not image:
            raise ValueError("OPENCODE_REVIEW_IMAGE is required for pod creation")
        if len(arguments) < 3 or arguments[-1].startswith("-"):
            raise ValueError("network create requires a final network name")
        return [[
            "pod", "create", "--name", arguments[-1], "--network=slirp4netns",
            "--userns=keep-id:uid=1000,gid=1000", "--share=net", "--share-parent=false",
            f"--infra-image={image}", "--infra-command=/bin/sleep infinity",
            "--add-host=credential-proxy:127.0.0.1",
            *arguments[2:-1],
        ]]
    if arguments[:2] == ["network", "ls"]:
        return [["pod", "ps", *arguments[2:]]]
    if arguments[:2] == ["network", "rm"]:
        return [["pod", "rm", "--force", *arguments[2:]]]
    if arguments[:1] == ["run"]:
        return [_run_arguments(arguments)]
    if arguments[:1] == ["rm"]:
        return _removal_commands(engine, arguments, log)
    return [arguments]


def main():
    """Find native Podman and preserve its exit status, streams and timeout PID."""
    log = None
    try:
        engine = shutil.which("podman")
        if engine is None:
            raise ValueError("native podman executable not found on PATH")
        if location := os.environ.get("OPENCODE_REVIEW_ENGINE_LOG"):
            log = Path(location)
            # Keep Podman's PID unchanged so caller timeouts stop the engine itself.
            with log.open("ab") as output:
                os.dup2(output.fileno(), 2)
        commands = _commands(engine, sys.argv[1:], log)
        for arguments in commands[:-1]:
            command = [engine, *arguments]
            _record(log, command)
            subprocess.run(command, check=True)
        command = [engine, *commands[-1]]
        _record(log, command)
        os.execv(engine, command)
    except subprocess.CalledProcessError as error:
        print(f"podman adapter: {shlex.join(error.cmd)} exited {error.returncode}", file=sys.stderr)
        return error.returncode if error.returncode > 0 else 128 - error.returncode
    except (OSError, ValueError) as error:
        print(f"podman adapter: {error}", file=sys.stderr)
        return 125


if __name__ == "__main__":
    sys.exit(main())
