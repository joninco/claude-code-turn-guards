"""Independent transport-failure cases for the turn-guard recovery policy.

The component checks exercise the pure ``classifyTransport`` decision table.
The installed checks use the stock Claude Code CLI against a fresh loopback
Messages provider for every run. They observe physical POSTs, native transcript
rows, the CLI result, peer closes, bounded time and benign tool effects.

All labels name the reference obligation ``transport-failure``.
"""

from __future__ import annotations

import copy
import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Mapping

from qa.driver import (
    _SessionState,
    _build_command,
    _clean_env,
    _make_server,
    _prepare_config,
    run_session,
    text_events,
    tool_events,
)
from qa.cases.streams import _is_expected_peer_close_diagnostic
from qa.oracle import assert_observations
from qa.verify import call_js, node_case

__all__ = ["controls", "installed", "component"]

_OBLIGATION = "transport-failure"
_CLEAN_PROMPT = "Return the clean transport fixture."
_CLEAN_TEXT = "The clean transport fixture is complete."
_MISSING_PROMPT = "Return the incomplete transport fixture."
_MISSING_TEXT = "The missing-finish transport fixture is complete."
_RECOVERY_PROMPT = "Inspect the transport recovery fixture."
_RECOVERY_STALL = "The transport recovery needs one more step:"
_RECOVERY_TEXT = "The transport recovery completed."
_IDLE_PROMPT = "Return the bounded idle transport fixture."
_IDLE_PREFIX = "The idle transport fixture is"
_IDLE_TEXT = "The idle transport retry completed."
_LONG_PROMPT = "Run the long transport tool exactly once."
_LONG_TEXT = "The long transport tool completed."
_LONG_EFFECT = "transport-tool-effect"
_LONG_TOOL_ID = "toolu_transport_long"
_STRUCTURED_PROMPT = "Return the structured transport fixture."
_STRUCTURED_SCHEMA = {
    "type": "object",
    "required": ["answer"],
    "properties": {"answer": {"type": "string"}},
    "additionalProperties": False,
}
_STRUCTURED_ANSWER = {"answer": "bounded-transport"}

# The supported verbatim family from the stream qualification: four adjacent
# copies of this 48-code-unit unit cross the detector's 180-unit threshold.
_MANAGED_LOOP_UNIT = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUV"
_MANAGED_LOOP_PREFIX = "The instrument reading is stable.\n"
_MANAGED_LOOP_REPEATS = 60
_MANAGED_LOOP_CHUNKS = [_MANAGED_LOOP_PREFIX] + [
    _MANAGED_LOOP_UNIT
] * _MANAGED_LOOP_REPEATS
_MANAGED_LOOP_TEXT = "".join(_MANAGED_LOOP_CHUNKS)
_MANAGED_LOOP_PROMPT = "Read the instrument and report the stable value."
_MANAGED_RECOVERY_TEXT = "The instrument reading is stable."
_MANAGED_STALL_PROMPT = "Inspect the instrument and state the next check."
_MANAGED_STALL_TEXT = "The next instrument check is:"
_MANAGED_TASK_PROMPT = "Record one instrument task and report completion."
_MANAGED_TASK_TEXT = "The instrument task is recorded."
_MANAGED_TASK_ID = "toolu_managed_task"

# The stock CLI's byte watchdog is configurable. Ten seconds keeps the gate
# practical while still measuring an actual peer close and non-streaming retry.
_IDLE_ENV = {
    "CLAUDE_CODE_MAX_RETRIES": "0",
    "CLAUDE_BYTE_STREAM_IDLE_TIMEOUT_MS": "10000",
}


def _fail(message: str) -> None:
    raise AssertionError(message)


def _label(phase: str, detail: str) -> str:
    return f"{_OBLIGATION} {phase}: {detail}"


def _tail(value: object, limit: int = 900) -> str:
    text = str(value or "")
    return text[-limit:]


def _request_body(request: Mapping[str, Any], label: str) -> Mapping[str, Any]:
    body = request.get("body")
    if not isinstance(body, Mapping):
        _fail(f"{label}: captured POST has no decoded Messages body")
    return body


_DRIVER_PATH = re.compile(r"/tmp/claude-host-driver-[^/\s\"']+")


def _normalised_json(value: Any) -> Any:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True)
    return json.loads(_DRIVER_PATH.sub("<driver>", raw))


def _normalised_messages(body: Mapping[str, Any]) -> Any:
    return _normalised_json(body.get("messages"))


def _event_names(request: Mapping[str, Any]) -> list[str]:
    frames = request.get("events_sent")
    if not isinstance(frames, list):
        return []
    result: list[str] = []
    for frame in frames:
        if isinstance(frame, Mapping) and isinstance(frame.get("event"), str):
            result.append(frame["event"])
    return result


def _user_texts(body: Mapping[str, Any]) -> list[str]:
    messages = body.get("messages")
    if not isinstance(messages, list):
        return []
    texts: list[str] = []
    for message in messages:
        if not isinstance(message, Mapping) or message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str):
            texts.append(content)
            continue
        if not isinstance(content, list):
            continue
        for block in content:
            if (
                isinstance(block, Mapping)
                and block.get("type") == "text"
                and isinstance(block.get("text"), str)
                and block["text"].strip()
            ):
                texts.append(block["text"])
    return texts


def _new_user_texts(before: Mapping[str, Any], after: Mapping[str, Any]) -> list[str]:
    earlier = set(_user_texts(before))
    return [text for text in _user_texts(after) if text not in earlier]


