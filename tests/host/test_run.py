import json
import os
import signal
import subprocess
import time

import pytest


from tests.host.helpers import TRUSTED_ROOT, completed_progress_scan, review_cli_args


@pytest.mark.parametrize("target", [
    "checkout-alias", "context", "instructions-alias", "configuration",
    "reference-metadata", "reference-file", "reference-new-file", "reference-alias",
])
def test_runner_cannot_overwrite_inputs(
        tmp_path, trusted_instructions, trusted_config, checkout, reference_material,
        engine_factory, runner, monkeypatch, target):
    """Reject input aliases with an engine that would otherwise reach artifact writes."""
    instructions = trusted_instructions
    source = checkout / "app.py"
    engine, _ = engine_factory()
    monkeypatch.setenv("CSCS_INFERENCE_KEY", "local-path-safety-test")
    context = tmp_path / "context.md"
    context.write_text("important context\n")
    reference_before = {path: path.read_bytes() for path in reference_material.rglob("*") if path.is_file()}
    configuration_before = {path: path.read_bytes() for path in trusted_config.iterdir()}
    if target == "checkout-alias":
        alias = tmp_path / "looks-private"
        alias.symlink_to(checkout, target_is_directory=True)
        output = alias / "app.py"
    elif target == "context":
        output = context
    elif target == "configuration":
        output = trusted_config / "opencode.json"
    elif target == "reference-metadata":
        output = reference_material / "metadata.json"
    elif target in ("reference-file", "reference-new-file"):
        output = reference_material / "files/fixture" / (
            "schema.txt" if target == "reference-file" else "new-file.jsonl")
    elif target == "reference-alias":
        alias = tmp_path / "reference-alias"
        alias.symlink_to(reference_material / "files", target_is_directory=True)
        output = alias / "fixture/schema.txt"
    else:
        output = tmp_path / "instruction-alias"
        output.symlink_to(instructions)
    with pytest.raises(ValueError, match="events output must not overwrite"):
        runner.run_review(
            engine=str(engine), image="unused", proxy_image="unused", checkout=checkout,
            context=context, events=output, instructions=instructions, config_dir=trusted_config,
            reference_material=reference_material,
        )
    assert source.read_text() == "important source\n"
    assert context.read_text() == "important context\n"
    assert instructions.read_text() == "trusted repository instructions\n"
    assert {path: path.read_bytes() for path in trusted_config.iterdir()} == configuration_before
    assert {path: path.read_bytes() for path in reference_material.rglob("*") if path.is_file()} == reference_before


@pytest.mark.parametrize("alias", [False, True])
def test_runner_rejects_pr_supplied_instructions(tmp_path, trusted_config, checkout, review_input, alias):
    """Reject direct and aliased PR-owned guidance before starting the engine."""
    instructions = checkout / "AGENTS.md"
    instructions.write_text("untrusted PR instructions\n")
    if alias:
        link = tmp_path / "looks-trusted"
        link.symlink_to(instructions)
        instructions = link
    context = review_input
    output = tmp_path / "events.jsonl"
    environment = dict(os.environ, CSCS_INFERENCE_KEY="local-path-safety-test")
    # A successful real executable makes acceptance observable if the path guard regresses.
    result = subprocess.run(review_cli_args(
        engine="/bin/true", checkout=checkout, context=context, events=output,
        instructions=instructions, config=trusted_config,
    ), cwd=TRUSTED_ROOT, env=environment, text=True, capture_output=True)
    assert result.returncode == 1
    assert not output.exists()
    assert instructions.read_text() == "untrusted PR instructions\n"


@pytest.mark.parametrize("changed_source", [False, True])
def test_cleanup_timeout_preserves_failure_and_checks_source(
        tmp_path, review_inputs, runner, monkeypatch, capsys, engine_factory, changed_source):
    """Preserve reviewer failure precedence while checking source integrity after cleanup timeout."""
    engine, state = engine_factory(exit_code=1)
    monkeypatch.setenv("CSCS_INFERENCE_KEY", "local-cleanup-test")
    real_run = subprocess.run

    def run(command, *args, **kwargs):
        """Inject container-removal timeout and an optional source mutation during cleanup."""
        if command[:2] == [str(engine), "rm"]:
            if changed_source:
                (review_inputs["checkout"] / "app.py").write_text("changed during cleanup\n")
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        return real_run(command, *args, **kwargs)

    monkeypatch.setattr(runner.subprocess, "run", run)
    expected = "checkout" if changed_source else "exit 1"
    with pytest.raises(ValueError, match=expected):
        runner.run_review(engine=str(engine), image="unused", proxy_image="unused", **review_inputs)
    assert "container cleanup failed" in capsys.readouterr().err
    diagnostic = json.loads((tmp_path / "events.diagnostics.json").read_text())
    assert diagnostic["status"] == "failed"
    assert diagnostic["failure"] == ("checkout_changed" if changed_source else "reviewer_exit")
    assert diagnostic["cleanup"] == "failed"
    assert diagnostic["exit_code"] == 1
    # Network cleanup must still be attempted after container removal times out.
    assert not json.loads(state.read_text())["network"]


