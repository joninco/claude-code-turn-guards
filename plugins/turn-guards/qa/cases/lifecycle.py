"""Independent lifecycle qualification cases for the turn-guard recovery policy.

The public checks in this module use the stock Claude Code CLI through
``qa.driver`` and the pure policy through ``src/recovery.js``.  Controls use
temporary sibling plugins under a path containing spaces, so they do not read
or modify the real Claude configuration or plugin installation.
"""

from __future__ import annotations

import copy
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Mapping, Sequence

import qa.driver as driver_module
from qa.driver import (
    _SessionState,
    _build_command,
    _clean_env,
    _make_server,
    _normalise_pty_output,
    _prepare_config,
    _read_transcript,
    _run_interactive,
    _run_noninteractive,
    run_session,
    text_events,
)
from qa.oracle import assert_observations
from qa.verify import call_js, node_case

__all__ = ["controls", "installed", "component"]


# ---------------------------------------------------------------------------
# Small observation and temporary-plugin helpers


def _fail(message: str) -> None:
    raise AssertionError(message)


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise AssertionError(f"could not read observation {path}: {exc}") from exc


def _json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
def _oracle_trace(trace: Mapping[str, Any]) -> dict[str, Any]:
    """Convert driver SSE records into the oracle's lossless pair form."""

    if not isinstance(trace, Mapping):
        raise AssertionError("driver trace is not an object")
    requests = trace.get("requests")
    if not isinstance(requests, list):
        raise AssertionError("driver trace has no requests list")
    converted: list[dict[str, Any]] = []
    for index, request in enumerate(requests):
        if not isinstance(request, Mapping):
            raise AssertionError(f"driver request {index} is not an object")
        record = dict(request)
        events = record.get("events_sent")
        if not isinstance(events, list):
            raise AssertionError(f"driver request {index} has no events_sent list")
        pairs: list[tuple[str, Mapping[str, Any]]] = []
        for event_index, event in enumerate(events):
            if isinstance(event, Mapping):
                if "event" not in event or not isinstance(event.get("event"), str):
                    raise AssertionError(f"request {index} event {event_index} has no name")
                payload = event.get("data")
                if not isinstance(payload, Mapping):
                    raise AssertionError(f"request {index} event {event_index} has no payload")
                pairs.append((event["event"], payload))
            elif isinstance(event, (tuple, list)) and len(event) == 2:
                pairs.append((str(event[0]), event[1]))
            else:
                raise AssertionError(
                    f"request {index} event {event_index} is neither a driver record nor a pair"
                )
        record["events_sent"] = pairs
        converted.append(record)
    result = dict(trace)
    result["requests"] = converted
    return result


def _assert_observations(trace: Mapping[str, Any], **expectations: Any) -> None:
    assert_observations(_oracle_trace(trace), **expectations)


def _new_plugin(prefix: str) -> tuple[Path, Path]:
    """Create an isolated plugin directory whose path contains spaces."""

    root = Path(tempfile.mkdtemp(prefix=f"{prefix} "))
    plugin = root / "sibling plugin"
    (plugin / ".claude-plugin").mkdir(parents=True)
    (plugin / "hooks").mkdir()
    (plugin / ".claude-plugin" / "plugin.json").write_text(
        json.dumps(
            {
                "name": re.sub(r"[^a-z0-9]+", "-", prefix.lower()).strip("-") or "lifecycle-probe",
                "version": "0.1.0",
                "description": "Isolated lifecycle qualification sibling plugin.",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    return root, plugin


def _write_json(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def _stop_mode_plugin(root: Path, mode: str) -> Path:
    plugin = root / "sibling plugin"
    calls = root / "stop-calls.jsonl"
    script = f"""#!/usr/bin/env python3
import json
from pathlib import Path
import sys
mode = sys.argv[1]
calls = Path({json.dumps(str(calls))})
payload = json.load(sys.stdin)
with calls.open('a', encoding='utf-8') as handle:
    handle.write(json.dumps({{
        'active': payload.get('stop_hook_active'),
        'prompt': payload.get('prompt_id'),
        'session': payload.get('session_id'),
    }}) + '\\n')
out = {{}}
if mode in ('both', 'reason'):
    out.update(decision='block', reason='SiblingReason-724')
if mode in ('both', 'context'):
    out['hookSpecificOutput'] = {{
        'hookEventName': 'Stop',
        'additionalContext': 'SiblingContext-582',
    }}
print(json.dumps(out))
"""
    (plugin / "hooks" / "stop.py").write_text(script, encoding="utf-8")
    (plugin / "hooks" / "hooks.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "Stop": [
                        {
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": "python3",
                                    "args": [
                                        "${CLAUDE_PLUGIN_ROOT}/hooks/stop.py",
                                        mode,
                                    ],
                                }
                            ]
                        }
                    ]
                }
            }
        )
        + "\n",
        encoding="utf-8",
    )
    return plugin