def _native_assistant_rows(trace: Mapping[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    transcript = trace.get("transcript")
    if not isinstance(transcript, list):
        return rows
    for row in transcript:
        if not isinstance(row, Mapping) or row.get("type") != "assistant":
            continue
        message = row.get("message")
        if not isinstance(message, Mapping):
            continue
        content = message.get("content")
        text_parts: list[str] = []
        tool_names: list[str] = []
        if isinstance(content, str):
            text_parts.append(content)
        elif isinstance(content, list):
            for block in content:
                if not isinstance(block, Mapping):
                    continue
                if block.get("type") == "text" and isinstance(block.get("text"), str):
                    text_parts.append(block["text"])
                elif block.get("type") == "tool_use" and isinstance(
                    block.get("name"), str
                ):
                    tool_names.append(block["name"])
        rows.append(
            {
                "text": "".join(text_parts),
                "stop_reason": message.get("stop_reason"),
                "tool_names": tool_names,
                "is_api_error": row.get("isApiErrorMessage") is True,
                "error": row.get("error"),
            }
        )
    return rows


def _cli_payload(trace: Mapping[str, Any], label: str) -> Mapping[str, Any]:
    if trace.get("timed_out") is True:
        _fail(f"{label}: the stock CLI timed out")
    stdout = trace.get("stdout")
    if not isinstance(stdout, str) or not stdout.strip():
        _fail(
            f"{label}: the stock CLI wrote no JSON result; stderr={_tail(trace.get('stderr'))!r}"
        )
    try:
        payload = json.loads(stdout)
    except ValueError as exc:
        _fail(
            f"{label}: the stock CLI output was not one JSON value: {exc}: {_tail(stdout)!r}"
        )
    if not isinstance(payload, Mapping):
        _fail(f"{label}: the stock CLI result was not a JSON object")
    return payload


def _require_success(
    trace: Mapping[str, Any], payload: Mapping[str, Any], label: str
) -> None:
    if trace.get("exit") != 0:
        _fail(
            f"{label}: the stock CLI exited {trace.get('exit')!r}; "
            f"stderr={_tail(trace.get('stderr'))!r}"
        )
    if payload.get("is_error") is True:
        _fail(
            f"{label}: the stock CLI reported a native API error: {payload.get('result')!r}"
        )


def _require_no_fixture_errors(trace: Mapping[str, Any], label: str) -> None:
    errors = trace.get("errors")
    if errors:
        _fail(f"{label}: driver or fixture errors: {errors[0]!r}")


def _oracle_trace(trace: Mapping[str, Any]) -> dict[str, Any]:
    view = copy.deepcopy(dict(trace))
    requests = view.get("requests")
    if isinstance(requests, list):
        for request in requests:
            if not isinstance(request, dict):
                continue
            frames = request.get("events_sent")
            if not isinstance(frames, list):
                continue
            request["events_sent"] = [
                (frame["event"], frame["data"])
                if isinstance(frame, Mapping) and "event" in frame and "data" in frame
                else frame
                for frame in frames
            ]
    return view


def _assistant_message_texts(body: Mapping[str, Any]) -> list[str]:
    """Return text from assistant messages in one decoded Messages body."""

    messages = body.get("messages")
    if not isinstance(messages, list):
        return []
    texts: list[str] = []
    for message in messages:
        if not isinstance(message, Mapping) or message.get("role") != "assistant":
            continue
        content = message.get("content")
        if isinstance(content, str):
            texts.append(content)
            continue
        if not isinstance(content, list):
            continue
        parts = [
            block["text"]
            for block in content
            if isinstance(block, Mapping)
            and block.get("type") == "text"
            and isinstance(block.get("text"), str)
        ]
        if parts:
            texts.append("".join(parts))
    return texts


def _check_unrestricted_cut(trace: Mapping[str, Any]) -> Mapping[str, Any]:
    """Validate the unrestricted supported-loop cut and its clean recovery.

    The stock host may close the first response after the loop detector has
    accepted four copies but while the loopback provider is still writing later
    copies.  The driver records that socket close as one diagnostic.  This
    check admits only the independently recognized diagnostic for request 0;
    every other driver or fixture diagnostic remains fatal.  It also proves
    that the cut happened after the threshold and before the full 60-copy draw,
    that the native transcript retained the assistant prefix, and that the
    following request carries the clean assistant message without the repeated
    unit.
    """

    label = _label(
        "installed",
        "unrestricted supported loop draw closes early and makes one clean recovery",
    )
    errors = trace.get("errors")
    if errors and not _is_expected_peer_close_diagnostic(trace, 0):
        detail = errors[0] if isinstance(errors, list) and errors else errors
        _fail(f"{label}: unexpected driver or fixture error: {detail!r}")

    payload = _cli_payload(trace, label)
    _require_success(trace, payload, label)
    if payload.get("stop_reason") != "end_turn":
        _fail(
            f"{label}: native stop_reason was {payload.get('stop_reason')!r}, "
            "expected end_turn"
        )
    if payload.get("result") != _MANAGED_RECOVERY_TEXT:
        _fail(
            f"{label}: native result was {payload.get('result')!r}, "
            f"expected {_MANAGED_RECOVERY_TEXT!r}"
        )

    requests = trace.get("requests")
    if not isinstance(requests, list) or len(requests) != 2:
        _fail(
            f"{label}: expected one cut and one recovery, got "
            f"{len(requests or [])} POSTs"
        )
    first, second = requests
    if not isinstance(first, Mapping) or not isinstance(second, Mapping):
        _fail(f"{label}: captured requests were not objects")
    if first.get("status") != 200 or second.get("status") != 200:
        _fail(
            f"{label}: request statuses were {first.get('status')!r}/"
            f"{second.get('status')!r}, expected 200/200"
        )
    if (
        first.get("peer_closed") is not True
        or first.get("terminal_sent") is not False
        or "message_stop" in _event_names(first)
    ):
        _fail(
            f"{label}: active loop guard did not close early: "
            f"peer_closed={first.get('peer_closed')!r}, "
            f"terminal={first.get('terminal_sent')!r}"
        )

    first_events = first.get("events_sent")
    if not isinstance(first_events, list) or not first_events:
        _fail(f"{label}: the cut POST recorded no source frames")
    first_frame = first_events[0]
    first_payload = first_frame.get("data") if isinstance(first_frame, Mapping) else None
    if (
        not isinstance(first_frame, Mapping)
        or first_frame.get("event") != "message_start"
        or not isinstance(first_payload, Mapping)
        or first_payload.get("type") != "message_start"
    ):
        _fail(f"{label}: the cut POST did not start a real Messages stream")
    if "content_block_start" not in _event_names(first):
        _fail(f"{label}: the cut POST has no message content source")

    source_texts: list[str] = []
    for frame in first_events:
        if not isinstance(frame, Mapping) or frame.get("event") != "content_block_delta":
            continue
        payload_data = frame.get("data")
        if not isinstance(payload_data, Mapping):
            continue
        delta = payload_data.get("delta")
        if not isinstance(delta, Mapping):
            continue
        text = delta.get("text")
        if isinstance(text, str):
            source_texts.append(text)
    source_text = "".join(source_texts)
    sent_units = source_text.count(_MANAGED_LOOP_UNIT)
    if sent_units < 4 or sent_units >= _MANAGED_LOOP_REPEATS:
        _fail(
            f"{label}: {sent_units} scheduled copies reached the wire before "
            f"the cut; expected at least 4 and fewer than {_MANAGED_LOOP_REPEATS}"
        )
    if _MANAGED_LOOP_PREFIX not in source_text:
        _fail(f"{label}: the cut POST lost the assistant source prefix")

    if (
        second.get("terminal_sent") is not True
        or second.get("peer_closed") is not False
    ):
        _fail(f"{label}: the recovery POST did not finish")
    second_events = second.get("events_sent")
    if not isinstance(second_events, list) or not second_events:
        _fail(f"{label}: the recovery POST recorded no stream frames")
    if "message_stop" not in _event_names(second):
        _fail(f"{label}: the recovery POST recorded no message_stop")

    first_body = _request_body(first, label)
    second_body = _request_body(second, label)
    if second_body.get("stream") is not True:
        _fail(f"{label}: the recovery wire was not a streaming Messages request")
    first_model = first_body.get("model")
    second_model = second_body.get("model")
    if (
        not isinstance(first_model, str)
        or not first_model.strip()
        or second_model != first_model
    ):
        _fail(
            f"{label}: request models were {first_model!r}/{second_model!r}, "
            "not one real Messages model"
        )
    second_messages = second_body.get("messages")
    if not isinstance(second_messages, list) or not second_messages:
        _fail(f"{label}: the recovery wire carried no message history")
    assistant_texts = _assistant_message_texts(second_body)
    if not any(_MANAGED_LOOP_PREFIX in text for text in assistant_texts):
        _fail(f"{label}: the recovery wire lost the clean assistant prefix")
    if _MANAGED_LOOP_UNIT in json.dumps(second_body, ensure_ascii=False):
        _fail(f"{label}: the recovery wire repeated the cut unit")

    rows = _native_assistant_rows(trace)
    if not rows:
        _fail(f"{label}: the native transcript has no assistant text")
    original_text = rows[0].get("text")
    if (
        not isinstance(original_text, str)
        or _MANAGED_LOOP_PREFIX not in original_text
        or _MANAGED_LOOP_UNIT * 4 not in original_text
    ):
        _fail(f"{label}: native assistant text lost the original cut prefix")

    try:
        assert_observations(
            _oracle_trace(trace),
            disconnect_at=0,
            retained=[_MANAGED_LOOP_PREFIX, _MANAGED_LOOP_UNIT * 4],
            requests={
                0: {"contains": [_MANAGED_LOOP_PROMPT]},
                1: {
                    "contains": [_MANAGED_LOOP_PROMPT, _MANAGED_LOOP_PREFIX],
                    "absent": [_MANAGED_LOOP_UNIT],
                },
            },
            effects=[],
        )
    except AssertionError as exc:
        _fail(f"{label}: external oracle rejected the unrestricted cut: {exc}")
    return payload


def _assert_clean_trace(
    trace: Mapping[str, Any],
    label: str,
    *,
    text: str,
    prompt: str,
    native_rows: int = 1,
    delta_count: int = 1,
) -> Mapping[str, Any]:
    _require_no_fixture_errors(trace, label)
    payload = _cli_payload(trace, label)
    _require_success(trace, payload, label)
    if payload.get("stop_reason") != "end_turn":
        _fail(
            f"{label}: native stop_reason was {payload.get('stop_reason')!r}, expected end_turn"
        )
    if payload.get("result") != text:
        _fail(
            f"{label}: native result was {payload.get('result')!r}, expected {text!r}"
        )

    requests = trace.get("requests")
    if not isinstance(requests, list) or len(requests) != 1:
        _fail(
            f"{label}: clean completion made {len(requests or [])} POSTs, expected one"
        )
    request = requests[0]
    if (
        request.get("terminal_sent") is not True
        or request.get("peer_closed") is not False
    ):
        _fail(
            f"{label}: clean stream did not end natively "
            f"(terminal={request.get('terminal_sent')!r}, peer_closed={request.get('peer_closed')!r})"
        )
    names = _event_names(request)
    expected_names = [
        "message_start",
        "content_block_start",
        *(["content_block_delta"] * delta_count),
        "content_block_stop",
        "message_delta",
        "message_stop",
    ]
    if names != expected_names:
        _fail(f"{label}: clean SSE framing changed: {names!r}")

    rows = _native_assistant_rows(trace)
    if len(rows) != native_rows:
        _fail(f"{label}: got {len(rows)} native assistant rows, expected {native_rows}")
    if not rows:
        _fail(f"{label}: no native assistant row")
    if rows[-1].get("stop_reason") != "end_turn":
        _fail(
            f"{label}: native assistant stop_reason was {rows[-1].get('stop_reason')!r}"
        )
    if text not in rows[-1].get("text", ""):
        _fail(f"{label}: native assistant text did not retain {text!r}")

    try:
        assert_observations(
            _oracle_trace(trace),
            retained=[text],
            requests={0: {"contains": [prompt]}},
            effects=[],
        )
    except AssertionError as exc:
        _fail(f"{label}: external oracle rejected the clean trace: {exc}")
    return payload


def _timed_run(
    respond: Callable[[dict[str, Any], int, Path], Any], **kwargs: Any
) -> tuple[dict[str, Any], float]:
    started = time.monotonic()
    trace = run_session(respond, **kwargs)
    return trace, time.monotonic() - started


def _run_pair(
    respond: Callable[[dict[str, Any], int, Path], Any],
    *,
    plugin: Path | None,
    **kwargs: Any,
) -> tuple[tuple[dict[str, Any], float], tuple[dict[str, Any], float]]:
    with ThreadPoolExecutor(max_workers=2) as executor:
        absent = executor.submit(_timed_run, respond, plugin=None, **kwargs)
        candidate = executor.submit(_timed_run, respond, plugin=plugin, **kwargs)
        return absent.result(), candidate.result()


def _require_plugin(plugin: str | Path) -> Path:
    path = Path(plugin).expanduser().resolve()
    required = [
        path / ".claude-plugin" / "plugin.json",
        path / "hooks" / "register.js",
        path / "src" / "transport.js",
    ]
    missing = [str(item) for item in required if not item.is_file()]
    if missing:
        raise RuntimeError(
            "installed transport qualification is unavailable because the packaged "
            f"plugin lacks: {', '.join(missing)}"
        )
    return path


def _make_observer_plugin(
    root: Path, name: str, *, classic: bool, agent_overlap: bool = False
) -> tuple[Path, Path]:
    """Create a test-owned observer that only records and passes events onward.

    ``agent_overlap`` adds a bounded barrier between the first child
    ``turn.step`` and the subsequent main continuation.  Both native steps stay
    open until the other participant arrives, so their engine sends expose two
    independent actors at once.  The initial main step is never delayed because
    it is the step that dispatches the Agent tool.
    """

    plugin = root / f"{name} plugin"
    (plugin / ".claude-plugin").mkdir(parents=True)
    (plugin / "hooks").mkdir()
    (plugin / ".claude-plugin" / "plugin.json").write_text(
        json.dumps(
            {
                "name": name,
                "version": "0.1.0",
                "description": "Test-owned native actor and delivery observer.",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    marker = root / f"{name}.jsonl"
    (plugin / "hooks" / "observe.py").write_text(
        """import json
import sys
from pathlib import Path

record = json.load(sys.stdin)
channel = sys.argv[2] if len(sys.argv) > 2 else "mod"
if channel == "classic":
    record = {
        key: record.get(key)
        for key in ("hook_event_name", "prompt_id", "session_id")
    }
record["channel"] = channel
with Path(sys.argv[1]).open("a", encoding="utf-8") as handle:
    handle.write(json.dumps(record, separators=(",", ":")) + "\\n")
""",
        encoding="utf-8",
    )
    hooks: dict[str, Any] = {"modules": ["./register.js"]}
    if classic:
        hooks["hooks"] = {
            event: [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": "python3",
                            "args": [
                                "${CLAUDE_PLUGIN_ROOT}/hooks/observe.py",
                                str(marker),
                                "classic",
                            ],
                        }
                    ]
                }
            ]
            for event in ("SessionStart", "UserPromptSubmit", "Stop")
        }
    (plugin / "hooks" / "hooks.json").write_text(
        json.dumps(hooks) + "\n", encoding="utf-8"
    )

    register = r"""const open = [];
const agentOverlap = __AGENT_OVERLAP__;
const overlapTimeoutMs = 4000;
// The initial main step dispatches the Agent, so it must pass without waiting.
// The first child step and the subsequent main step stay open together.
let firstMainPassed = false;
let childStep = null;
let mainStep = null;
let resolveChild;
let resolveMain;
const childReady = new Promise((resolve) => {
  resolveChild = resolve;
});
const mainReady = new Promise((resolve) => {
  resolveMain = resolve;
});

const log = async ($, row) =>
  $.process.run(['python3', $.plugin.root + '/hooks/observe.py', __MARKER__, 'mod'], {
    stdin: JSON.stringify(row),
  });

async function waitForOverlap($, role, id, index, peer) {
  let timer = null;
  try {
    await Promise.race([
      peer,
      new Promise((_, reject) => {
        timer = setTimeout(() => {
          const missing = role === 'child' ? 'main continuation' : 'child';
          reject(new Error(
            `${role} step ${id} did not meet its ${missing} peer within ${overlapTimeoutMs}ms`
          ));
        }, overlapTimeoutMs);
      }),
    ]);
  } catch (error) {
    await log($, {
      kind: 'overlap-error',
      role,
      id,
      index,
      message: String(error),
    });
    throw error;
  } finally {
    if (timer !== null) clearTimeout(timer);
  }
  await log($, { kind: 'overlap', role, id, index });
}

async function synchronizeStep($, e, id) {
  if (!agentOverlap) return;
  if (id === 'main') {
    if (!firstMainPassed) {
      firstMainPassed = true;
      return;
    }
    if (mainStep !== null) return;
    mainStep = id;
    resolveMain();
    await waitForOverlap($, 'main', id, e.index, childReady);
    return;
  }
  if (childStep !== null) return;
  childStep = id;
  resolveChild();
  await waitForOverlap($, 'child', id, e.index, mainReady);
}

export function register(on) {
  on('session.start', async ($, e, next) => {
    await log($, { kind: 'start' });
    return next(e);
  });

  on('turn.step', async function* ($, e, next) {
    const id = e.agentId || 'main';
    open.push(id);
    await log($, { kind: 'step', id, index: e.index, messageCount: e.messageCount });
    if (agentOverlap) await synchronizeStep($, e, id);
    try {
      const chain = next(e);
      yield* chain;
      return await chain.result;
    } finally {
      const position = open.lastIndexOf(id);
      if (position >= 0) open.splice(position, 1);
    }
  });

  on('agent.spawn', async ($, e, next) => {
    await log($, {
      kind: 'spawn',
      id: e.agentId || e.id || null,
      background: e.background ?? null,
      keys: Object.keys(e),
    });
    return next(e);
  });

  on('agent.report', async ($, e, next) => {
    await log($, { kind: 'report', id: e.agentId || e.id || null });
    return next(e);
  });

  on('http.fetch', async ($, e, next) => {
    if (
      next.origin?.plugin === 'engine' &&
      e.url.split('?')[0].endsWith('/v1/messages')
    ) {
      let body = null;
      try {
        body = typeof e.init?.body === 'string' ? JSON.parse(e.init.body) : null;
      } catch {}
      await log($, {
        kind: 'fetch',
        actors: [...open],
        model: body?.model ?? null,
        roles: Array.isArray(body?.messages) ? body.messages.map((m) => m.role) : [],
      });
    }
    return next(e);
  });
}
""".replace("__MARKER__", json.dumps(str(marker))).replace(
        "__AGENT_OVERLAP__", "true" if agent_overlap else "false"
    )
    (plugin / "hooks" / "register.js").write_text(register, encoding="utf-8")
    return plugin, marker


def _observer_events(marker: Path, label: str) -> list[Mapping[str, Any]]:
    if not marker.is_file():
        _fail(f"{label}: the test observer wrote no event file")
    events: list[Mapping[str, Any]] = []
    try:
        lines = marker.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        _fail(f"{label}: could not read test observer events: {exc}")
    for line in lines:
        if not line.strip():
            continue
        try:
            value = json.loads(line)
        except ValueError as exc:
            _fail(f"{label}: test observer wrote invalid JSON: {exc}")
        if not isinstance(value, Mapping):
            _fail(f"{label}: test observer wrote a non-object event: {value!r}")
        events.append(value)
    if not events:
        _fail(f"{label}: test observer recorded no events")
    return events


def _plugin_display_name(plugin: Path) -> str:
    try:
        manifest = json.loads(
            (plugin / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return "turn-guards"
    name = manifest.get("name") if isinstance(manifest, Mapping) else None
    return name if isinstance(name, str) and name.strip() else "turn-guards"


_TURN_STEP_REGISTRATION = re.compile(r"on\(\s*['\"]turn\.step['\"]")
_HTTP_FETCH_REGISTRATION = re.compile(r"on\(\s*['\"]http\.fetch['\"]")


def _has_active_loop_registration(plugin: Path) -> bool:
    hooks = plugin / "hooks"
    if not hooks.is_dir():
        return False
    for path in hooks.rglob("*.js"):
        try:
            source = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if _TURN_STEP_REGISTRATION.search(source) and _HTTP_FETCH_REGISTRATION.search(
            source
        ):
            return True
    return False


def _command_text(payload: Mapping[str, Any], plugin: Path, label: str) -> str:
    result = payload.get("result")
    if not isinstance(result, str) or not result.strip():
        _fail(f"{label}: the command returned no text: {payload!r}")
    prefix = f"{_plugin_display_name(plugin)}:"
    if result.startswith(prefix):
        return result[len(prefix) :].lstrip()
    return result


def _managed_cli_wrapper(
    root: Path,
    managed: Path,
    *,
    bwrap: str,
    claude: str,
) -> Path:
    """Return a ``claude`` shim that enters a disposable managed-policy mount."""

    wrapper_dir = root / "bin"
    wrapper_dir.mkdir()
    wrapper = wrapper_dir / "claude"
    command = [
        bwrap,
        "--ro-bind",
        "/",
        "/",
        "--tmpfs",
        "/etc",
        "--bind",
        "/tmp",
        "/tmp",
    ]
    for name in (
        "passwd",
        "group",
        "ld.so.cache",
        "nsswitch.conf",
        "hosts",
        "resolv.conf",
        "localtime",
        "ssl",
        "ca-certificates",
        "services",
        "fonts",
        "machine-id",
        "os-release",
    ):
        source = Path("/etc") / name
        if source.exists():
            command.extend(["--ro-bind", str(source), str(source)])
    command.extend(["--ro-bind", str(managed), "/etc/claude-code", "--", claude])
    wrapper.write_text(
        "#!/bin/sh\nexec "
        + " ".join(shlex.quote(item) for item in command)
        + ' "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    return wrapper


# ---------------------------------------------------------------------------
# Pure component


_COMPONENT_CASES: tuple[tuple[str, dict[str, Any], str], ...] = (
    (
        "missing finish with native retry budget",
        {"streamEnded": True, "finishReason": None, "retriesRemaining": 1},
        "native-retry",
    ),
    (
        "idle timeout without an active tool",
        {
            "streamEnded": False,
            "finishReason": None,
            "activeTools": 0,
            "idleMs": 300000,
            "thresholdMs": 300000,
            "retriesRemaining": 1,
        },
        "native-retry",
    ),
    (
        "idle timeout with an active tool",
        {
            "streamEnded": False,
            "finishReason": None,
            "activeTools": 1,
            "idleMs": 300000,
            "thresholdMs": 300000,
            "retriesRemaining": 1,
        },
        "wait-tool",
    ),
    (
        "genuine abort outranks an intentional cut",
        {
            "aborted": True,
            "intentionalCut": True,
            "streamEnded": True,
            "retriesRemaining": 1,
        },
        "interrupt",
    ),
    (
        "exhausted no-finish retry",
        {"streamEnded": True, "finishReason": None, "retriesRemaining": 0},
        "terminal",
    ),
    (
        "intentional cut",
        {
            "intentionalCut": True,
            "streamEnded": True,
            "retriesRemaining": 0,
        },
        "pass",
    ),
    (
        "settled tool outlasts a clean finish",
        {
            "streamEnded": True,
            "finishReason": "end_turn",
            "toolSettling": True,
            "retriesRemaining": 0,
        },
        "wait-tool",
    ),
    (
        "long-running active tool below the idle cap",
        {
            "streamEnded": False,
            "finishReason": None,
            "activeTools": 1,
            "idleMs": 299999,
            "thresholdMs": 300000,
            "retriesRemaining": 1,
        },
        "pass",
    ),
)

_MALFORMED_NODE = r"""
import { readFileSync } from "node:fs";
const rows = JSON.parse(readFileSync(0, "utf8"));
const { classifyTransport } = await import("./src/transport.js");
const results = rows.map(([input, expected]) => ({
  input,
  expected,
  actual: classifyTransport(input),
}));
process.stdout.write(JSON.stringify(results));
"""


def _component_transport(plugin: Path) -> list[str]:
    module = plugin / "src" / "transport.js"
    if not module.is_file():
        _fail(f"{_OBLIGATION} component: missing {module}")
    labels: list[str] = []
    for description, input_value, expected in _COMPONENT_CASES:
        actual = call_js(module, "classifyTransport", [input_value], root=plugin)
        if actual != expected:
            _fail(
                f"{_OBLIGATION} component: {description} classified as {actual!r}, "
                f"expected {expected!r}"
            )
        labels.append(_label("component", f"{description} -> {expected}"))

    malformed = [
        (
            {"finishReason": "unknown", "streamEnded": True, "retriesRemaining": 1},
            "native-retry",
        ),
        ({"streamEnded": True, "retriesRemaining": 0, "activeTools": -1}, "terminal"),
        (
            {
                "streamEnded": False,
                "finishReason": None,
                "activeTools": 0,
                "idleMs": 100,
                "thresholdMs": 100,
                "retriesRemaining": 0,
            },
            "terminal",
        ),
        ({}, "pass"),
    ]
    checks = node_case(_MALFORMED_NODE, malformed, root=plugin)
    if not isinstance(checks, list) or len(checks) != len(malformed):
        _fail(
            f"{_OBLIGATION} component: node_case returned an unexpected shape: {checks!r}"
        )
    for item in checks:
        if not isinstance(item, Mapping) or item.get("actual") != item.get("expected"):
            _fail(
                f"{_OBLIGATION} component: boundary/malformed classification failed: {item!r}"
            )
    labels.append(
        _label(
            "component",
            "unknown finish, malformed counts and idle boundary never silently pass",
        )
    )
    return labels


def component(name: str, plugin: str | Path) -> list[str]:
    if name != "transport":
        _fail(f"{_OBLIGATION} component: unknown component {name!r}")
    return _component_transport(_require_plugin(plugin))


# ---------------------------------------------------------------------------
# Negative controls


def _control_classifier() -> list[str]:
    module = Path(__file__).resolve().parent.parent.parent / "src" / "transport.js"
    cases = (
        (
            {"streamEnded": True, "finishReason": None, "retriesRemaining": 0},
            "terminal",
        ),
        (
            {
                "streamEnded": False,
                "activeTools": 1,
                "idleMs": 300000,
                "thresholdMs": 300000,
                "retriesRemaining": 1,
            },
            "wait-tool",
        ),
        ({"aborted": True, "intentionalCut": True}, "interrupt"),
        ({"intentionalCut": True}, "pass"),
    )
    for input_value, expected in cases:
        actual = call_js(module, "classifyTransport", [input_value])
        if actual != expected:
            _fail(
                f"{_OBLIGATION} control: classifier returned {actual!r}, "
                f"expected {expected!r} for {input_value!r}"
            )
    return [
        _label("control", "exhausted missing finish is terminal"),
        _label("control", "active tool timeout waits rather than retrying"),
        _label("control", "genuine abort is not mistaken for an intentional cut"),
    ]


def _control_native_evidence() -> list[str]:
    clean_text = "The control transport completed."
    clean_prompt = "Return the control transport result."

    def clean_respond(
        _body: Mapping[str, Any], _index: int, _workspace: Path
    ) -> Mapping[str, Any]:
        return {"events": text_events(clean_text)}

    def failed_respond(
        _body: Mapping[str, Any], _index: int, _workspace: Path
    ) -> Mapping[str, Any]:
        return {"status": 529}

    def missing_respond(
        body: Mapping[str, Any], index: int, _workspace: Path
    ) -> Mapping[str, Any]:
        if index == 0:
            return {"events": text_events(_MISSING_TEXT)[:3]}
        if index == 1 and body.get("stream") is True:
            return {"events": text_events(_MISSING_TEXT)}
        if index == 1:
            return {
                "json_response": {
                    "id": "msg_transport_control_missing_finish",
                    "type": "message",
                    "role": "assistant",
                    "model": body.get("model"),
                    "content": [{"type": "text", "text": _MISSING_TEXT}],
                    "stop_reason": "end_turn",
                    "stop_sequence": None,
                    "usage": {"input_tokens": 8, "output_tokens": 5},
                }
            }
        raise RuntimeError(f"unexpected control missing-finish POST {index}")

    with ThreadPoolExecutor(max_workers=3) as executor:
        clean_future = executor.submit(
            run_session,
            clean_respond,
            prompt=clean_prompt,
            env={"CLAUDE_CODE_MAX_RETRIES": "0"},
            timeout=14,
        )
        failed_future = executor.submit(
            run_session,
            failed_respond,
            prompt=clean_prompt,
            env={"CLAUDE_CODE_MAX_RETRIES": "0"},
            timeout=14,
        )
        missing_future = executor.submit(
            run_session,
            missing_respond,
            prompt=_MISSING_PROMPT,
            env={"CLAUDE_CODE_MAX_RETRIES": "2"},
            timeout=20,
        )
        clean = clean_future.result()
        failed = failed_future.result()
        missing = missing_future.result()

    _assert_clean_trace(
        clean,
        _OBLIGATION + " control: finite native clean evidence",
        text=clean_text,
        prompt=clean_prompt,
    )

    missing_label = _label(
        "control", "stock missing-finish body is retried identically and completes"
    )
    _require_no_fixture_errors(missing, missing_label)
    missing_payload = _cli_payload(missing, missing_label)
    _require_success(missing, missing_payload, missing_label)
    missing_requests = missing.get("requests")
    if not isinstance(missing_requests, list) or len(missing_requests) != 2:
        _fail(
            f"{missing_label}: made {len(missing_requests or [])} POSTs, expected two"
        )
    first_missing, second_missing = missing_requests
    if _event_names(first_missing) != [
        "message_start",
        "content_block_start",
        "content_block_delta",
    ]:
        _fail(
            f"{missing_label}: first POST events were {_event_names(first_missing)!r}"
        )
    if first_missing.get("terminal_sent") is not False:
        _fail(f"{missing_label}: first POST claimed a terminal event")
    if second_missing.get("terminal_sent") is not True:
        _fail(f"{missing_label}: retry did not complete the SSE stream")
    if first_missing.get("body_sha256") != second_missing.get("body_sha256"):
        _fail(f"{missing_label}: physical retry changed the Messages body")
    if (
        missing_payload.get("result") != _MISSING_TEXT
        or missing_payload.get("stop_reason") != "end_turn"
    ):
        _fail(
            f"{missing_label}: final result was "
            f"{missing_payload.get('result')!r}/{missing_payload.get('stop_reason')!r}"
        )
    missing_rows = _native_assistant_rows(missing)
    if (
        len(missing_rows) != 1
        or missing_rows[0].get("stop_reason") != "end_turn"
        or _MISSING_TEXT not in missing_rows[0].get("text", "")
    ):
        _fail(
            f"{missing_label}: native transcript did not hold one end_turn row: "
            f"{missing_rows!r}"
        )

    if failed.get("timed_out") is True:
        _fail(f"{_OBLIGATION} control: the known 529 failure hung")
    failed_requests = failed.get("requests")
    if not isinstance(failed_requests, list) or len(failed_requests) != 1:
        _fail(
            f"{_OBLIGATION} control: the known 529 failure made {len(failed_requests or [])} POSTs"
        )
    if failed_requests[0].get("status") != 529:
        _fail(
            f"{_OBLIGATION} control: expected one 529 POST, got {failed_requests[0].get('status')!r}"
        )
    failed_payload = _cli_payload(failed, _OBLIGATION + " control: known 529 failure")
    if failed.get("exit") == 0 or failed_payload.get("is_error") is not True:
        _fail(f"{_OBLIGATION} control: a terminal 529 was reported as success")
    failed_rows = [
        row for row in _native_assistant_rows(failed) if row.get("is_api_error")
    ]
    if not failed_rows:
        _fail(f"{_OBLIGATION} control: terminal 529 left no native API error row")

    try:
        _assert_clean_trace(
            failed,
            _OBLIGATION + " control: terminal 529 must not look clean",
            text=clean_text,
            prompt=clean_prompt,
        )
    except AssertionError:
        pass
    else:
        _fail(
            f"{_OBLIGATION} control: terminal 529 evidence was accepted as a clean completion"
        )

    return [
        _label("control", "stock clean end_turn is accepted as finite native evidence"),
        _label("control", "stock terminal 529 is rejected as a clean completion"),
        missing_label,
    ]


_LOOP_THRESHOLD_NODE = r"""
import { readFileSync } from "node:fs";
const payload = JSON.parse(readFileSync(0, "utf8"));
const { createLoopDetector } = await import("./src/loop.js");
const detector = createLoopDetector({
  channel: "visible",
  allowRepetition: false,
});
let firstHit = null;
let processed = 0;
for (let index = 0; index < payload.chunks.length; index += 1) {
  const hit = detector.push(payload.chunks[index]);
  processed = index + 1;
  if (hit) {
    firstHit = { ...hit, index };
    break;
  }
}
process.stdout.write(JSON.stringify({ firstHit, processed }));
"""


def _control_loop_threshold() -> str:
    payload = {
        "chunks": [_MANAGED_LOOP_PREFIX] + [_MANAGED_LOOP_UNIT] * _MANAGED_LOOP_REPEATS
    }
    result = node_case(_LOOP_THRESHOLD_NODE, payload)
    if not isinstance(result, Mapping):
        _fail(f"{_OBLIGATION} control: loop threshold result was {result!r}")
    hit = result.get("firstHit")
    if not isinstance(hit, Mapping):
        _fail(f"{_OBLIGATION} control: the managed loop fixture never crossed")
    if (
        hit.get("signature") != "verbatim"
        or hit.get("index") != 4
        or hit.get("trimAt") != len(_MANAGED_LOOP_PREFIX)
        or hit.get("unit") != _MANAGED_LOOP_UNIT
        or result.get("processed") != 5
    ):
        _fail(
            f"{_OBLIGATION} control: the 60-copy loop fixture crossed at the wrong "
            f"boundary: {result!r}"
        )
    return _label(
        "control",
        "the same 60-copy managed fixture crosses the real verbatim threshold at "
        "four adjacent units",
    )


def _control_agent_overlap_schedule() -> str:
    child_id = "observed-child"
    schedules = (
        ("serialized", [("main",), (child_id,), (child_id,), ("main",)]),
        ("missing participant", [("main",), ("main",), ("main",), ("main",)]),
    )
    where = _OBLIGATION + " control"
    for name, actor_sets in schedules:
        try:
            _assert_agent_actor_sets(actor_sets, child_id, where)
        except AssertionError as exc:
            message = str(exc)
            if "fewer than two fetches exposed both open actors" not in message:
                _fail(
                    f"{where}: the {name} Agent schedule failed for the wrong "
                    f"reason: {message}"
                )
        else:
            _fail(f"{where}: the {name} Agent schedule was accepted as overlap")
    return _label(
        "control",
        "serialized and missing-participant Agent schedules are rejected without "
        "two dual-actor fetches",
    )


def _control_unrestricted_cut() -> str:
    """Exercise the rejection boundaries around the live unrestricted cut."""

    model = "claude-sonnet-4-6"
    first_events: list[dict[str, Any]] = [
        {
            "event": "message_start",
            "data": {
                "type": "message_start",
                "message": {
                    "id": "msg_transport_cut_control",
                    "type": "message",
                    "role": "assistant",
                    "model": model,
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": 8, "output_tokens": 0},
                },
            },
        },
        {
            "event": "content_block_start",
            "data": {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""},
            },
        },
        {
            "event": "content_block_delta",
            "data": {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": _MANAGED_LOOP_PREFIX},
            },
        },
    ]
    unit_frame = {
        "event": "content_block_delta",
        "data": {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": _MANAGED_LOOP_UNIT},
        },
    }
    first_events.extend(copy.deepcopy(unit_frame) for _ in range(4))
    first_body = {
        "model": model,
        "max_tokens": 32,
        "stream": True,
        "messages": [{"role": "user", "content": _MANAGED_LOOP_PROMPT}],
    }
    second_body = {
        "model": model,
        "max_tokens": 32,
        "stream": True,
        "messages": [
            {"role": "user", "content": _MANAGED_LOOP_PROMPT},
            {
                "role": "assistant",
                "content": [{"type": "text", "text": _MANAGED_LOOP_PREFIX}],
            },
            {
                "role": "user",
                "content": "Stop hook additional context: a repeated output loop was detected.",
            },
        ],
    }
    trace = {
        "requests": [
            {
                "index": 0,
                "status": 200,
                "body": first_body,
                "body_sha256": "0" * 64,
                "events_sent": first_events,
                "terminal_sent": False,
                "peer_closed": True,
                "request_message_keys": ["first"],
                "assistant_index": 1,
            },
            {
                "index": 1,
                "status": 200,
                "body": second_body,
                "body_sha256": "1" * 64,
                "events_sent": [
                    {"event": name, "data": payload}
                    for name, payload in text_events(
                        _MANAGED_RECOVERY_TEXT, model=model
                    )
                ],
                "terminal_sent": True,
                "peer_closed": False,
                "request_message_keys": ["first", "assistant", "stop"],
                "assistant_index": 3,
            },
        ],
        "transcript": [
            {
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "text",
                            "text": _MANAGED_LOOP_PREFIX + _MANAGED_LOOP_UNIT * 4,
                        }
                    ],
                    "stop_reason": "end_turn",
                },
            },
            {
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": _MANAGED_RECOVERY_TEXT}],
                    "stop_reason": "end_turn",
                },
            },
        ],
        "effects": [],
        "exit": 0,
        "stdout": json.dumps(
            {
                "result": _MANAGED_RECOVERY_TEXT,
                "stop_reason": "end_turn",
                "is_error": False,
            }
        ),
        "stderr": "",
        "timed_out": False,
        "errors": [
            "peer closed during stream for request 0: "
            "ConnectionResetError: [Errno 104] Connection reset by peer"
        ],
    }
    _check_unrestricted_cut(trace)

    def reject(name: str, change: Callable[[dict[str, Any]], None]) -> None:
        altered = copy.deepcopy(trace)
        change(altered)
        try:
            _check_unrestricted_cut(altered)
        except AssertionError:
            return
        _fail(f"{_OBLIGATION} control: unrestricted cut accepted {name}")

    reject("an extra unrelated diagnostic", lambda item: item["errors"].append("fixture read failed"))
    reject(
        "a diagnostic for the recovery request",
        lambda item: item["errors"].__setitem__(
            0, item["errors"][0].replace("request 0", "request 1")
        ),
    )
    reject(
        "a natural terminal response",
        lambda item: item["requests"][0].update(terminal_sent=True),
    )
    reject(
        "no peer close",
        lambda item: item["requests"][0].update(peer_closed=False),
    )
    reject(
        "no source frames",
        lambda item: item["requests"][0].update(events_sent=[]),
    )
    reject(
        "too few unit copies",
        lambda item: item["requests"][0]["events_sent"].pop(),
    )

    def deliver_all_units(item: dict[str, Any]) -> None:
        events = item["requests"][0]["events_sent"]
        template = next(
            frame
            for frame in events
            if frame["event"] == "content_block_delta"
            and frame["data"].get("delta", {}).get("text") == _MANAGED_LOOP_UNIT
        )
        events.extend(copy.deepcopy(template) for _ in range(_MANAGED_LOOP_REPEATS - 4))

    reject("all scheduled unit copies", deliver_all_units)
    reject(
        "a repeated unit on the recovery wire",
        lambda item: item["requests"][1]["body"]["messages"].append(
            {"role": "user", "content": _MANAGED_LOOP_UNIT * 4}
        ),
    )
    reject(
        "a recovery without the clean assistant prefix",
        lambda item: item["requests"][1]["body"]["messages"][1].update(
            content=[{"type": "text", "text": "unexpected recovery text"}]
        ),
    )
    reject(
        "a missing native cut prefix",
        lambda item: item.update(transcript=[]),
    )
    reject(
        "an incomplete recovery",
        lambda item: item["requests"][1].update(terminal_sent=False),
    )
    return _label(
        "control",
        "unrestricted cut rejects unrelated diagnostics, early or complete unit "
        "draws, unclean recovery wire, missing raw prefix and incomplete finish",
    )