def test_progress_reports_silence_without_exposing_event_text(tmp_path, runner, capsys):
    """Report quiet and active intervals using counts without exposing event text or secrets."""
    private_event = b'{"type":"reasoning","text":"private reasoning and credential marker"}\n'
    with (tmp_path / "events.jsonl").open("w+b") as output:
        class Reports:
            count = 0

            def wait(self, interval):
                """Advance deterministic report ticks and publish one private event between them."""
                assert interval == 0.25
                self.count += 1
                if self.count == 2:
                    os.write(output.fileno(), private_event)
                return self.count > 2

        # Drive a quiet tick and an output tick without waiting for wall-clock time.
        runner._report_progress(output, Reports(), runner.time.monotonic(), 0.25)
    progress = capsys.readouterr().out
    assert "0 bytes (+0)" in progress
    assert f"{len(private_event)} bytes (+{len(private_event)})" in progress
    assert "reasoning:1" in progress
    assert "private reasoning" not in progress
    assert "credential marker" not in progress


def test_progress_waits_for_complete_events_and_counts_them_once(tmp_path, runner, capsys):
    """Defer incomplete event lines and count each completed event only once."""
    diagnostic = {}
    with (tmp_path / "events.jsonl").open("w+b") as output:
        class Reports:
            count = 0

            def wait(self, interval):
                """Split one completion event across deterministic report ticks before stopping."""
                assert interval == 0.25
                self.count += 1
                if self.count == 1:
                    os.write(output.fileno(), b'{"type":"step_finish","part":{"reason":"length')
                elif self.count == 2:
                    os.write(output.fileno(), b'"}}\n')
                return self.count > 2

        runner._report_progress(output, Reports(), runner.time.monotonic(), 0.25, diagnostic)
    lines = capsys.readouterr().out.splitlines()
    assert "events=none" in lines[0]
    assert "step_finish:1" in lines[1]
    assert "step_finish:1" in lines[2] and "step_finish:2" not in lines[2]
    assert "invalid" not in "\n".join(lines)
    assert diagnostic["events"] == {"step_finish": 1}
    assert diagnostic["phases"] == {}
    assert "last_finish" not in diagnostic


def test_progress_summarizes_final_errors_without_exposing_unknown_fields(tmp_path, runner, capsys):
    """Summarize errors and unknown labels without copying untrusted fields into logs."""
    completed_progress_scan(
        runner, tmp_path / "events.jsonl",
        b'{"type":"error","error":{"message":"private error marker"}}\n'
        b'{"type":"private event marker"}\n'
        b'{"type":"review_phase","phase":"private phase marker"}\n'
        b'{"type":"step_finish","part":{"reason":"private finish marker"}}',
    )
    progress = capsys.readouterr().out
    assert "error:1" in progress and "unknown:1" in progress
    assert "step_finish:1" in progress
    assert "phase=other" in progress
    assert "private" not in progress
    assert "last_finish" not in progress


@pytest.mark.parametrize("inspection_stop", ["normal_exit", "time_limit", "iteration_limit", "output_limit"])
@pytest.mark.parametrize("final_stop", ["normal_exit", "output_limit"])
def test_progress_retains_independent_phase_durations_and_causes(
        tmp_path, runner, capsys, inspection_stop, final_stop):
    """Collect both terminal records without treating CLI finish reasons as phase completion."""
    events = [
        {"type": "review_phase", "phase": "inspection", "state": "start"},
        {"type": "step_start"},
        {"type": "step_finish", "part": {"reason": "length"}},
        {"type": "review_phase", "phase": "inspection", "state": "end",
         "elapsed_seconds": 12.345, "steps": 1, "stop_reason": inspection_stop},
        {"type": "review_phase", "phase": "final", "state": "start"},
        {"type": "step_start"},
        {"type": "step_finish", "part": {"reason": "stop"}},
        {"type": "review_phase", "phase": "final", "state": "end",
         "elapsed_seconds": 0.125, "steps": 1, "stop_reason": final_stop},
    ]
    diagnostic = completed_progress_scan(
        runner, tmp_path / "events.jsonl",
        b"".join(json.dumps(event).encode() + b"\n" for event in events),
    )
    assert diagnostic["phase"] == "final"
    assert diagnostic["phases"] == {
        "inspection": {"state": "end", "elapsed_seconds": 12.345, "steps": 1,
                       "stop_reason": inspection_stop},
        "final": {"state": "end", "elapsed_seconds": 0.125, "steps": 1, "stop_reason": final_stop},
    }
    assert diagnostic["events"] == {"review_phase": 4, "step_start": 2, "step_finish": 2}
    assert "last_finish" not in diagnostic
    progress = capsys.readouterr().out
    for phase, elapsed, cause in (("inspection", 12.345, inspection_stop), ("final", 0.125, final_stop)):
        summary, = [line for line in progress.splitlines() if f"phase={phase}; state=end" in line]
        assert f"elapsed_seconds={elapsed}" in summary
        assert "steps=1" in summary
        assert f"stop_reason={cause}" in summary
    assert "last_finish" not in progress


def test_final_start_never_inherits_inspection_stopping_cause(tmp_path, runner, capsys):
    """Keep a missing final terminal record unknown instead of reusing inspection's time limit."""
    diagnostic = completed_progress_scan(
        runner, tmp_path / "events.jsonl",
        b'{"type":"review_phase","phase":"inspection","state":"end",'
        b'"elapsed_seconds":30,"steps":4,"stop_reason":"time_limit"}\n'
        b'{"type":"step_finish","part":{"reason":"length"}}\n'
        b'{"type":"review_phase","phase":"final","state":"start"}\n',
    )
    assert diagnostic["phase"] == "final"
    assert set(diagnostic["phases"]) == {"inspection"}
    diagnostic["failure"] = "reviewer_exit"
    reason = runner._failure_reason(diagnostic)
    assert reason == runner._failure_reason({"failure": "reviewer_exit"})
    assert "last_finish" not in diagnostic
    progress = capsys.readouterr().out
    assert "last_finish" not in progress
    assert not any("phase=final" in line and "time_limit" in line for line in progress.splitlines())


