"""Read explicitly selected UTF-8 files confined to a trusted checkout."""

import json
from pathlib import Path
import shutil
import stat

from common.paths import relative_path


def read_text(checkout, relative, *, required, kind):
    """Read a regular UTF-8 source; reject escaping/broken links even for optional files."""
    checkout = Path(checkout).resolve(strict=True)
    relative_path(relative, field=f"{kind} path")
    label = json.dumps(relative, ensure_ascii=False)
    source = checkout / relative
    try:
        try:
            source.lstat()
        except FileNotFoundError:
            parent = source.parent
            while parent != checkout:
                try:
                    parent.lstat()
                except FileNotFoundError:
                    parent = parent.parent
                    continue
                resolved = parent.resolve(strict=True)
                if resolved != checkout and checkout not in resolved.parents:
                    raise ValueError(f"{kind} source {label} must resolve inside the checkout")
                break
            if required:
                raise ValueError(f"required {kind} source {label} is missing")
            print(f"Consumer {kind} source {label} missing; skipping.")
            return None
        source = source.resolve(strict=True)
        if checkout not in source.parents:
            raise ValueError(f"{kind} source {label} must resolve inside the checkout")
        if not stat.S_ISREG(source.stat().st_mode):
            raise ValueError(f"{kind} source {label} must be a regular file")
        content = source.read_bytes()
    except (OSError, RuntimeError) as error:
        raise ValueError(f"{kind} source {label} could not be read or resolved") from error
    try:
        content = content.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ValueError(f"{kind} source {label} must be UTF-8") from error
    print(f"Loaded consumer {kind} source {label}.")
    return source, content


def remove_owned_tree(path):
    """Remove a directory created by this operation, including read-only descendants."""
    for directory, _, _ in Path(path).walk(follow_symlinks=False):
        directory.chmod(0o700)
    shutil.rmtree(path)