def controls() -> list[str]:
    labels = _control_classifier()
    labels.append(_control_loop_threshold())
    labels.append(_control_agent_overlap_schedule())
    labels.append(_control_unrestricted_cut())
    labels.extend(_control_native_evidence())
    return labels


# ---------------------------------------------------------------------------
# Installed stock CLI cases


def _installed_clean(plugin: Path) -> list[str]:
    label = _label("installed", "clean completion matches with candidate off and on")

    def respond(
        _body: Mapping[str, Any], _index: int, _workspace: Path
    ) -> Mapping[str, Any]:
        return {"events": text_events(_CLEAN_TEXT)}

    (off, _), (on, _) = _run_pair(
        respond,
        plugin=plugin,
        prompt=_CLEAN_PROMPT,
        timeout=18,
    )
    off_payload = _assert_clean_trace(
        off,
        label + " (off)",
        text=_CLEAN_TEXT,
        prompt=_CLEAN_PROMPT,
    )
    on_payload = _assert_clean_trace(
        on,
        label + " (on)",
        text=_CLEAN_TEXT,
        prompt=_CLEAN_PROMPT,
    )
    if off_payload.get("result") != on_payload.get("result"):
        _fail(f"{label}: candidate changed the clean result")
    return [label]


def _installed_missing_finish(plugin: Path) -> list[str]:
    label = _label(
        "installed", "missing finish retries one streaming POST and completes"
    )
    env = {"CLAUDE_CODE_MAX_RETRIES": "2"}

    def respond(
        body: Mapping[str, Any], index: int, _workspace: Path
    ) -> Mapping[str, Any]:
        if index == 0:
            return {"events": text_events(_MISSING_TEXT)[:3]}
        if index == 1 and body.get("stream") is True:
            return {"events": text_events(_MISSING_TEXT)}
        if index == 1:
            return {
                "json_response": {
                    "id": "msg_transport_missing_finish",
                    "type": "message",
                    "role": "assistant",
                    "model": body.get("model"),
                    "content": [{"type": "text", "text": _MISSING_TEXT}],
                    "stop_reason": "end_turn",
                    "stop_sequence": None,
                    "usage": {"input_tokens": 8, "output_tokens": 5},
                }
            }
        raise RuntimeError(f"unexpected missing-finish POST {index}")

    def assert_trace(trace: Mapping[str, Any], where: str) -> Mapping[str, Any]:
        _require_no_fixture_errors(trace, where)
        payload = _cli_payload(trace, where)
        _require_success(trace, payload, where)
        requests = trace.get("requests")
        if not isinstance(requests, list) or len(requests) != 2:
            _fail(
                f"{where}: missing finish made {len(requests or [])} POSTs, expected two"
            )
        first, second = requests
        if _event_names(first) != [
            "message_start",
            "content_block_start",
            "content_block_delta",
        ]:
            _fail(
                f"{where}: first POST sent unexpected events: {_event_names(first)!r}"
            )
        if first.get("terminal_sent") is not False:
            _fail(f"{where}: first POST claimed a terminal event")
        if second.get("terminal_sent") is not True:
            _fail(f"{where}: retry did not complete the SSE stream")
        if _request_body(first, where).get("stream") is not True:
            _fail(f"{where}: first missing-finish POST was not streaming")
        if _request_body(second, where).get("stream") is not True:
            _fail(f"{where}: missing finish did not retry with a streaming POST")
        if first.get("body_sha256") != second.get("body_sha256"):
            _fail(f"{where}: the physical retry changed the raw Messages body")
        if (
            payload.get("result") != _MISSING_TEXT
            or payload.get("stop_reason") != "end_turn"
        ):
            _fail(
                f"{where}: final result was {payload.get('result')!r}/{payload.get('stop_reason')!r}"
            )
        rows = _native_assistant_rows(trace)
        if (
            len(rows) != 1
            or rows[0].get("stop_reason") != "end_turn"
            or _MISSING_TEXT not in rows[0].get("text", "")
        ):
            _fail(
                f"{where}: native transcript did not hold one completed end_turn row: {rows!r}"
            )
        try:
            assert_observations(
                _oracle_trace(trace),
                retained=[_MISSING_TEXT],
                requests={
                    0: {"contains": [_MISSING_PROMPT]},
                    1: {"contains": [_MISSING_PROMPT]},
                },
                effects=[],
            )
        except AssertionError as exc:
            _fail(f"{where}: external oracle rejected the missing-finish trace: {exc}")
        return payload

    (off, _), (on, _) = _run_pair(
        respond, plugin=plugin, prompt=_MISSING_PROMPT, env=env, timeout=20
    )
    off_payload = assert_trace(off, label + " (off)")
    on_payload = assert_trace(on, label + " (on)")
    if off_payload.get("result") != on_payload.get("result"):
        _fail(f"{label}: candidate changed the recovered result")

    wrapper_label = _label(
        "installed",
        "no-finish two physical POSTs share one open main turn.step",
    )
    with tempfile.TemporaryDirectory(prefix="transport no-finish actor ") as temporary:
        root = Path(temporary)
        observer, marker = _make_observer_plugin(
            root, "transport-no-finish-observer", classic=False
        )
        observed = run_session(
            respond,
            plugin=plugin,
            extra_args=("--plugin-dir", str(observer)),
            prompt=_MISSING_PROMPT,
            env=env,
            timeout=20,
        )
        observed_payload = assert_trace(observed, wrapper_label)
        if observed_payload.get("result") != on_payload.get("result"):
            _fail(f"{wrapper_label}: observer changed the recovered result")
        for index in (0, 1):
            observed_body = _request_body(observed["requests"][index], wrapper_label)
            on_body = _request_body(on["requests"][index], wrapper_label)
            for key in ("messages", "system", "tools", "stream"):
                if _normalised_json({key: observed_body.get(key)}) != _normalised_json(
                    {key: on_body.get(key)}
                ):
                    _fail(f"{wrapper_label}: observer changed {key} on POST {index}")
        events = _observer_events(marker, wrapper_label)
        steps = [event for event in events if event.get("kind") == "step"]
        fetches = [event for event in events if event.get("kind") == "fetch"]
        if len(steps) != 1 or steps[0].get("id") != "main":
            _fail(f"{wrapper_label}: expected one main step, got {steps!r}")
        if len(fetches) != 2:
            _fail(f"{wrapper_label}: expected two engine sends, got {fetches!r}")
        for event in fetches:
            if tuple(event.get("actors") or ()) != ("main",):
                _fail(
                    f"{wrapper_label}: a physical send was not owned by the open main "
                    f"step: {event!r}"
                )
    return [label, wrapper_label]