@pytest.mark.parametrize(("elapsed", "steps", "safe_elapsed", "safe_steps"), [
    (0, 0, 0, 0),
    (1.125, 3, 1.125, 3),
    (10 ** 400, 10 ** 400, 10 ** 400, 10 ** 400),
    (True, True, None, None),
    (-1, -1, None, None),
    (float("nan"), 1.5, None, None),
    (float("inf"), "private steps marker", None, None),
    (-float("inf"), [], None, None),
    ("private elapsed marker", {}, None, None),
    ([], None, None, None),
    ({}, False, None, None),
    (None, 2, None, 2),
])
def test_progress_sanitizes_numeric_phase_telemetry(
        tmp_path, runner, capsys, elapsed, steps, safe_elapsed, safe_steps):
    """Reject malformed numbers without copying arbitrary payloads or nonfinite JSON into diagnostics."""
    event = {"type": "review_phase", "phase": "inspection", "state": "failed",
             "elapsed_seconds": elapsed, "steps": steps, "stop_reason": "error"}
    diagnostic = completed_progress_scan(
        runner, tmp_path / "events.jsonl", json.dumps(event).encode() + b"\n",
    )
    assert diagnostic["phases"]["inspection"] == {
        "state": "failed", "elapsed_seconds": safe_elapsed, "steps": safe_steps, "stop_reason": "error",
    }
    # Strict serialization also rejects NaN or infinity retained accidentally.
    raw = json.dumps(diagnostic, allow_nan=False)
    progress = capsys.readouterr().out
    assert "private" not in raw + progress
    assert "NaN" not in raw + progress
    assert "Infinity" not in raw + progress
    assert f"elapsed_seconds={safe_elapsed if safe_elapsed is not None else 'unknown'}" in progress
    assert f"steps={safe_steps if safe_steps is not None else 'unknown'}" in progress


@pytest.mark.parametrize("field", ["phase", "state", "stop_reason"])
@pytest.mark.parametrize("value", ["private ::error:: forged label", [], {}, True, None])
def test_progress_sanitizes_phase_labels(tmp_path, runner, capsys, field, value):
    """Allow only fixed phase, terminal state, and cause labels, including unhashable hostile values."""
    event = {"type": "review_phase", "phase": "inspection", "state": "failed",
             "elapsed_seconds": 1, "steps": 0, "stop_reason": "error", field: value}
    diagnostic = completed_progress_scan(
        runner, tmp_path / "events.jsonl", json.dumps(event).encode() + b"\n",
    )
    assert diagnostic["events"] == {"review_phase": 1}
    if field == "stop_reason":
        assert diagnostic["phases"]["inspection"]["stop_reason"] == "unknown"
    else:
        assert diagnostic["phases"] == {}
    assert diagnostic["phase"] == ("other" if field == "phase" else "inspection")
    assert "private" not in json.dumps(diagnostic) + capsys.readouterr().out


def test_progress_keeps_missing_phase_fields_unknown_and_survives_oversized_numbers(
        tmp_path, runner, capsys):
    """Leave absent telemetry unknown and continue collecting after an integer exceeds parser limits."""
    diagnostic = completed_progress_scan(
        runner, tmp_path / "events.jsonl",
        b'{"type":"review_phase","phase":"inspection","state":"end","steps":' + b"9" * 5000 + b"}\n"
        b'{"type":"review_phase","phase":"final","state":"end"}\n',
    )
    assert diagnostic["events"] == {"invalid": 1, "review_phase": 1}
    assert diagnostic["phases"] == {
        "final": {"state": "end", "elapsed_seconds": None, "steps": None, "stop_reason": "unknown"},
    }
    progress = capsys.readouterr().out
    assert "elapsed_seconds=unknown" in progress
    assert "steps=unknown" in progress
    assert "stop_reason=unknown" in progress
    assert "999999" not in progress


@pytest.mark.parametrize(("error", "status", "timeout"), [
    ({"type": "provider.transport", "status": 200,
      "message": "Timed out waiting for the response to complete"}, 200, "response_complete"),
    ({"type": "provider.transport",
      "message": "Timed out waiting for response headers"}, None, "response_headers"),
    ({"type": "provider.transport", "message": "Response chunk timeout"}, None, "response_chunk"),
    ({"type": "provider.transport", "status": 200,
      "message": "Timed out waiting for response data"}, 200, "response_chunk"),
    ({"type": "TimeoutError", "message": "Request failed"}, None, "unspecified"),
    ({"type": "provider.api", "status": 504}, 504, "http_status"),
    ({"type": "provider.api", "status": 413, "message": "Request too large"}, 413, "not_reported"),
    ({"type": "provider.api", "status": 503, "message": "Unavailable"}, 503, "not_reported"),
    ({"type": [], "status": True, "message": {}}, None, "not_reported"),
    (None, None, "not_reported"),
])
def test_error_diagnostics_distinguish_timeouts_and_http_failures(
        tmp_path, runner, capsys, error, status, timeout):
    """Classify explicit timeout evidence separately from HTTP failures and successful stream status."""
    diagnostic = completed_progress_scan(
        runner, tmp_path / "events.jsonl",
        b"".join(json.dumps(event).encode() + b"\n" for event in [
            {"type": "review_phase", "phase": "inspection", "state": "start"},
            {"type": "error", "error": error},
        ]),
    )
    detail, = diagnostic["errors"]
    assert detail["phase"] == "inspection"
    assert detail["http_status"] == status
    assert detail["timeout"] == timeout
    assert diagnostic["events"]["error"] == 1
    progress = capsys.readouterr().out
    assert "provider.transport" not in progress
    assert f"last_error_http_status={status or 'unknown'}" in progress
    assert f"last_error_timeout={timeout}" in progress


