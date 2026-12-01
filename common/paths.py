"""Validate checkout-relative paths without consulting the filesystem."""

from pathlib import Path


def relative_path(value, *, field="path"):
    """Require a printable relative path without parent traversal; preserve literal filenames."""
    if (not isinstance(value, str) or not value or not value.isprintable()
            or Path(value).is_absolute() or ".." in Path(value).parts):
        raise ValueError(f"{field} must be printable and checkout-relative without parent traversal")
    return value
