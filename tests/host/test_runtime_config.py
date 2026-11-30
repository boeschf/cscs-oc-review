"""Check shared runtime staging, web policy, and supplied-reference permissions."""

import json

import pytest

from common.limits import load
from host import runtime_config


@pytest.mark.parametrize("allow_web", [False, True])
def test_stage_stages_policy_without_changing_source(
        config_factory, tmp_path, reference_material, allow_web):
    """Preserve shared settings while applying web policy and reference-specific read access."""
    config = {"model": "fixture/reviewer", "permissions": [
        {"action": "edit", "resource": "*", "effect": "deny"}],
        "agents": {"fixture": {"steps": 2}},
        "providers": {"cscs": {"settings": {"baseURL": "https://fixture.invalid/v1", "apiKey": "unused"}}}}
    source = config_factory(opencode=json.dumps(config).encode(), limits={
        "provider_header_seconds": 1.25, "provider_chunk_seconds": 0.0005,
    })
    before = {path.name: path.read_bytes() for path in source.iterdir()}
    target = tmp_path / "staged"
    runtime_config.stage(source, target, allow_web=allow_web, timing=load(source / "limits.json"),
                         reference_paths=("/references/fixture",))
    staged = json.loads((target / "opencode.json").read_text())
    permissions = staged.pop("permissions")
    provider = staged["providers"]["cscs"]["settings"]
    assert provider.pop("headerTimeout") == 1250
    assert provider.pop("chunkTimeout") == 1
    assert staged == {key: value for key, value in config.items() if key != "permissions"}
    expected = config["permissions"]
    if not allow_web:
        expected = expected + [
            {"action": "websearch", "resource": "*", "effect": "deny"},
            {"action": "webfetch", "resource": "*", "effect": "deny"},
        ]
    expected = expected + [
        {"action": "external_directory", "resource": "/references", "effect": "deny"},
        {"action": "external_directory", "resource": "/references/**", "effect": "deny"},
        {"action": "external_directory", "resource": "/references/fixture", "effect": "allow"},
        {"action": "external_directory", "resource": "/references/fixture/**", "effect": "allow"},
    ]
    assert permissions == expected
    assert json.loads((target / "limits.json").read_text()) == load(source / "limits.json")
    assert (target / "credential-proxy.json").read_bytes() == before["credential-proxy.json"]
    assert {path.name: path.read_bytes() for path in source.iterdir()} == before


@pytest.mark.parametrize("content", [b"{", b"[]", b"{}", b'{"permissions": {}}'])
def test_stage_rejects_invalid_json_or_permissions_shape(config_factory, tmp_path, reference_material, content):
    """Reject invalid JSON or a missing permissions list before creating staged output."""
    source = config_factory(opencode=content)
    target = tmp_path / "staged"
    with pytest.raises(ValueError):
        runtime_config.stage(source, target, allow_web=False, timing=load(source / "limits.json"))
    assert not target.exists()


@pytest.mark.parametrize("value", ["false", None, 0])
def test_stage_requires_a_boolean(config_factory, tmp_path, value):
    """Prevent truthy strings or numeric flags from bypassing the web opt-in contract."""
    source = config_factory()
    target = tmp_path / "staged"
    with pytest.raises(ValueError, match="must be a boolean"):
        runtime_config.stage(source, target, allow_web=value, timing=load(source / "limits.json"))
    assert not target.exists()


@pytest.mark.parametrize("provider", [None, [], "invalid", {"settings": None}, {"settings": []}])
def test_stage_rejects_invalid_provider_settings(config_factory, tmp_path, provider):
    """Reject malformed provider configuration before writing a runtime directory."""
    source = config_factory(opencode=json.dumps({
        "permissions": [], "providers": {"cscs": provider},
    }).encode())
    target = tmp_path / "staged"
    with pytest.raises(ValueError, match="CSCS provider settings"):
        runtime_config.stage(source, target, allow_web=False, timing=load(source / "limits.json"))
    assert not target.exists()


@pytest.mark.parametrize("field", ["headerTimeout", "chunkTimeout"])
def test_provider_timeout_values_have_one_source(config_factory, tmp_path, field):
    """Reject timeout literals in OpenCode configuration instead of silently ignoring them."""
    source = config_factory(opencode=json.dumps({
        "permissions": [], "providers": {"cscs": {"settings": {field: 123}}},
    }).encode())
    target = tmp_path / "staged"
    with pytest.raises(ValueError, match="configure provider timeouts in limits.json"):
        runtime_config.stage(source, target, allow_web=False, timing=load(source / "limits.json"))
    assert not target.exists()


@pytest.mark.parametrize("kind", ["source", "inside", "alias", "existing"])
def test_stage_preserves_inputs_and_existing_outputs(config_factory, tmp_path, kind):
    """Require a fresh destination outside source, including resolved aliases."""
    source = config_factory()
    before = {path.name: path.read_bytes() for path in source.iterdir()}
    target = tmp_path / "staged"
    if kind == "source":
        target = source
    elif kind == "inside":
        target = source / "staged"
    elif kind == "alias":
        target.symlink_to(source, target_is_directory=True)
        target = target / "staged"
    else:
        target.mkdir()
        (target / "keep").write_text("Preserve output.\n")
    with pytest.raises((ValueError, OSError)):
        runtime_config.stage(source, target, allow_web=False, timing=load(source / "limits.json"))
    assert {path.name: path.read_bytes() for path in source.iterdir()} == before
    if kind == "existing":
        assert (target / "keep").read_text() == "Preserve output.\n"
    elif kind != "source":
        assert not target.exists()


def test_stage_rolls_back_owned_partial_output(config_factory, tmp_path, monkeypatch):
    """Clean partial writes while preserving source and neighboring output."""
    from pathlib import Path

    source = config_factory()
    before = {path.name: path.read_bytes() for path in source.iterdir()}
    timing = load(source / "limits.json")
    target = tmp_path / "staged"
    sibling = tmp_path / "keep"
    sibling.write_text("Preserve sibling.\n")
    original = Path.write_text

    def fail(path, *args, **kwargs):
        """Fail the second output write to exercise owned-tree cleanup."""
        if path.parent == target and path.name == "limits.json":
            raise OSError("staged limits write failed")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", fail)
    with pytest.raises(OSError, match="staged limits write failed"):
        runtime_config.stage(source, target, allow_web=False, timing=timing)
    assert not target.exists()
    assert sibling.read_text() == "Preserve sibling.\n"
    assert {path.name: path.read_bytes() for path in source.iterdir()} == before