def test_error_artifact_redacts_credentials_before_truncation(
        tmp_path, runner, monkeypatch, capsys):
    """Redact credential variants and unknown secret shapes before bounded private persistence."""
    secret = 'inference-key/"with spaces'
    monkeypatch.setenv("CSCS_INFERENCE_KEY", secret)
    marker = "UNRETAINED_RESPONSE_PAYLOAD"
    message = (
        f"{secret} {json.dumps(secret)[1:-1]} {runner.quote(secret, safe='')} "
        f"{runner.quote_plus(secret, safe='')} "
        'Authorization: Bearer unknown-bearer-value; {"apiKey": "unknown-api-value"} '
        "password='unknown password value'; https://user:unknown-url-value@example.invalid "
        "Bearer standalone-value\n"
    )
    # A separate message places a secret across the output boundary.
    diagnostic = completed_progress_scan(
        runner, tmp_path / "events.jsonl",
        b"".join(json.dumps({"type": "error", "error": {
            "type": f"provider.{secret}", "message": text, "status": 500,
            "responseBody": marker, "headers": {"Authorization": marker},
        }}).encode() + b"\n" for text in (message, "x" * 1020 + secret + " trailing detail")),
    )
    path = tmp_path / "events.diagnostics.json"
    runner._write_diagnostic(path, diagnostic)
    raw = path.read_text()
    detail, boundary = json.loads(raw)["errors"]
    assert detail["type"] == "provider.[REDACTED]"
    assert detail["message_truncated"] is False
    assert boundary["message_truncated"] is True
    assert len(boundary["message"]) == 1024
    assert "[REDACTED]" in detail["message"]
    for forbidden in (secret, "inference-key", "unknown-bearer-value", "unknown-api-value",
                      "unknown password value", "unknown-url-value", "standalone-value", marker):
        assert forbidden not in raw
    assert path.stat().st_mode & 0o777 == 0o600
    progress = capsys.readouterr().out
    assert "provider." not in progress and "REDACTED" not in progress


def test_error_diagnostics_keep_recent_failures_with_bounded_storage(tmp_path, runner):
    """Count every failure while retaining only the most recent bounded error details."""
    diagnostic = completed_progress_scan(
        runner, tmp_path / "events.jsonl",
        b"".join(json.dumps({"type": "error", "error": {
            "type": "provider.api", "status": status,
        }}).encode() + b"\n" for status in range(500, 510)),
    )
    assert diagnostic["events"]["error"] == 10
    assert [detail["http_status"] for detail in diagnostic["errors"]] == list(range(502, 510))



@pytest.mark.parametrize(("tool", "state", "result"), [
    ("read", {"status": "completed"}, "read/completed"),
    ("read", {"status": "error"}, "read/error"),
    ("execute", {"status": "completed", "metadata": {"metadata": {"error": True}}}, "execute/error"),
    ("shell", {"status": "completed", "metadata": {"metadata": {"exit": 128}}}, "shell/error"),
    ("shell", {"status": "completed", "metadata": {"metadata": {"exit": 0}}}, "shell/completed"),
    ("private tool marker", {"status": "private status marker"}, "other/other"),
])
def test_progress_classifies_tool_results_without_exposing_payload(
        tmp_path, runner, capsys, tool, state, result):
    """Summarize allowlisted tool outcomes without logging private arguments or results."""
    state = dict(state, input={"command": "private command marker"},
                 output="private output marker", error="private error marker")
    event = {"type": "tool_use", "part": {"tool": tool, "state": state}}
    completed_progress_scan(runner, tmp_path / "events.jsonl", json.dumps(event).encode() + b"\n")
    progress = capsys.readouterr().out
    assert f"tools={result}:1" in progress
    assert "private" not in progress


