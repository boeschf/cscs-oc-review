"""Read and validate caller-owned review settings from the trusted default branch."""

from pathlib import Path, PurePosixPath
import re
from urllib.parse import unquote, urlsplit

from common.identifiers import SHA
from common.paths import relative_path
from common.serialization import unique_mapping
from host.files import read_text


DEFAULT_PATH = ".github/cscs-review-config.yml"
# Fixed container root; host bundles keep snapshot files in a separate directory.
REFERENCE_ROOT = "/references"
SAFE_COMPONENT = re.compile(r"[A-Za-z0-9._-]+\Z")


def require_mapping(value, fields, kind):
    """Require an object containing only the named string keys."""
    if not isinstance(value, dict) or any(not isinstance(key, str) or key not in fields for key in value):
        raise ValueError(f"invalid {kind}: expected a mapping with only {', '.join(sorted(fields))}")
    return value


def _url(value):
    """Require an anonymous HTTPS URL without hidden request components."""
    if (not isinstance(value, str) or not value or not value.isprintable() or "\\" in value
            or any(character.isspace() for character in value)
            or "?" in value or "#" in value):
        raise ValueError("reference url must be anonymous HTTPS without query or fragment")
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError as error:
        raise ValueError("invalid reference url") from error
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or (port is not None and not 1 <= port <= 65535)):
        raise ValueError("reference url must be anonymous HTTPS without credentials")
    if any(ord(character) < 32 or ord(character) == 127 for character in unquote(value)):
        raise ValueError("invalid reference url control character")
    return parsed


def _ref(value):
    """Accept commit IDs or literal branch/tag names, never Git revision expressions."""
    if not isinstance(value, str) or not value:
        raise ValueError("reference ref must be a nonempty string")
    if SHA.fullmatch(value):
        return value
    if re.fullmatch(r"[0-9A-Fa-f]{40}", value):
        raise ValueError("commit ref must be a lowercase full SHA")
    name = value
    if value.startswith("refs/"):
        if value.startswith("refs/heads/"):
            name = value[len("refs/heads/"):]
        elif value.startswith("refs/tags/"):
            name = value[len("refs/tags/"):]
        else:
            raise ValueError("reference ref must name a branch or tag")
    if (not name or not name.isprintable() or name == "@" or name.startswith("-") or ".." in name or "@{" in name
            or re.search(r"[\s\x00-\x20\x7f~^:?*\[\\]", name)
            or any(not part or part.startswith(".") or part.endswith((".", ".lock")) for part in name.split("/"))):
        raise ValueError("invalid reference ref")
    return value


def _mount(value):
    """Require a canonical, portable absolute descendant of /references."""
    if not isinstance(value, str) or not value.startswith(REFERENCE_ROOT + "/"):
        raise ValueError("mount-path must be a strict descendant of /references")
    parts = value.split("/")[1:]
    if any(part in {".", ".."} or not SAFE_COMPONENT.fullmatch(part) for part in parts):
        raise ValueError("invalid reference mount-path")
    return value


def normalize_references(value):
    """Normalize reference records and reject overlapping container destinations."""
    if not isinstance(value, list):
        raise ValueError("references must be a list")
    result = []
    destinations = []
    for entry in value:
        require_mapping(entry, {"url", "ref", "mount-path"}, "reference")
        if not {"url", "ref"} <= entry.keys():
            raise ValueError("reference requires url and ref")
        parsed = _url(entry["url"])
        revision = _ref(entry["ref"])
        if "mount-path" in entry:
            destination = _mount(entry["mount-path"])
        else:
            path = unquote(parsed.path).rstrip("/").removesuffix(".git")
            destination = _mount(REFERENCE_ROOT + "/" + parsed.hostname + path)
        path = PurePosixPath(destination)
        if any(path == other or path in other.parents or other in path.parents for other in destinations):
            raise ValueError("reference mount-path destinations overlap")
        destinations.append(path)
        result.append({"url": entry["url"], "ref": revision, "mount-path": destination})
    return result


def normalize(document):
    """Return the complete normalized settings object from a strict configuration mapping."""
    require_mapping(document, {"allow-web", "instructions-path", "references"}, "review settings")
    allow_web = document.get("allow-web", False)
    if not isinstance(allow_web, bool):
        raise ValueError("allow-web must be a boolean")
    instructions = document.get("instructions-path", "")
    if not isinstance(instructions, str):
        raise ValueError("instructions-path must be a string")
    if instructions:
        instructions = relative_path(instructions, field="instructions-path")
        if Path(instructions).suffix.lower() != ".md":
            raise ValueError("instructions-path must select a Markdown file")
    return {"allow-web": allow_web, "instructions-path": instructions,
            "references": normalize_references(document.get("references", []))}


def load(checkout, config_path=""):
    """Read the optional default or required explicit YAML config from a confined checkout."""
    if not isinstance(config_path, str):
        raise ValueError("config-path must be a string")
    loaded = read_text(checkout, config_path or DEFAULT_PATH,
                       required=bool(config_path), kind="review configuration")
    if loaded is None:
        return normalize({})
    # Authorization-only imports must not need the workflow's YAML dependency.
    import yaml

    class UniqueLoader(yaml.SafeLoader):
        """Reject YAML duplicate keys, including duplicates introduced by merge keys."""

        def construct_mapping(self, node, deep=False):
            """Construct one mapping and reject nonstring or duplicate keys."""
            if not isinstance(node, yaml.MappingNode):
                raise ValueError("review settings must be a mapping")
            self.flatten_mapping(node)
            return unique_mapping((self.construct_object(key, deep=deep),
                                   self.construct_object(value, deep=deep))
                                  for key, value in node.value)

    try:
        document = yaml.load(loaded[1], Loader=UniqueLoader)
    except yaml.YAMLError as error:
        raise ValueError(f"invalid review configuration YAML: {error}") from error
    return normalize(document)
