# Development

## Source layout

| Directory | Responsibility |
| --- | --- |
| `common/` | GitHub transport/pagination, identifiers, relative paths, strict mapping construction, and shared timing validation |
| `host/` | Consumer settings, instruction/context preparation, reference snapshots, container lifecycle, progress, and extraction |
| `tools/` | Caller generation, source/post-release preparation, development reviews, and the rootless Podman adapter |
| `image/` | Container definition, phase runner, entrypoint, and baked reviewer policy |
| `config/` | Trusted model, execution-limit, and credential-proxy configuration |
| `tests/common/` | Shared transport, identifier, timing-schema, and workflow-budget contracts |
| `tests/host/` | Host behavior, runtime staging, and opt-in container/CLI checks; provider fixture in `fixtures/` |
| `tests/tools/` | Caller and release behavior; API recording and errors in `support.py` |
| `tests/runtime/` | Node.js phase-runner scenarios |

Shared code must not import host or release policy.
Release-domain constants belong in `tools/release_contract.py`.
Test fixtures remain under `tests/`; `tests/conftest.py` blocks production urllib clients for every Python suite.
HTTP transport tests explicitly use a guarded loopback fixture.

## Runtime timing policy

Edit [config/limits.json](../config/limits.json) for runtime timing values; all fields use seconds and permit fractional values.
Every field is required and must be a positive finite number; booleans, numeric strings, duplicate keys, and unknown fields are rejected.
Values must remain finite when converted to milliseconds and combined into derived budgets.
These are trusted repository settings, not consumer configuration.

| Field | Meaning |
| --- | --- |
| `inspection_seconds` | Maximum duration of the source-inspection phase. |
| `finalization_seconds` | Maximum duration of the tools-disabled final-response phase. |
| `execution_overhead_seconds` | Additional host execution allowance; also limits proxy startup from the start of runner staging. |
| `termination_grace_seconds` | Wait after SIGTERM before SIGKILL; also bounds host process waits and progress-thread joining. |
| `reference_preparation_seconds` | One monotonic deadline for validating, fetching, checking out, and staging all references; partial-bundle cleanup still runs after expiry. |
| `git_command_seconds` | Timeout for each trusted host Git command; reference commands are also capped by their remaining preparation time. |
| `provider_header_seconds` | Maximum provider wait for response headers. |
| `provider_chunk_seconds` | Maximum gap between provider response chunks, not a total response deadline. |
| `container_command_seconds` | Per-command container-engine timeout; startup commands also respect the proxy startup deadline, while cleanup commands receive a fresh command timeout. |
| `github_request_seconds` | Socket timeout for GitHub API requests and public release-asset downloads, not an aggregate pagination or download deadline. |
| `progress_report_seconds` | Interval between progress summaries, not an execution deadline. |

[common/limits.py](../common/limits.py) validates the schema and calculates host execution and minimum review-job budgets.
The job reserve includes host stopping, progress-thread joining, two resource listings, and at most two removal commands.
Each trusted entry point loads timing policy once and passes explicit values to Git, HTTP, proxy, and progress operations.
Runtime staging rounds provider waits up to whole OpenCode milliseconds and mounts the same limits snapshot for the host and image.
Provider timeout literals in `opencode.json` are rejected.
Timeout or cancellation stops Git's process group before partial snapshots are removed.
GitHub job timeouts remain outer safety ceilings in workflow YAML.
The ordinary CI suite checks that the review ceiling exceeds preparation, execution, stopping, and container-cleanup reserves.
Keep additional headroom for checkouts, dependency setup, and image pulls.

## Phase diagnostics

The image's [phase runner](../image/run-review.mjs) emits terminal markers for inspection and finalization.
Host diagnostics store these records under `phases.inspection` and `phases.final` and print fixed-label summaries in the job log.

| Field | Meaning |
| --- | --- |
| `state` | `end` or `failed`; inspection stopped at a limit can end and continue to finalization with an incomplete-coverage marker. |
| `elapsed_seconds` | Monotonic phase duration, independent of the host's overall execution time. |
| `steps` | Number of model iterations started in that phase, not tool calls. |
| `stop_reason` | `normal_exit`, `time_limit`, `iteration_limit`, `output_limit`, `error`, or `interrupted`. |