@pytest.mark.parametrize("exit_code", [0, 7])
def test_runner_retains_private_events_and_sanitized_diagnostics(
        tmp_path, review_inputs, reference_material, runner, monkeypatch, capfd, engine_factory, exit_code):
    """Preserve private artifacts while independently asserting isolation, readonly mounts, and cleanup."""
    review_inputs["context"].write_text("private context marker\n")
    review_inputs["reference_material"] = reference_material
    phases = {
        "inspection": {"state": "end", "elapsed_seconds": 4.125, "steps": 2, "stop_reason": "output_limit"},
        "final": {"state": "failed" if exit_code else "end", "elapsed_seconds": 1.25, "steps": 1,
                  "stop_reason": "error" if exit_code else "normal_exit"},
    }
    phase_events = []
    for phase, terminal in phases.items():
        phase_events.extend([
            {"type": "review_phase", "phase": phase, "state": "start"},
            {"type": "review_phase", "phase": phase, **terminal},
        ])
    engine, state = engine_factory(exit_code=exit_code, events=phase_events)
    monkeypatch.setenv("CSCS_INFERENCE_KEY", "private credential marker")
    events = review_inputs["events"]
    if exit_code:
        with pytest.raises(ValueError, match=f"exit {exit_code}"):
            runner.run_review(engine=str(engine), image="unused", proxy_image="unused", **review_inputs)
    else:
        runner.run_review(engine=str(engine), image="unused", proxy_image="unused", **review_inputs)
    diagnostic_path = tmp_path / "events.diagnostics.json"
    raw = diagnostic_path.read_text()
    diagnostic = json.loads(raw)
    assert diagnostic["status"] == ("failed" if exit_code else "success")
    assert diagnostic["failure"] == ("reviewer_exit" if exit_code else "none")
    assert diagnostic["exit_code"] == exit_code
    assert diagnostic["events"] == {"reasoning": 1, "unknown": 1, "review_phase": 4}
    assert diagnostic["phases"] == phases
    assert diagnostic["phase"] == "final"
    assert "last_finish" not in diagnostic
    assert diagnostic["summary_complete"] is True
    assert diagnostic["elapsed_seconds"] >= 0
    assert diagnostic["cleanup"] == "completed"
    resources = json.loads(state.read_text())
    assert not resources["containers"] and not resources["network"]
    reviewer, = [call for call in resources["calls"] if call[0] == "run" and "--detach" not in call]
    proxy, = [call for call in resources["calls"] if call[0] == "run" and "--detach" in call]
    # Deliberately do not derive expected flags from production's shared tuple.
    for command in (reviewer, proxy):
        assert "--pull=never" in command
        assert "--read-only" in command
        assert "--cap-drop=ALL" in command
        assert "--security-opt=no-new-privileges" in command
        assert all(command[index + 1].endswith(":ro")
                   for index, flag in enumerate(command) if flag == "--volume")
    assert "--user=1000:1000" in reviewer
    assert "--env" in reviewer and "CSCS_REVIEW_PROXY_TOKEN" in reviewer
    assert "--env=XDG_CONFIG_HOME=/tmp/config" in proxy
    assert "--env=XDG_CONFIG_HOME=/tmp/config" not in reviewer
    reference_mount = f"{reference_material / 'files'}:/references:ro"
    assert reference_mount in reviewer
    assert reference_mount not in proxy
    assert "CSCS_REVIEW_PROXY_TOKEN" not in proxy
    assert diagnostic_path.stat().st_mode & 0o777 == 0o600
    assert "private model marker" in events.read_text()
    stderr_path = tmp_path / "events.stderr.log"
    assert "private stderr credential marker" in stderr_path.read_text()
    assert stderr_path.stat().st_mode & 0o777 == 0o600
    captured = capfd.readouterr()
    assert "private" not in raw + captured.out + captured.err
    for phase, terminal in phases.items():
        summary, = [line for line in captured.out.splitlines()
                    if f"phase={phase}; state={terminal['state']}" in line]
        assert f"elapsed_seconds={terminal['elapsed_seconds']}" in summary
        assert f"stop_reason={terminal['stop_reason']}" in summary


def test_provider_timeout_reports_a_safe_reason_without_logging_provider_text(
        tmp_path, review_inputs, runner, monkeypatch, capfd, engine_factory):
    """Explain a failed stream publicly while retaining provider text only in diagnostics."""
    marker = "private response marker ::error::FORGED_ANNOTATION"
    engine, _ = engine_factory(exit_code=1, events=(
        {"type": "review_phase", "phase": "inspection", "state": "start"},
        {"type": "error", "error": {
            "type": "provider.transport", "status": 200,
            "message": "Timed out waiting for response data; " + marker,
        }},
    ))
    monkeypatch.setenv("CSCS_INFERENCE_KEY", "local-reporting-test")
    with pytest.raises(ValueError, match="inference response data") as failure:
        runner.run_review(engine=str(engine), image="unused", proxy_image="unused", **review_inputs)
    diagnostic = json.loads((tmp_path / "events.diagnostics.json").read_text())
    assert diagnostic["errors"][0]["timeout"] == "response_chunk"
    assert marker in diagnostic["errors"][0]["message"]
    assert "response data" in diagnostic["failure_reason"]
    assert "HTTP 200" in diagnostic["failure_reason"]
    captured = capfd.readouterr()
    assert marker not in captured.out + captured.err + str(failure.value) + diagnostic["failure_reason"]