def _stop_mode_result(mode: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    root, plugin = _new_plugin(f"lifecycle stop {mode}")
    try:
        plugin = _stop_mode_plugin(root, mode)
        result = run_session(
            lambda body, index, workspace: {"events": text_events("Sibling response.")},
            plugin=plugin,
            prompt="Lifecycle sibling Stop control",
            extra_args=("--max-turns", "16"),
            timeout=22,
        )
        calls_path = root / "stop-calls.jsonl"
        calls = []
        if calls_path.is_file():
            for line in calls_path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    calls.append(json.loads(line))
        return result, calls
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _control_stop_modes() -> str:
    observations: dict[str, Any] = {}
    for mode in ("none", "context", "reason", "both"):
        result, calls = _stop_mode_result(mode)
        if result.get("timed_out"):
            _fail(f"stock Stop control {mode!r} timed out")
        if result.get("errors"):
            _fail(f"stock Stop control {mode!r} reported driver errors: {result['errors']}")
        if result.get("exit") != 0:
            _fail(f"stock Stop control {mode!r} exited {result.get('exit')}")
        requests = result.get("requests") or []
        expected_requests = 1 if mode == "none" else 9
        if len(requests) != expected_requests:
            _fail(
                f"stock Stop control {mode!r} made {len(requests)} requests; "
                f"expected {expected_requests}"
            )
        if len(calls) != expected_requests:
            _fail(
                f"stock Stop control {mode!r} ran the Stop command {len(calls)} times; "
                f"expected {expected_requests}"
            )
        prompts = {call.get("prompt") for call in calls if isinstance(call.get("prompt"), str)}
        if len(prompts) != 1:
            _fail(f"stock Stop control {mode!r} changed prompt identity across continuations: {prompts}")
        for index, request in enumerate(requests):
            wire = _json_text((request.get("body") or {}).get("messages"))
            context_count = wire.count("SiblingContext-582")
            reason_count = wire.count("SiblingReason-724")
            expected_context = index if mode in ("context", "both") else 0
            expected_reason = 2 * index if mode in ("reason", "both") else 0
            if context_count != expected_context or reason_count != expected_reason:
                _fail(
                    f"stock Stop control {mode!r} request {index} carried "
                    f"context={context_count}, reason={reason_count}; expected "
                    f"context={expected_context}, reason={expected_reason}"
                )
        observations[mode] = {
            "requests": len(requests),
            "stop_calls": len(calls),
            "active": [call.get("active") for call in calls],
        }
    if observations["none"]["requests"] != 1:
        _fail("the no-hook sibling control did not remain a single native request")
    for mode in ("context", "reason", "both"):
        if observations[mode]["requests"] != 9:
            _fail(f"the stock native eight-continuation cap did not hold for {mode!r}")
    return "bounded-escalation control: sibling context/reason/both/no-hook and stock eight-continuation cap"


def _interactive_compact_plugin(root: Path, *, interrupt: bool) -> tuple[Path, Path]:
    plugin = root / "sibling plugin"
    log = root / "interactive-compact.jsonl"
    js = f"""const log = {json.dumps(str(log))};
async function record($, value) {{
  await $.process.run(
    ['python3', '-c', "import sys;open(sys.argv[1],'a').write(sys.stdin.read()+'\\\\n')", log],
    {{stdin: JSON.stringify(value)}}
  );
}}
export function register(on) {{
  let consumed = false;
  on('prompt.submit', async ($, e, next) => {{
    await record($, {{event: 'submit', origin: e.origin?.kind}});
    return next(e);
  }});
  on('session.compact', async ($, e, next) => {{
    await record($, {{event: 'compact', trigger: e.trigger}});
    return next(e);
  }});
  on('turn.complete', async ($, e, next) => {{
    const result = await next(e);
    const info = await $.session.info();
    await record($, {{
      event: 'complete',
      aborted: e.isAborted,
      reason: e.reason,
      prompt: info.promptId,
      turn: e.turnId,
    }});
    if (consumed || e.agentId || e.isAborted) return result;
    consumed = true;
    try {{
      const value = await $.session.compact({{
        instructions: 'Keep the compact observation 509.'
      }});
      await record($, {{event: 'compact-result', skip: !!value.skip, prompt: info.promptId}});
      if (!value.skip) {{
        void $.prompt.submit({{
          text: 'Return the compass fixture result number 427.'
        }}).catch(async (error) => {{
          await record($, {{event: 'submit-error', message: String(error)}});
        }});
      }}
    }} catch (error) {{
      await record($, {{event: 'compact-error', message: String(error)}});
    }}
    return result;
  }});
}}
"""
    (plugin / "hooks" / "hooks.json").write_text(
        json.dumps({"modules": ["./register.js"]}) + "\n", encoding="utf-8"
    )
    (plugin / "hooks" / "register.js").write_text(js, encoding="utf-8")
    return plugin, log


def _interactive_respond():
    def respond(body: Mapping[str, Any], index: int, workspace: Path) -> Mapping[str, Any]:
        wire = _json_text(body.get("messages"))
        if "Keep the compact observation 509." in wire:
            return {
                "events": text_events(["summary fixture "] * 10, finish="end_turn"),
            }
        if "Return the compass fixture result number 427." in wire:
            return {"events": text_events("The compass fixture result is 427.")}
        return {"events": text_events("The compass reads north.")}

    return respond


def _interactive_compaction_control() -> str:
    normal_root, normal_plugin = _new_plugin("lifecycle interactive compact")
    try:
        normal_plugin, normal_log = _interactive_compact_plugin(normal_root, interrupt=False)
        normal = run_session(
            _interactive_respond(),
            plugin=normal_plugin,
            prompt="Describe the compass fixture.",
            interactive=True,
            timeout=18,
        )
        if normal.get("timed_out"):
            _fail("interactive compaction control timed out")
        if normal.get("exit") != 0:
            _fail(f"interactive compaction control exited {normal.get('exit')}")
        if normal.get("errors"):
            _fail(f"interactive compaction control reported driver errors: {normal['errors']}")
        requests = normal.get("requests") or []
        summaries = [r for r in requests if "Keep the compact observation 509." in _json_text(r.get("body"))]
        continuations = [r for r in requests if "Return the compass fixture result number 427." in _json_text(r.get("body"))]
        if len(requests) != 4 or len(summaries) != 2 or len(continuations) != 1:
            _fail(
                "interactive compaction did not produce one native boundary handoff: "
                f"requests={len(requests)} summaries={len(summaries)} continuations={len(continuations)}"
            )
        boundaries = [
            row
            for row in normal.get("transcript") or []
            if isinstance(row, dict)
            and row.get("type") == "system"
            and row.get("subtype") == "compact_boundary"
        ]
        if len(boundaries) != 1:
            _fail(f"interactive compaction wrote {len(boundaries)} native compact boundaries; expected 1")
        events = [
            json.loads(line)
            for line in normal_log.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        compact_events = [event for event in events if event.get("event") == "compact"]
        result_events = [event for event in events if event.get("event") == "compact-result"]
        plugin_submit = [
            event
            for event in events
            if event.get("event") == "submit" and event.get("origin") == "plugin"
        ]
        if len(compact_events) != 1 or len(result_events) != 1 or result_events[0].get("skip"):
            _fail(f"interactive compaction did not complete through the plugin API: {events}")
        if not plugin_submit:
            _fail("interactive compaction did not submit its continuation as a plugin-origin prompt")
        completions = [event for event in events if event.get("event") == "complete"]
        if len(completions) != 2:
            _fail(f"expected a genuine turn and one plugin continuation, saw {completions}")
        if completions[0].get("prompt") == completions[1].get("prompt"):
            _fail("the plugin continuation reused the genuine native prompt ID")
    finally:
        shutil.rmtree(normal_root, ignore_errors=True)

    interrupt_root, interrupt_plugin = _new_plugin("lifecycle interactive escape")
    try:
        interrupt_plugin, interrupt_log = _interactive_compact_plugin(interrupt_root, interrupt=True)
        summary_started = threading.Event()
        holder: dict[str, int] = {}
        sent: list[str] = []
        import qa.driver as driver_module

        original_openpty = driver_module.pty.openpty

        def openpty():
            master, slave = original_openpty()
            holder["master"] = master
            return master, slave

        def respond(body: Mapping[str, Any], index: int, workspace: Path) -> Mapping[str, Any]:
            wire = _json_text(body.get("messages"))
            if "Keep the compact observation 509." in wire:
                if index == 1:
                    summary_started.set()
                return {
                    "events": text_events(["summary fixture "] * 10, finish="end_turn"),
                    "delay": 0.15,
                }
            if "Return the compass fixture result number 427." in wire:
                return {"events": text_events("The compass fixture result is 427.")}
            return {"events": text_events("The compass reads north.")}

        def escape_monitor() -> None:
            if not summary_started.wait(10):
                sent.append("summary-not-seen")
                return
            time.sleep(0.6)
            master = holder.get("master")
            if master is None:
                sent.append("pty-not-seen")
                return
            try:
                os.write(master, b"\x1b")
            except OSError as exc:
                sent.append(f"write-failed:{exc}")
                return
            sent.append("sent")

        driver_module.pty.openpty = openpty
        monitor = threading.Thread(target=escape_monitor, daemon=True)
        monitor.start()
        try:
            interrupted = run_session(
                respond,
                plugin=interrupt_plugin,
                prompt="Describe the compass fixture.",
                interactive=True,
                timeout=18,
            )
        finally:
            driver_module.pty.openpty = original_openpty
            monitor.join(timeout=2)
        if sent != ["sent"]:
            _fail(f"physical Escape was not written to the PTY: {sent}")
        if interrupted.get("timed_out"):
            _fail("interactive Escape control timed out")
        if interrupted.get("exit") != 0:
            _fail(f"interactive Escape control exited {interrupted.get('exit')}")
        requests = interrupted.get("requests") or []
        if len(requests) != 2:
            _fail(f"interactive Escape made {len(requests)} requests; expected two summary requests")
        if not requests[-1].get("peer_closed"):
            _fail("interactive Escape did not close the summary stream before its terminal event")
        boundaries = [
            row
            for row in interrupted.get("transcript") or []
            if isinstance(row, dict)
            and row.get("type") == "system"
            and row.get("subtype") == "compact_boundary"
        ]
        if boundaries:
            _fail("interactive Escape wrote a compact boundary")
        events = [
            json.loads(line)
            for line in interrupt_log.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        errors = [event for event in events if event.get("event") == "compact-error"]
        if not errors or "Compaction canceled." not in str(errors[-1].get("message")):
            _fail(f"interactive Escape did not surface the native cancellation: {events}")
        if any(
            event.get("event") == "compact-result"
            for event in events
        ):
            _fail("interactive Escape spent a completed compaction")
        if any(
            "Return the compass fixture result number 427." in _json_text(request.get("body"))
            for request in requests
        ):
            _fail("interactive Escape started a continuation")
    finally:
        shutil.rmtree(interrupt_root, ignore_errors=True)
    return "closeout-terminal control: interactive compact handoff, Escape cancellation, and one plugin continuation"


def _print_compaction_control() -> str:
    root, plugin = _new_plugin("lifecycle print compact")
    log = root / "print-compact.jsonl"
    try:
        js = f"""const log = {json.dumps(str(log))};
async function record($, value) {{
  await $.process.run(
    ['python3', '-c', "import sys;open(sys.argv[1],'a').write(sys.stdin.read()+'\\\\n')", log],
    {{stdin: JSON.stringify(value)}}
  );
}}
export function register(on) {{
  let consumed = false;
  on('turn.complete', async ($, e, next) => {{
    const result = await next(e);
    if (consumed || e.agentId || e.isAborted) return result;
    consumed = true;
    try {{
      const value = await $.session.compact({{instructions: 'Print refusal fixture.'}});
      await record($, {{kind: 'ok', skip: !!value.skip}});
    }} catch (error) {{
      await record($, {{kind: 'error', message: String(error)}});
    }}
    return result;
  }});
}}
"""
        (plugin / "hooks" / "hooks.json").write_text(
            json.dumps({"modules": ["./register.js"]}) + "\n", encoding="utf-8"
        )
        (plugin / "hooks" / "register.js").write_text(js, encoding="utf-8")
        result = run_session(
            lambda body, index, workspace: {"events": text_events("Print refusal fixture response.")},
            plugin=plugin,
            prompt="Print refusal fixture",
            timeout=20,
        )
        if result.get("timed_out"):
            _fail("print-mode compaction control timed out")
        if result.get("errors"):
            _fail(f"print-mode compaction control reported driver errors: {result['errors']}")
        if result.get("exit") != 0:
            _fail(f"print-mode compaction control exited {result.get('exit')}")
        if len(result.get("requests") or []) != 1:
            _fail("print-mode compaction request created an automatic followup")
        rows = [
            json.loads(line)
            for line in log.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        if len(rows) != 1 or rows[0].get("kind") != "error":
            _fail(f"print-mode compaction did not report the native refusal: {rows}")
        if "not available in a headless (-p / SDK) session yet" not in str(rows[0].get("message")):
            _fail(f"print-mode compaction refusal has an unexpected message: {rows[0]}")
        try:
            reply = json.loads(result.get("stdout") or "")
        except ValueError:
            reply = {}
        if reply.get("subtype") != "success" or reply.get("stop_reason") != "end_turn":
            _fail(f"print-mode refusal did not leave a visible successful terminal outcome: {reply}")
    finally:
        shutil.rmtree(root, ignore_errors=True)
    return "closeout-terminal control: print-mode compaction refusal is visible and makes no followup"


def _dummy_provider(text: str = "Dummy local response.") -> Any:
    def respond(body: Mapping[str, Any], index: int, workspace: Path) -> Mapping[str, Any]:
        return {"events": text_events(f"{text} Request {index}.")}

    return respond


class _CliHarness:
    """Keep one accepted-driver provider and config across real CLI children."""

    def __init__(
        self,
        respond: Any,
        plugin: Path | None,
        *,
        env: Mapping[str, str] | None = None,
    ):
        self.root = Path(tempfile.mkdtemp(prefix="lifecycle cli harness "))
        self.config = self.root / "config"
        self.home = self.root / "home"
        self.workspace = self.root / "project"
        self.tmp = self.root / "tmp"
        for directory in (self.config, self.home, self.workspace, self.tmp):
            directory.mkdir(parents=True)
        _prepare_config(self.config, self.workspace)
        self.plugin = Path(plugin).expanduser().resolve() if plugin is not None else None
        self.executable = shutil.which("claude")
        if self.executable is None:
            shutil.rmtree(self.root, ignore_errors=True)
            raise RuntimeError("stock CLI not found on PATH: claude")
        self.state = _SessionState(respond, self.workspace)
        self.server = _make_server(self.state)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.initial_session = str(uuid.uuid4())
        self.env = _clean_env(
            self.config,
            self.home,
            self.tmp,
            self.initial_session,
            f"http://127.0.0.1:{self.server.server_port}",
        )
        if env:
            self.env.update({str(key): str(value) for key, value in env.items()})
        self.stages: list[dict[str, Any]] = []

    def __enter__(self) -> "_CliHarness":
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        self.close()

    def _command(
        self,
        prompt: str,
        *,
        session_id: str | None = None,
        resume: str | None = None,
        fork: bool = False,
        interactive: bool = False,
    ) -> list[str]:
        base = session_id or resume or self.initial_session
        command = _build_command(
            self.executable,
            base,
            prompt,
            (),
            self.plugin,
            (),
            interactive,
        )
        if resume is not None:
            try:
                position = command.index("--session-id")
            except ValueError as exc:
                raise RuntimeError("driver command has no --session-id") from exc
            del command[position : position + 2]
            command += ["--resume", resume]
            if fork:
                command += ["--fork-session"]
        return command

    def run(
        self,
        prompt: str,
        *,
        session_id: str | None = None,
        resume: str | None = None,
        fork: bool = False,
        timeout: float = 24,
    ) -> dict[str, Any]:
        command = self._command(prompt, session_id=session_id, resume=resume, fork=fork)
        exit_code, stdout, stderr, timed_out = _run_noninteractive(
            command, self.workspace, self.env, timeout
        )
        try:
            reply = json.loads(stdout)
        except ValueError:
            reply = {}
        stage = {
            "prompt": prompt,
            "command": command,
            "exit": exit_code,
            "stdout": stdout,
            "stderr": stderr,
            "timed_out": timed_out,
            "reply": reply if isinstance(reply, dict) else {},
        }
        stage["session_id"] = stage["reply"].get("session_id") or resume or session_id or self.initial_session
        self.stages.append(stage)
        return stage

    def run_interactive(
        self,
        prompt: str,
        *,
        timeout: float = 24,
        terminal_event: threading.Event | None = None,
        interrupt_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        command = self._command(prompt, interactive=True)
        exit_code, raw_stdout, stderr, timed_out = _run_interactive(
            command,
            self.workspace,
            self.env,
            prompt,
            timeout,
            terminal_event=terminal_event,
            interrupt_event=interrupt_event,
        )
        stage = {
            "prompt": prompt,
            "command": command,
            "exit": exit_code,
            "stdout": _normalise_pty_output(raw_stdout),
            "stdout_raw": raw_stdout,
            "stderr": stderr,
            "timed_out": timed_out,
            "reply": {},
            "interactive": True,
            "session_id": self.initial_session,
        }
        self.stages.append(stage)
        return stage

    def wait(self, seconds: float = 3.0) -> None:
        self.state.wait_for_handlers(seconds)

    def transcript_path(self, session_id: str) -> Path:
        candidates = sorted(self.config.rglob(f"{session_id}.jsonl"), key=lambda path: str(path))
        if not candidates:
            _fail(f"native transcript is missing for session {session_id}")
        return candidates[0]

    def transcript(self, session_id: str) -> list[Any]:
        return _read_transcript(self.config, session_id)

    def bridge_state(self, transcript_path: Path, session_id: str, prompt_id: str | None = None) -> Mapping[str, Any]:
        assert self.plugin is not None
        bridge = self.plugin / "hooks" / "state" / "bridge.py"
        if not bridge.is_file():
            _fail(f"state bridge is missing: {bridge}")
        event = {
            "type": "status",
            "sessionId": session_id,
            "promptId": prompt_id,
            "id": f"status-{uuid.uuid4()}",
        }
        payload = {"transcriptPath": str(transcript_path), "event": event}
        completed = subprocess.run(
            [sys.executable, str(bridge)],
            cwd=str(self.workspace),
            env=self.env,
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            timeout=12,
            check=False,
        )
        if completed.returncode != 0:
            _fail(f"state bridge status failed: {completed.stderr[-600:]}")
        text = completed.stdout.strip()
        candidates = [text] + list(reversed(text.splitlines()))
        for candidate in candidates:
            try:
                value = json.loads(candidate)
            except ValueError:
                continue
            if isinstance(value, Mapping) and isinstance(value.get("state"), Mapping):
                return value
        _fail(f"state bridge status did not return JSON state: {text[-600:]}")

    def close(self) -> None:
        try:
            self.wait()
        finally:
            try:
                self.server.shutdown()
            except Exception:
                pass
            try:
                self.server.server_close()
            except Exception:
                pass
            if self.thread.is_alive():
                self.thread.join(timeout=2)
            shutil.rmtree(self.root, ignore_errors=True)


def _oracle_adapter_control() -> str:
    result = run_session(
        lambda body, index, workspace: {"events": text_events("Finite stock response.")},
        prompt="Inspect the finite oracle fixture.",
        timeout=18,
    )
    if result.get("timed_out") or result.get("errors") or result.get("exit") != 0:
        _fail(f"positive finite stream failed: {result.get('errors') or result.get('stderr')[-500:]}")
    _assert_observations(result, retained=["Finite stock response."])
    try:
        _assert_observations(result, disconnect_at=0)
    except AssertionError:
        pass
    else:
        _fail("the oracle accepted a completed finite stream as a deliberate cut")
    return "bounded-escalation control: oracle accepts a finite positive trace and rejects a wrong cut"


def _stock_lineage_control() -> str:
    with _CliHarness(_dummy_provider("Stock lineage response."), None) as harness:
        created = harness.run("Create the stock lineage session.")
        resumed = harness.run("Resume the stock lineage session.", resume=created["session_id"])
        forked = harness.run(
            "Fork the stock lineage session.",
            resume=created["session_id"],
            fork=True,
        )
    if created.get("timed_out") or resumed.get("timed_out") or forked.get("timed_out"):
        _fail("stock resume/fork control timed out")
    if any(stage.get("exit") != 0 for stage in (created, resumed, forked)):
        _fail("stock resume/fork control exited nonzero")
    if resumed.get("session_id") != created.get("session_id"):
        _fail("stock resume did not reuse its session UUID")
    if forked.get("session_id") == created.get("session_id"):
        _fail("stock fork did not allocate a fresh session UUID")
    if len(harness.state.requests) != 3:
        _fail("stock resume/fork control did not make one provider request per model turn")
    if harness.state.diagnostics:
        _fail(f"stock resume/fork control reported driver diagnostics: {harness.state.diagnostics}")
    return "disable-restart-fork control: live stock resume keeps identity and fork allocates a fresh session"


def controls() -> list[str]:
    """Return measured stock observations that reject self-certified recovery."""

    labels: list[str] = []
    labels.append(_control_stop_modes())
    labels.append(_interactive_compaction_control())
    labels.append(_print_compaction_control())
    labels.append(_oracle_adapter_control())
    labels.append(_stock_lineage_control())
    return labels


# ---------------------------------------------------------------------------
# Installed recovery checks


def _installed_missing(plugin: Path) -> list[str]:
    required = {
        "src/recovery.js": "pure recovery policy",
        "hooks/state/transition.mjs": "policy bridge entry",
        "hooks/state/bridge.py": "atomic state store",
        "hooks/stop.py": "native command/recovery entry",
        "hooks/register.js": "mod registration",
        "hooks/hooks.json": "command-hook registration",
    }
    missing = [name for name in required if not (plugin / name).is_file()]
    if missing:
        raise RuntimeError(
            "installed recovery is unavailable: missing "
            + ", ".join(f"{name} ({required[name]})" for name in missing)
        )
    return []


def _cli_reply(result: Mapping[str, Any]) -> Mapping[str, Any]:
    try:
        value = json.loads(str(result.get("stdout") or ""))
    except ValueError:
        return {}
    return value if isinstance(value, Mapping) else {}


_LOOP_PROMPT = "Inspect the lifecycle fixture."
_UNRELATED_PROMPT = "Inspect an unrelated lifecycle fixture."
def _plugin_name(plugin: Path) -> str:
    manifest = _read_json(plugin / ".claude-plugin" / "plugin.json")
    name = manifest.get("name") if isinstance(manifest, Mapping) else None
    if not isinstance(name, str) or not name:
        _fail("plugin manifest has no plugin name")
    return name


def _stream_records(output: Any) -> list[Mapping[str, Any]]:
    records: list[Mapping[str, Any]] = []
    if not isinstance(output, str):
        return records
    for line in output.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, Mapping):
            records.append(value)
    return records


def _plugin_ui_logs(output: Any, plugin_name: str) -> list[str]:
    messages: list[str] = []
    for record in _stream_records(output):
        if record.get("type") != "system" or record.get("subtype") != "ui_log":
            continue
        if record.get("plugin") != plugin_name:
            continue
        text = record.get("text")
        if isinstance(text, str) and text.strip():
            messages.append(text)
    return messages




def _loop_unit() -> str:
    return "The next operation will inspect the same document. "


def _withheld_loop_events(repeat: int = 35) -> Mapping[str, Any]:
    events = text_events(["Ready.\n"] + [_loop_unit()] * repeat, finish="end_turn")
    # Keep the terminal frame in the scripted stream.  The driver withholds it
    # until hold_open expires; a guard cut closes the socket first, so the
    # request records peer_closed, no terminal event, and an ungenerated tail.
    return {"events": events, "delay": 0.01, "hold_open": 2.0}


def _finite_loop_events(repeat: int = 10) -> Mapping[str, Any]:
    return {"events": text_events(["Ready.\n"] + [_loop_unit()] * repeat, finish="end_turn")}


def _installed_loop_cut(plugin: Path) -> str:
    def respond(body: Mapping[str, Any], index: int, workspace: Path) -> Mapping[str, Any]:
        if index == 0:
            return _withheld_loop_events()
        return {"events": text_events("Recovery complete.")}

    result = run_session(
        respond,
        plugin=plugin,
        prompt=_LOOP_PROMPT,
        extra_args=("--max-turns", "8"),
        timeout=22,
    )
    if result.get("timed_out"):
        _fail("installed loop cut timed out")
    if result.get("exit") != 0:
        _fail(f"installed loop cut exited {result.get('exit')}: {result.get('stderr')[-600:]}")
    requests = result.get("requests") or []
    if len(requests) < 2:
        _fail(f"installed loop cut made {len(requests)} request(s); expected a recovered second request")
    if requests[0].get("terminal_sent"):
        _fail("installed loop cut let the first provider stream reach message_stop")
    if not requests[0].get("peer_closed"):
        _fail("installed loop cut did not close the live stream before the terminal event")
    if not requests[-1].get("terminal_sent"):
        _fail("the request after the cut did not reach a native terminal event")
    try:
        _assert_observations(
            result,
            disconnect_at=0,
            retained=[_loop_unit().strip()],
        )
    except AssertionError as exc:
        _fail(f"loop-cut trace failed the external oracle: {exc}")
    reply = _cli_reply(result)
    if reply.get("subtype") != "success":
        _fail(f"installed loop run did not end successfully: {reply}")
    return "bounded-escalation installed: ready loop cut preserves the transcript and recovers on the next request"


def _copy_plugin(plugin: Path) -> tuple[Path, Path]:
    root = Path(tempfile.mkdtemp(prefix="lifecycle installed copy "))
    destination = root / "plugin with spaces"
    destination.mkdir()
    for name in (".claude-plugin", "hooks", "src"):
        source = plugin / name
        if source.is_dir():
            shutil.copytree(source, destination / name)
    package = plugin / "package.json"
    if package.is_file():
        shutil.copy2(package, destination / "package.json")
    return root, destination


def _add_unrelated_prompt_hook(plugin: Path, marker: Path) -> None:
    manifest_path = plugin / "hooks" / "hooks.json"
    manifest = _read_json(manifest_path)
    hooks = manifest.setdefault("hooks", {})
    prompt_hooks = hooks.setdefault("UserPromptSubmit", [])
    if not isinstance(prompt_hooks, list):
        _fail("installed copy has an unexpected UserPromptSubmit hook shape")
    prompt_hooks.append(
        {
            "hooks": [
                {
                    "type": "command",
                    "command": "python3",
                    "args": [
                        "-c",
                        "from pathlib import Path; import sys; Path(sys.argv[1]).write_text('unrelated-hook\\n')",
                        str(marker),
                    ],
                }
            ]
        }
    )
    _write_json(manifest_path, manifest)


def _remove_stop_handler(plugin: Path) -> None:
    stop = plugin / "hooks" / "stop.py"
    try:
        stop.unlink()
    except FileNotFoundError:
        pass
    manifest_path = plugin / "hooks" / "hooks.json"
    manifest = _read_json(manifest_path)
    hooks = manifest.get("hooks")
    if isinstance(hooks, dict):
        hooks.pop("Stop", None)
    _write_json(manifest_path, manifest)


def _before_ready_pty(plugin: Path) -> None:
    root, copied = _copy_plugin(plugin)
    try:
        _remove_stop_handler(copied)
        marker_path = root / "pty-unrelated-hook.txt"
        _add_unrelated_prompt_hook(copied, marker_path)
        with _CliHarness(lambda body, index, workspace: _finite_loop_events(), copied) as harness:
            stage = harness.run_interactive(
                "Inspect the finite handler fixture.",
                timeout=20,
                terminal_event=harness.state.terminal_event,
            )
            harness.wait()
        if stage.get("timed_out") or stage.get("exit") != 0:
            _fail(f"PTY before-ready missing-handler run failed: {stage.get('stderr')[-600:]}")
        requests = harness.state.requests
        if len(requests) != 1:
            _fail(f"PTY before-ready missing-handler run made {len(requests)} requests")
        if not requests[0].get("terminal_sent") or requests[0].get("peer_closed"):
            _fail("PTY before-ready missing-handler run still armed a cut")
        if marker_path.read_text(encoding="utf-8").strip() != "unrelated-hook":
            _fail("PTY before-ready removal suppressed the unrelated hook")
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _capture_pending(harness: _CliHarness, timeout: float = 6.0) -> Mapping[str, Any]:
    """Read the durable pending action written by the real cut, if present."""

    deadline = time.monotonic() + timeout
    last_error = "pending action was not present"
    while time.monotonic() < deadline:
        try:
            path = harness.transcript_path(harness.initial_session)
            rows = harness.transcript(harness.initial_session)
            prompt = _prompt_id(rows, plugin=False)
            state = harness.bridge_state(path, harness.initial_session, prompt)
            value = state.get("state")
            if not isinstance(value, Mapping):
                raise AssertionError("bridge status returned no state object")
            if value.get("sessionId") != harness.initial_session:
                raise AssertionError(
                    f"pending state belongs to session {value.get('sessionId')!r}, "
                    f"not {harness.initial_session!r}"
                )
            turn = value.get("turn")
            if not isinstance(turn, Mapping):
                raise AssertionError("bridge state has no turn object")
            if turn.get("promptId") != prompt:
                raise AssertionError(
                    f"pending state prompt {turn.get('promptId')!r} does not match "
                    f"native prompt {prompt!r}"
                )
            pending = turn.get("pending")
            if pending is None:
                last_error = "pending action was not present"
                time.sleep(0.05)
                continue
            if not isinstance(pending, Mapping):
                raise AssertionError(f"pending action is not an object: {pending!r}")
            if pending.get("kind") != "loop" or pending.get("guard") != "loop":
                raise AssertionError(f"pending action is not the loop cut: {pending}")
            step_key = turn.get("stepKey")
            if not isinstance(step_key, str) or pending.get("stepKey") != step_key:
                raise AssertionError(
                    f"pending action step {pending.get('stepKey')!r} does not match "
                    f"turn step {step_key!r}"
                )
            if not isinstance(pending.get("cueReceipt"), str) or not pending["cueReceipt"]:
                raise AssertionError("pending action has no durable cue receipt")
            return state
        except (AssertionError, OSError, RuntimeError, subprocess.SubprocessError):
            active = sys.exception()
            last_error = f"{type(active).__name__}: {active}"
        time.sleep(0.05)
    _fail(
        f"the genuine PTY cut did not expose a pending loop action for session "
        f"{harness.initial_session}: {last_error}"
    )


def _wait_for_file(path: Path, timeout: float, description: str) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.is_file():
            return
        time.sleep(0.01)
    _fail(f"{description}: {path} was not created within {timeout:g}s")


def _install_stop_barrier(root: Path, plugin: Path) -> tuple[Path, Path]:
    """Install an isolated python3 shim that pauses only the tagged Stop hook.

    The shim lives in a temporary PATH directory used by this fixture only. It
    leaves the copied manifest and stop.py intact until the test removes the
    implementation, then returns a successful no-op for the already-started
    Stop process. The same shim forwards every other Python invocation.
    """

    stop_path = plugin / "hooks" / "stop.py"
    barrier = root / "stop-barrier"
    barrier.mkdir()
    shim_dir = root / "stop-barrier-bin"
    shim_dir.mkdir()
    script = """#!__PYTHON__
import json
import os
import subprocess
import sys
import time
from pathlib import Path

STOP = Path(__STOP__)
BARRIER = Path(__BARRIER__)
TAG = "turn-guards-native"


def forward(data=None):
    completed = subprocess.run(
        [sys.executable, *sys.argv[1:]],
        input=data,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    sys.stdout.buffer.write(completed.stdout)
    sys.stdout.buffer.flush()
    sys.stderr.buffer.write(completed.stderr)
    sys.stderr.buffer.flush()
    return completed.returncode


def main():
    args = sys.argv[1:]
    target = TAG in args and any(
        os.path.normpath(value) == os.path.normpath(str(STOP)) for value in args
    )
    if not target or (BARRIER / "disabled").is_file():
        return forward()
    data = sys.stdin.buffer.read()
    event = None
    if data:
        try:
            event = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            event = None
    if not isinstance(event, dict) or event.get("hook_event_name") != "Stop":
        return forward(data)
    (BARRIER / "entered").write_text("entered\\n", encoding="utf-8")
    deadline = time.monotonic() + 30.0
    while not (BARRIER / "release").is_file():
        if time.monotonic() >= deadline:
            (BARRIER / "timeout").write_text("timeout\\n", encoding="utf-8")
            return 0
        time.sleep(0.01)
    if (BARRIER / "disabled").is_file():
        return forward(data)
    if not STOP.is_file():
        (BARRIER / "done").write_text("missing\\n", encoding="utf-8")
        return 0
    status = forward(data)
    (BARRIER / "done").write_text(f"forwarded:{status}\\n", encoding="utf-8")
    return status


if __name__ == "__main__":
    raise SystemExit(main())
"""
    script = (
        script.replace("__PYTHON__", sys.executable)
        .replace("__STOP__", json.dumps(str(stop_path)))
        .replace("__BARRIER__", json.dumps(str(barrier)))
    )
    shim = shim_dir / "python3"
    shim.write_text(script, encoding="utf-8")
    shim.chmod(0o755)
    return shim_dir, barrier


def _after_cut_pty(plugin: Path) -> None:
    """Exercise Stop-handler removal after an interactive loop cut.

    ``installed(plugin)`` reaches this case after the registration under test
    has installed its interactive cut path. A temporary PATH shim pauses only
    the tagged Stop command, so the copied handler can be removed after the
    durable reservation and before its queued steer is spent.
    """

    root, copied = _copy_plugin(plugin)
    barrier: Path | None = None
    try:
        stop_path = copied / "hooks" / "stop.py"
        stop_bytes = stop_path.read_bytes()
        manifest_path = copied / "hooks" / "hooks.json"
        manifest_bytes = manifest_path.read_bytes()
        shim_dir, barrier = _install_stop_barrier(root, copied)
        observed: dict[str, Any] = {
            "removed": False,
            "pending": None,
            "removed_at": -1,
            "native_before": None,
            "prompt": None,
            "exit_sent": False,
            "errors": [],
        }

        def respond(body: Mapping[str, Any], index: int, workspace: Path) -> Mapping[str, Any]:
            if index == 0:
                return _withheld_loop_events(repeat=20)
            return {"events": text_events("Bounded recovery response.")}

        path_prefix = shim_dir.as_posix()
        env = {"PATH": path_prefix + os.pathsep + os.environ.get("PATH", "")}
        with _CliHarness(respond, copied, env=env) as harness:
            holder: dict[str, int] = {}
            original_openpty = driver_module.pty.openpty

            def openpty():
                master_raw, slave = original_openpty()
                holder["master"] = master_raw
                return master_raw, slave

            def send_exit() -> None:
                if observed["exit_sent"]:
                    return
                master_raw = holder.get("master")
                if master_raw is None:
                    return
                try:
                    os.write(master_raw, b"/exit\r")
                except OSError:
                    return
                observed["exit_sent"] = True

            def monitor() -> None:
                try:
                    deadline = time.monotonic() + 15
                    while time.monotonic() < deadline:
                        with harness.state.lock:
                            requests = list(harness.state.requests)
                        if requests and requests[0].get("peer_closed"):
                            observed["removed_at"] = len(requests)
                            path = harness.transcript_path(harness.initial_session)
                            rows = harness.transcript(harness.initial_session)
                            observed["prompt"] = _prompt_id(rows, plugin=False)
                            pending = _capture_pending(harness)
                            observed["pending"] = pending
                            state = pending.get("state")
                            turn = state.get("turn") if isinstance(state, Mapping) else None
                            if not isinstance(turn, Mapping):
                                raise AssertionError("pending bridge state has no turn")
                            if turn.get("ready") is not True or turn.get("handlerMissing") is True:
                                raise AssertionError(
                                    "the active Stop implementation was not healthy before removal: "
                                    f"ready={turn.get('ready')!r} handlerMissing={turn.get('handlerMissing')!r}"
                                )
                            if not stop_path.is_file():
                                raise AssertionError("stop.py disappeared before simulated removal")
                            if manifest_path.read_bytes() != manifest_bytes:
                                raise AssertionError("the Stop manifest changed before simulated removal")
                            observed["native_before"] = path.read_bytes()
                            _wait_for_file(
                                barrier / "entered",
                                10.0,
                                "the tagged Stop hook did not enter the test barrier",
                            )
                            stop_path.unlink()
                            observed["removed"] = True
                            (barrier / "release").write_text("release\n", encoding="utf-8")
                            _wait_for_file(
                                barrier / "done",
                                10.0,
                                "the missing Stop barrier did not finish",
                            )
                            deadline = time.monotonic() + 1.0
                            while time.monotonic() < deadline:
                                with harness.state.lock:
                                    count = len(harness.state.requests)
                                if count != 1:
                                    raise AssertionError(
                                        "the missing Stop handler allowed a followup request: "
                                        f"expected 1 total, observed {count}"
                                    )
                                time.sleep(0.02)
                            current_bytes = path.read_bytes()
                            if not current_bytes.startswith(observed["native_before"]):
                                raise AssertionError(
                                    "the native transcript rewrote its original record during "
                                    "simulated handler removal"
                                )
                            current_rows = harness.transcript(harness.initial_session)
                            native_text = _json_text(current_rows)
                            if "Inspect the cut handler fixture." not in native_text:
                                raise AssertionError("the original native prompt text was not preserved")
                            if _loop_unit().strip() not in native_text:
                                raise AssertionError("the generated native assistant text was not preserved")
                            if _plugin_prompt_rows(current_rows):
                                raise AssertionError(
                                    "the missing Stop handler created an automatic followup prompt"
                                )
                            send_exit()
                            return
                        time.sleep(0.01)
                    raise AssertionError("provider peer close was not observed")
                except BaseException as exc:
                    observed["errors"].append(f"{type(exc).__name__}: {exc}")
                finally:
                    send_exit()

            driver_module.pty.openpty = openpty
            thread = threading.Thread(target=monitor, daemon=True)
            thread.start()
            try:
                stage = harness.run_interactive(
                    "Inspect the cut handler fixture.",
                    timeout=22,
                )
            finally:
                driver_module.pty.openpty = original_openpty
                if thread.is_alive() and not (barrier / "release").is_file():
                    (barrier / "release").write_text("release\n", encoding="utf-8")
                thread.join(timeout=15)
            harness.wait()
            if thread.is_alive():
                _fail("PTY after-cut monitor did not finish")
            if stage.get("timed_out") or stage.get("exit") != 0:
                _fail(f"PTY after-cut missing-handler run failed: {stage.get('stderr')[-600:]}")
            if observed["errors"]:
                _fail(f"PTY after-cut monitor failed: {observed['errors']}")
            if not observed["removed"]:
                _fail("the Stop handler was not removed after the PTY cut")
            requests = list(harness.state.requests)
            if len(requests) != 1:
                _fail(f"the missing Stop handler produced {len(requests) - 1} followup request(s)")
            request = requests[0]
            if not request.get("peer_closed") or request.get("terminal_sent"):
                _fail("PTY after-cut evidence did not show a genuine live cut")
            event_count = request.get("event_count")
            events_sent = request.get("events_sent")
            if not isinstance(event_count, int) or not isinstance(events_sent, list):
                _fail("PTY after-cut request has no event accounting")
            if event_count <= len(events_sent):
                _fail("the live cut did not leave provider output ungenerated")
            if any(
                isinstance(event, Mapping) and event.get("event") == "message_stop"
                for event in events_sent
            ):
                _fail("the live cut generated a terminal event")
            pending = observed.get("pending")
            if not isinstance(pending, Mapping):
                _fail("the genuine PTY cut did not expose saved pending bridge state")
            state = pending.get("state")
            turn = state.get("turn") if isinstance(state, Mapping) else None
            if not isinstance(turn, Mapping):
                _fail("pending bridge state has no turn")
            if state.get("sessionId") != harness.initial_session:
                _fail("pending state did not retain the native session UUID")
            if turn.get("promptId") != observed.get("prompt"):
                _fail("pending state did not retain the native prompt UUID")

            # Restore the exact implementation and disable the test-only shim
            # before an unrelated prompt. Its Stop path must stay quiet.
            stop_path.write_bytes(stop_bytes)
            (barrier / "disabled").write_text("disabled\n", encoding="utf-8")
            fresh_session = str(uuid.uuid4())
            before = len(harness.state.requests)
            unrelated = harness.run(
                _UNRELATED_PROMPT,
                session_id=fresh_session,
                timeout=22,
            )
            harness.wait()
            if unrelated.get("timed_out") or unrelated.get("exit") != 0:
                _fail(f"PTY unrelated prompt failed: {unrelated.get('stderr')[-600:]}")
            if len(harness.state.requests) != before + 1:
                _fail("the PTY after-cut pending state woke an unrelated prompt")
            fresh_rows = harness.transcript(fresh_session)
            if _plugin_prompt_rows(fresh_rows):
                _fail("the PTY unrelated prompt received a plugin correction")
            fresh_path = harness.transcript_path(fresh_session)
            try:
                fresh_prompt = _prompt_id(fresh_rows, plugin=False)
            except AssertionError:
                fresh_prompt = _unrelated_prompt_id(
                    fresh_rows,
                    session_id=fresh_session,
                    prompt_text=_UNRELATED_PROMPT,
                )
            fresh_state = harness.bridge_state(fresh_path, fresh_session, fresh_prompt)
            fresh_turn = fresh_state.get("state", {}).get("turn")
            if isinstance(fresh_turn, Mapping) and fresh_turn.get("pending"):
                _fail("the PTY unrelated prompt inherited stale pending recovery")
    finally:
        if barrier is not None and barrier.is_dir():
            (barrier / "release").write_text("release\n", encoding="utf-8")
            (barrier / "disabled").write_text("disabled\n", encoding="utf-8")
        shutil.rmtree(root, ignore_errors=True)


def _installed_missing_handler(plugin: Path) -> str:
    # First remove the Stop command before readiness.  The copied plugin must
    # not arm a recoverable cut, while an unrelated UserPromptSubmit hook still
    # runs and the ordinary provider turn reaches its native terminal event.
    root, copied = _copy_plugin(plugin)
    try:
        _remove_stop_handler(copied)
        marker_path = root / "unrelated-hook.txt"
        _add_unrelated_prompt_hook(copied, marker_path)
        result = run_session(
            lambda body, index, workspace: _finite_loop_events(),
            plugin=copied,
            prompt=_LOOP_PROMPT,
            extra_args=("--max-turns", "4"),
            timeout=20,
        )
        if result.get("timed_out"):
            _fail("missing-recovery-handler control timed out")
        if result.get("exit") != 0:
            _fail(f"missing-recovery-handler control exited {result.get('exit')}: {result.get('stderr')[-600:]}")
        requests = result.get("requests") or []
        if len(requests) != 1:
            _fail(f"missing handler made {len(requests)} model requests; expected one unguarded request")
        if not requests[0].get("terminal_sent") or requests[0].get("peer_closed"):
            _fail("missing handler still armed a live cut before readiness")
        try:
            _assert_observations(result)
        except AssertionError as exc:
            _fail(f"missing-handler trace failed the external oracle: {exc}")
        if marker_path.read_text(encoding="utf-8").strip() != "unrelated-hook":
            _fail("removing the recovery handler suppressed an unrelated UserPromptSubmit hook")
        reply = _cli_reply(result)
        if reply.get("subtype") != "success":
            _fail(f"missing handler did not end visibly: {reply}")
    finally:
        shutil.rmtree(root, ignore_errors=True)

    _before_ready_pty(plugin)
    _after_cut_pty(plugin)
    return "bounded-escalation installed: removed Stop handler never arms and an after-cut pending does not wake an unrelated prompt"


def _installed_print_closeout(plugin: Path) -> str:
    def respond(body: Mapping[str, Any], index: int, workspace: Path) -> Mapping[str, Any]:
        if index < 3:
            return _withheld_loop_events(repeat=20)
        return {"events": text_events("Unexpected continuation after terminal halt.")}

    result = run_session(
        respond,
        plugin=plugin,
        prompt=_LOOP_PROMPT,
        extra_args=("--max-turns", "8", "--verbose", "--output-format", "stream-json"),
        timeout=24,
    )
    if result.get("timed_out"):
        _fail("installed print closeout timed out")
    if result.get("exit") != 0:
        _fail(f"installed print closeout exited {result.get('exit')}: {result.get('stderr')[-800:]}")
    requests = result.get("requests") or []
    if len(requests) != 3:
        _fail(f"installed print closeout made {len(requests)} requests; expected three bounded cuts")
    if any(not request.get("peer_closed") for request in requests[:3]):
        _fail("a bounded loop cut did not close its live provider stream")

    records = _stream_records(result.get("stdout"))
    results = [record for record in records if record.get("type") == "result"]
    if not results or results[-1].get("subtype") != "success" or results[-1].get("is_error"):
        _fail(f"print-mode closeout did not end with a successful CLI result event: {results[-1:] if results else []}")
    plugin_name = _plugin_name(plugin)
    ui_logs = _plugin_ui_logs(result.get("stdout"), plugin_name)
    diagnostics = [
        text
        for text in ui_logs
        if re.search(
            r"terminal|halt|limit|closeout|compact|unavailable",
            text,
            re.IGNORECASE,
        )
    ]
    if not diagnostics:
        _fail(f"print-mode closeout did not emit a visible plugin ui_log diagnostic: {ui_logs}")
    wire = _json_text([request.get("body") for request in requests])
    if any(text in wire for text in diagnostics):
        _fail("the user-only ui_log diagnostic was sent to the provider")
    return "closeout-terminal installed: print-mode compaction ends with a visible user-only ui_log diagnostic"


def _prompt_id(rows: Sequence[Any], *, plugin: bool) -> str:
    for row in rows:
        if not isinstance(row, Mapping) or row.get("type") != "user":
            continue
        prompt_id = row.get("promptId")
        if not isinstance(prompt_id, str) or not prompt_id:
            continue
        has_plugin_prompt = isinstance(row.get("pluginPrompt"), Mapping)
        typed = row.get("promptSource") == "typed"
        if plugin and has_plugin_prompt:
            return prompt_id
        if not plugin and typed:
            return prompt_id
    label = "plugin continuation" if plugin else "typed"
    _fail(f"native transcript has no {label} prompt identifier")


def _row_message_text(row: Mapping[str, Any]) -> str | None:
    message = row.get("message")
    if not isinstance(message, Mapping):
        return None
    content = message.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return None
    parts = [
        block["text"]
        for block in content
        if isinstance(block, Mapping)
        and block.get("type") == "text"
        and isinstance(block.get("text"), str)
    ]
    return "".join(parts) if parts else None


def _unrelated_prompt_id(
    rows: Sequence[Any],
    *,
    session_id: str,
    prompt_text: str,
) -> str:
    """Return the exact human prompt identity from the noninteractive run."""

    matches: list[str] = []
    for row in rows:
        if not isinstance(row, Mapping) or row.get("type") != "user":
            continue
        if row.get("promptSource") != "sdk" or row.get("sessionId") != session_id:
            continue
        if _row_message_text(row) != prompt_text:
            continue
        prompt_id = row.get("promptId")
        if isinstance(prompt_id, str) and prompt_id:
            matches.append(prompt_id)
    if len(matches) != 1:
        _fail(
            "noninteractive unrelated run has no unique SDK prompt row for "
            f"session {session_id!r} and input {prompt_text!r}: {matches}"
        )
    return matches[0]


def _plugin_prompt_rows(rows: Sequence[Any]) -> list[Mapping[str, Any]]:
    return [
        row
        for row in rows
        if isinstance(row, Mapping)
        and row.get("type") == "user"
        and isinstance(row.get("pluginPrompt"), Mapping)
    ]


def _compact_boundaries(rows: Sequence[Any]) -> list[Mapping[str, Any]]:
    return [
        row
        for row in rows
        if isinstance(row, Mapping)
        and row.get("type") == "system"
        and row.get("subtype") == "compact_boundary"
    ]


_EXPECTED_PEER_CLOSE_DIAGNOSTIC = re.compile(
    r"peer closed during stream for request (0|[1-9][0-9]*): "
    r"(?:ConnectionResetError|BrokenPipeError): [^\r\n]+"
)


def _peer_close_diagnostic(index: int) -> str:
    return (
        f"peer closed during stream for request {index}: "
        "ConnectionResetError: [Errno 104] Connection reset by peer"
    )


def _peer_close_request_evidence(request: Any) -> bool:
    """Validate one request whose peer closed before its terminal frame."""

    if not isinstance(request, Mapping):
        return False
    if request.get("peer_closed") is not True or request.get("terminal_sent") is not False:
        return False
    event_count = request.get("event_count")
    events = request.get("events_sent")
    if (
        type(event_count) is not int
        or event_count <= 0
        or not isinstance(events, list)
        or not events
        or event_count <= len(events)
    ):
        return False
    first = events[0]
    if not isinstance(first, Mapping) or first.get("event") != "message_start":
        return False
    first_payload = first.get("data")
    if not isinstance(first_payload, Mapping) or first_payload.get("type") != "message_start":
        return False
    for frame in events:
        if not isinstance(frame, Mapping):
            return False
        name = frame.get("event")
        payload = frame.get("data")
        if not isinstance(name, str) or not isinstance(payload, Mapping):
            return False
        if payload.get("type") != name:
            return False
        if name == "message_stop" or payload.get("type") == "message_stop":
            return False
    return True


def _is_expected_peer_close_evidence(
    stage: Mapping[str, Any],
    requests: Sequence[Any],
    diagnostics: Sequence[Any],
    expected: Sequence[int],
) -> bool:
    """Accept independently measured early closes with optional writer diagnostics.

    The driver reports a close during a pending stream write as a narrow typed
    diagnostic.  A close observed by its hold-open socket poll has the same
    ``peer_closed`` receipt but no diagnostic.  Every expected request therefore
    has to satisfy the socket/frame/exit conditions whether or not a diagnostic
    accompanies it.  Any supplied diagnostics must be unique, strictly typed and
    addressed to one of those expected requests; unrelated, duplicate or
    unmeasured claims invalidate the evidence.
    """

    if not isinstance(stage, Mapping) or stage.get("timed_out"):
        return False
    if type(stage.get("exit")) is not int or stage["exit"] != 0:
        return False
    if not isinstance(requests, list) or not isinstance(diagnostics, list):
        return False
    expected_list = list(expected)
    if (
        not expected_list
        or any(type(index) is not int or index < 0 for index in expected_list)
        or len(set(expected_list)) != len(expected_list)
        or max(expected_list) >= len(requests)
    ):
        return False
    for index in expected_list:
        if not _peer_close_request_evidence(requests[index]):
            return False
    seen: set[int] = set()
    for diagnostic in diagnostics:
        if not isinstance(diagnostic, str):
            return False
        match = _EXPECTED_PEER_CLOSE_DIAGNOSTIC.fullmatch(diagnostic)
        if match is None:
            return False
        index = int(match.group(1))
        if index not in expected_list or index in seen:
            return False
        seen.add(index)
    return True


def _generated_repeat_count(request: Mapping[str, Any]) -> int:
    events = request.get("events_sent")
    if not isinstance(events, list):
        return 0
    unit = _loop_unit()
    generated = 0
    for frame in events:
        if not isinstance(frame, Mapping) or frame.get("event") != "content_block_delta":
            continue
        payload = frame.get("data")
        delta = payload.get("delta") if isinstance(payload, Mapping) else None
        text = delta.get("text") if isinstance(delta, Mapping) else None
        if isinstance(text, str):
            generated += text.count(unit)
    return generated


def _assert_planned_repeat_remains(
    request: Mapping[str, Any],
    *,
    repeat: int,
    label: str,
) -> None:
    generated = _generated_repeat_count(request)
    if generated <= 0 or generated >= repeat:
        _fail(
            f"{label}: at least one planned repeated segment must remain ungenerated; "
            f"delivered {generated} of {repeat}"
        )


def _native_loop_originals(rows: Sequence[Any], *, units: int = 4) -> list[str]:
    unit = _loop_unit() * units
    uuids: set[str] = set()
    for row in rows:
        if not isinstance(row, Mapping) or row.get("type") != "assistant":
            continue
        text = _row_message_text(row)
        if not isinstance(text, str) or unit not in text:
            continue
        row_uuid = row.get("uuid")
        if isinstance(row_uuid, str) and row_uuid:
            uuids.add(row_uuid)
    return sorted(uuids)


def _assert_clean_interactive_wire(requests: Sequence[Any]) -> None:
    unit = _loop_unit()
    for index, request in enumerate(requests[1:], start=1):
        if not isinstance(request, Mapping):
            _fail(f"interactive wire request {index} is not an object")
        body = request.get("body")
        messages = body.get("messages") if isinstance(body, Mapping) else None
        if not isinstance(messages, list):
            _fail(f"interactive wire request {index} has no message list")
        for message in messages:
            if not isinstance(message, Mapping) or message.get("role") != "assistant":
                continue
            if unit in _json_text(message.get("content")):
                _fail(f"interactive wire request {index} retained a raw repeated segment")


def _assert_peer_close_rejection_copies(
    observed: Mapping[str, Any],
    expected: Sequence[int],
) -> None:
    """Prove the evidence predicate rejects damaged copies of real observations."""

    baseline = {
        "stage": observed.get("stage"),
        "requests": observed.get("requests"),
        "diagnostics": observed.get("diagnostics"),
    }
    expected_list = list(expected)
    if not _is_expected_peer_close_evidence(
        baseline["stage"], baseline["requests"], baseline["diagnostics"], expected_list
    ):
        _fail("peer-close control baseline was not valid evidence")
    first = expected_list[0]
    unmeasured = max(expected_list) + 1

    def reject(label: str, mutate: Any) -> None:
        trial = copy.deepcopy(baseline)
        mutate(trial)
        if _is_expected_peer_close_evidence(
            trial["stage"], trial["requests"], trial["diagnostics"], expected_list
        ):
            _fail(f"peer-close control accepted damaged evidence: {label}")

    def duplicate_diagnostic(trial: dict[str, Any]) -> None:
        if trial["diagnostics"]:
            trial["diagnostics"].append(trial["diagnostics"][0])
        else:
            trial["diagnostics"][:] = [
                _peer_close_diagnostic(first),
                _peer_close_diagnostic(first),
            ]

    reject("duplicate diagnostic", duplicate_diagnostic)
    reject(
        "unrelated request diagnostic",
        lambda trial: trial["diagnostics"].__setitem__(
            0,
            _peer_close_diagnostic(unmeasured),
        ),
    )
    reject(
        "unmeasured peer close",
        lambda trial: trial["requests"][first].__setitem__("peer_closed", False),
    )
    reject(
        "terminal frame",
        lambda trial: trial["requests"][first]["events_sent"].append(
            {"event": "message_stop", "data": {"type": "message_stop"}}
        ),
    )
    reject(
        "invalid message_start frame",
        lambda trial: trial["requests"][first]["events_sent"].__setitem__(
            0, {"event": "message_start", "data": {}}
        ),
    )
    reject(
        "all output generated",
        lambda trial: trial["requests"][first].__setitem__(
            "event_count", len(trial["requests"][first]["events_sent"])
        ),
    )
    reject("failed CLI", lambda trial: trial["stage"].__setitem__("exit", 1))


def _run_installed_interactive(plugin: Path, *, interrupt: bool) -> dict[str, Any]:
    # This drives the installed plugin interactively. The plugin under test
    # performs session.compact and prompt.submit; this harness never injects
    # a simulated product hook output.
    control = {"cuts": 0, "summaries": 0, "continuations": 0}
    summary_started = threading.Event()
    continuation_started = threading.Event()
    monitor_error: list[str] = []
    escape = {"sent": False, "request_count": -1}

    def respond(body: Mapping[str, Any], index: int, workspace: Path) -> Mapping[str, Any]:
        if control["cuts"] < 3:
            control["cuts"] += 1
            return _withheld_loop_events(repeat=20)
        if control["summaries"] < 2:
            control["summaries"] += 1
            if control["summaries"] == 1:
                summary_started.set()
            return {
                "events": text_events(["Summary fixture text "] * 10, finish="end_turn"),
                "delay": 0.15 if interrupt else 0.01,
            }
        control["continuations"] += 1
        continuation_started.set()
        return {"events": text_events("Installed plugin continuation complete.")}

    with _CliHarness(respond, plugin) as harness:
        holder: dict[str, int] = {}
        master_ready = threading.Event()
        original_openpty = driver_module.pty.openpty

        def openpty():
            master, slave = original_openpty()
            holder["master"] = master
            master_ready.set()
            return master, slave

        def monitor() -> None:
            if not master_ready.wait(10):
                monitor_error.append("PTY master was not captured")
                return
            master = holder.get("master")
            if master is None:
                monitor_error.append("PTY master was not captured")
                return
            if interrupt:
                if not summary_started.wait(15):
                    monitor_error.append("summary stream was not observed")
                    return
                time.sleep(0.35)
                escape["request_count"] = len(harness.state.requests)
                try:
                    os.write(master, b"\x1b")
                except OSError as exc:
                    monitor_error.append(f"physical Escape write failed: {exc}")
                    return
                escape["sent"] = True
                time.sleep(0.8)
            else:
                if not continuation_started.wait(15):
                    monitor_error.append("plugin continuation was not observed")
                    return
                time.sleep(0.8)
            try:
                os.write(master, b"/exit\r")
            except OSError:
                pass

        driver_module.pty.openpty = openpty
        thread = threading.Thread(target=monitor, daemon=True)
        thread.start()
        try:
            stage = harness.run_interactive(
                "Inspect the interactive lifecycle fixture.",
                timeout=26,
            )
        finally:
            driver_module.pty.openpty = original_openpty
            thread.join(timeout=2)
        harness.wait()
        rows = harness.transcript(harness.initial_session)
        return {
            "stage": stage,
            "control": dict(control),
            "requests": list(harness.state.requests),
            "rows": rows,
            "transcript_path": harness.transcript_path(harness.initial_session),
            "bridge_state": harness.bridge_state(
                harness.transcript_path(harness.initial_session),
                harness.initial_session,
                _prompt_id(rows, plugin=bool(_plugin_prompt_rows(rows))),
            ),
            "monitor_error": list(monitor_error),
            "escape": dict(escape),
            "diagnostics": list(harness.state.diagnostics),
        }


def _installed_interactive_handoff(plugin: Path) -> str:
    # The installed plugin runs with interactive=True and performs
    # session.compact followed by one prompt.submit continuation.
    observed = _run_installed_interactive(plugin, interrupt=False)
    stage = observed["stage"]
    if stage.get("timed_out") or stage.get("exit") != 0:
        _fail(f"installed interactive handoff failed: {stage.get('stderr')[-600:]}")
    if observed["monitor_error"]:
        _fail(f"installed interactive handoff monitor failed: {observed['monitor_error']}")
    control = observed["control"]
    if control != {"cuts": 3, "summaries": 2, "continuations": 1}:
        _fail(f"installed interactive handoff counts were {control}")
    requests = observed["requests"]
    if len(requests) != 6:
        _fail(f"installed interactive handoff made {len(requests)} provider requests; expected 6")
    if any(not request.get("peer_closed") for request in requests[:3]):
        _fail("installed interactive handoff did not cut each of the three live strike streams")
    cut_indices = [0, 1, 2]
    if not _is_expected_peer_close_evidence(
        stage, requests, observed["diagnostics"], cut_indices
    ):
        _fail(
            "installed interactive handoff reported invalid socket-close evidence: "
            f"{observed['diagnostics']}"
        )
    for index in cut_indices:
        _assert_planned_repeat_remains(
            requests[index],
            repeat=20,
            label=f"installed interactive handoff cut {index}",
        )
    _assert_peer_close_rejection_copies(observed, cut_indices)
    if any(
        request.get("terminal_sent") is not True or request.get("peer_closed") is not False
        for request in requests[3:]
    ):
        _fail("installed interactive handoff did not complete its summary and continuation wires")
    rows = observed["rows"]
    boundaries = _compact_boundaries(rows)
    if len(boundaries) != 1:
        _fail(f"installed interactive handoff wrote {len(boundaries)} compact boundaries")
    plugin_rows = _plugin_prompt_rows(rows)
    if len(plugin_rows) != 1:
        _fail(f"installed interactive handoff wrote {len(plugin_rows)} plugin prompt rows")
    originals = _native_loop_originals(rows)
    if len(originals) != 3:
        _fail(f"installed interactive handoff retained {len(originals)} native loop originals; expected 3")
    _assert_clean_interactive_wire(requests)
    typed_id = _prompt_id(rows, plugin=False)
    plugin_id = plugin_rows[0].get("promptId")
    if not isinstance(plugin_id, str) or not plugin_id or plugin_id == typed_id:
        _fail("installed plugin continuation reused the genuine native prompt identifier")
    state = observed["bridge_state"].get("state") or {}
    turn = state.get("turn") if isinstance(state.get("turn"), Mapping) else {}
    if turn.get("loopHits") != 3 or turn.get("compactions") != 1:
        _fail(f"interactive compaction reset the logical loop budget: {turn}")
    if turn.get("pending"):
        _fail("interactive compaction left pending recovery after its continuation")
    return "closeout-terminal installed: three strikes compact once and submit one continuation with a new prompt ID on the same logical budget"


def _installed_interrupt_followup(plugin: Path) -> str:
    observed = _run_installed_interactive(plugin, interrupt=True)
    stage = observed["stage"]
    if stage.get("timed_out") or stage.get("exit") != 0:
        _fail(f"installed interactive interrupt failed: {stage.get('stderr')[-600:]}")
    if observed["monitor_error"]:
        _fail(f"installed interactive interrupt monitor failed: {observed['monitor_error']}")
    if not observed["escape"].get("sent"):
        _fail("installed interactive interrupt did not send a physical Escape")
    control = observed["control"]
    if control["cuts"] != 3 or control["summaries"] < 1 or control["continuations"] != 0:
        _fail(f"installed interactive interrupt counts were {control}")
    requests = observed["requests"]
    escape_count = observed["escape"].get("request_count")
    if not isinstance(escape_count, int) or len(requests) != escape_count:
        _fail(
            f"installed interrupt made {len(requests)} requests after Escape was recorded "
            f"at {escape_count}"
        )
    if not requests or not requests[-1].get("peer_closed"):
        _fail("installed interrupt left the incomplete summary stream open")
    expected_closes = list(range(len(requests)))
    if not _is_expected_peer_close_evidence(
        stage, requests, observed["diagnostics"], expected_closes
    ):
        _fail(
            "installed interactive interrupt reported invalid socket-close evidence: "
            f"{observed['diagnostics']}"
        )
    for index in expected_closes[:3]:
        _assert_planned_repeat_remains(
            requests[index],
            repeat=20,
            label=f"installed interactive interrupt cut {index}",
        )
    _assert_peer_close_rejection_copies(observed, expected_closes)
    if _compact_boundaries(observed["rows"]):
        _fail("installed interrupt wrote a native compact boundary")
    if _plugin_prompt_rows(observed["rows"]):
        _fail("installed interrupt emitted a plugin prompt correction or follow-up")
    if len(_native_loop_originals(observed["rows"])) != 3:
        _fail("installed interrupt did not retain three native loop originals")
    _assert_clean_interactive_wire(requests)
    state = observed["bridge_state"].get("state") or {}
    turn = state.get("turn") if isinstance(state.get("turn"), Mapping) else {}
    if turn.get("loopHits") != 3:
        _fail(f"installed interrupt did not retain three loop hits: {turn}")
    if turn.get("terminal") is not True or turn.get("terminalReason") != "user-interrupt":
        _fail(f"installed interrupt did not latch user-interrupt: {turn}")
    if turn.get("pending"):
        _fail("installed interrupt left a pending recovery action")
    if turn.get("compactions") not in (0, None):
        _fail(f"installed interrupt spent a completed compaction: {turn}")
    return "closeout-terminal installed: physical Escape during summary leaves no correction or automatic follow-up"


def _settings_from_text(text: str) -> dict[str, bool]:
    lower = text.lower()
    values: dict[str, bool] = {}
    for guard in ("loop", "stall", "stop"):
        matches = re.findall(rf"\b{guard}\s*=\s*(on|off)\b", lower)
        if not matches:
            _fail(f"guard status did not name {guard}=on/off: {text!r}")
        values[guard] = matches[-1] == "on"
    return values


def _installed_resume_fork(plugin: Path) -> str:
    with _CliHarness(_dummy_provider("Toggle lineage response."), plugin) as harness:
        parent = harness.run("Create the parent session for toggle persistence.")
        if parent.get("timed_out") or parent.get("exit") != 0:
            _fail(f"parent create turn failed: {parent.get('stderr')[-600:]}")
        parent_id = parent.get("session_id")
        if not isinstance(parent_id, str) or not parent_id:
            _fail("parent create turn returned no native session ID")
        requests_after_parent = len(harness.state.requests)

        for guard in ("loop", "stall", "stop"):
            toggled = harness.run(f"/turn-guards {guard} off", resume=parent_id)
            if toggled.get("timed_out") or toggled.get("exit") != 0:
                _fail(f"parent {guard} toggle failed: {toggled.get('stdout')[-400:]}")
            if len(harness.state.requests) != requests_after_parent:
                _fail(f"parent {guard} toggle made a model request")
            text = str(_cli_reply(toggled).get("result") or "")
            if "unavailable" in text.lower() or "inactive" in text.lower():
                _fail(f"parent {guard} toggle was not applied: {text!r}")

        parent_status = harness.run("/turn-guards status", resume=parent_id)
        if parent_status.get("timed_out") or parent_status.get("exit") != 0:
            _fail(f"parent status after toggles failed: {parent_status.get('stdout')[-400:]}")
        parent_text = str(_cli_reply(parent_status).get("result") or "")
        if _settings_from_text(parent_text) != {"loop": False, "stall": False, "stop": False}:
            _fail(f"parent settings did not persist across restart: {parent_text!r}")

        forked = harness.run(
            "Create the forked toggle session.",
            resume=parent_id,
            fork=True,
        )
        if forked.get("timed_out") or forked.get("exit") != 0:
            _fail(f"fork model turn failed: {forked.get('stderr')[-600:]}")
        fork_id = forked.get("session_id")
        if not isinstance(fork_id, str) or not fork_id or fork_id == parent_id:
            _fail(f"fork did not allocate a fresh session ID: {fork_id!r}")

        fork_status = harness.run("/turn-guards status", resume=fork_id)
        fork_text = str(_cli_reply(fork_status).get("result") or "")
        if _settings_from_text(fork_text) != {"loop": False, "stall": False, "stop": False}:
            _fail(f"fork did not inherit all disabled settings: {fork_text!r}")

        changed = harness.run("/turn-guards loop on", resume=fork_id)
        if changed.get("timed_out") or changed.get("exit") != 0:
            _fail(f"fork loop toggle failed: {changed.get('stdout')[-400:]}")
        fork_changed = harness.run("/turn-guards status", resume=fork_id)
        fork_changed_text = str(_cli_reply(fork_changed).get("result") or "")
        if _settings_from_text(fork_changed_text) != {"loop": True, "stall": False, "stop": False}:
            _fail(f"fork did not retain its changed setting: {fork_changed_text!r}")
        parent_after = harness.run("/turn-guards status", resume=parent_id)
        parent_after_text = str(_cli_reply(parent_after).get("result") or "")
        if _settings_from_text(parent_after_text) != {"loop": False, "stall": False, "stop": False}:
            _fail(f"fork toggle changed the parent settings: {parent_after_text!r}")

        harness.wait()
        if len(harness.state.requests) != 2:
            _fail(
                "toggle/resume/fork sequence made "
                f"{len(harness.state.requests)} model requests; expected parent and fork turns only"
            )
        if harness.state.diagnostics:
            _fail(f"toggle/resume/fork sequence reported driver diagnostics: {harness.state.diagnostics}")
        if not harness.transcript(parent_id) or not harness.transcript(fork_id):
            _fail("toggle/resume/fork sequence did not persist both native transcripts")
    return "disable-restart-fork installed: all three toggles survive restart and fork inheritance leaves the parent unchanged"


def installed(plugin: Path) -> list[str]:
    """Run installed-CLI lifecycle checks through the supplied plugin."""

    plugin = Path(plugin).expanduser().resolve()
    _installed_missing(plugin)
    labels = [
        _installed_loop_cut(plugin),
        _installed_missing_handler(plugin),
        _installed_print_closeout(plugin),
        _installed_resume_fork(plugin),
        _installed_interactive_handoff(plugin),
        _installed_interrupt_followup(plugin),
    ]
    return labels


# ---------------------------------------------------------------------------
# Pure transition checks


def _recovery_path(plugin: Path) -> Path:
    path = Path(plugin).expanduser().resolve() / "src" / "recovery.js"
    if not path.is_file():
        raise RuntimeError(
            "recovery component is unavailable: src/recovery.js does not exist"
        )
    return path


_TRANSITION_NODE = r"""
import { pathToFileURL } from "node:url";

const chunks = [];
for await (const chunk of process.stdin) chunks.push(chunk);
const payload = JSON.parse(Buffer.concat(chunks).toString("utf8"));
const module = await import(pathToFileURL(payload.module).href);
if (typeof module.transition !== "function") {
  throw new Error("src/recovery.js does not export transition(previous,event)");
}

const output = [];
for (const run of payload.runs) {
  let previous = null;
  const steps = [];
  for (let index = 0; index < run.events.length; index += 1) {
    if (run.reload && run.reload[index] && previous !== null) {
      previous = JSON.parse(JSON.stringify(previous));
    }
    let value;
    try {
      value = await module.transition(previous, run.events[index]);
    } catch (error) {
      const detail = error && error.stack ? error.stack : String(error);
      throw new Error(`${run.name} event ${index}: ${detail}`);
    }
    if (!value || typeof value !== "object" || !("state" in value) || !("action" in value)) {
      throw new Error(`${run.name} event ${index}: transition did not return {state,action}`);
    }
    previous = value.state;
    steps.push({action: value.action, state: previous});
  }
  output.push({name: run.name, steps});
}
process.stdout.write(JSON.stringify(output));
"""


class _Scenario:
    """Build one deterministic series of canonical policy events.

    Synthetic profiles advertise compaction support with
    ``begin.compactionSupported``/``begin.compaction`` and identify a plugin
    handoff with ``prompt.origin == "plugin"`` plus ``handoffFrom``.  A
    composer-origin prompt is a fresh human turn and must reset only that
    turn's budget in the policy test.
    """

    def __init__(self, name: str, *, session: str, prompt: str, text: str = "Do the requested work"):
        self.name = name
        self.session = session
        self.prompt = prompt
        self._ordinal = 0
        self.events: list[dict[str, Any]] = []
        self.reload: list[bool] = []
        self.add(
            "prompt",
            text=text,
            ready=True,
            origin="composer",
            source="composer",
        )

    def _next_id(self, kind: str) -> str:
        self._ordinal += 1
        return f"{self.session}:{self.prompt}:{kind}:{self._ordinal}"

    def add(self, kind: str, *, prompt: str | None = None, reload: bool = False, **fields: Any) -> dict[str, Any]:
        event: dict[str, Any] = {
            "type": kind,
            "sessionId": self.session,
            "promptId": self.prompt if prompt is None else prompt,
            "id": self._next_id(kind),
        }
        event.update(fields)
        self.events.append(event)
        self.reload.append(bool(reload))
        return event

    def prompt_event(
        self,
        prompt: str,
        text: str,
        *,
        ready: bool = True,
        origin: str = "composer",
        reload: bool = False,
        **fields: Any,
    ) -> dict[str, Any]:
        self.prompt = prompt
        return self.add(
            "prompt",
            prompt=prompt,
            text=text,
            ready=ready,
            origin=origin,
            source=origin,
            reload=reload,
            **fields,
        )

    def begin(self, step: str, *, compaction: bool = True, host_cap: int = 200, **fields: Any) -> dict[str, Any]:
        return self.add(
            "begin",
            stepKey=step,
            toolsAvailable=True,
            structured=False,
            main=True,
            hostCap=host_cap,
            compactionSupported=compaction,
            compaction=compaction,
            interactive=compaction,
            **fields,
        )

    def cut(self, step: str, *, signature: str = "verbatim", **fields: Any) -> dict[str, Any]:
        return self.add(
            "cut",
            stepKey=step,
            signature=signature,
            mark={"kind": "trim", "guard": "loop", "at": 0},
            capable=True,
            **fields,
        )

    def finish(self, step: str, text: str = "Completed.", *, stall: Any = None, **fields: Any) -> dict[str, Any]:
        event = {
            "stopReason": "end_turn",
            "toolCount": 0,
            "synthetic": False,
            "structured": False,
            "summary": False,
            "aborted": False,
            "error": False,
            "text": text,
            "stall": stall,
            "mark": None,
        }
        event.update(fields)
        return self.add("finish", stepKey=step, **event)

    def stop(self, step: str, *, host_cap: int = 200, **fields: Any) -> dict[str, Any]:
        stop_fields = {"stopHookActive": False}
        stop_fields.update(fields)
        return self.add("stop", stepKey=step, hostCap=host_cap, **stop_fields)

    def snapshot(self, items: Sequence[Mapping[str, Any]], **fields: Any) -> dict[str, Any]:
        return self.add(
            "snapshot",
            items=[dict(item) for item in items],
            authoritative=True,
            verified=True,
            **fields,
        )

    def task_create(
        self,
        task_id: str,
        subject: str,
        *,
        status: str = "pending",
        ordinal: int | None = None,
    ) -> dict[str, Any]:
        tool_ordinal = len(self.events) + 1 if ordinal is None else ordinal
        return self.add(
            "tool",
            name="TaskCreate",
            input={"subject": subject},
            result={
                "task": {"id": task_id, "subject": subject, "status": status},
            },
            tool_use_id=f"task-create-{tool_ordinal}",
            toolUseId=f"task-create-{tool_ordinal}",
        )

    def task_update(self, task_id: str, *, ordinal: int) -> dict[str, Any]:
        return self.add(
            "tool",
            name="TaskUpdate",
            input={"taskId": task_id, "status": "completed"},
            result={
                "success": True,
                "taskId": task_id,
                "updatedFields": {"status": "completed"},
                "statusChange": {"from": "pending", "to": "completed"},
            },
            tool_use_id=f"task-update-{ordinal}",
            toolUseId=f"task-update-{ordinal}",
        )

    def bash(self, *, ordinal: int = 1) -> dict[str, Any]:
        return self.add(
            "tool",
            name="Bash",
            input={"command": "printf benign"},
            result={"success": True, "stdout": "benign"},
            tool_use_id=f"bash-{ordinal}",
            toolUseId=f"bash-{ordinal}",
        )


def _run_scenarios(plugin: Path, scenarios: Sequence[_Scenario], reloads: Sequence[Sequence[bool]] | None = None) -> dict[str, list[dict[str, Any]]]:
    recovery = _recovery_path(plugin)
    runs = []
    for index, scenario in enumerate(scenarios):
        run_reload = list(scenario.reload)
        if reloads is not None:
            run_reload = list(reloads[index])
        runs.append(
            {
                "name": scenario.name,
                "events": scenario.events,
                "reload": run_reload,
            }
        )
    payload = {"module": str(recovery), "runs": runs}
    try:
        result = node_case(_TRANSITION_NODE, payload, root=plugin)
    except RuntimeError as exc:
        raise AssertionError(f"recovery transition check failed: {exc}") from exc
    if not isinstance(result, list):
        raise AssertionError("transition harness returned a non-list result")
    return {run["name"]: run["steps"] for run in result}


def _action(step: Mapping[str, Any]) -> Mapping[str, Any]:
    value = step.get("action")
    return value if isinstance(value, Mapping) else {}


def _state(step: Mapping[str, Any]) -> Mapping[str, Any]:
    value = step.get("state")
    return value if isinstance(value, Mapping) else {}


def _turn(step: Mapping[str, Any]) -> Mapping[str, Any]:
    value = _state(step).get("turn")
    return value if isinstance(value, Mapping) else {}


def _turn_value(step: Mapping[str, Any], name: str, default: Any = None) -> Any:
    return _turn(step).get(name, default)


def _reason(step: Mapping[str, Any]) -> str:
    return str(_action(step).get("reason") or "")


def _expect(condition: bool, message: str) -> None:
    if not condition:
        _fail(message)


def _expect_guard(step: Mapping[str, Any], kind: str, guard: str, context: str) -> None:
    action = _action(step)
    _expect(action.get("kind") == kind, f"{context}: expected {kind!r}, saw {action.get('kind')!r}: {action}")
    _expect(action.get("guard") == guard, f"{context}: expected guard {guard!r}, saw {action.get('guard')!r}: {action}")


def _expect_quiet_action(step: Mapping[str, Any], context: str) -> None:
    """Require a quiet decision with no correction attached for any owner."""

    action = _action(step)
    _expect(action.get("kind") == "none", f"{context}: expected no recovery action, saw {action}")
    _expect(action.get("guard") is None, f"{context}: quiet action named an owner: {action}")
    for field in ("steer", "guidance"):
        _expect(
            action.get(field) is None,
            f"{context}: quiet action attached a model-facing correction in {field!r}: {action}",
        )


def _step_key(turn: str, index: int) -> str:
    return f"{turn}/{index}"


def _check_default_controls(plugin: Path) -> None:
    event = {
        "type": "status",
        "sessionId": "session-defaults",
        "promptId": None,
        "id": "status-defaults",
    }
    try:
        result = call_js("src/recovery.js", "transition", [None, event], root=plugin)
    except RuntimeError as exc:
        raise AssertionError(f"default transition check failed: {exc}") from exc
    if not isinstance(result, dict) or not isinstance(result.get("state"), dict):
        _fail("default transition did not return a state object")
    action = result.get("action")
    if not isinstance(action, Mapping) or action.get("kind") != "none":
        _fail(f"a status before the first prompt produced {action!r}")
    settings = result["state"].get("settings")
    if settings != {"loop": True, "stall": True, "stop": True}:
        _fail(f"absent previous state did not start all controls enabled: {settings!r}")


def _recovery_component(plugin: Path) -> list[str]:
    _recovery_path(plugin)
    _check_default_controls(plugin)
    labels: list[str] = ["bounded-escalation: recovery control defaults"]
    settings_cases = _guard_settings_cases()
    scenarios = [
        _redelivery_scenario(),
        _readiness_scenario(),
        _independent_a_scenario(),
        _independent_b_scenario(),
        _separate_hits_scenario(),
        _precedence_abort_scenario(),
        _precedence_failure_scenario(),
        _precedence_loop_scenario(),
        _precedence_work_scenario(),
        _precedence_markup_scenario(),
        _precedence_stall_scenario(),
        _ladder_scenario(),
        _shared_compaction_scenario(),
        _unsupported_compaction_scenario(),
        _stop_budget_base_scenario(),
        _stop_budget_scenario(),
        _native_cap_scenario(),
        _disable_scenario(),
        _budget_reset_scenario(),
        _plugin_handoff_scenario(),
        _tool_credit_scenario(),
        _stale_list_unrelated_scenario(),
        _stale_list_resumed_scenario(),
        _stale_list_negated_scenario(),
        _interrupt_wait_scenario(),
        _interrupt_genuine_scenario(),
        _interrupt_failure_scenario(),
    ]
    scenarios.extend(case[0] for case in settings_cases)
    scenarios_by_name = {scenario.name: scenario for scenario in scenarios}
    results = _run_scenarios(plugin, scenarios)

    _check_redelivery(results["redelivery"], scenarios_by_name["redelivery"])
    labels.append("bounded-escalation: recovery duplicate receipts and counters")
    _check_readiness(results["readiness"])
    labels.append("bounded-escalation: recovery readiness, persisted cut, and no unrelated wake")
    _check_independent_sessions(results["independent session A"], results["independent session B"])
    labels.append("bounded-escalation: recovery independent session state")
    _check_separate_hits(results["separate loop and stall hits"])
    labels.append("bounded-escalation: recovery separate loop and stall strike counters")
    for name in (
        "precedence abort",
        "precedence failure",
        "precedence loop over stall",
        "precedence work over ambiguous stall",
        "precedence markup over work",
        "precedence ambiguous stall",
    ):
        _check_precedence(name, results[name])
    labels.append("bounded-escalation: recovery abort/failure, loop, markup, work, and stall precedence")
    _check_ladder(results["compaction ladder"], scenarios_by_name["compaction ladder"])
    labels.append("bounded-escalation: recovery bounded 3/6/9 compaction ladder")
    _check_shared_compaction(results["shared compactions"], scenarios_by_name["shared compactions"])
    labels.append("bounded-escalation: recovery shared completed compaction budget")
    _check_unsupported_compaction(
        results["unsupported compaction"],
        scenarios_by_name["unsupported compaction"],
    )
    labels.append("bounded-escalation: recovery visible halt when compaction is unavailable")
    _check_stop_budget(
        results["stop budget base"],
        scenarios_by_name["stop budget base"],
        results["stop budget"],
        scenarios_by_name["stop budget"],
    )
    labels.append("closeout-terminal: recovery stop budget 10, completion increments, 110 ceiling, and two closeouts")
    _check_native_cap(results["native cap"], scenarios_by_name["native cap"])
    labels.append("bounded-escalation: recovery native eight-continuation cap with another hook continuing")
    for scenario, expected_kind, expected_guard, work, disabled in settings_cases:
        _check_guard_settings(
            results[scenario.name],
            scenario,
            expected_kind,
            expected_guard,
            work=work,
            disabled=disabled,
        )
    labels.append("disable-restart-fork: recovery isolated guard switches and owner-correct mixed precedence")
    _check_disable(results["disable and terminal"], scenarios_by_name["disable and terminal"])
    labels.append("disable-restart-fork: recovery next-step disable and terminal latch")
    _check_budget_reset(
        results["budget reset"],
        scenarios_by_name["budget reset"],
        results["plugin handoff"],
        scenarios_by_name["plugin handoff"],
    )
    labels.append("disable-restart-fork: recovery genuine prompt budget reset and plugin handoff preservation")
    _check_tool_credit(results["tool credit"], scenarios_by_name["tool credit"])
    labels.append("closeout-terminal: recovery tool progress versus tool invocation")
    _check_stale_list(
        results["list freshness unrelated"],
        results["list freshness resumed"],
        results["list freshness negated"],
    )
    labels.append("bounded-escalation: recovery confirmed work freshness and stale-list quiet")
    _check_interrupt("pending user", results["pending user"])
    _check_interrupt("genuine interrupt", results["genuine interrupt"])
    _check_interrupt("provider failure", results["provider failure"])
    labels.append("bounded-escalation: recovery pending user and genuine interrupt")
    return labels


def component(name: str, plugin: Path) -> list[str]:
    if name != "recovery":
        raise RuntimeError(f"lifecycle: unknown component {name!r}")
    return _recovery_component(Path(plugin).expanduser().resolve())


# ---------------------------------------------------------------------------
# Scenario construction


def _replay(scenario: _Scenario, event: Mapping[str, Any], *, reload: bool = False) -> None:
    scenario.events.append(dict(event))
    scenario.reload.append(bool(reload))


def _redelivery_scenario() -> _Scenario:
    scenario = _Scenario("redelivery", session="session-redelivery", prompt="prompt-redelivery")
    step = _step_key("turn-redelivery", 0)
    scenario.begin(step)
    cut = scenario.cut(step)
    _replay(scenario, cut, reload=True)
    stop = scenario.stop(step)
    _replay(scenario, stop, reload=True)
    return scenario


def _readiness_scenario() -> _Scenario:
    scenario = _Scenario("readiness", session="session-readiness", prompt="prompt-readiness")
    scenario.events[0]["ready"] = False
    first = _step_key("turn-readiness", 0)
    scenario.begin(first, reload=True)
    scenario.cut(first)
    scenario.stop(first)
    scenario.prompt_event("prompt-readiness", "Readiness has been verified.", ready=True)
    second = _step_key("turn-readiness", 1)
    scenario.begin(second)
    scenario.cut(second)
    scenario.stop(second, prompt="prompt-foreign")
    stop = scenario.stop(second, reload=True)
    _replay(scenario, stop, reload=True)
    return scenario


def _independent_a_scenario() -> _Scenario:
    scenario = _Scenario("independent session A", session="session-A", prompt="prompt-A")
    step = _step_key("turn-A", 0)
    scenario.begin(step)
    scenario.cut(step)
    scenario.stop(step)
    return scenario


def _independent_b_scenario() -> _Scenario:
    scenario = _Scenario("independent session B", session="session-B", prompt="prompt-B")
    step = _step_key("turn-B", 0)
    scenario.begin(step)
    scenario.finish(step)
    scenario.stop(step)
    return scenario


def _stall_candidate(signature: str, *, definite: bool, trim: int | None) -> dict[str, Any]:
    return {
        "signature": signature,
        "trimAt": trim,
        "definite": definite,
        "steer": "Recovery instruction owned by the policy test.",
    }


def _separate_hits_scenario() -> _Scenario:
    scenario = _Scenario("separate loop and stall hits", session="session-hits", prompt="prompt-hits")
    loop0 = _step_key("turn-hits", 0)
    scenario.begin(loop0)
    scenario.cut(loop0)
    scenario.stop(loop0)
    scenario.finish(loop0, text="", synthetic=True)

    stall1 = _step_key("turn-hits", 1)
    scenario.begin(stall1)
    scenario.finish(
        stall1,
        text="The next check is:",
        stall=_stall_candidate("colon", definite=False, trim=19),
    )
    scenario.stop(stall1)
    scenario.finish(stall1, text="", synthetic=True)

    loop2 = _step_key("turn-hits", 2)
    scenario.begin(loop2)
    scenario.cut(loop2)
    scenario.stop(loop2)
    return scenario


def _base_work() -> list[dict[str, Any]]:
    return [
        {"id": "task-open", "subject": "Keep the working tree clean", "status": "pending"},
        {"id": "task-done", "subject": "Record the first observation", "status": "pending"},
    ]


def _create_tasks(scenario: _Scenario, tasks: Sequence[Mapping[str, Any]]) -> None:
    """Add successful native creations before their authoritative snapshot."""

    for task in tasks:
        scenario.task_create(
            str(task["id"]),
            str(task["subject"]),
            status=str(task.get("status", "pending")),
        )


def _guard_settings_scenario(
    name: str,
    *,
    disabled: Sequence[str] = (),
    work: bool,
    cut: bool = False,
    ending: str = "natural",
) -> _Scenario:
    """Build one isolated policy case for independent guard switches.

    ``work`` installs the two verified pending tasks from ``_base_work``; when
    false, the case supplies a verified empty authoritative list. ``ending`` is
    a natural completion, definite stranded markup, or an ambiguous colon. A cut
    adds a committed loop signal before the finish.
    """

    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    scenario = _Scenario(name, session=f"session-{slug}", prompt=f"prompt-{slug}")
    tasks = _base_work() if work else []
    if tasks:
        _create_tasks(scenario, tasks)
    scenario.snapshot(tasks)
    for guard in disabled:
        scenario.add("toggle", guard=guard, enabled=False)
    step = _step_key(f"turn-{slug}", 0)
    scenario.begin(step)
    if cut:
        scenario.cut(step)
    if ending == "natural":
        scenario.finish(step, text="All assigned work is complete.")
    elif ending == "definite":
        scenario.finish(
            step,
            text="</function_calls>",
            stall=_stall_candidate("eaten-call", definite=True, trim=0),
        )
    elif ending == "ambiguous":
        scenario.finish(
            step,
            text="The next check is:",
            stall=_stall_candidate("colon", definite=False, trim=19),
        )
    else:
        raise RuntimeError(f"guard settings: unknown ending {ending!r}")
    scenario.stop(step)
    return scenario


def _guard_settings_cases() -> list[tuple[_Scenario, str, str | None, bool, tuple[str, ...]]]:
    """Return isolated guard-switch cases and their owner-correct decisions."""

    specifications = (
        (
            "guard settings isolated loop off",
            ("loop",),
            False,
            True,
            "natural",
            "none",
            None,
        ),
        (
            "guard settings isolated stall off",
            ("stall",),
            False,
            False,
            "ambiguous",
            "none",
            None,
        ),
        (
            "guard settings isolated stop off",
            ("stop",),
            False,
            False,
            "natural",
            "none",
            None,
        ),
        (
            "guard settings mixed work with loop off",
            ("loop",),
            True,
            True,
            "natural",
            "steer",
            "stop",
        ),
        (
            "guard settings mixed work with stall off",
            ("stall",),
            True,
            False,
            "ambiguous",
            "steer",
            "stop",
        ),
        (
            "guard settings ambiguous work with stop off",
            ("stop",),
            True,
            False,
            "ambiguous",
            "steer",
            "stall",
        ),
        (
            "guard settings definite work with stop off",
            ("stop",),
            True,
            False,
            "definite",
            "steer",
            "stall",
        ),
        (
            "guard settings loop work with stop off",
            ("stop",),
            True,
            True,
            "natural",
            "steer",
            "loop",
        ),
        (
            "guard settings natural work with stall and loop on",
            ("stall",),
            True,
            False,
            "natural",
            "steer",
            "stop",
        ),
        (
            "guard settings natural work with stall and loop off",
            ("loop", "stall"),
            True,
            False,
            "natural",
            "steer",
            "stop",
        ),
        (
            "guard settings all off",
            ("loop", "stall", "stop"),
            True,
            True,
            "definite",
            "none",
            None,
        ),
        (
            "guard settings precedence loop",
            (),
            True,
            True,
            "definite",
            "steer",
            "loop",
        ),
        (
            "guard settings precedence definite stall",
            (),
            True,
            False,
            "definite",
            "steer",
            "stall",
        ),
        (
            "guard settings precedence work",
            (),
            True,
            False,
            "natural",
            "steer",
            "stop",
        ),
        (
            "guard settings precedence ambiguous stall",
            (),
            True,
            False,
            "ambiguous",
            "steer",
            "stop",
        ),
    )
    cases = []
    for name, disabled, work, cut, ending, kind, guard in specifications:
        scenario = _guard_settings_scenario(
            name,
            disabled=disabled,
            work=work,
            cut=cut,
            ending=ending,
        )
        cases.append((scenario, kind, guard, work, tuple(disabled)))
    return cases


def _precedence_abort_scenario() -> _Scenario:
    scenario = _Scenario("precedence abort", session="session-abort", prompt="prompt-abort")
    step = _step_key("turn-abort", 0)
    scenario.begin(step)
    scenario.cut(step)
    scenario.finish(step, text="Interrupted output", aborted=True)
    scenario.stop(step)
    return scenario


def _precedence_failure_scenario() -> _Scenario:
    scenario = _Scenario("precedence failure", session="session-failure", prompt="prompt-failure")
    step = _step_key("turn-failure", 0)
    scenario.begin(step)
    scenario.cut(step)
    scenario.add("failure", stepKey=step, message="provider failed")
    scenario.stop(step)
    return scenario


def _precedence_loop_scenario() -> _Scenario:
    scenario = _Scenario("precedence loop over stall", session="session-loop-precedence", prompt="prompt-loop-precedence")
    step = _step_key("turn-loop-precedence", 0)
    scenario.begin(step)
    scenario.cut(step)
    scenario.finish(
        step,
        text="</function_calls>",
        stall=_stall_candidate("eaten-call", definite=True, trim=0),
    )
    scenario.stop(step)
    return scenario


def _precedence_work_scenario() -> _Scenario:
    scenario = _Scenario("precedence work over ambiguous stall", session="session-work-precedence", prompt="prompt-work-precedence")
    step = _step_key("turn-work-precedence", 0)
    tasks = _base_work()
    _create_tasks(scenario, tasks)
    scenario.snapshot(tasks)
    scenario.begin(step)
    scenario.finish(
        step,
        text="The next check is:",
        stall=_stall_candidate("colon", definite=False, trim=19),
    )
    scenario.stop(step)
    return scenario


def _precedence_markup_scenario() -> _Scenario:
    scenario = _Scenario("precedence markup over work", session="session-markup-precedence", prompt="prompt-markup-precedence")
    step = _step_key("turn-markup-precedence", 0)
    tasks = _base_work()
    _create_tasks(scenario, tasks)
    scenario.snapshot(tasks)
    scenario.begin(step)
    scenario.finish(
        step,
        text="</function_calls>",
        stall=_stall_candidate("eaten-call", definite=True, trim=0),
    )
    scenario.stop(step)
    return scenario


def _precedence_stall_scenario() -> _Scenario:
    scenario = _Scenario("precedence ambiguous stall", session="session-stall-precedence", prompt="prompt-stall-precedence")
    step = _step_key("turn-stall-precedence", 0)
    scenario.begin(step)
    scenario.finish(
        step,
        text="The next check is:",
        stall=_stall_candidate("colon", definite=False, trim=19),
    )
    scenario.stop(step)
    return scenario


def _cut_hit(scenario: _Scenario, step: str, hit: int, *, compaction: bool = True) -> Mapping[str, Any]:
    scenario.begin(step, compaction=compaction)
    cut = scenario.cut(step)
    stop = scenario.stop(step)
    scenario.finish(step, text="", synthetic=True)
    return stop


def _ladder_scenario() -> _Scenario:
    scenario = _Scenario("compaction ladder", session="session-ladder", prompt="prompt-ladder")
    for hit in range(1, 10):
        step = _step_key("turn-ladder", hit)
        _cut_hit(scenario, step, hit)
        if hit in (3, 6):
            scenario.add(
                "compacted",
                status="completed",
                completed=True,
                compactionId=f"compaction-{hit}",
                stepKey=step,
            )
    return scenario


def _stall_hit(scenario: _Scenario, step: str) -> Mapping[str, Any]:
    scenario.begin(step)
    scenario.finish(
        step,
        text="The next check is:",
        stall=_stall_candidate("colon", definite=False, trim=19),
    )
    stop = scenario.stop(step)
    scenario.finish(step, text="", synthetic=True)
    return stop


def _shared_compaction_scenario() -> _Scenario:
    scenario = _Scenario("shared compactions", session="session-shared", prompt="prompt-shared")
    for hit in (1, 2, 3):
        step = _step_key("turn-shared-loop-a", hit)
        _cut_hit(scenario, step, hit)
        if hit == 3:
            scenario.add("compacted", status="completed", completed=True, compactionId="compaction-loop-3")
    for hit in (1, 2, 3):
        step = _step_key("turn-shared-stall", hit)
        _stall_hit(scenario, step)
        if hit == 3:
            scenario.add("compacted", status="completed", completed=True, compactionId="compaction-stall-3")
    for hit in (4, 5, 6):
        step = _step_key("turn-shared-loop-b", hit)
        _cut_hit(scenario, step, hit)
    return scenario


def _unsupported_compaction_scenario() -> _Scenario:
    scenario = _Scenario("unsupported compaction", session="session-unsupported", prompt="prompt-unsupported")
    for hit in (1, 2, 3):
        step = _step_key("turn-unsupported", hit)
        _cut_hit(scenario, step, hit, compaction=False)
    return scenario


def _append_stop_cycle(
    scenario: _Scenario,
    index: int,
    tasks: Sequence[Mapping[str, Any]],
    *,
    host_cap: int = 200,
    stop_hook_active: bool = False,
    **stop_fields: Any,
) -> None:
    step = _step_key("turn-budget", index)
    scenario.begin(step, host_cap=host_cap)
    scenario.snapshot(tasks)
    scenario.finish(step, text="The requested work is complete.")
    stop_kwargs = {"stopHookActive": stop_hook_active}
    stop_kwargs.update(stop_fields)
    scenario.stop(step, host_cap=host_cap, **stop_kwargs)


def _stop_budget_base_scenario() -> _Scenario:
    scenario = _Scenario("stop budget base", session="session-budget-base", prompt="prompt-budget-base")
    tasks = [{"id": "task-base", "subject": "Remain open", "status": "pending"}]
    _create_tasks(scenario, tasks)
    for index in range(15):
        _append_stop_cycle(scenario, index, tasks, host_cap=200)
    return scenario


def _stop_budget_scenario() -> _Scenario:
    scenario = _Scenario("stop budget", session="session-budget", prompt="prompt-budget")
    tasks = [
        {"id": f"task-{index}", "subject": f"Work item {index}", "status": "pending"}
        for index in range(12)
    ]
    _create_tasks(scenario, tasks)
    completed = 0
    for index in range(120):
        _append_stop_cycle(scenario, index, tasks, host_cap=200)
        if index in {9, 19, 29, 39, 49, 59, 69, 79, 89, 99} and completed < 10:
            completed += 1
            task_id = f"task-{completed}"
            scenario.task_update(task_id, ordinal=completed)
            for task in tasks:
                if task["id"] == task_id:
                    task["status"] = "completed"
    return scenario


def _native_cap_scenario() -> _Scenario:
    scenario = _Scenario("native cap", session="session-native-cap", prompt="prompt-native-cap")
    tasks = [{"id": "task-cap", "subject": "Remain open", "status": "pending"}]
    _create_tasks(scenario, tasks)
    for index in range(15):
        _append_stop_cycle(
            scenario,
            index,
            tasks,
            host_cap=8,
            stop_hook_active=index > 0,
            hostConsecutive=index,
            otherHookContinued=True,
            otherStopHook=True,
            anotherHook=True,
        )
    return scenario


def _disable_scenario() -> _Scenario:
    scenario = _Scenario("disable and terminal", session="session-disable", prompt="prompt-disable")
    initial_tasks = _base_work()
    _create_tasks(scenario, initial_tasks)
    scenario.snapshot(initial_tasks)
    loop0 = _step_key("turn-disable", 0)
    scenario.begin(loop0)
    scenario.cut(loop0)
    scenario.stop(loop0)
    scenario.finish(loop0, text="", synthetic=True)
    scenario.add("toggle", guard="loop", enabled=False)
    loop1 = _step_key("turn-disable", 1)
    scenario.begin(loop1, reload=True)
    scenario.cut(loop1)
    scenario.stop(loop1)
    scenario.finish(loop1, text="", synthetic=True)
    scenario.add("toggle", guard="loop", enabled=True)
    loop2 = _step_key("turn-disable", 2)
    scenario.begin(loop2)
    scenario.cut(loop2)
    scenario.stop(loop2)
    scenario.finish(loop2, text="", synthetic=True)

    scenario.add("toggle", guard="stall", enabled=False)
    stall3 = _step_key("turn-disable", 3)
    scenario.begin(stall3)
    scenario.finish(
        stall3,
        text="The next check is:",
        stall=_stall_candidate("colon", definite=False, trim=19),
    )
    scenario.stop(stall3)
    scenario.finish(stall3, text="", synthetic=True)
    scenario.add("toggle", guard="stall", enabled=True)
    stall4 = _step_key("turn-disable", 4)
    scenario.begin(stall4)
    scenario.finish(
        stall4,
        text="The next check is:",
        stall=_stall_candidate("colon", definite=False, trim=19),
    )
    scenario.stop(stall4)
    scenario.finish(stall4, text="", synthetic=True)

    scenario.add("toggle", guard="stop", enabled=False)
    stop5 = _step_key("turn-disable", 5)
    scenario.begin(stop5)
    scenario.finish(
        stop5,
        text="The next check is:",
        stall=_stall_candidate("colon", definite=False, trim=19),
    )
    scenario.stop(stop5)
    scenario.finish(stop5, text="", synthetic=True)
    scenario.add("toggle", guard="stop", enabled=True)
    stop6 = _step_key("turn-disable", 6)
    scenario.begin(stop6)
    scenario.finish(
        stop6,
        text="The next check is:",
        stall=_stall_candidate("colon", definite=False, trim=19),
    )
    scenario.stop(stop6)
    scenario.finish(stop6, text="", synthetic=True)

    scenario.add("failure", message="The provider failed this turn")
    scenario.add("toggle", guard="loop", enabled=False)
    scenario.add("toggle", guard="loop", enabled=True)
    scenario.bash()
    scenario.stop(stop6)
    scenario.prompt_event("prompt-disable-new", "Start a genuinely new request.", ready=True)
    new_tasks = [{"id": "task-new", "subject": "New request remains open", "status": "pending"}]
    _create_tasks(scenario, new_tasks)
    scenario.snapshot(new_tasks)
    fresh = _step_key("turn-disable", 7)
    scenario.begin(fresh)
    scenario.finish(fresh, text="The new request is complete.")
    scenario.stop(fresh)
    return scenario


def _budget_reset_scenario() -> _Scenario:
    scenario = _Scenario("budget reset", session="session-reset", prompt="prompt-reset")
    initial_tasks = _base_work()
    _create_tasks(scenario, initial_tasks)
    scenario.snapshot(initial_tasks)
    step0 = _step_key("turn-reset", 0)
    scenario.begin(step0)
    first_begin = scenario.events[-1]
    scenario.finish(step0, text="First response is complete.")
    scenario.stop(step0)
    _replay(scenario, first_begin, reload=True)
    step1 = _step_key("turn-reset", 1)
    scenario.begin(step1)
    scenario.finish(step1, text="Second response is complete.")
    scenario.stop(step1)
    scenario.prompt_event("prompt-reset-new", "A genuine new request.", ready=True)
    new_tasks = [{"id": "task-new", "subject": "A new task", "status": "pending"}]
    _create_tasks(scenario, new_tasks)
    scenario.snapshot(new_tasks)
    step2 = _step_key("turn-reset", 2)
    scenario.begin(step2)
    scenario.finish(step2, text="New response is complete.")
    scenario.stop(step2)
    return scenario


def _plugin_handoff_scenario() -> _Scenario:
    scenario = _Scenario("plugin handoff", session="session-handoff", prompt="prompt-handoff")
    initial_tasks = _base_work()
    _create_tasks(scenario, initial_tasks)
    scenario.snapshot(initial_tasks)
    for index in range(3):
        step = _step_key("turn-handoff", index)
        scenario.begin(step)
        scenario.finish(step, text=f"Logical step {index}.")
        scenario.stop(step)
    scenario.prompt_event(
        "prompt-handoff-plugin",
        "Continue the plugin-owned compaction handoff.",
        ready=True,
        origin="plugin",
        handoffFrom="prompt-handoff",
    )
    handoff_tasks = [
        {"id": "task-handoff", "subject": "Handoff task remains open", "status": "pending"}
    ]
    _create_tasks(scenario, handoff_tasks)
    scenario.snapshot(handoff_tasks)
    step3 = _step_key("turn-handoff", 3)
    scenario.begin(step3)
    scenario.finish(step3, text="Handoff continuation.")
    scenario.stop(step3)
    scenario.prompt_event("prompt-handoff-human", "A genuine human resumption.", ready=True)
    human_tasks = [{"id": "task-human", "subject": "Human task", "status": "pending"}]
    _create_tasks(scenario, human_tasks)
    scenario.snapshot(human_tasks)
    step4 = _step_key("turn-handoff", 4)
    scenario.begin(step4)
    scenario.finish(step4, text="Human response.")
    scenario.stop(step4)
    return scenario


def _tool_credit_scenario() -> _Scenario:
    scenario = _Scenario("tool credit", session="session-tool-credit", prompt="prompt-tool-credit")
    tasks = [
        {"id": "task-open-credit", "subject": "Remain open", "status": "pending"},
        {"id": "task-complete-credit", "subject": "Finish once", "status": "pending"},
    ]
    _create_tasks(scenario, tasks)
    scenario.snapshot(tasks)
    step0 = _step_key("turn-tool-credit", 0)
    scenario.begin(step0)
    scenario.finish(step0, text="First completion.")
    scenario.stop(step0)
    scenario.bash(ordinal=1)
    scenario.task_update("task-complete-credit", ordinal=2)
    for task in tasks:
        if task["id"] == "task-complete-credit":
            task["status"] = "completed"
    step1 = _step_key("turn-tool-credit", 1)
    scenario.begin(step1)
    scenario.snapshot(tasks)
    scenario.finish(step1, text="Second completion.")
    scenario.stop(step1)
    return scenario


def _stale_list_scenario(name: str, second_text: str) -> _Scenario:
    """Build a second genuine turn whose snapshot cannot refresh old work."""

    scenario = _Scenario(
        name,
        session=f"session-{name.replace(' ', '-')}",
        prompt="prompt-stale-initial",
        text="Check the gauge.",
    )
    subject = "Record the gauge serial"
    scenario.task_create("task-gauge", subject)
    snapshot = [{"id": "task-gauge", "subject": subject, "status": "pending"}]
    scenario.prompt_event("prompt-stale-second", second_text, ready=True)
    step = _step_key(f"turn-{name.replace(' ', '-')}", 0)
    scenario.begin(step)
    scenario.snapshot(snapshot)
    scenario.snapshot(snapshot)
    scenario.finish(step, text="The pressure reading is normal.")
    scenario.stop(step)
    return scenario


def _stale_list_unrelated_scenario() -> _Scenario:
    return _stale_list_scenario("list freshness unrelated", "Explain the pressure reading.")


def _stale_list_resumed_scenario() -> _Scenario:
    return _stale_list_scenario("list freshness resumed", "Please continue the task list.")


def _stale_list_negated_scenario() -> _Scenario:
    return _stale_list_scenario("list freshness negated", "Do not continue the task list.")


def _interrupt_wait_scenario() -> _Scenario:
    scenario = _Scenario("pending user", session="session-pending-user", prompt="prompt-pending-user")
    step = _step_key("turn-pending-user", 0)
    scenario.begin(step)
    scenario.cut(step)
    scenario.finish(step, text="I need your approval before continuing.", waiting=True)
    scenario.stop(step)
    return scenario


def _interrupt_genuine_scenario() -> _Scenario:
    scenario = _Scenario("genuine interrupt", session="session-interrupt", prompt="prompt-interrupt")
    step = _step_key("turn-interrupt", 0)
    scenario.begin(step)
    scenario.cut(step)
    scenario.add("interrupt", stepKey=step, reason="user pressed Escape")
    scenario.stop(step)
    return scenario


def _interrupt_failure_scenario() -> _Scenario:
    scenario = _Scenario("provider failure", session="session-provider-failure", prompt="prompt-provider-failure")
    step = _step_key("turn-provider-failure", 0)
    scenario.begin(step)
    scenario.cut(step)
    scenario.add("failure", stepKey=step, message="provider disconnected")
    scenario.stop(step)
    return scenario


# ---------------------------------------------------------------------------
# Scenario assertions


def _check_redelivery(
    steps: Sequence[Mapping[str, Any]],
    scenario: _Scenario | None = None,
) -> None:
    _expect(len(steps) == 6, f"redelivery: expected 6 transitions, saw {len(steps)}")
    if scenario is None:
        begin_index, cut_indices, stop_indices = 1, (2, 3), (4, 5)
    else:
        event_types = [str(event.get("type")) for event in scenario.events]
        _expect(
            event_types == ["prompt", "begin", "cut", "cut", "stop", "stop"],
            f"redelivery: unexpected event sequence {event_types}",
        )
        begin_index = event_types.index("begin")
        cut_indices = tuple(index for index, kind in enumerate(event_types) if kind == "cut")
        stop_indices = tuple(index for index, kind in enumerate(event_types) if kind == "stop")

    begin = _action(steps[begin_index])
    _expect(begin.get("kind") == "none", f"redelivery: begin emitted {begin}")
    _expect(begin.get("acknowledged") is not True, f"redelivery: begin acknowledged a reserve: {begin}")
    _expect(_turn_value(steps[begin_index], "loopHits") in (0, None), "redelivery: begin counted a loop hit")
    _expect(not _turn_value(steps[begin_index], "pending"), "redelivery: begin armed a pending action")

    first_cut_index, duplicate_cut_index = cut_indices
    first_cut = _action(steps[first_cut_index])
    _expect(first_cut.get("kind") == "none", f"redelivery: cut reserve was not a none action: {first_cut}")
    _expect(first_cut.get("acknowledged") is True, f"redelivery: cut was not acknowledged: {first_cut}")
    _expect(_turn_value(steps[first_cut_index], "loopHits") == 1, "redelivery: first cut did not count one loop hit")
    _expect(bool(_turn_value(steps[first_cut_index], "pending")), "redelivery: first cut did not persist a pending action")

    duplicate_cut = _action(steps[duplicate_cut_index])
    _expect(duplicate_cut.get("kind") == "none", f"redelivery: duplicate cut emitted {duplicate_cut}")
    _expect(duplicate_cut.get("acknowledged") is not True, f"redelivery: duplicate cut was acknowledged: {duplicate_cut}")
    _expect(_turn_value(steps[duplicate_cut_index], "loopHits") == 1, "redelivery: duplicate cut spent another loop hit")
    _expect(
        _turn_value(steps[duplicate_cut_index], "pending") == _turn_value(steps[first_cut_index], "pending"),
        "redelivery: duplicate cut changed the reserved action",
    )

    first_stop_index, duplicate_stop_index = stop_indices
    _expect_guard(steps[first_stop_index], "steer", "loop", "redelivery: first loop stop")
    before = steps[first_stop_index]
    duplicate_stop = _action(steps[duplicate_stop_index])
    _expect(duplicate_stop.get("kind") == "none", f"redelivery: duplicate stop emitted {duplicate_stop}")
    stable_budget_fields = (
        "loopHits",
        "stallHits",
        "ordinary",
        "resets",
        "continuations",
        "absolute",
        "closeouts",
        "compactions",
        "hostConsecutive",
        "hostCap",
    )
    for field in stable_budget_fields:
        _expect(
            _turn_value(steps[duplicate_stop_index], field) == _turn_value(before, field),
            f"redelivery: duplicate stop changed {field}",
        )
    before_budget = _action(before).get("budget")
    duplicate_budget = duplicate_stop.get("budget")
    if isinstance(before_budget, Mapping) and isinstance(duplicate_budget, Mapping):
        for field in stable_budget_fields:
            _expect(
                before_budget.get(field) == duplicate_budget.get(field),
                f"redelivery: duplicate stop changed action budget field {field}",
            )
    _expect(
        _turn_value(steps[duplicate_stop_index], "pending") == _turn_value(before, "pending"),
        "redelivery: duplicate stop duplicated the pending action",
    )


def _check_stale_list(
    unrelated: Sequence[Mapping[str, Any]],
    resumed: Sequence[Mapping[str, Any]],
    negated: Sequence[Mapping[str, Any]],
) -> None:
    unrelated_action = _action(unrelated[-1])
    _expect(
        unrelated_action.get("kind") == "none",
        "list freshness: repeated authoritative snapshots woke stale work on an unrelated prompt: "
        f"{unrelated_action}",
    )
    resumed_action = _action(resumed[-1])
    _expect_guard(resumed[-1], "steer", "stop", "list freshness: explicit affirmative resumption")
    selection = f"{resumed_action.get('reason', '')} {resumed_action.get('steer', '')}"
    _expect(
        "Record the gauge serial" in selection,
        "list freshness: affirmative resumption did not select the remaining task: "
        f"{resumed_action}",
    )
    negated_action = _action(negated[-1])
    _expect(
        negated_action.get("kind") == "none",
        f"list freshness: negated resumption woke stale work: {negated_action}",
    )


def _check_readiness(steps: Sequence[Mapping[str, Any]]) -> None:
    _expect(not _action(steps[2]).get("acknowledged"), "readiness: unready cut was acknowledged")
    _expect(not _turn_value(steps[2], "pending"), "readiness: unready cut armed a pending action")
    _expect(_turn_value(steps[2], "loopHits") == 0, "readiness: unready cut counted a hit")
    _expect(_action(steps[3]).get("kind") == "none", "readiness: unready stop tried to recover")
    ready_cut = _action(steps[6])
    _expect(ready_cut.get("acknowledged") is True, f"readiness: ready cut was not acknowledged: {ready_cut}")
    _expect(bool(_turn_value(steps[6], "pending")), "readiness: ready cut did not persist its repair")
    _expect(_action(steps[7]).get("kind") == "none", "readiness: foreign prompt woke the stored repair")
    _expect(bool(_turn_value(steps[7], "pending")), "readiness: foreign stop cleared the pending repair")
    _expect_guard(steps[8], "steer", "loop", "readiness: reloaded pending repair")
    _expect(_action(steps[9]).get("kind") == "none", "readiness: duplicate stop repeated the repair")


def _check_independent_sessions(
    a_steps: Sequence[Mapping[str, Any]],
    b_steps: Sequence[Mapping[str, Any]],
) -> None:
    _expect_guard(a_steps[3], "steer", "loop", "independent session A")
    _expect(_turn_value(a_steps[3], "loopHits") == 1, "independent session A did not count its hit")
    _expect(_action(b_steps[3]).get("kind") == "none", "independent session B inherited session A's pending steer")
    _expect(_turn_value(b_steps[3], "loopHits") in (0, None), "independent session B inherited session A's loop counter")
    _expect(_state(a_steps[3]).get("sessionId") == "session-A", "session A state lost its session identity")
    _expect(_state(b_steps[3]).get("sessionId") == "session-B", "session B state lost its session identity")


def _check_separate_hits(steps: Sequence[Mapping[str, Any]]) -> None:
    _expect_guard(steps[3], "steer", "loop", "separate hits: first loop")
    _expect(_turn_value(steps[3], "loopHits") == 1, "separate hits: first loop hit count")
    _expect(_turn_value(steps[3], "stallHits") in (0, None), "separate hits: loop incremented stall counter")
    _expect_guard(steps[7], "steer", "stall", "separate hits: stall")
    _expect(_turn_value(steps[7], "stallHits") == 1, "separate hits: stall hit count")
    _expect(_turn_value(steps[7], "loopHits") == 1, "separate hits: stall changed loop counter")
    _expect_guard(steps[11], "steer", "loop", "separate hits: second loop")
    _expect(_turn_value(steps[11], "loopHits") == 2, "separate hits: second loop hit count")
    _expect(_turn_value(steps[11], "stallHits") == 1, "separate hits: second loop changed stall counter")


def _check_precedence(name: str, steps: Sequence[Mapping[str, Any]]) -> None:
    if name == "precedence abort":
        _expect(_action(steps[-1]).get("kind") not in ("steer", "compact"), "abort was overridden by recovery")
        _expect(not _turn_value(steps[-1], "pending"), "abort left a pending repair")
    elif name == "precedence failure":
        _expect(_action(steps[-1]).get("kind") not in ("steer", "compact"), "provider failure was overridden")
        _expect(_turn_value(steps[-1], "terminal") is True, "provider failure did not latch terminal")
        _expect(not _turn_value(steps[-1], "pending"), "provider failure left a pending repair")
    elif name == "precedence loop over stall":
        _expect_guard(steps[-1], "steer", "loop", "pending loop must precede definite markup")
    elif name == "precedence work over ambiguous stall":
        _expect_guard(steps[-1], "steer", "stop", "verified work must precede ambiguous stall")
        _expect(_turn_value(steps[-1], "stallHits") in (0, None), "work precedence spent a stall strike")
        _expect("Keep the working tree clean" in str(_action(steps[-1]).get("steer")), "work steer did not name the open item")
    elif name == "precedence markup over work":
        _expect_guard(steps[-1], "steer", "stall", "definite markup must precede verified work")
    elif name == "precedence ambiguous stall":
        _expect_guard(steps[-1], "steer", "stall", "ambiguous stall did not run after higher priorities")
    else:
        _fail(f"unknown precedence scenario {name!r}")


def _check_ladder(steps: Sequence[Mapping[str, Any]], scenario: _Scenario) -> None:
    stop_indices = [index for index, event in enumerate(scenario.events) if event.get("type") == "stop"]
    _expect(len(stop_indices) == 9, f"ladder: expected 9 stop decisions, saw {len(stop_indices)}")
    kinds = [_action(steps[index]).get("kind") for index in stop_indices]
    expected = ["steer", "steer", "compact", "steer", "steer", "compact", "steer", "steer", "halt"]
    _expect(kinds == expected, f"ladder: expected {expected}, saw {kinds}")
    for position, index in enumerate(stop_indices, start=1):
        _expect(
            _turn_value(steps[index], "loopHits") == position,
            f"ladder: stop {position} saw loopHits={_turn_value(steps[index], 'loopHits')}",
        )
    final = steps[stop_indices[-1]]
    _expect(_turn_value(final, "compactions") == 2, "ladder: completed compaction count is not two")
    _expect(_turn_value(final, "terminal") is True, "ladder: hit nine did not latch terminal")
    _expect(not _turn_value(final, "pending"), "ladder: terminal decision left a pending repair")


def _check_shared_compaction(steps: Sequence[Mapping[str, Any]], scenario: _Scenario) -> None:
    stop_indices = [index for index, event in enumerate(scenario.events) if event.get("type") == "stop"]
    kinds = [_action(steps[index]).get("kind") for index in stop_indices]
    _expect(kinds.count("compact") == 2, f"shared compactions: expected two compact actions, saw {kinds}")
    _expect("halt" in kinds, f"shared compactions: third compactable strike did not halt: {kinds}")
    _expect(kinds.index("halt") == len(kinds) - 1, f"shared compactions: recovery continued after halt: {kinds}")
    final = steps[stop_indices[-1]]
    _expect(_turn_value(final, "compactions") == 2, "shared compactions: completed count is not two")
    _expect(_turn_value(final, "terminal") is True, "shared compactions: exhaustion did not latch terminal")


def _check_unsupported_compaction(steps: Sequence[Mapping[str, Any]], scenario: _Scenario) -> None:
    stop_indices = [index for index, event in enumerate(scenario.events) if event.get("type") == "stop"]
    kinds = [_action(steps[index]).get("kind") for index in stop_indices]
    _expect(kinds == ["steer", "steer", "halt"], f"unsupported compaction fallback was {kinds}")
    final = steps[stop_indices[-1]]
    _expect(_turn_value(final, "compactions") in (0, None), "unsupported profile spent a completed compaction")
    _expect(_turn_value(final, "terminal") is True, "unsupported profile did not latch terminal")
    reason = _reason(final).lower()
    _expect(
        any(token in reason for token in ("compact", "unsupported", "unavailable", "halt", "headless", "print")),
        f"unsupported fallback did not expose a visible reason: {_reason(final)!r}",
    )


def _stop_actions(steps: Sequence[Mapping[str, Any]], scenario: _Scenario) -> list[Mapping[str, Any]]:
    return [
        steps[index]
        for index, event in enumerate(scenario.events)
        if event.get("type") == "stop"
    ]


def _check_stop_budget(
    base_steps: Sequence[Mapping[str, Any]],
    base_scenario: _Scenario,
    steps: Sequence[Mapping[str, Any]],
    scenario: _Scenario,
) -> None:
    base = _stop_actions(base_steps, base_scenario)
    base_kinds = [str(_action(step).get("kind")) for step in base]
    base_steers = base_kinds.count("steer")
    _expect(10 <= base_steers <= 12, f"stop budget: initial ten-request budget produced {base_kinds}")
    base_halt = next((index for index, kind in enumerate(base_kinds) if kind == "halt"), None)
    _expect(base_halt is not None, f"stop budget: no-completion run never halted: {base_kinds}")
    _expect(base_halt == base_steers, f"stop budget: halt was not adjacent to the initial budget: {base_kinds}")
    _expect(all(kind in ("none", "halt") for kind in base_kinds[base_halt + 1 :]), "stop budget: recovery continued after base halt")
    _expect(_turn_value(base[base_halt], "terminal") is True, "stop budget: base halt did not latch terminal")
    _expect(_turn_value(base[base_halt], "resets", 0) in (0, None), "stop budget: unearned completion reset the initial budget")

    full = _stop_actions(steps, scenario)
    full_kinds = [str(_action(step).get("kind")) for step in full]
    first_halt = next((index for index, kind in enumerate(full_kinds) if kind == "halt"), None)
    _expect(first_halt is not None, "stop budget: completion credits never reached a terminal halt")
    continuations = full_kinds[:first_halt]
    _expect(all(kind in ("steer", "compact") for kind in continuations), f"stop budget: invalid action before halt: {full_kinds}")
    _expect(len(continuations) == 110, f"stop budget: expected exactly 110 continuations, saw {len(continuations)}")
    _expect(all(kind in ("none", "halt") for kind in full_kinds[first_halt + 1 :]), "stop budget: recovery continued after ceiling")
    final = full[first_halt]
    _expect(_turn_value(final, "closeouts") == 2, "stop budget: expected exactly two exhausted closeout attempts")
    _expect(_turn_value(final, "terminal") is True, "stop budget: ceiling halt did not latch terminal")
    _expect(_turn_value(final, "resets") == 10, "stop budget: expected exactly ten verified completion resets")


def _check_native_cap(steps: Sequence[Mapping[str, Any]], scenario: _Scenario) -> None:
    decisions = _stop_actions(steps, scenario)
    kinds = [str(_action(step).get("kind")) for step in decisions]
    stop_events = [event for event in scenario.events if event.get("type") == "stop"]
    _expect(
        all(event.get("otherHookContinued") is True for event in stop_events),
        "native cap: scenario did not keep another Stop hook continuing",
    )
    steers = sum(kind == "steer" for kind in kinds)
    _expect(steers == 8, f"native cap: plugin issued {steers} continuations under the eight cap: {kinds}")
    first_halt = next((index for index, kind in enumerate(kinds) if kind == "halt"), None)
    _expect(first_halt == 8, f"native cap: expected halt on the ninth decision, saw {kinds}")
    _expect(all(kind in ("none", "halt") for kind in kinds[first_halt + 1 :]), "native cap: continued after host halt")
    _expect(_turn_value(decisions[first_halt], "terminal") is True, "native cap: halt did not latch terminal")


def _check_guard_settings(
    steps: Sequence[Mapping[str, Any]],
    scenario: _Scenario,
    expected_kind: str,
    expected_guard: str | None,
    *,
    work: bool,
    disabled: Sequence[str],
) -> None:
    """Compare one isolated switch case with the active owner's exact decision."""

    stop_indices = [
        index for index, event in enumerate(scenario.events)
        if event.get("type") == "stop"
    ]
    if len(stop_indices) != 1:
        _fail(f"guard settings: expected one Stop decision, saw {len(stop_indices)}")
    step = steps[stop_indices[0]]
    action = _action(step)
    context = f"guard settings {scenario.name!r}"
    if expected_kind == "none":
        _expect_quiet_action(step, context)
    else:
        _expect_guard(step, expected_kind, expected_guard or "", context)
        _expect(
            isinstance(action.get("steer"), str) and bool(action["steer"]),
            f"{context}: active owner did not expose visible steer guidance: {action}",
        )
        if expected_guard == "stop":
            _expect(
                "Keep the working tree clean" in str(action.get("steer")),
                f"{context}: stop steer did not name the verified open task: {action}",
            )

    settings = _state(step).get("settings")
    _expect(isinstance(settings, Mapping), f"{context}: state has no settings object")
    for guard in ("loop", "stall", "stop"):
        expected = guard not in disabled
        _expect(
            settings.get(guard) == expected,
            f"{context}: {guard} setting was {settings.get(guard)!r}, expected {expected}",
        )

    expected_loop_hits = 1 if expected_guard == "loop" else 0
    expected_stall_hits = 1 if expected_guard == "stall" else 0
    expected_continuations = 0 if expected_kind == "none" else 1
    _expect(
        _turn_value(step, "loopHits") == expected_loop_hits,
        f"{context}: loop accounting was {_turn_value(step, 'loopHits')!r}, "
        f"expected {expected_loop_hits}",
    )
    _expect(
        _turn_value(step, "stallHits") == expected_stall_hits,
        f"{context}: stall accounting was {_turn_value(step, 'stallHits')!r}, "
        f"expected {expected_stall_hits}",
    )
    _expect(
        _turn_value(step, "continuations") == expected_continuations,
        f"{context}: continuation accounting was {_turn_value(step, 'continuations')!r}, "
        f"expected {expected_continuations}",
    )
    _expect(_turn_value(step, "resets") == 0, f"{context}: inactive stop owner granted a reset")
    _expect(_turn_value(step, "terminal") is False, f"{context}: test case latched a terminal turn")

    worklist = _state(step).get("worklist")
    _expect(isinstance(worklist, Mapping), f"{context}: state has no work list")
    _expect(worklist.get("verified") is True, f"{context}: work list is not verified")
    items = worklist.get("items")
    _expect(isinstance(items, list), f"{context}: work list has no items array")
    _expect(
        all(isinstance(item, Mapping) for item in items),
        f"{context}: work list contains a non-object item: {items!r}",
    )
    expected_items = {str(task["id"]): "pending" for task in _base_work()} if work else {}
    actual_items = {
        str(item.get("id")): item.get("status")
        for item in items
    }
    _expect(
        actual_items == expected_items,
        f"{context}: inactive or active owner consumed the verified work list: {actual_items}",
    )


def _check_disable(steps: Sequence[Mapping[str, Any]], scenario: _Scenario) -> None:
    stop_indices = [index for index, event in enumerate(scenario.events) if event.get("type") == "stop"]
    stop_actions = [steps[index] for index in stop_indices]
    expected = [
        ("steer", "loop"),
        ("steer", "stop"),
        ("steer", "loop"),
        ("steer", "stop"),
        ("steer", "stop"),
        ("steer", "stall"),
        ("steer", "stop"),
        ("none", None),
        ("steer", "stop"),
    ]
    _expect(
        len(stop_actions) == len(expected),
        f"disable settings: expected {len(expected)} stop decisions, saw {len(stop_actions)}",
    )
    for index, ((kind, guard), step) in enumerate(zip(expected, stop_actions)):
        if guard is None:
            _expect_quiet_action(step, f"disable settings: clean stop {index}")
        else:
            _expect_guard(step, kind, guard, f"disable settings: stop {index}")

    for index, guard_name, enabled in (
        (1, "loop", False),
        (2, "loop", True),
        (3, "stall", False),
        (4, "stall", True),
        (5, "stop", False),
        (6, "stop", True),
    ):
        _expect(
            _state(stop_actions[index]).get("settings", {}).get(guard_name) is enabled,
            f"disable settings: {guard_name} toggle did not persist at stop {index}",
        )

    _expect(
        _turn_value(stop_actions[1], "loopHits") == _turn_value(stop_actions[0], "loopHits"),
        "disable settings: disabled loop owner counted a loop while work was active",
    )
    _expect(
        _turn_value(stop_actions[3], "stallHits") == _turn_value(stop_actions[2], "stallHits"),
        "disable settings: disabled stall owner counted an ambiguous ending while work was active",
    )
    _expect(
        _turn_value(stop_actions[5], "resets") == _turn_value(stop_actions[4], "resets"),
        "disable settings: disabled stop owner granted a completion reset",
    )
    worklist = _state(stop_actions[5]).get("worklist")
    items = worklist.get("items") if isinstance(worklist, Mapping) else None
    statuses = {
        str(item.get("id")): item.get("status")
        for item in items or []
        if isinstance(item, Mapping)
    }
    _expect(
        all(statuses.get(str(task["id"])) == "pending" for task in _base_work()),
        f"disable settings: disabled stop consumed verified work: {statuses}",
    )
    _expect(
        "Keep the working tree clean" in str(_action(stop_actions[6]).get("steer")),
        "disable settings: re-enabled stop did not select the previously eligible task",
    )

    terminal_step = stop_actions[7]
    _expect(_turn_value(terminal_step, "terminal") is True, "disable settings: terminal failure did not latch")
    _expect(not _turn_value(terminal_step, "pending"), "disable settings: terminal failure left pending guidance")
    fresh_step = stop_actions[8]
    _expect(_turn_value(fresh_step, "terminal") is False, "disable settings: genuine prompt did not clear terminal")
    _expect_guard(fresh_step, "steer", "stop", "disable settings: genuine prompt")
    _expect(
        "New request remains open" in str(_action(fresh_step).get("steer")),
        "disable settings: genuine prompt did not select its verified task",
    )


def _check_budget_reset(
    steps: Sequence[Mapping[str, Any]],
    scenario: _Scenario,
    handoff_steps: Sequence[Mapping[str, Any]],
    handoff_scenario: _Scenario,
) -> None:
    prompt_state = steps[0]
    initial_budget = _turn_value(prompt_state, "ordinary")
    stop_indices = [index for index, event in enumerate(scenario.events) if event.get("type") == "stop"]
    after_first = steps[stop_indices[0]]
    _expect(_turn_value(after_first, "ordinary") != initial_budget, "budget reset: first continuation did not spend budget")
    begin_indices = [
        index for index, event in enumerate(scenario.events) if event.get("type") == "begin"
    ]
    duplicate_begin_index = begin_indices[1]
    _expect(
        _turn_value(steps[duplicate_begin_index], "ordinary") == _turn_value(after_first, "ordinary"),
        "budget reset: redelivered begin reset the logical budget",
    )
    new_prompt_index = next(
        index
        for index, event in enumerate(scenario.events)
        if event.get("type") == "prompt" and event.get("promptId") == "prompt-reset-new"
    )
    _expect(
        _turn_value(steps[new_prompt_index], "ordinary") == initial_budget,
        "budget reset: genuine prompt did not start the same initial budget",
    )
    _expect(
        _action(steps[stop_indices[-1]]).get("kind") == "steer",
        "budget reset: new genuine prompt could not recover fresh work",
    )

    handoff_stop_indices = [index for index, event in enumerate(handoff_scenario.events) if event.get("type") == "stop"]
    before_handoff = handoff_steps[handoff_stop_indices[2]]
    handoff_prompt_index = next(
        index
        for index, event in enumerate(handoff_scenario.events)
        if event.get("type") == "prompt" and event.get("promptId") == "prompt-handoff-plugin"
    )
    _expect(
        _turn_value(handoff_steps[handoff_prompt_index], "ordinary") == _turn_value(before_handoff, "ordinary"),
        "budget reset: plugin handoff reset the logical budget",
    )
    _expect(
        _state(handoff_steps[handoff_prompt_index]).get("sessionId") == "session-handoff",
        "budget reset: plugin handoff lost its session",
    )
    handoff_stop_index = handoff_stop_indices[3]
    _expect_guard(
        handoff_steps[handoff_stop_index],
        "steer",
        "stop",
        "budget reset: plugin handoff stop",
    )
    handoff_action = _action(handoff_steps[handoff_stop_index])
    handoff_selection = f"{handoff_action.get('reason', '')} {handoff_action.get('steer', '')}"
    _expect(
        "Handoff task remains open" in handoff_selection,
        f"budget reset: plugin handoff stop did not select its open task: {handoff_action}",
    )
    _expect(
        _turn_value(handoff_steps[handoff_stop_index], "ordinary")
        == _turn_value(before_handoff, "ordinary") - 1,
        "budget reset: plugin handoff stop did not spend exactly one logical continuation",
    )
    _expect(
        _turn_value(handoff_steps[handoff_stop_index], "resets", 0)
        == _turn_value(before_handoff, "resets", 0),
        "budget reset: plugin handoff stop reset the completion budget",
    )
    _expect(
        _turn_value(handoff_steps[handoff_stop_index], "continuations")
        == _turn_value(before_handoff, "continuations") + 1,
        "budget reset: plugin handoff stop did not preserve the logical continuation count",
    )
    human_index = next(
        index
        for index, event in enumerate(handoff_scenario.events)
        if event.get("type") == "prompt" and event.get("promptId") == "prompt-handoff-human"
    )
    initial_handoff_budget = _turn_value(handoff_steps[0], "ordinary")
    _expect(
        _turn_value(handoff_steps[human_index], "ordinary") == initial_handoff_budget,
        "budget reset: genuine human resumption did not reset the budget",
    )
    _expect(
        _action(handoff_steps[handoff_stop_indices[-1]]).get("kind") == "steer",
        "budget reset: genuine human resumption could not recover fresh work",
    )


def _check_tool_credit(steps: Sequence[Mapping[str, Any]], scenario: _Scenario) -> None:
    event_types = [event.get("type") for event in scenario.events]
    first_stop = next(index for index, kind in enumerate(event_types) if kind == "stop")
    bash_index = next(index for index, event in enumerate(scenario.events) if event.get("name") == "Bash")
    update_index = next(index for index, event in enumerate(scenario.events) if event.get("name") == "TaskUpdate")
    second_stop = max(index for index, kind in enumerate(event_types) if kind == "stop")
    resets_after_first = _turn_value(steps[first_stop], "resets", 0)
    _expect(
        _turn_value(steps[bash_index], "resets", 0) == resets_after_first,
        "tool credit: a plain Bash call reset the plugin completion budget",
    )
    _expect(
        _turn_value(steps[update_index], "resets", 0) == resets_after_first,
        "tool credit: TaskUpdate reset the budget before the next Stop decision",
    )
    _expect(
        _turn_value(steps[second_stop], "resets", 0) == resets_after_first + 1,
        "tool credit: verified completion did not grant exactly one ten-request reset",
    )


def _check_interrupt(name: str, steps: Sequence[Mapping[str, Any]]) -> None:
    final = steps[-1]
    _expect(_action(final).get("kind") not in ("steer", "compact"), f"{name}: interrupt was overridden by recovery")
    _expect(not _turn_value(final, "pending"), f"{name}: interrupt left a pending recovery")
    if name == "pending user":
        _expect(_turn_value(final, "terminal") is not True, "pending user incorrectly latched a terminal failure")
    else:
        _expect(_turn_value(final, "terminal") is True, f"{name}: interrupt/failure did not latch terminal")