`normal_exit` means the CLI exited normally, not that inspection covered every changed area or proved correctness.
Missing or invalid numeric measurements become `null`, invalid stopping causes become `unknown`, and absent terminal markers leave no phase record; the host does not estimate these values from progress reports.
Host-wide deadlines, interruption, and container cleanup failures remain separate from phase stop reasons.
Runtime telemetry changes require an [image rebuild and digest update](releases.md#image-publication); changing host code does not modify the pinned image.

## Input preparation

`python -m host.context inputs` prepares instructions, reference snapshots, context, and runtime configuration after the validated PR checkout.
The command owns a fresh output directory and removes partial results on failure.
Settings stay in memory; reference metadata remains available to the separate launcher.
Component modules expose library functions instead of separate preparation CLIs.

## Local checks

Run from the trusted repository root with Node.js 24 and uv available:

```bash
uv run --python 3.12 --with pytest --with-requirements tools/requirements.txt python -m pytest -q tests
node --test tests/runtime/test-run-review.mjs
bash -n image/entrypoint.sh
```

Ordinary tests use temporary repositories and controlled child processes, require no inference credentials, and skip container and CLI integration checks unless explicitly enabled.
CI also runs actionlint and parses CI YAML and embedded shell, including local composite actions.
Checks, review preparation, and release workflows share [.github/actions/setup-validation-tools/](../.github/actions/setup-validation-tools/), which owns Python/uv setup and optional checksum-verified actionlint installation.
PyYAML is pinned in [tools/requirements.txt](../tools/requirements.txt) for YAML parsing and local checks; Dependabot checks the pin weekly.
Repeated action pins use file-local anchors where possible; Dependabot maintains literal cross-file pins.
Permissions, checkout inputs, and concurrency remain explicit rather than shared through anchors.
Reference tests route validated fixture URLs to local repositories and execute native Git; ordinary tests do not fetch external reference repositories.

## OpenCode permission checks

Set `REVIEW_OPENCODE_BIN` to the absolute path of the OpenCode CLI version declared by `OPENCODE_VERSION` in [image/Containerfile](../image/Containerfile):

```bash
REVIEW_OPENCODE_BIN=/absolute/path/to/opencode uv run --python 3.12 --with pytest --with-requirements tools/requirements.txt python -m pytest -q tests/host/test_opencode_permissions.py
```

The tests resolve each agent's effective web, edit, reference-directory, and finalizer permissions without inference.
They use private home/configuration/data/cache directories and do not forward credentials or discover a CLI on `PATH`.
CI installs and checks the recipe's npm CLI version, then runs only this file; staging unit tests remain in the ordinary suite.
These checks do not verify the digest-pinned production image.

## Deterministic container tests

Use a Linux Docker daemon with working bridge networking:

```bash
REVIEW_CONTAINER_TEST_ENGINE=docker uv run --python 3.12 --with pytest --with-requirements tools/requirements.txt python -m pytest -q tests/host/test_proxy_integration.py
```

The suite reads both image references from the worker YAML and uses fake HTTPS inference and canary keys to check credentials, read-only source/reference mounts, and reference reads.
It needs neither a test repository service nor live inference.
Set `REVIEW_CONTAINER_TEST_IMAGE` to test a locally built reviewer candidate instead of the published pin.

Changes to image inputs require a candidate rebuild before container testing.
See [image publication](releases.md#image-publication) before changing a production pin.

## CSCS-CI development review

After checking that the candidate code is safe to run with the CI secrets, a trusted maintainer posts this comment on the PR:

```text
cscs-ci run dev-review
```

The bootstrap derives the PR number from `CI_COMMIT_REF_NAME`, using CSCS-CI's mirrored ref format `__CSCSCI__pr<number>`, and rejects missing or non-PR refs before runtime setup.
Before inference, the candidate checkout SHA must equal the target PR's current head SHA validated through GitHub's API.
Consumer settings, selected instruction files, and general repository guidance come from the validated PR snapshot, including changes not merged to the default branch.
Host implementation, shared configuration, limits, model, and worker image pins come from the matching candidate checkout.
Production reviews continue to load consumer settings and instructions from the default branch.
Image changes still require a rebuilt image and candidate digest pin; development review does not build an image.

The workflow uses Beverin's x86_64 `mi300` bare-metal runner and rootless Podman.
The CI account needs native `/usr/bin/python3`, subordinate UID/GID mappings, and `slirp4netns`.
The bootstrap, [.cscs/scripts/dev-review.sh](../.cscs/scripts/dev-review.sh), forwards only the selected credentials and CI ref and supplies the derived PR number to the driver, without placing credential values in process arguments.
It installs checksum-pinned AMD64 `crun` and `uv` binaries and a managed Python interpreter.
Public tool downloads have bounded retries and require the pinned SHA-256 before use.
Container storage and tool caches remain private and node-local.
Node-local storage uses tmpfs, so the Slurm memory request must cover filesystem data, including extracted VFS image layers, container copies, and tool caches.
The bootstrap disables container cgroups, maps container UID 1000 to the execution account, and uses pod networking instead of a veth bridge.
Cleanup resets only the job's explicitly configured Podman storage before removing the private workspace; cleanup failure fails the job.
The Slurm allocation does not change phase or provider limits from `config/limits.json`.

The `dev-review/` artifacts contain `review.md` when available, sanitized `diagnostics.json`, provenance/review status in `result.json`, `review.log`, runtime metadata in `runtime.json`, and the setup/cleanup report in `bootstrap.xml`.
`result.json` records repository, PR, candidate/reviewed SHAs, and model/image pins.
Artifacts exclude context, instructions, raw events, provider stderr, proxy configuration, keys, and engine diagnostics; cleanup removes private intermediates.
The pipeline uses no GitHub write credential and publishes no comments; it does not test production GitHub comment authorization or publication.
Secrets stay in the upstream CSCS-CI project; forks need no secret configuration.
Selected candidate host code receives the keys, so run only approved revisions under trusted-maintainer control.
The credential proxy protects the review agent, not against malicious host code.

## Source conventions

Document every retained function, including test helpers and nested callbacks, with its purpose, inputs, or failure contract.
Use concise docstrings for Python and comments or JSDoc for JavaScript.
Write Markdown with one sentence per source line and no redundant or decorative prose.
Do not reformat Markdown under `image/`; it is baked into the runtime image.

Keep source data and modules at mode `0640` and directories at `0750` in the CSCS workspace.
Preserve ownership, group ACLs, and default ACLs; do not grant public access or follow symlinks during normalization.
Module-only Python CLIs are not executable and use `python -m` invocation.
The Containerfile sets runtime asset permissions independently of checkout modes.
Git records executable bits, not these local read/write modes or ACLs.
Exclude `.git`, agent state, caches, environments, private configuration, and generated runtime fixtures from source permission changes.