@pytest.mark.parametrize("phase", ["inspection", "final"])
@pytest.mark.parametrize(("stop_reason", "reason_fragment"), [
    ("time_limit", "time limit"),
    ("interrupted", "interrupted"),
    ("error", "failed"),
])
@pytest.mark.parametrize("generic_error", [False, True])
def test_failed_phase_reports_fixed_cause_without_losing_cleanup(
        tmp_path, review_inputs, runner, monkeypatch, capfd, engine_factory,
        phase, stop_reason, reason_fragment, generic_error):
    """Persist failed terminal telemetry and explain phase failures without provider text in logs."""
    events = [{"type": "review_phase", "phase": phase, "state": "start"}]
    if generic_error:
        events.append({"type": "error", "error": {
            "type": "private provider label", "message": "private provider payload",
        }})
    terminal = {"state": "failed", "elapsed_seconds": 2.345, "steps": 2, "stop_reason": stop_reason}
    events.append({"type": "review_phase", "phase": phase, **terminal})
    engine, state = engine_factory(exit_code=1, events=events)
    monkeypatch.setenv("CSCS_INFERENCE_KEY", "phase-failure-test")
    with pytest.raises(ValueError) as failure:
        runner.run_review(engine=str(engine), image="unused", proxy_image="unused", **review_inputs)
    diagnostic = json.loads((tmp_path / "events.diagnostics.json").read_text())
    assert diagnostic["status"] == "failed"
    assert diagnostic["failure"] == "reviewer_exit"
    assert diagnostic["phases"] == {phase: terminal}
    assert phase in diagnostic["failure_reason"]
    assert reason_fragment in diagnostic["failure_reason"]
    assert diagnostic["failure_reason"] in str(failure.value)
    assert diagnostic["cleanup"] == "completed"
    resources = json.loads(state.read_text())
    assert not resources["containers"] and not resources["network"]
    captured = capfd.readouterr()
    assert "private" not in captured.out + captured.err + str(failure.value)
    summary, = [line for line in captured.out.splitlines() if f"phase={phase}; state=failed" in line]
    assert "elapsed_seconds=2.345" in summary
    assert "steps=2" in summary
    assert f"stop_reason={stop_reason}" in summary
    assert "last_finish" not in diagnostic


@pytest.mark.parametrize("error", [
    {"type": "provider.transport", "message": "Response chunk timeout", "status": 200},
    {"type": "provider.api", "message": "Unavailable", "status": 503},
])
def test_phase_cause_does_not_replace_provider_timeout_or_status(tmp_path, runner, error):
    """Give detailed provider timeout and HTTP evidence precedence over a phase's generic error."""
    diagnostic = completed_progress_scan(
        runner, tmp_path / "events.jsonl",
        b"".join(json.dumps(event).encode() + b"\n" for event in [
            {"type": "review_phase", "phase": "final", "state": "start"},
            {"type": "error", "error": error},
            {"type": "review_phase", "phase": "final", "state": "failed",
             "elapsed_seconds": 1, "steps": 0, "stop_reason": "error"},
        ]),
    )
    diagnostic["failure"] = "reviewer_exit"
    without_terminal = dict(diagnostic, phases={})
    assert runner._failure_reason(diagnostic) == runner._failure_reason(without_terminal)
    assert f"HTTP {error['status']}" in runner._failure_reason(diagnostic)


@pytest.mark.parametrize("failure", ["timeout", "interrupted", "cleanup_failed"])
def test_phase_cause_keeps_host_failure_reasons_distinct(tmp_path, runner, failure):
    """Do not replace host-wide deadline, interruption, or cleanup failures with terminal phase causes."""
    diagnostic = completed_progress_scan(
        runner, tmp_path / "events.jsonl",
        b'{"type":"review_phase","phase":"inspection","state":"failed",'
        b'"elapsed_seconds":3,"steps":1,"stop_reason":"time_limit"}\n',
    )
    diagnostic["failure"] = failure
    assert runner._failure_reason(diagnostic) == runner._failure_reason({"failure": failure})


def test_hanging_reviewer_is_killed_and_container_cleanup_is_bounded(
        tmp_path, review_inputs, runner, monkeypatch, engine_factory):
    """Enforce the hard deadline, kill the engine client, and clean resources without source mutation."""
    engine, state = engine_factory(hang=True)
    monkeypatch.setenv("CSCS_INFERENCE_KEY", "local-deadline-test")
    limits_path = review_inputs["config_dir"] / "limits.json"
    limits_path.write_text(json.dumps(json.loads(limits_path.read_text()) | {
        "inspection_seconds": 0.1, "finalization_seconds": 0.1,
        "execution_overhead_seconds": 1, "termination_grace_seconds": 0.1,
    }))
    started = time.monotonic()
    with pytest.raises(ValueError, match="hard deadline"):
        runner.run_review(engine=str(engine), image="unused", proxy_image="unused", **review_inputs)
    assert time.monotonic() - started < 5
    diagnostic = json.loads((tmp_path / "events.diagnostics.json").read_text())
    assert diagnostic["status"] == "failed"
    assert diagnostic["failure"] == "timeout"
    assert diagnostic["exit_code"] == -signal.SIGKILL
    assert diagnostic["process_cleanup"] == "completed"
    assert diagnostic["cleanup"] == "completed"
    resources = json.loads(state.read_text())
    assert not resources["containers"] and not resources["network"]
    assert (review_inputs["checkout"] / "app.py").read_text() == "important source\n"


@pytest.mark.parametrize("link", [os.symlink, os.link], ids=["symlink", "hardlink"])
@pytest.mark.parametrize("suffix", ["diagnostics.json", "stderr.log"])
def test_private_outputs_cannot_overwrite_inputs(
        tmp_path, review_inputs, runner, monkeypatch, suffix, link):
    """Reject diagnostic and stderr aliases to protected review inputs before event creation."""
    link(review_inputs["context"], tmp_path / f"events.{suffix}")
    monkeypatch.setenv("CSCS_INFERENCE_KEY", "local-path-safety-test")
    with pytest.raises(ValueError, match=suffix.split(".")[0]):
        runner.run_review(engine="/bin/true", image="unused", proxy_image="unused", **review_inputs)
    assert review_inputs["context"].read_text() == "review input\n"
    assert not (tmp_path / "events.jsonl").exists()


