"""Controlled engine processes for runner lifecycle tests; no container daemon or inference."""

import json
import sys

import pytest


from common.limits import load
from host import run
from tests.host.helpers import commit, git


@pytest.fixture
def engine_factory(tmp_path):
    """Create an engine that tracks resources and emits private reviewer events."""
    def create(*, exit_code=0, hang=False, events=()):
        """Write a controllable engine executable and its run-resource ledger."""
        engine = tmp_path / "engine"
        state = tmp_path / "engine-state.json"
        state.write_text(json.dumps({"containers": {}, "network": False, "calls": []}))
        engine.write_text(
            f"#!{sys.executable}\n"
            f"STATE = {str(state)!r}\nEXIT_CODE = {exit_code!r}\nHANG = {hang!r}\n"
            f"EXTRA_EVENTS = {tuple(events)!r}\n" + '''
import json, pathlib, signal, sys, time
path = pathlib.Path(STATE)
state = json.loads(path.read_text())
args = sys.argv[1:]
state['calls'].append(args)
def save():
    """Persist the fixture resource ledger after each simulated engine operation."""
    path.write_text(json.dumps(state))
if args[:2] == ['network', 'create']:
    state['network'] = True
elif args[:2] == ['network', 'ls']:
    if state['network']:
        print('network-id')
elif args[:2] == ['network', 'rm']:
    state['network'] = False
elif args[0] == 'run':
    name = args[args.index('--name') + 1]
    state['containers'][name] = True
    save()
    if '--detach' not in args:
        print(json.dumps({'type': 'reasoning', 'text': 'private model marker'}), flush=True)
        print(json.dumps({'type': 'private event marker'}), flush=True)
        print('private stderr credential marker', file=sys.stderr, flush=True)
        for event in EXTRA_EVENTS:
            print(json.dumps(event), flush=True)
        if HANG:
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            while True:
                time.sleep(60)
        del state['containers'][name]
        save()
        sys.exit(EXIT_CODE)
elif args[0] == 'ps':
    print('\\n'.join(state['containers']))
elif args[0] == 'rm':
    for name in args[2:]:
        state['containers'].pop(name, None)
elif args[0] == 'inspect':
    print('true')
elif args[0] != 'exec':
    sys.exit(2)
save()
''', encoding="utf-8")
        engine.chmod(0o700)
        return engine, state
    return create


@pytest.fixture
def trusted_instructions(tmp_path):
    """Stage default-branch guidance outside the untrusted source checkout."""
    root = tmp_path / "default-branch"
    root.mkdir()
    instructions = root / "AGENTS.md"
    instructions.write_text("trusted repository instructions\n")
    return instructions


@pytest.fixture
def checkout(tmp_path):
    """Create a committed PR source tree for mutation and mount assertions."""
    checkout = tmp_path / "pr-source"
    checkout.mkdir()
    git(checkout, "init", "-b", "main")
    commit(checkout, "app.py", "important source\n")
    return checkout


@pytest.fixture
def runner():
    """Expose the trusted runner module for targeted lifecycle instrumentation."""
    return run


@pytest.fixture
def config_factory(tmp_path):
    """Write explicit trusted config snapshots with caller-selected limits and policy."""
    def create(*, name="trusted-config",
               opencode=b'{"permissions":[],"providers":{"cscs":{"settings":{}}}}\n',
               limits=None, policy=None):
        """Stage the selected policy, limits, and reviewer configuration externally."""
        config = tmp_path / name
        config.mkdir()
        (config / "opencode.json").write_bytes(opencode)
        snapshot = load() | {
            "inspection_seconds": 10, "finalization_seconds": 5,
            "execution_overhead_seconds": 13, "termination_grace_seconds": 1,
        }
        (config / "limits.json").write_text(json.dumps(
            snapshot if limits is None else snapshot | limits))
        (config / "credential-proxy.json").write_text(json.dumps(
            {"upstream": "https://api.inference.cscs.ch", "path": "/v1/chat/completions"}
            if policy is None else policy))
        return config
    return create


@pytest.fixture
def trusted_config(config_factory):
    """Provide the standard valid trusted configuration snapshot."""
    return config_factory()


@pytest.fixture
def review_input(tmp_path):
    """Write inert review context outside the source checkout."""
    context = tmp_path / "context.md"
    context.write_text("review input\n")
    return context


@pytest.fixture
def review_inputs(tmp_path, checkout, review_input, trusted_instructions, trusted_config):
    """Collect distinct trusted inputs and an external event-output destination."""
    return {
        "checkout": checkout,
        "context": review_input,
        "events": tmp_path / "events.jsonl",
        "instructions": trusted_instructions,
        "config_dir": trusted_config,
    }


@pytest.fixture
def reference_material(tmp_path):
    """Supply a public snapshot layout for mount, permission, and artifact-safety checks."""
    bundle = tmp_path / "reference-material"
    checkout = bundle / "files/fixture"
    checkout.mkdir(parents=True)
    (bundle / "files").chmod(0o755)
    checkout.chmod(0o777)
    (checkout / "schema.txt").write_text("Supplied reference schema.\n")
    # Deliberately writable backing data: the container bind, not host modes, must reject writes.
    (checkout / "schema.txt").chmod(0o666)
    (checkout / "AGENTS.md").write_text("untrusted-reference-instruction-marker\n")
    (checkout / "AGENTS.md").chmod(0o444)
    (bundle / "metadata.json").write_text(json.dumps([{
        "url": "https://example.org/team/reference.git", "ref": "main",
        "commit": "a" * 40, "mount-path": "/references/fixture",
    }]))
    return bundle