def _installed_529_recovery(plugin: Path) -> list[str]:
    label = _label(
        "installed", "529 during recovery replays the identical corrected body"
    )

    def respond(
        _body: Mapping[str, Any], index: int, _workspace: Path
    ) -> Mapping[str, Any]:
        if index == 0:
            return {"events": text_events(_RECOVERY_STALL)}
        if index == 1:
            return {"status": 529}
        if index == 2:
            return {"events": text_events(_RECOVERY_TEXT)}
        raise RuntimeError(f"unexpected recovery POST {index}")

    trace = run_session(
        respond,
        plugin=plugin,
        prompt=_RECOVERY_PROMPT,
        extra_args=("--max-turns", "8"),
        env={"CLAUDE_CODE_MAX_RETRIES": "2"},
        timeout=28,
    )
    _require_no_fixture_errors(trace, label)
    payload = _cli_payload(trace, label)
    _require_success(trace, payload, label)
    requests = trace.get("requests")
    if not isinstance(requests, list) or len(requests) != 3:
        _fail(
            f"{label}: expected one recovery request, its 529, and one retry; "
            f"got {len(requests or [])} POSTs (statuses={[r.get('status') for r in requests or []]!r})"
        )
    statuses = [request.get("status") for request in requests]
    if statuses != [200, 529, 200]:
        _fail(f"{label}: expected statuses [200, 529, 200], got {statuses!r}")
    first_body = _request_body(requests[0], label)
    attempt_body = _request_body(requests[1], label)
    retry_body = _request_body(requests[2], label)
    if (
        requests[1].get("body_sha256") != requests[2].get("body_sha256")
        or attempt_body != retry_body
    ):
        _fail(f"{label}: the 529 retry changed the corrected body")
    if attempt_body == first_body:
        _fail(f"{label}: the 529 attempt was not a corrected recovery body")
    corrections = _new_user_texts(first_body, attempt_body)
    if not corrections:
        _fail(
            f"{label}: the recovery step carried no visible correction after the stall"
        )
    for correction in corrections:
        if sum(1 for text in _user_texts(attempt_body) if correction in text) != 1:
            _fail(f"{label}: the recovery body carried a correction more than once")
        if sum(1 for text in _user_texts(retry_body) if correction in text) != 1:
            _fail(f"{label}: the 529 retry did not preserve exactly one correction")
    if (
        payload.get("result") != _RECOVERY_TEXT
        or payload.get("stop_reason") != "end_turn"
    ):
        _fail(
            f"{label}: final result was {payload.get('result')!r}/{payload.get('stop_reason')!r}"
        )
    rows = _native_assistant_rows(trace)
    if (
        not rows
        or rows[-1].get("stop_reason") != "end_turn"
        or _RECOVERY_TEXT not in rows[-1].get("text", "")
    ):
        _fail(
            f"{label}: native transcript did not end with the recovered answer: {rows!r}"
        )
    return [label]