@pytest.mark.parametrize("link", [os.symlink, os.link], ids=["symlink", "hardlink"])
@pytest.mark.parametrize(("alias", "target"), [
    ("diagnostics", "events"),
    ("stderr", "events"),
    ("stderr", "diagnostics"),
])
def test_private_outputs_cannot_collide_with_other_artifacts(
        tmp_path, review_inputs, runner, alias, target, link):
    """Reject collisions among event, diagnostic, and stderr destinations without truncation."""
    artifacts = {
        "events": tmp_path / "events.jsonl",
        "diagnostics": tmp_path / "events.diagnostics.json",
        "stderr": tmp_path / "events.stderr.log",
    }
    artifacts[target].write_text("existing private artifact\n")
    link(artifacts[target], artifacts[alias])
    with pytest.raises(ValueError, match="output must not"):
        runner.run_review(engine="/bin/true", image="unused", proxy_image="unused",
                          **(review_inputs | {"events": artifacts["events"]}))
    assert artifacts[target].read_text() == "existing private artifact\n"
    assert review_inputs["context"].read_text() == "review input\n"


@pytest.mark.parametrize("link", [os.symlink, os.link], ids=["symlink", "hardlink"])
@pytest.mark.parametrize("artifact", ["diagnostics", "stderr"])
def test_private_outputs_cannot_overwrite_source(
        review_inputs, runner, artifact, link):
    """Reject diagnostic and stderr aliases into the source tree before creating events."""
    events = review_inputs["events"]
    suffix = ".diagnostics.json" if artifact == "diagnostics" else ".stderr.log"
    link(review_inputs["checkout"] / "app.py", events.with_suffix(suffix))
    with pytest.raises(ValueError, match=artifact):
        runner.run_review(engine="/bin/true", image="unused", proxy_image="unused", **review_inputs)
    assert (review_inputs["checkout"] / "app.py").read_text() == "important source\n"
    assert not events.exists()


@pytest.mark.parametrize("target", ["directory", "opencode.json", "limits.json", "credential-proxy.json"])
def test_runner_rejects_pr_configuration_symlinks(
        tmp_path, review_inputs, runner, target):
    """Reject PR-owned configuration reached through directory or individual-file aliases."""
    checkout = review_inputs["checkout"]
    trusted_config = review_inputs["config_dir"]
    if target == "directory":
        alias = tmp_path / "config-alias"
        alias.symlink_to(checkout, target_is_directory=True)
        config = alias
    else:
        source = checkout / target
        source.write_bytes((trusted_config / target).read_bytes())
        (trusted_config / target).unlink()
        (trusted_config / target).symlink_to(source)
        config = trusted_config
    output = review_inputs["events"]
    with pytest.raises(ValueError, match="trusted configuration"):
        runner.run_review(engine="/bin/true", image="unused", proxy_image="unused",
                          **(review_inputs | {"config_dir": config}))
    assert not output.exists()


@pytest.mark.parametrize("changes", [
    {"inspection_seconds": 0},
    {"finalization_seconds": True},
    {"termination_grace_seconds": float("inf")},
    {"container_command_seconds": -1},
    {"progress_report_seconds": False},
    {"provider_header_seconds": float("nan")},
    None,
    {"execution_seconds": 17},
])
def test_invalid_limits_fail_before_launch(
        review_inputs, runner, changes):
    """Reject missing, unknown, nonpositive, boolean, and nonfinite shared limits before launch."""
    path = review_inputs["config_dir"] / "limits.json"
    limits = json.loads(path.read_text())
    if changes is None:
        del limits["github_request_seconds"]
    else:
        limits.update(changes)
    path.write_text(json.dumps(limits))
    output = review_inputs["events"]
    with pytest.raises(ValueError, match="limits.json"):
        runner.run_review(engine="/bin/true", image="unused", proxy_image="unused", **review_inputs)
    assert not output.exists()


@pytest.mark.parametrize(("remaining", "cleanup", "expected"), [
    (2, False, 2),
    (20, False, 7),
    (-1, True, 7),
])
def test_proxy_command_caps_use_snapshot_and_fresh_cleanup_deadlines(
        tmp_path, runner, monkeypatch, remaining, cleanup, expected):
    """Clamp startup commands to remaining time but grant each cleanup its configured cap."""
    proxy = runner.CredentialProxy(
        "/engine", "unused", "test", tmp_path, {}, "private-key",
        100 + remaining, command_timeout=7,
    )
    monkeypatch.setattr(runner.time, "monotonic", lambda: 100)
    timeouts = []

    def command(arguments, **kwargs):
        """Record command deadlines without starting an engine."""
        timeouts.append(kwargs["timeout"])

    monkeypatch.setattr(runner.subprocess, "run", command)
    proxy._run(["network", "ls"], cleanup=cleanup)
    proxy._run(["network", "ls"], cleanup=cleanup)
    assert timeouts == [expected, expected]




def test_partial_proxy_startup_cleans_network_without_starting_reviewer(
        review_inputs, runner, monkeypatch, engine_factory):
    """Clean partial proxy resources after setup fails without launching the reviewer."""
    engine, state = engine_factory()
    monkeypatch.setenv("CSCS_INFERENCE_KEY", "canary-key")
    control = runner.CredentialProxy._run

    def fail_after_network_creation(self, arguments, **kwargs):
        """Fail immediately after a successful network creation to exercise partial-startup cleanup."""
        result = control(self, arguments, **kwargs)
        if arguments[:2] == ["network", "create"]:
            raise subprocess.CalledProcessError(1, arguments)
        return result

    monkeypatch.setattr(runner.CredentialProxy, "_run", fail_after_network_creation)
    events = review_inputs["events"]
    with pytest.raises(ValueError, match="proxy setup failed"):
        runner.run_review(engine=str(engine), image="unused", proxy_image="unused", **review_inputs)
    assert not events.exists()
    resources = json.loads(state.read_text())
    assert not resources["network"] and not resources["containers"]
    diagnostic = json.loads(events.with_suffix(".diagnostics.json").read_text())
    assert diagnostic["failure"] == "proxy_setup"
    assert diagnostic["cleanup"] == "completed"


