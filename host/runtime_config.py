"""Stage trusted runtime files with validated web and reference-directory permissions."""

import json
import math
from pathlib import Path
import shutil

from host.files import remove_owned_tree
from host.settings import REFERENCE_ROOT


WEB_ACTIONS = ("websearch", "webfetch")
PROVIDER_TIMEOUTS = {"headerTimeout": "provider_header_seconds", "chunkTimeout": "provider_chunk_seconds"}


def stage(source, target, *, allow_web, timing, reference_paths=()):
    """Stage runtime files in a fresh directory using one validated timing snapshot.

    OpenCode validates the remaining configuration schema when it loads the files.
    Never overwrite source configuration or a preexisting destination.
    """
    if not isinstance(allow_web, bool):
        raise ValueError("allow_web must be a boolean")
    source = Path(source).resolve(strict=True)
    target = Path(target)
    if target.is_symlink():
        raise ValueError("runtime target must be a fresh directory")
    target = target.resolve()
    if target == source or source in target.parents:
        raise ValueError("runtime target must be outside source configuration")
    config = json.loads((source / "opencode.json").read_text())
    if not isinstance(config, dict) or not isinstance(config.get("permissions"), list):
        raise ValueError("opencode.json must define a global permissions list")
    try:
        provider = config["providers"]["cscs"]["settings"]
    except (KeyError, TypeError) as error:
        raise ValueError("opencode.json must define CSCS provider settings") from error
    if not isinstance(provider, dict):
        raise ValueError("opencode.json must define CSCS provider settings")
    if any(field in provider for field in PROVIDER_TIMEOUTS):
        raise ValueError("configure provider timeouts in limits.json, not opencode.json")
    for field, setting in PROVIDER_TIMEOUTS.items():
        # OpenCode uses milliseconds; keep positive sub-millisecond values from becoming zero.
        provider[field] = math.ceil(timing[setting] * 1000)
    # OpenCode appends agent rules to global rules; CLI tests check the effective policy.
    if not allow_web:
        config["permissions"].extend(
            {"action": action, "resource": "*", "effect": "deny"} for action in WEB_ACTIONS)
    # OpenCode permits external directories by default; deny the reference tree before
    # granting only the configured snapshots. Agent rules still deny all finalizer tools.
    config["permissions"].extend(
        {"action": "external_directory", "resource": resource, "effect": "deny"}
        for resource in (REFERENCE_ROOT, REFERENCE_ROOT + "/**"))
    for path in reference_paths:
        config["permissions"].extend(
            {"action": "external_directory", "resource": resource, "effect": "allow"}
            for resource in (path, path + "/**"))
    target.mkdir(parents=True)
    try:
        (target / "opencode.json").write_text(json.dumps(config) + "\n")
        (target / "limits.json").write_text(json.dumps(timing) + "\n")
        shutil.copyfile(source / "credential-proxy.json", target / "credential-proxy.json")
    except BaseException:
        remove_owned_tree(target)
        raise