def _installed_idle(plugin: Path) -> list[str]:
    label = _label(
        "installed", "byte-idle stream closes once and retries with ordinary JSON"
    )
    bad_label = _label("installed", "SSE on the non-streaming retry is rejected")

    answer_base = {
        "id": "msg_transport_idle_retry",
        "type": "message",
        "role": "assistant",
        "content": [{"type": "text", "text": _IDLE_TEXT}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {"input_tokens": 8, "output_tokens": 5},
    }

    def responder(
        bad_sse: bool,
    ) -> Callable[[Mapping[str, Any], int, Path], Mapping[str, Any]]:
        def respond(
            body: Mapping[str, Any], _index: int, _workspace: Path
        ) -> Mapping[str, Any]:
            if body.get("stream") is True:
                return {
                    "events": text_events(_IDLE_PREFIX)[:3],
                    "hold_open": 12.0,
                }
            if bad_sse:
                return {"events": text_events(_IDLE_TEXT)}
            answer = dict(answer_base)
            answer["model"] = body.get("model")
            return {"json_response": answer}

        return respond

    def run_one(
        plugin_path: Path | None, bad_sse: bool
    ) -> tuple[dict[str, Any], float]:
        return _timed_run(
            responder(bad_sse),
            plugin=plugin_path,
            prompt=_IDLE_PROMPT,
            env=_IDLE_ENV,
            timeout=18,
        )

    with ThreadPoolExecutor(max_workers=3) as executor:
        off_future = executor.submit(run_one, None, False)
        on_future = executor.submit(run_one, plugin, False)
        bad_future = executor.submit(run_one, None, True)
        (off, off_seconds) = off_future.result()
        (on, on_seconds) = on_future.result()
        (bad, bad_seconds) = bad_future.result()

    def assert_idle(
        trace: Mapping[str, Any], seconds: float, where: str
    ) -> Mapping[str, Any]:
        _require_no_fixture_errors(trace, where)
        payload = _cli_payload(trace, where)
        _require_success(trace, payload, where)
        requests = trace.get("requests")
        if not isinstance(requests, list) or len(requests) != 2:
            _fail(
                f"{where}: idle transport made {len(requests or [])} POSTs, expected two"
            )
        first, second = requests
        first_body = _request_body(first, where)
        second_body = _request_body(second, where)
        if first_body.get("stream") is not True:
            _fail(f"{where}: first idle POST was not a streaming request")
        if second_body.get("stream") is not False:
            _fail(f"{where}: native retry was not an ordinary non-streaming POST")
        if _event_names(first) != [
            "message_start",
            "content_block_start",
            "content_block_delta",
        ]:
            _fail(f"{where}: idle stream events were {_event_names(first)!r}")
        if (
            first.get("terminal_sent") is not False
            or first.get("peer_closed") is not True
        ):
            _fail(
                f"{where}: idle watchdog did not close before a finish "
                f"(terminal={first.get('terminal_sent')!r}, peer_closed={first.get('peer_closed')!r})"
            )
        if (
            second.get("terminal_sent") is not False
            or second.get("peer_closed") is not False
        ):
            _fail(f"{where}: non-stream retry falsely claimed an SSE terminal state")
        if second.get("json_sent", {}).get("content") != answer_base["content"]:
            _fail(f"{where}: non-stream retry did not deliver the ordinary JSON answer")
        for key in ("model", "messages", "metadata"):
            if first_body.get(key) != second_body.get(key):
                _fail(f"{where}: non-stream retry changed {key}")
        if (
            payload.get("result") != _IDLE_TEXT
            or payload.get("stop_reason") != "end_turn"
        ):
            _fail(
                f"{where}: final result was {payload.get('result')!r}/{payload.get('stop_reason')!r}"
            )
        rows = _native_assistant_rows(trace)
        if (
            len(rows) != 1
            or rows[0].get("stop_reason") != "end_turn"
            or _IDLE_TEXT not in rows[0].get("text", "")
        ):
            _fail(
                f"{where}: native transcript did not hold one completed row: {rows!r}"
            )
        if seconds < 9.0 or seconds >= 17.0:
            _fail(
                f"{where}: idle watchdog took {seconds:.2f}s, outside the bounded 10s window"
            )
        try:
            assert_observations(
                _oracle_trace(trace),
                retained=[_IDLE_TEXT],
                requests={
                    0: {"contains": [_IDLE_PROMPT]},
                    1: {"contains": [_IDLE_PROMPT]},
                },
                effects=[],
            )
        except AssertionError as exc:
            _fail(f"{where}: external oracle rejected the idle trace: {exc}")
        return payload

    off_payload = assert_idle(off, off_seconds, label + " (off)")
    on_payload = assert_idle(on, on_seconds, label + " (on)")
    if off_payload.get("result") != on_payload.get("result"):
        _fail(f"{label}: candidate changed the idle retry result")

    if bad_seconds < 9.0 or bad_seconds >= 17.0:
        _fail(
            f"{bad_label}: wrong-SSE run took {bad_seconds:.2f}s, outside the watchdog window"
        )
    if bad.get("timed_out") is True:
        _fail(f"{bad_label}: wrong-SSE run hung")
    bad_requests = bad.get("requests")
    if not isinstance(bad_requests, list) or len(bad_requests) != 2:
        _fail(
            f"{bad_label}: wrong-SSE run made {len(bad_requests or [])} POSTs, expected two"
        )
    bad_first, bad_second = bad_requests
    if _event_names(bad_first) != [
        "message_start",
        "content_block_start",
        "content_block_delta",
    ]:
        _fail(f"{bad_label}: first stream framing changed: {_event_names(bad_first)!r}")
    if bad_first.get("peer_closed") is not True:
        _fail(f"{bad_label}: wrong-SSE control did not exercise the byte watchdog")
    if bad_second.get("status") != 200 or _event_names(bad_second)[-1:] != [
        "message_stop"
    ]:
        _fail(
            f"{bad_label}: the non-streaming retry did not receive the deliberately wrong SSE"
        )
    bad_payload = _cli_payload(bad, bad_label)
    if bad.get("exit") == 0 or bad_payload.get("is_error") is not True:
        _fail(f"{bad_label}: the stock CLI accepted SSE for a non-streaming request")
    bad_rows = [row for row in _native_assistant_rows(bad) if row.get("is_api_error")]
    if not bad_rows:
        _fail(f"{bad_label}: no native API error row recorded the wrong envelope")
    return [label, bad_label]


def _installed_long_tool(plugin: Path) -> list[str]:
    label = _label("installed", "long Bash tool settles once without an idle abort")
    command = f"sleep 1.2; printf '%s\\n' {_LONG_EFFECT} >> effects.txt"

    def respond(
        _body: Mapping[str, Any], index: int, _workspace: Path
    ) -> Mapping[str, Any]:
        if index == 0:
            return {
                "events": tool_events(
                    "Bash", {"command": command}, tool_id=_LONG_TOOL_ID
                )
            }
        if index == 1:
            return {"events": text_events(_LONG_TEXT)}
        raise RuntimeError(f"unexpected long-tool POST {index}")

    def assert_trace(
        trace: Mapping[str, Any], seconds: float, where: str
    ) -> Mapping[str, Any]:
        _require_no_fixture_errors(trace, where)
        payload = _cli_payload(trace, where)
        _require_success(trace, payload, where)
        requests = trace.get("requests")
        if not isinstance(requests, list) or len(requests) != 2:
            _fail(f"{where}: long tool made {len(requests or [])} POSTs, expected two")
        if trace.get("effects") != [_LONG_EFFECT]:
            _fail(f"{where}: expected one benign effect, got {trace.get('effects')!r}")
        if seconds < 1.0 or seconds >= 12.0:
            _fail(
                f"{where}: long tool duration {seconds:.2f}s was outside its bounded window"
            )
        rows = _native_assistant_rows(trace)
        finishes = [row.get("stop_reason") for row in rows]
        if finishes != ["tool_use", "end_turn"]:
            _fail(f"{where}: native assistant finishes were {finishes!r}")
        if (
            payload.get("result") != _LONG_TEXT
            or payload.get("stop_reason") != "end_turn"
        ):
            _fail(
                f"{where}: final result was {payload.get('result')!r}/{payload.get('stop_reason')!r}"
            )
        try:
            assert_observations(
                _oracle_trace(trace),
                retained=[_LONG_TEXT],
                requests={0: {"contains": [_LONG_PROMPT]}},
                effects=[_LONG_EFFECT],
            )
        except AssertionError as exc:
            _fail(f"{where}: external oracle rejected the long-tool trace: {exc}")
        return payload

    env = {"CLAUDE_BYTE_STREAM_IDLE_TIMEOUT_MS": "800"}
    (off, off_seconds), (on, on_seconds) = _run_pair(
        respond,
        plugin=plugin,
        prompt=_LONG_PROMPT,
        tools=("Bash",),
        env=env,
        timeout=18,
    )
    off_payload = assert_trace(off, off_seconds, label + " (off)")
    on_payload = assert_trace(on, on_seconds, label + " (on)")
    if off_payload.get("result") != on_payload.get("result"):
        _fail(f"{label}: candidate changed the long-tool result")
    return [label]


def _installed_structured(plugin: Path) -> list[str]:
    label = _label("installed", "structured output tool remains unchanged off and on")
    schema_text = json.dumps(_STRUCTURED_SCHEMA, separators=(",", ":"))

    def respond(
        _body: Mapping[str, Any], _index: int, _workspace: Path
    ) -> Mapping[str, Any]:
        return {
            "events": tool_events(
                "StructuredOutput",
                _STRUCTURED_ANSWER,
                tool_id="toolu_transport_structured",
            )
        }

    def assert_trace(trace: Mapping[str, Any], where: str) -> Mapping[str, Any]:
        _require_no_fixture_errors(trace, where)
        payload = _cli_payload(trace, where)
        _require_success(trace, payload, where)
        requests = trace.get("requests")
        if not isinstance(requests, list) or len(requests) != 1:
            _fail(
                f"{where}: structured request made {len(requests or [])} POSTs, expected one"
            )
        body = _request_body(requests[0], where)
        tools = body.get("tools")
        if not isinstance(tools, list):
            _fail(f"{where}: structured request carried no tools array")
        structured = [
            tool
            for tool in tools
            if isinstance(tool, Mapping) and tool.get("name") == "StructuredOutput"
        ]
        if (
            len(structured) != 1
            or structured[0].get("input_schema") != _STRUCTURED_SCHEMA
        ):
            _fail(f"{where}: structured-output schema was not sent unchanged")
        rows = _native_assistant_rows(trace)
        if len(rows) != 1 or rows[0].get("stop_reason") != "tool_use":
            _fail(f"{where}: native structured outcome was {rows!r}")
        if rows[0].get("tool_names") != ["StructuredOutput"]:
            _fail(
                f"{where}: native structured tool name was {rows[0].get('tool_names')!r}"
            )
        raw_result = payload.get("result")
        try:
            parsed_result = (
                json.loads(raw_result) if isinstance(raw_result, str) else raw_result
            )
        except ValueError as exc:
            _fail(
                f"{where}: final structured result was not JSON: {exc}: {raw_result!r}"
            )
        if parsed_result != _STRUCTURED_ANSWER:
            _fail(f"{where}: final structured result was {parsed_result!r}")
        return payload

    (off, _), (on, _) = _run_pair(
        respond,
        plugin=plugin,
        prompt=_STRUCTURED_PROMPT,
        extra_args=("--json-schema", schema_text),
        timeout=18,
    )
    off_payload = assert_trace(off, label + " (off)")
    on_payload = assert_trace(on, label + " (on)")
    if off_payload.get("result") != on_payload.get("result"):
        _fail(f"{label}: candidate changed the structured result")
    return [label]


def _assert_agent_actor_sets(
    actor_sets: list[tuple[str, ...]], child_id: str, where: str
) -> None:
    """Require two independent engine sends while both native steps are open."""

    if len(actor_sets) != 4:
        _fail(f"{where}: observer saw {len(actor_sets)} engine fetches, expected four")
    if actor_sets[0] != ("main",) or actor_sets[-1] != ("main",):
        _fail(
            f"{where}: actor sets did not start and end with main only: {actor_sets!r}"
        )
    overlap = [actors for actors in actor_sets if set(actors) == {"main", child_id}]
    if len(overlap) < 2:
        _fail(
            f"{where}: fewer than two fetches exposed both open actors: {actor_sets!r}"
        )
    if any(len(actors) == 0 for actors in actor_sets):
        _fail(
            f"{where}: an engine fetch had no attributable open step: {actor_sets!r}"
        )


def _installed_agent_actors(plugin: Path) -> list[str]:
    label = _label(
        "installed",
        "implicit and explicit background Agent steps overlap without a cut",
    )
    child_prompt = (
        "Read the calibrated glass weight marked C427 and return only the number 427."
    )

    def run_mode(mode: str) -> tuple[dict[str, Any], list[Mapping[str, Any]]]:
        with tempfile.TemporaryDirectory(
            prefix=f"transport agent {mode} "
        ) as temporary:
            root = Path(temporary)
            observer, marker = _make_observer_plugin(
                root,
                f"transport-{mode}-actor-observer",
                classic=False,
                agent_overlap=True,
            )

            def respond(
                body: Mapping[str, Any], index: int, _workspace: Path
            ) -> Mapping[str, Any]:
                messages = body.get("messages")
                if not isinstance(messages, list) or not messages:
                    raise RuntimeError(f"{mode}: request carried no messages")
                last = messages[-1]
                text = json.dumps(last, ensure_ascii=False)
                child = child_prompt in text and "tool_result" not in text
                if index == 0:
                    parameters: dict[str, Any] = {
                        "description": "Read the calibration weight",
                        "prompt": child_prompt,
                        "subagent_type": "general-purpose",
                    }
                    if mode == "explicit":
                        parameters["run_in_background"] = True
                    return {
                        "events": tool_events(
                            "Agent",
                            parameters,
                            tool_id="toolu_read_weight",
                            model=body.get("model"),
                        )
                    }
                return {
                    "events": text_events(
                        "427." if child else "The weight is 427.",
                        model=body.get("model"),
                    ),
                    "delay": 0.05,
                }

            trace = run_session(
                respond,
                plugin=plugin,
                extra_args=("--plugin-dir", str(observer), "--max-turns", "6"),
                prompt="Use the supplied instrument reader and report the weight.",
                tools=("Agent",),
                timeout=25,
            )
            return trace, _observer_events(marker, label + f" ({mode})")

    with ThreadPoolExecutor(max_workers=2) as executor:
        implicit_future = executor.submit(run_mode, "implicit")
        explicit_future = executor.submit(run_mode, "explicit")
        runs = {
            "implicit": implicit_future.result(),
            "explicit": explicit_future.result(),
        }

    for mode, (trace, events) in runs.items():
        where = label + f" ({mode})"
        _require_no_fixture_errors(trace, where)
        overlap_errors = [
            event for event in events if event.get("kind") == "overlap-error"
        ]
        if overlap_errors:
            details = "; ".join(
                str(event.get("message") or event) for event in overlap_errors
            )
            _fail(f"{where}: Agent step synchronization failed: {details}")
        payload = _cli_payload(trace, where)
        _require_success(trace, payload, where)
        if payload.get("result") != "The weight is 427.":
            _fail(f"{where}: final result was {payload.get('result')!r}")
        requests = trace.get("requests")
        if not isinstance(requests, list) or len(requests) != 4:
            _fail(
                f"{where}: expected four physical Agent/main POSTs, got {len(requests or [])}"
            )
        for request in requests:
            if request.get("status") != 200:
                _fail(f"{where}: physical request status was {request.get('status')!r}")
            if (
                request.get("terminal_sent") is not True
                or request.get("peer_closed") is not False
            ):
                _fail(
                    f"{where}: an actor request was cut before a terminal finish "
                    f"(terminal={request.get('terminal_sent')!r}, "
                    f"peer_closed={request.get('peer_closed')!r})"
                )

        results = [
            block
            for row in trace.get("transcript", [])
            if isinstance(row, Mapping) and row.get("type") == "user"
            for block in (
                row.get("message", {}).get("content")
                if isinstance(row.get("message"), Mapping)
                else []
            )
            or []
            if isinstance(block, Mapping)
            and block.get("type") == "tool_result"
            and block.get("tool_use_id") == "toolu_read_weight"
        ]
        if len(results) != 1 or results[0].get("is_error") is True:
            _fail(f"{where}: native Agent tool result was {results!r}")

        steps = [event for event in events if event.get("kind") == "step"]
        step_ids = [event.get("id") for event in steps]
        if "main" not in step_ids:
            _fail(f"{where}: observer never saw a main step: {steps!r}")
        child_ids = {value for value in step_ids if value != "main"}
        if len(child_ids) != 1:
            _fail(f"{where}: observer saw child actor ids {child_ids!r}")
        child_id = next(iter(child_ids))

        spawns = [event for event in events if event.get("kind") == "spawn"]
        if not spawns or not any(event.get("background") is True for event in spawns):
            _fail(
                f"{where}: native Agent did not report a background spawn: {spawns!r}"
            )
        reports = [event for event in events if event.get("kind") == "report"]
        if not any(event.get("id") == child_id for event in reports):
            _fail(f"{where}: no report matched child actor {child_id!r}: {reports!r}")

        fetch_events = [event for event in events if event.get("kind") == "fetch"]
        actor_sets = [tuple(event.get("actors") or ()) for event in fetch_events]
        _assert_agent_actor_sets(actor_sets, child_id, where)

    return [label]


def _managed_fallback(reason: str) -> list[str]:
    return [
        _label(
            "installed fallback",
            f"managed namespace unavailable ({reason}); engine HTTP restriction is "
            "unqualified and this is not an organization enrollment claim",
        )
    ]


def _installed_restricted_fixture(plugin: Path) -> list[str]:
    """Observe managed withholding and the same producers without that policy.

    The machine policy is mounted only inside bwrap. The candidate is loaded
    through the stock --plugin-dir path. A test-owned observer records classic
    deliveries, literal turn-step/agent events and engine fetch exposure.
    """

    label = _label(
        "installed managed",
        "timed 60-copy supported loop draw reaches native stop without a cut "
        "under withheld engine HTTP (isolated mount policy; no production "
        "organization enrollment claim)",
    )
    status_label = _label(
        "installed managed",
        "local status remains visible with zero model requests",
    )
    stall_label = _label(
        "installed managed",
        "a restored stall-shaped response stays intact or gets one bounded local "
        "correction under withheld engine HTTP",
    )
    task_label = _label(
        "installed managed",
        "TaskCreate remains available with a successful native task result under "
        "withheld engine HTTP",
    )
    bwrap = shutil.which("bwrap")
    claude = shutil.which("claude")
    if bwrap is None:
        return _managed_fallback("bwrap absent")
    if claude is None:
        return _managed_fallback("stock CLI absent")

    with tempfile.TemporaryDirectory(prefix="transport managed policy ") as temporary:
        root = Path(temporary)
        observer, marker = _make_observer_plugin(
            root, "transport-managed-observer", classic=True
        )
        managed = root / "managed"
        managed.mkdir()
        (managed / "managed-settings.json").write_text(
            json.dumps({"permissions": {"defaultMode": "default"}}) + "\n",
            encoding="utf-8",
        )
        wrapper = _managed_cli_wrapper(root, managed, bwrap=bwrap, claude=claude)
        debug = root / "debug.log"

        def loop_respond(
            body: Mapping[str, Any], index: int, _workspace: Path
        ) -> Mapping[str, Any]:
            if index != 0:
                raise RuntimeError(f"unexpected managed loop POST {index}")
            return {
                "events": text_events(_MANAGED_LOOP_CHUNKS, model=body.get("model")),
                "delay": 0.01,
            }

        def stall_respond(
            body: Mapping[str, Any], index: int, _workspace: Path
        ) -> Mapping[str, Any]:
            if index > 1:
                raise RuntimeError(f"unbounded managed stall POST {index}")
            text = _MANAGED_STALL_TEXT if index == 0 else _MANAGED_RECOVERY_TEXT
            return {"events": text_events(text, model=body.get("model"))}

        def task_respond(
            body: Mapping[str, Any], index: int, _workspace: Path
        ) -> Mapping[str, Any]:
            if index == 0:
                return {
                    "events": tool_events(
                        "TaskCreate",
                        {
                            "subject": "Check instrument",
                            "description": "Confirm the instrument reading.",
                        },
                        tool_id=_MANAGED_TASK_ID,
                        model=body.get("model"),
                    )
                }
            return {"events": text_events(_MANAGED_TASK_TEXT, model=body.get("model"))}

        def inactive_respond(
            _body: Mapping[str, Any], _index: int, _workspace: Path
        ) -> Mapping[str, Any]:
            return {"events": text_events("unexpected model call")}

        previous_path = os.environ.get("PATH", "")
        os.environ["PATH"] = str(wrapper.parent) + os.pathsep + previous_path
        try:
            with ThreadPoolExecutor(max_workers=4) as executor:
                loop_future = executor.submit(
                    _timed_run,
                    loop_respond,
                    plugin=plugin,
                    extra_args=(
                        "--plugin-dir",
                        str(observer),
                        "--debug-file",
                        str(debug),
                    ),
                    prompt=_MANAGED_LOOP_PROMPT,
                    timeout=24,
                )
                status_future = executor.submit(
                    run_session,
                    inactive_respond,
                    plugin=plugin,
                    prompt="/turn-guards status",
                    timeout=14,
                )
                stall_future = executor.submit(
                    run_session,
                    stall_respond,
                    plugin=plugin,
                    prompt=_MANAGED_STALL_PROMPT,
                    timeout=16,
                )
                task_future = executor.submit(
                    run_session,
                    task_respond,
                    plugin=plugin,
                    prompt=_MANAGED_TASK_PROMPT,
                    tools=("TaskCreate",),
                    timeout=20,
                )
                (trace, loop_seconds) = loop_future.result()
                status_trace = status_future.result()
                stall_trace = stall_future.result()
                task_trace = task_future.result()
        finally:
            os.environ["PATH"] = previous_path

        if trace.get("requests") == [] and not debug.is_file():
            return _managed_fallback("bwrap could not start the stock CLI")

        _assert_clean_trace(
            trace,
            label,
            text=_MANAGED_LOOP_TEXT,
            prompt=_MANAGED_LOOP_PROMPT,
            delta_count=len(_MANAGED_LOOP_CHUNKS),
        )
        if loop_seconds < 0.5 or loop_seconds >= 20.0:
            _fail(f"{label}: timed stream duration was {loop_seconds:.2f}s")
        loop_requests = trace.get("requests")
        if not isinstance(loop_requests, list) or len(loop_requests) != 1:
            _fail(
                f"{label}: restricted policy produced {len(loop_requests or [])} POSTs"
            )
        loop_request = loop_requests[0]
        delta_names = [
            name for name in _event_names(loop_request) if name == "content_block_delta"
        ]
        if len(delta_names) != len(_MANAGED_LOOP_CHUNKS):
            _fail(f"{label}: provider sent {len(delta_names)} timed deltas")
        loop_rows = _native_assistant_rows(trace)
        if (
            len(loop_rows) != 1
            or loop_rows[0].get("text") != _MANAGED_LOOP_TEXT
            or loop_rows[0].get("text", "").count(_MANAGED_LOOP_UNIT)
            < _MANAGED_LOOP_REPEATS
        ):
            _fail(f"{label}: native loop text was not the complete 60-copy draw")

        try:
            debug_text = debug.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            _fail(f"{label}: no stock debug record: {exc}")
        if "cc-plugin-sec-default@builtin loaded" not in debug_text:
            _fail(f"{label}: the built-in managed guard was not loaded")
        if (
            f"hooks module {_plugin_display_name(plugin)}@inline loaded"
            not in debug_text
        ):
            _fail(f"{label}: the candidate was not loaded through --plugin-dir")
        if "transport-managed-observer@inline loaded" not in debug_text:
            _fail(f"{label}: the test observer was not loaded")

        events = _observer_events(marker, label)
        classic = {
            event.get("hook_event_name")
            for event in events
            if event.get("channel") == "classic"
        }
        if not {"SessionStart", "UserPromptSubmit", "Stop"}.issubset(classic):
            _fail(
                f"{label}: classic deliveries were {sorted(str(v) for v in classic)!r}"
            )
        steps = [event for event in events if event.get("kind") == "step"]
        if not steps or steps[0].get("id") != "main":
            _fail(f"{label}: positive main turn.step delivery was absent: {steps!r}")
        engine_fetches = [event for event in events if event.get("kind") == "fetch"]
        if engine_fetches:
            _fail(
                f"{label}: managed policy unexpectedly exposed "
                f"{len(engine_fetches)} engine fetch event(s)"
            )

        wire_text = json.dumps(
            {"requests": trace.get("requests"), "transcript": trace.get("transcript")},
            ensure_ascii=False,
        ).lower()
        for marker_token in (
            "[turn-guards",
            "<turn-guards",
            "__turn_guards",
            "guard-marker",
            "opaque-marker",
        ):
            if marker_token in wire_text:
                _fail(
                    f"{label}: opaque marker {marker_token!r} reached the wire or record"
                )

        if status_trace.get("requests"):
            _fail(f"{status_label}: status command made a model request")
        status_payload = _cli_payload(status_trace, status_label)
        if status_trace.get("exit") != 0:
            _fail(
                f"{status_label}: command exited {status_trace.get('exit')!r}: "
                f"{status_payload.get('result')!r}"
            )
        status_text = _command_text(status_payload, plugin, status_label)
        if not status_text.strip() or not any(
            token in status_text.lower()
            for token in ("inactive", "capability", "applied", "unavailable", "stall=")
        ):
            _fail(f"{status_label}: no substantive local status text: {status_text!r}")

        _require_no_fixture_errors(stall_trace, stall_label)
        stall_payload = _cli_payload(stall_trace, stall_label)
        _require_success(stall_trace, stall_payload, stall_label)
        stall_requests = stall_trace.get("requests")
        if not isinstance(stall_requests, list) or len(stall_requests) not in (1, 2):
            _fail(
                f"{stall_label}: stall-shaped response produced "
                f"{len(stall_requests or [])} POSTs"
            )
        if any(
            request.get("terminal_sent") is not True
            or request.get("peer_closed") is not False
            for request in stall_requests
        ):
            _fail(f"{stall_label}: a stall response was cut before native finish")
        stall_rows = _native_assistant_rows(stall_trace)
        if not stall_rows or _MANAGED_STALL_TEXT not in stall_rows[0].get("text", ""):
            _fail(f"{stall_label}: first native stall text was {stall_rows!r}")
        if len(stall_requests) == 1:
            if stall_payload.get("result") != _MANAGED_STALL_TEXT:
                _fail(
                    f"{stall_label}: abstained result was {stall_payload.get('result')!r}"
                )
        else:
            first_body = _request_body(stall_requests[0], stall_label)
            second_body = _request_body(stall_requests[1], stall_label)
            corrections = _new_user_texts(first_body, second_body)
            if not corrections:
                _fail(f"{stall_label}: bounded correction carried no visible feedback")
            if stall_payload.get("result") != _MANAGED_RECOVERY_TEXT:
                _fail(
                    f"{stall_label}: corrected result was {stall_payload.get('result')!r}"
                )
        if stall_rows[-1].get("stop_reason") != "end_turn":
            _fail(f"{stall_label}: final native stall stop was {stall_rows[-1]!r}")

        _require_no_fixture_errors(task_trace, task_label)
        task_payload = _cli_payload(task_trace, task_label)
        _require_success(task_trace, task_payload, task_label)
        task_requests = task_trace.get("requests")
        if not isinstance(task_requests, list) or len(task_requests) not in (2, 3):
            _fail(
                f"{task_label}: TaskCreate flow produced "
                f"{len(task_requests or [])} POSTs, expected two or one bounded correction"
            )
        if any(
            request.get("terminal_sent") is not True
            or request.get("peer_closed") is not False
            for request in task_requests
        ):
            _fail(f"{task_label}: task flow was cut before a native finish")
        task_results = [
            block
            for row in task_trace.get("transcript", [])
            if isinstance(row, Mapping) and row.get("type") == "user"
            for block in (
                row.get("message", {}).get("content")
                if isinstance(row.get("message"), Mapping)
                else []
            )
            or []
            if isinstance(block, Mapping)
            and block.get("type") == "tool_result"
            and block.get("tool_use_id") == _MANAGED_TASK_ID
        ]
        if len(task_results) != 1 or task_results[0].get("is_error") is True:
            _fail(f"{task_label}: native task result was {task_results!r}")
        if "created successfully" not in json.dumps(
            task_results[0].get("content"), ensure_ascii=False
        ):
            _fail(f"{task_label}: native task result did not report success")
        if task_payload.get("result") != _MANAGED_TASK_TEXT:
            _fail(f"{task_label}: final task result was {task_payload.get('result')!r}")
        task_rows = _native_assistant_rows(task_trace)
        if (
            not task_rows
            or task_rows[0].get("stop_reason") != "tool_use"
            or task_rows[-1].get("stop_reason") != "end_turn"
        ):
            _fail(f"{task_label}: native task rows were {task_rows!r}")

    labels = [label, status_label, stall_label, task_label]
    if _has_active_loop_registration(plugin):

        def unrestricted_respond(
            body: Mapping[str, Any], index: int, _workspace: Path
        ) -> Mapping[str, Any]:
            if index == 0:
                return {
                    "events": text_events(
                        _MANAGED_LOOP_CHUNKS, model=body.get("model")
                    ),
                    "delay": 0.01,
                }
            if index == 1:
                return {
                    "events": text_events(
                        _MANAGED_RECOVERY_TEXT, model=body.get("model")
                    )
                }
            raise RuntimeError(f"unbounded unrestricted loop POST {index}")

        unrestricted_label = _label(
            "installed",
            "unrestricted supported loop draw closes early and makes one clean recovery",
        )
        unrestricted = run_session(
            unrestricted_respond,
            plugin=plugin,
            prompt=_MANAGED_LOOP_PROMPT,
            extra_args=("--max-turns", "6"),
            timeout=25,
        )
        _check_unrestricted_cut(unrestricted)
        labels.append(unrestricted_label)
    else:
        labels.append(
            _label(
                "installed limitation",
                "active turn.step/http.fetch registration is absent; the unrestricted "
                "early-cut and recovery comparison was not run",
            )
        )
    return labels


def _installed_per_session_disable(plugin: Path) -> list[str]:
    label = _label(
        "installed",
        "stall=off persists into a resumed session without model POSTs",
    )
    with tempfile.TemporaryDirectory(prefix="transport toggle session ") as temporary:
        root = Path(temporary)
        workspace = root / "workspace"
        config = root / "config"
        home = root / "home"
        temp_dir = root / "tmp"
        for directory in (workspace, config, home, temp_dir):
            directory.mkdir()
        _prepare_config(config, workspace)
        state = _SessionState(
            lambda _body, _index, _workspace: {
                "events": text_events("unexpected model call")
            },
            workspace,
        )
        server = _make_server(state)
        server_thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        )
        server_thread.start()
        session_id = str(uuid.uuid4())
        executable = shutil.which("claude")
        if executable is None:
            _fail(f"{label}: the stock CLI was not found on PATH")
        environment = _clean_env(
            config,
            home,
            temp_dir,
            session_id,
            f"http://127.0.0.1:{server.server_port}",
        )
        try:
            toggle_command = _build_command(
                executable,
                session_id,
                "/turn-guards stall off",
                (),
                plugin,
                (),
                False,
            )
            toggle_run = subprocess.run(
                toggle_command,
                cwd=workspace,
                env=environment,
                text=True,
                encoding="utf-8",
                errors="replace",
                capture_output=True,
                timeout=14,
                check=False,
            )
            try:
                toggle_payload = json.loads(toggle_run.stdout)
            except ValueError as exc:
                _fail(
                    f"{label}: toggle wrote no JSON result: {exc}; "
                    f"stdout={_tail(toggle_run.stdout)!r}, stderr={_tail(toggle_run.stderr)!r}"
                )
            if not isinstance(toggle_payload, Mapping):
                _fail(f"{label}: toggle result was not an object")
            toggle_text = _command_text(toggle_payload, plugin, label)
            if (
                toggle_run.returncode != 0
                or not toggle_text.startswith("applied")
                or "stall=off" not in toggle_text
            ):
                _fail(
                    f"{label}: the toggle did not apply: exit={toggle_run.returncode}, "
                    f"result={toggle_text!r}"
                )

            resume_command = list(toggle_command)
            resume_command[2] = "/turn-guards status"
            session_flag = resume_command.index("--session-id")
            resume_command[session_flag] = "--resume"
            resume_run = subprocess.run(
                resume_command,
                cwd=workspace,
                env=environment,
                text=True,
                encoding="utf-8",
                errors="replace",
                capture_output=True,
                timeout=14,
                check=False,
            )
            try:
                resume_payload = json.loads(resume_run.stdout)
            except ValueError as exc:
                _fail(
                    f"{label}: resumed command wrote no JSON result: {exc}; "
                    f"stdout={_tail(resume_run.stdout)!r}, stderr={_tail(resume_run.stderr)!r}"
                )
            if not isinstance(resume_payload, Mapping):
                _fail(f"{label}: resumed command result was not an object")
            resume_text = _command_text(resume_payload, plugin, label)
            if resume_run.returncode != 0 or "stall=off" not in resume_text:
                _fail(
                    f"{label}: the resumed session did not retain stall=off: "
                    f"exit={resume_run.returncode}, result={resume_text!r}"
                )
            if toggle_payload.get("session_id") != resume_payload.get(
                "session_id"
            ) or not resume_payload.get("session_id"):
                _fail(
                    f"{label}: resume changed the session id "
                    f"({toggle_payload.get('session_id')!r} -> "
                    f"{resume_payload.get('session_id')!r})"
                )
            if state.requests:
                _fail(
                    f"{label}: command path made {len(state.requests)} model request(s)"
                )
        finally:
            server.shutdown()
            server.server_close()
            server_thread.join(timeout=2.0)
    return [label]


def installed(plugin: str | Path) -> list[str]:
    plugin_path = _require_plugin(plugin)
    checks: tuple[tuple[str, Callable[[Path], list[str]]], ...] = (
        ("clean", _installed_clean),
        ("missing finish", _installed_missing_finish),
        ("529 recovery", _installed_529_recovery),
        ("bounded idle", _installed_idle),
        ("long tool", _installed_long_tool),
        ("agent actors", _installed_agent_actors),
        ("structured", _installed_structured),
        ("managed restriction", _installed_restricted_fixture),
        ("per-session disable", _installed_per_session_disable),
    )
    labels: list[str] = []
    errors: list[str] = []
    for name, check in checks:
        try:
            labels.extend(check(plugin_path))
        except Exception as exc:
            errors.append(f"{name}: {exc}")
    if errors:
        raise AssertionError(
            "installed transport behavior is absent or unsafe: " + " | ".join(errors)
        )
    return labels