def test_cleanup_failure_cannot_report_a_successful_review(
        review_inputs, runner, monkeypatch, engine_factory):
    """Turn an otherwise successful review into failure if its resources cannot be removed."""
    engine, state = engine_factory()
    monkeypatch.setenv("CSCS_INFERENCE_KEY", "canary-key")
    control = runner.CredentialProxy._run

    def fail_container_listing(self, arguments, **kwargs):
        """Timeout container discovery while allowing independent network cleanup to continue."""
        if arguments[0] == "ps":
            raise subprocess.TimeoutExpired(arguments, 0)
        return control(self, arguments, **kwargs)

    monkeypatch.setattr(runner.CredentialProxy, "_run", fail_container_listing)
    events = review_inputs["events"]
    with pytest.raises(ValueError, match="could not be cleaned up"):
        runner.run_review(engine=str(engine), image="unused", proxy_image="unused", **review_inputs)
    diagnostic = json.loads(events.with_suffix(".diagnostics.json").read_text())
    assert diagnostic["status"] == "failed" and diagnostic["failure"] == "cleanup_failed"
    assert not json.loads(state.read_text())["network"]


def test_sigterm_reaps_reviewer_and_proxy_resources(
        tmp_path, trusted_instructions, trusted_config, checkout, review_input, engine_factory):
    """Route SIGTERM through interruption diagnostics and cleanup without leaking credentials."""
    instructions = trusted_instructions
    engine, state = engine_factory(hang=True)
    context = review_input
    events = tmp_path / "events.jsonl"
    process = subprocess.Popen(review_cli_args(
        engine=engine, checkout=checkout, context=context, events=events,
        instructions=instructions, config=trusted_config,
    ), cwd=TRUSTED_ROOT, env=dict(os.environ, CSCS_INFERENCE_KEY="canary-key"),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        deadline = time.monotonic() + 5
        while True:
            try:
                containers = json.loads(state.read_text())["containers"]
                if any(name.endswith("-reviewer") for name in containers):
                    break
            except json.JSONDecodeError:
                pass
            if process.poll() is not None or time.monotonic() >= deadline:
                pytest.fail("reviewer did not start before cancellation")
            time.sleep(0.01)
        process.send_signal(signal.SIGTERM)
        stdout, stderr = process.communicate(timeout=5)
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate()
    assert process.returncode == 130
    diagnostic = json.loads(events.with_suffix(".diagnostics.json").read_text())
    assert diagnostic["failure"] == "interrupted"
    assert diagnostic["cleanup"] == "completed"
    resources = json.loads(state.read_text())
    assert not resources["containers"] and not resources["network"]
    assert "canary-key" not in stdout + stderr


def test_cli_imports_only_from_trusted_package_root(
        tmp_path, trusted_instructions, trusted_config, checkout, review_input, engine_factory):
    """Keep PR-local module names from replacing trusted host imports in module invocation."""
    marker = tmp_path / "untrusted-import"
    for module in ("context.py", "extract.py", "credential_proxy.py", "run.py"):
        (checkout / module).write_text(
            f"from pathlib import Path\nPath({str(marker)!r}).touch()\nraise RuntimeError('PR import')\n")
    engine, state = engine_factory()
    events = tmp_path / "events.jsonl"
    result = subprocess.run(review_cli_args(
        engine=engine, checkout=checkout, context=review_input, events=events,
        instructions=trusted_instructions, config=trusted_config,
    ), cwd=TRUSTED_ROOT, env=dict(os.environ, CSCS_INFERENCE_KEY="canary-key"),
        text=True, capture_output=True)
    assert result.returncode == 0, result.stderr
    assert not marker.exists()
    resources = json.loads(state.read_text())
    assert not resources["containers"] and not resources["network"]


@pytest.mark.parametrize("alias", [False, True])
def test_runner_rejects_pr_supplied_reference_material(
        tmp_path, review_inputs, reference_material, runner, alias):
    """Reject reference bundles inside the PR checkout, including aliases outside it."""
    supplied = review_inputs["checkout"] / "reference-material"
    reference_material.rename(supplied)
    selected = supplied
    if alias:
        selected = tmp_path / "looks-trusted"
        selected.symlink_to(supplied, target_is_directory=True)
    before = (supplied / "metadata.json").read_bytes()
    with pytest.raises(ValueError, match="reference material must be outside"):
        runner.run_review(engine="/bin/true", image="unused", proxy_image="unused",
                          reference_material=selected, **review_inputs)
    assert (supplied / "metadata.json").read_bytes() == before
    assert not review_inputs["events"].exists()


def test_checkout_state_detects_worktree_changes(checkout, runner):
    """Use an explicit Git deadline while retaining source-integrity detection."""
    before = runner.checkout_state(checkout, timeout=10)
    (checkout / "app.py").write_text("changed source\n")
    assert runner.checkout_state(checkout, timeout=10) != before
