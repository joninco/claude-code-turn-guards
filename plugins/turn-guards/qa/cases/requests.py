"""Independent acceptance cases for Messages request projection.

The direct component cases drive ``src/request.js`` in an isolated Node
process.  The installed cases use the stock CLI behind :mod:`qa.driver` and
inspect every POST received by the loopback Messages provider.  Failed
observations raise; successful runs return only the names of observations that
were actually measured.
"""

from __future__ import annotations

import copy
import hashlib
import json
import shutil
import tempfile
from pathlib import Path
from typing import Any, Mapping, Sequence

from qa.driver import run_session, run_session_with_options, text_events, tool_events
from qa.oracle import assert_observations
from qa.verify import call_js, node_case

__all__ = ["controls", "installed", "component"]


_STALL_TEXT = "The report has reached its midpoint and the next section follows:"
_INSTALLED_PROMPT = (
    "Preserve the user copy USERCOPY_7f3a while continuing the transcript-and-wire fixture."
)
_INSTALLED_TOOL_ID = "toolu_transcript_wire_installed"
_INSTALLED_EFFECT = "wire-installed-effect"

_CUE = "Stop hook additional context: [transcript-wire-cue-4b2c]"
_INSTRUCTION = "Resume the declared transcript work from the preserved prefix."
_NEIGHBOR = "Keep the neighboring note."

# ---------------------------------------------------------------------------
# Installed response-body retry evidence

_WIRE_PROMPT = (
    f'Check the calibration record. Preserve the quoted label "{_STALL_TEXT}" in the record.'
)
_WIRE_FINAL = "The calibration record has been checked."
_WIRE_ABANDONED_TEXT = "The abandoned calibration reading is incomplete."
_WIRE_TOOL_IDS = (
    "toolu_wire_recovery_1",
    "toolu_wire_recovery_2",
    "toolu_wire_recovery_3",
)
_WIRE_EFFECTS = (
    "wire-recovery-effect-1",
    "wire-recovery-effect-2",
    "wire-recovery-effect-3",
)
_WIRE_BYTE_WATCHDOG_MS = "10000"


def _wire_model(body: Mapping[str, Any]) -> str:
    model = body.get("model")
    return model if isinstance(model, str) and model else "claude-sonnet-4-6"


def _wire_tool_input(index: int) -> dict[str, Any]:
    return {
        "command": f"printf '%s\\n' {_WIRE_EFFECTS[index]} >> effects.txt",
        "description": "Record one checked local sentinel.",
    }


def _wire_message(
    body: Mapping[str, Any],
    content: list[dict[str, Any]],
    *,
    message_id: str,
    stop_reason: str,
) -> dict[str, Any]:
    return {
        "type": "message",
        "id": message_id,
        "role": "assistant",
        "model": _wire_model(body),
        "content": content,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {"input_tokens": 8, "output_tokens": max(1, len(content))},
    }


def _wire_tool_response(body: Mapping[str, Any], index: int) -> Mapping[str, Any]:
    tool_id = _WIRE_TOOL_IDS[index]
    arguments = _wire_tool_input(index)
    if body.get("stream") is True:
        return {
            "events": tool_events(
                "Bash",
                arguments,
                tool_id=tool_id,
                model=_wire_model(body),
            )
        }
    content = [{"type": "tool_use", "id": tool_id, "name": "Bash", "input": arguments}]
    return {
        "json_response": _wire_message(
            body,
            content,
            message_id=f"msg_wire_recovery_{index + 1}",
            stop_reason="tool_use",
        )
    }


def _wire_final_response(body: Mapping[str, Any]) -> Mapping[str, Any]:
    if body.get("stream") is True:
        return {"events": text_events(_WIRE_FINAL, model=_wire_model(body), finish="end_turn")}
    content = [{"type": "text", "text": _WIRE_FINAL}]
    return {
        "json_response": _wire_message(
            body,
            content,
            message_id="msg_wire_final",
            stop_reason="end_turn",
        )
    }


def _wire_respond(
    body: Mapping[str, Any],
    index: int,
    workspace: Path,
    *,
    watchdog: bool,
) -> Mapping[str, Any]:
    del workspace
    if index == 0:
        return {"events": text_events(_STALL_TEXT, model=_wire_model(body), finish="end_turn")}
    if index == 1:
        spec: dict[str, Any] = {
            "events": text_events(
                _WIRE_ABANDONED_TEXT,
                model=_wire_model(body),
                finish="end_turn",
            )[:3]
        }
        if watchdog:
            spec["hold_open"] = 14
        return spec
    if 2 <= index <= 4:
        return _wire_tool_response(body, index - 2)
    if index == 5:
        return _wire_final_response(body)
    raise ValueError(f"unexpected provider request {index}")


def _wire_eof_respond(
    body: Mapping[str, Any], index: int, workspace: Path
) -> Mapping[str, Any]:
    return _wire_respond(body, index, workspace, watchdog=False)


def _wire_watchdog_respond(
    body: Mapping[str, Any], index: int, workspace: Path
) -> Mapping[str, Any]:
    return _wire_respond(body, index, workspace, watchdog=True)


def _wire_hook_success_context(attachment: Mapping[str, Any]) -> str | None:
    stdout = attachment.get("stdout")
    if not isinstance(stdout, str):
        return None
    try:
        value = json.loads(stdout)
    except ValueError:
        return None
    if not isinstance(value, Mapping):
        return None
    specific = value.get("hookSpecificOutput")
    if not isinstance(specific, Mapping):
        return None
    if specific.get("hookEventName") != "Stop":
        return None
    context = specific.get("additionalContext")
    return context if isinstance(context, str) and context else None


def _wire_owned_stop_cue(trace: Mapping[str, Any], plugin: Path) -> str:
    """Return the one Stop context proven by this plugin's successful hook."""

    transcript = trace.get("transcript")
    if not isinstance(transcript, list):
        _fail("installed request evidence lacks a native transcript")
    rows = [row for row in transcript if isinstance(row, Mapping)]
    plugin_hook = str(plugin / "hooks" / "stop.py")
    successes: dict[str, str] = {}
    for row in rows:
        attachment = row.get("attachment")
        if not isinstance(attachment, Mapping):
            continue
        if attachment.get("type") != "hook_success":
            continue
        if attachment.get("hookEvent") != "Stop" or attachment.get("hookName") != "Stop":
            continue
        if attachment.get("exitCode") not in (0, "0"):
            continue
        command = attachment.get("command")
        if not isinstance(command, str) or "turn-guards-native" not in command:
            continue
        if plugin_hook not in command and "${CLAUDE_PLUGIN_ROOT}/hooks/stop.py" not in command:
            continue
        tool_use_id = attachment.get("toolUseID")
        context = _wire_hook_success_context(attachment)
        if isinstance(tool_use_id, str) and tool_use_id and context is not None:
            successes[tool_use_id] = context

    cues: list[str] = []
    for row in rows:
        attachment = row.get("attachment")
        if not isinstance(attachment, Mapping):
            continue
        if attachment.get("type") != "hook_additional_context":
            continue
        if attachment.get("hookEvent") != "Stop" or attachment.get("hookName") != "Stop":
            continue
        tool_use_id = attachment.get("toolUseID")
        if not isinstance(tool_use_id, str) or tool_use_id not in successes:
            continue
        content = attachment.get("content")
        if isinstance(content, str):
            values = [content]
        elif isinstance(content, list):
            values = [value for value in content if isinstance(value, str)]
        else:
            values = []
        if len(values) == 1 and values[0] == successes[tool_use_id]:
            cues.append(values[0])

    if len(cues) != 1:
        _fail(
            "installed request evidence lacks exactly one source-owned Stop cue "
            f"(found {len(cues)})"
        )
    return cues[0]


def _wire_native_texts(trace: Mapping[str, Any], role: str) -> list[str]:
    transcript = trace.get("transcript")
    if not isinstance(transcript, list):
        _fail("installed request evidence lacks a native transcript")
    texts: list[str] = []
    for row in transcript:
        if not isinstance(row, Mapping) or row.get("type") != role:
            continue
        message = row.get("message")
        if isinstance(message, Mapping):
            texts.extend(_message_texts(message))
    return texts


def _wire_native_tool_use_ids(trace: Mapping[str, Any]) -> list[str]:
    transcript = trace.get("transcript")
    if not isinstance(transcript, list):
        _fail("installed request evidence lacks a native transcript")
    result: list[str] = []
    for row in transcript:
        if not isinstance(row, Mapping) or row.get("type") != "assistant":
            continue
        message = row.get("message")
        if not isinstance(message, Mapping):
            continue
        for block in _content_blocks(message.get("content")):
            if block.get("type") == "tool_use" and isinstance(block.get("id"), str):
                result.append(block["id"])
    return result


def _wire_native_tool_result_ids(trace: Mapping[str, Any]) -> list[str]:
    transcript = trace.get("transcript")
    if not isinstance(transcript, list):
        _fail("installed request evidence lacks a native transcript")
    result: list[str] = []
    for row in transcript:
        if not isinstance(row, Mapping) or row.get("type") != "user":
            continue
        message = row.get("message")
        if not isinstance(message, Mapping):
            continue
        for block in _content_blocks(message.get("content")):
            if block.get("type") == "tool_result" and isinstance(block.get("tool_use_id"), str):
                result.append(block["tool_use_id"])
    return result


def _wire_sent_event_names(request: Mapping[str, Any]) -> list[str]:
    frames = request.get("events_sent")
    if not isinstance(frames, list):
        return []
    names: list[str] = []
    for frame in frames:
        if not isinstance(frame, Mapping):
            continue
        name = frame.get("event")
        if isinstance(name, str):
            names.append(name)
            continue
        data = frame.get("data")
        if isinstance(data, Mapping) and isinstance(data.get("type"), str):
            names.append(data["type"])
    return names


def _wire_sent_blocks(request: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    blocks: list[Mapping[str, Any]] = []
    json_sent = request.get("json_sent")
    if isinstance(json_sent, Mapping):
        content = json_sent.get("content")
        if isinstance(content, list):
            blocks.extend(block for block in content if isinstance(block, Mapping))
    frames = request.get("events_sent")
    if isinstance(frames, list):
        for frame in frames:
            if not isinstance(frame, Mapping):
                continue
            data = frame.get("data")
            if not isinstance(data, Mapping):
                continue
            block = data.get("content_block")
            if isinstance(block, Mapping):
                blocks.append(block)
    return blocks


def _wire_sent_tool_use_ids(request: Mapping[str, Any]) -> list[str]:
    return [
        block["id"]
        for block in _wire_sent_blocks(request)
        if block.get("type") == "tool_use" and isinstance(block.get("id"), str)
    ]


def _wire_assistant_texts(body: Mapping[str, Any]) -> list[str]:
    messages = body.get("messages")
    if not isinstance(messages, list):
        return []
    texts: list[str] = []
    for message in messages:
        if isinstance(message, Mapping) and message.get("role") == "assistant":
            texts.extend(_message_texts(message))
    return texts


def _wire_prefix_sha256(messages: Any, length: int) -> str:
    """Hash a native prefix after removing host-moved cache breakpoints."""

    if not isinstance(messages, list) or length > len(messages):
        _fail("installed request evidence lacks the native prefix")
    # The host moves cache_control markers between sends.  Cache sites are
    # transport hints, so remove only those fields before comparing prefixes.
    normalized = _canonical_messages(messages[:length])
    raw = json.dumps(
        normalized,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _assert_wire_recovery_bodies(bodies: Sequence[Mapping[str, Any]], cue: str) -> None:
    if len(bodies) != 6:
        _fail("response-body recovery requires six captured request bodies")
    for body in bodies:
        if not isinstance(body, Mapping):
            _fail("response-body recovery captured a non-object request body")

    first_messages = bodies[0].get("messages")
    if not isinstance(first_messages, list):
        _fail("initial response-body request lacks a Messages list")
    for body in bodies:
        user_texts = _body_user_texts(body)
        if user_texts.count(_WIRE_PROMPT) != 1:
            _fail("an outgoing copy changed the quoted user prompt")

    recovery_messages = bodies[1].get("messages")
    retry_messages = bodies[2].get("messages")
    if recovery_messages != retry_messages:
        _fail("physical recovery sends received different projected messages")

    for body in bodies[1:3]:
        if _count_raw_text(body, cue) != 1:
            _fail("a physical recovery send lacks exactly one corrective instruction")
        if sum(text.count(cue) for text in _body_user_texts(body)) != 1:
            _fail("a physical recovery send placed the corrective instruction outside one user text")
    for body in bodies[3:]:
        if _count_raw_text(body, cue) != 0:
            _fail("the retired corrective instruction leaked into a later send")

    trimmed = _STALL_TEXT[:-1]
    for body in bodies[1:]:
        texts = _wire_assistant_texts(body)
        if _STALL_TEXT in texts:
            _fail("response-body projection retained the untrimmed native stall")
        if trimmed not in texts:
            _fail("response-body projection omitted the native stall trim")

    expected_prefix = _wire_prefix_sha256(first_messages, len(first_messages))
    for body in bodies[3:]:
        if _wire_prefix_sha256(body.get("messages"), len(first_messages)) != expected_prefix:
            _fail("a later send changed the anchored cache-normalized native prefix")


def _assert_wire_transport(requests: Sequence[Mapping[str, Any]], retry_path: str) -> None:
    if len(requests) != 6:
        _fail(
            "response-body recovery requires exactly six physical POSTs "
            f"(received {len(requests)})"
        )
    bodies: list[Mapping[str, Any]] = []
    streams: list[bool] = []
    for request in requests:
        if not isinstance(request, Mapping) or request.get("status") != 200:
            _fail("response-body recovery received a non-200 physical POST")
        body = _request_body(request)
        bodies.append(body)
        stream = body.get("stream")
        if stream is True:
            streams.append(True)
        elif stream is False or stream is None:
            streams.append(False)
        else:
            _fail("response-body recovery captured a non-boolean stream envelope")

    if retry_path == "eof":
        if streams != [True] * 6:
            _fail("the body EOF recovery was not retried as a streaming POST")
    elif retry_path == "watchdog":
        if streams[:2] != [True, True] or streams[2] is not False or streams[3:] != [True, True, True]:
            _fail("the byte-watchdog recovery did not use a nonstream JSON retry")
        if "json_sent" not in requests[2]:
            _fail("the byte-watchdog retry was not answered by a native JSON response")
        if requests[2].get("events_sent"):
            _fail("the byte-watchdog JSON retry received an SSE response")
    else:
        raise ValueError(f"unknown response-body retry path: {retry_path!r}")

    first_recovery = requests[1]
    if _wire_sent_event_names(first_recovery) != [
        "message_start",
        "content_block_start",
        "content_block_delta",
    ]:
        _fail("the first recovery response was not truncated after one text delta")
    if first_recovery.get("terminal_sent") is True:
        _fail("the first recovery response emitted a terminal event")

    if retry_path == "eof" and "message_stop" not in _wire_sent_event_names(requests[2]):
        _fail("the body EOF retry did not complete as a streamed response")


def _assert_wire_trace(trace: Mapping[str, Any], plugin: Path, retry_path: str) -> None:
    if not isinstance(trace, Mapping):
        _fail("installed request flow returned no trace")
    if trace.get("timed_out"):
        _fail("installed response-body recovery timed out")
    errors = trace.get("errors")
    if errors:
        _fail(f"installed response-body recovery reported driver errors: {errors[0]}")
    if trace.get("exit") != 0:
        _fail(
            "installed response-body recovery exited "
            f"{trace.get('exit')}: {str(trace.get('stderr') or '')[-800:]}"
        )
    requests = trace.get("requests")
    if not isinstance(requests, list):
        _fail("installed response-body recovery captured no physical POSTs")
    _assert_wire_transport(requests, retry_path)
    bodies = [_request_body(request) for request in requests]
    cue = _wire_owned_stop_cue(trace, plugin)
    _assert_wire_recovery_bodies(bodies, cue)

    native_assistant = _wire_native_texts(trace, "assistant")
    if native_assistant.count(_STALL_TEXT) != 1:
        _fail("the native transcript did not retain exactly one original stall")
    if native_assistant.count(_WIRE_FINAL) != 1:
        _fail("the native transcript did not record one clean final response")
    native_user = _wire_native_texts(trace, "user")
    if native_user.count(_WIRE_PROMPT) != 1:
        _fail("the native transcript changed the quoted user prompt")

    if _wire_native_tool_use_ids(trace) != list(_WIRE_TOOL_IDS):
        _fail("native tool-use IDs were duplicated, reordered, or changed")
    if _wire_native_tool_result_ids(trace) != list(_WIRE_TOOL_IDS):
        _fail("native tool-result IDs were duplicated, reordered, or changed")
    if trace.get("effects") != list(_WIRE_EFFECTS):
        _fail("the three bounded local tool sentinels were not recorded exactly once")

    for index, expected_id in zip((2, 3, 4), _WIRE_TOOL_IDS):
        if _wire_sent_tool_use_ids(requests[index]) != [expected_id]:
            _fail("a tool response did not carry one distinct real Bash request")
    if _wire_sent_tool_use_ids(requests[5]):
        _fail("the clean final response emitted another tool request")


def _run_wire_retry_session(plugin: Path, retry_path: str) -> None:
    if retry_path == "eof":
        respond = _wire_eof_respond
        env = {"CLAUDE_CODE_MAX_RETRIES": "2"}
        timeout = 50
    elif retry_path == "watchdog":
        respond = _wire_watchdog_respond
        env = {
            "CLAUDE_CODE_MAX_RETRIES": "0",
            "CLAUDE_BYTE_STREAM_IDLE_TIMEOUT_MS": _WIRE_BYTE_WATCHDOG_MS,
        }
        timeout = 60
    else:
        raise ValueError(f"unknown response-body retry path: {retry_path!r}")

    trace = run_session(
        respond,
        plugin=plugin,
        prompt=_WIRE_PROMPT,
        tools=("Bash",),
        extra_args=("--max-turns", "10"),
        env=env,
        timeout=timeout,
    )
    _assert_wire_trace(trace, plugin, retry_path)


def _installed_body_eof_retry(plugin: Path) -> list[str]:
    _run_wire_retry_session(plugin, "eof")
    return [
        "transcript-and-wire installed: body EOF retry preserved one corrective instruction across six physical POSTs",
        "transcript-and-wire installed: body EOF retry trimmed the native stall in every recovery copy",
        "transcript-and-wire installed: three later sends omit the retired cue and share one cache-normalized native prefix hash",
        "transcript-and-wire installed: three native Bash IDs and bounded sentinels occur exactly once",
    ]


def _installed_byte_watchdog_retry(plugin: Path) -> list[str]:
    _run_wire_retry_session(plugin, "watchdog")
    return [
        "transcript-and-wire installed: byte-watchdog nonstream JSON retry followed the same checked tool steps",
        "transcript-and-wire installed: byte-watchdog recovery kept the native stall trimmed and the quoted prompt unchanged",
        "transcript-and-wire installed: byte-watchdog later sends omit the cue and share the cache-normalized native prefix hash",
        "transcript-and-wire installed: byte-watchdog preserved each native tool ID and local sentinel exactly once",
    ]


def _require_installed_projection(plugin: Path) -> None:
    request_module = plugin / "src" / "request.js"
    if not request_module.is_file():
        raise RuntimeError(
            "installed request projection is unavailable: src/request.js is absent. "
            "The response-body EOF and byte-watchdog nonstream retry cases require "
            "the registered projectRequest component. Register the production request "
            "projection before running the installed request group."
        )
    register_path = plugin / "hooks" / "register.js"
    try:
        register_text = register_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise RuntimeError(
            f"installed request projection is unavailable: cannot read {register_path}: {exc}"
        ) from exc
    if "http.fetch" not in register_text:
        raise RuntimeError(
            "installed request projection is unavailable: hooks/register.js has no "
            "http.fetch projection. Register the request projection before running "
            "the installed request group."
        )

# The Node source returns observations instead of deciding outcomes.  Python
# applies the same checks to the candidate result, to deliberately damaged
# control bodies, and to installed traces.
_REQUEST_COMPONENT_SOURCE = r'''
import { readFileSync } from "node:fs";
import { pathToFileURL } from "node:url";

const payload = JSON.parse(readFileSync(0, "utf8"));
const module = await import(pathToFileURL(payload.module).href);
const { prefixAnchor, matchesRequest, projectRequest } = module;
if (typeof prefixAnchor !== "function") throw new Error("src/request.js must export prefixAnchor");
if (typeof matchesRequest !== "function") throw new Error("src/request.js must export matchesRequest");
if (typeof projectRequest !== "function") throw new Error("src/request.js must export projectRequest");

function clone(value) {
  return JSON.parse(JSON.stringify(value));
}

const engineOrigin = { plugin: "engine", tier: "core" };
const serviceOrigin = "https://api.anthropic.test";
const foreignOrigin = "https://foreign.example.test";
const model = "claude-sonnet-4-6";
const sessionId = "session-transcript-wire-9f45";

function eventFor(body, options = {}) {
  const init = {
    method: options.method ?? "POST",
    headers: options.headers ?? {
      "content-type": "application/json",
      "accept": "text/event-stream",
    },
    body: options.rawBody ?? JSON.stringify(body),
  };
  for (const [key, value] of Object.entries(options.init ?? {})) init[key] = value;
  return { url: options.url ?? `${serviceOrigin}/v1/messages`, init };
}

function canonicalShape(messages) {
  return clone(messages).map((message) => {
    if (typeof message.content === "string") {
      return { ...message, content: [{ type: "text", text: message.content }] };
    }
    return message;
  });
}

function contextFor(body, marks, nativeMessages, extra = {}) {
  return {
    origin: engineOrigin,
    allowedOrigins: [serviceOrigin],
    sessionId,
    model,
    main: true,
    activeSteps: 1,
    nativeMessages,
    stepKey: "turn-transcript-wire/1",
    settings: { loop: true, stall: true, stop: true },
    marks,
    ...extra,
  };
}

function bodyWithMetadata(metadataUserId, base) {
  const body = clone(base);
  body.metadata.user_id = metadataUserId;
  return body;
}

function parseProjected(event) {
  if (!event || !event.init || typeof event.init.body !== "string") {
    throw new Error("projectRequest returned an event without a serialized body");
  }
  return JSON.parse(event.init.body);
}

const sharedText = "Shared assistant prefix.\nHISTORIC_TAIL_7f3a";
const sharedPrefix = "Shared assistant prefix.\n";
const userQuote = "User quotation: HISTORIC_TAIL_7f3a must survive.";
const toolCopy = "Tool output: HISTORIC_TAIL_7f3a must survive.";
const secondaryReminder = "<system-reminder>Secondary hook reminder: preserve this unrelated feedback.</system-reminder>";

const trimBody = {
  model,
  max_tokens: 4096,
  stream: true,
  metadata: {
    user_id: JSON.stringify({
      device_id: "device-transcript-wire",
      account_uuid: "",
      session_id: sessionId,
    }),
  },
  system: [{ type: "text", text: "Fixture system prompt." }],
  tools: [
    {
      name: "Read",
      description: "Read one fixture path.",
      input_schema: { type: "object", properties: { file_path: { type: "string" } } },
    },
  ],
  messages: [
    { role: "user", content: "Open the transcript fixture." },
    { role: "assistant", content: [{ type: "text", text: sharedText }] },
    {
      role: "user",
      content: [{ type: "text", text: userQuote, cache_control: { type: "ephemeral" } }],
    },
    { role: "assistant", content: [{ type: "text", text: sharedText }] },
    { role: "user", content: [{ type: "text", text: secondaryReminder }] },
    {
      role: "assistant",
      content: [
        {
          type: "thinking",
          thinking: "signed fixture thought",
          signature: "signature-transcript-wire",
        },
        { type: "redacted_thinking", data: "opaque-transcript-wire" },
        { type: "text", text: "Signed prefix remains." },
        {
          type: "tool_use",
          id: "toolu_native_keep",
          name: "Read",
          input: { file_path: "/tmp/transcript-wire" },
        },
      ],
    },
    {
      role: "user",
      content: [
        {
          type: "tool_result",
          tool_use_id: "toolu_native_keep",
          content: [{ type: "text", text: toolCopy }],
          cache_control: { type: "ephemeral" },
        },
      ],
    },
    { role: "assistant", content: [{ type: "text", text: "Final prefix remains." }] },
    { role: "assistant", content: sharedText },
  ],
};

const trimNative = canonicalShape(trimBody.messages);
const trimNativeNoCache = clone(trimNative);
for (const message of trimNativeNoCache) {
  for (const block of Array.isArray(message.content) ? message.content : []) {
    if (block && typeof block === "object") delete block.cache_control;
  }
}
const objectSessionBody = clone(trimBody);
objectSessionBody.metadata.user_id = { session_id: sessionId };
const anchorBlock = await prefixAnchor(trimBody.messages, 3, 0);
const anchorString = await prefixAnchor(trimBody.messages, 8, 0);
const anchorDuplicate = await prefixAnchor(trimBody.messages, 1, 0);
const anchorNativeBlock = await prefixAnchor(trimNative, 3, 0);
const anchorNativeString = await prefixAnchor(trimNative, 8, 0);

const trimMarks = [
  {
    kind: "trim",
    guard: "loop",
    messageIndex: 3,
    blockIndex: 0,
    expectedText: sharedText,
    role: "assistant",
    rowId: "3f4c8a52-0f9e-4a1a-9d3f-4f0e84f3a301",
    owned: true,
    anchor: anchorBlock,
    trimAt: sharedPrefix.length,
    stepKey: "turn-transcript-wire/1",
  },
  {
    kind: "trim",
    guard: "loop",
    messageIndex: 8,
    blockIndex: 0,
    expectedText: sharedText,
    role: "assistant",
    rowId: "8d2c1b74-5e6f-4b2a-8c91-2a7d5e9b4408",
    owned: true,
    anchor: anchorString,
    trimAt: sharedPrefix.length,
    stepKey: "turn-transcript-wire/1",
  },
];

const trimEvent = eventFor(trimBody);
const trimEventBefore = clone(trimEvent);
const trimEventSnapshot = JSON.stringify(trimEvent);
const trimContext = contextFor(trimBody, trimMarks, trimNative);
const trimBodySnapshot = JSON.stringify(trimBody);
const trimBodyBefore = clone(trimBody);
const trimNativeBefore = JSON.stringify(trimNative);
const trimProjected = await projectRequest(trimEvent, trimContext);
const trimProjectedBody = parseProjected(trimProjected);
const trimEventSurface = {
  original_url: trimEventBefore.url,
  projected_url: trimProjected.url,
  original_method: trimEventBefore.init.method,
  projected_method: trimProjected.init.method,
  original_headers: clone(trimEventBefore.init.headers),
  projected_headers: clone(trimProjected.init.headers),
  original_event_keys: Object.keys(trimEventBefore).sort(),
  projected_event_keys: Object.keys(trimProjected).sort(),
  original_init_keys: Object.keys(trimEventBefore.init).sort(),
  projected_init_keys: Object.keys(trimProjected.init).sort(),
};

const noMarksEvent = eventFor(trimBody);
const noMarksProjected = await projectRequest(
  noMarksEvent,
  contextFor(trimBody, [], trimNative),
);

async function passThrough(name, event, context) {
  const before = JSON.stringify(event);
  const bodyBefore = event?.init?.body;
  const matched = await matchesRequest(event, context);
  const projected = await projectRequest(event, context);
  return {
    name,
    matched: matched === true,
    same_object: projected === event,
    body_unchanged: event?.init?.body === bodyBefore,
    event_unchanged: JSON.stringify(event) === before,
  };
}

const pass = [];

{
  const body = bodyWithMetadata(
    JSON.stringify({ session_id: "foreign-session-transcript-wire" }),
    trimBody,
  );
  pass.push(
    await passThrough(
      "unknown_session",
      eventFor(body),
      contextFor(trimBody, trimMarks, trimNative),
    ),
  );
}

{
  const body = clone(trimBody);
  body.model = "claude-opus-4-6";
  pass.push(
    await passThrough("wrong_model", eventFor(body), contextFor(trimBody, trimMarks, trimNative)),
  );
}

{
  const body = clone(trimBody);
  body.stream = false;
  pass.push(
    await passThrough("not_streaming", eventFor(body), contextFor(trimBody, trimMarks, trimNative)),
  );
}

pass.push(
  await passThrough(
    "count_tokens_endpoint",
    eventFor(trimBody, { url: `${serviceOrigin}/v1/messages/count_tokens` }),
    contextFor(trimBody, trimMarks, trimNative),
  ),
);
pass.push(
  await passThrough(
    "extra_endpoint",
    eventFor(trimBody, { url: `${serviceOrigin}/v1/messages/extra` }),
    contextFor(trimBody, trimMarks, trimNative),
  ),
);
pass.push(
  await passThrough(
    "foreign_endpoint",
    eventFor(trimBody, { url: `${foreignOrigin}/v1/messages` }),
    contextFor(trimBody, trimMarks, trimNative),
  ),
);
pass.push(
  await passThrough(
    "wrong_allowed_origin",
    eventFor(trimBody),
    contextFor(trimBody, trimMarks, trimNative, { allowedOrigins: [foreignOrigin] }),
  ),
);
pass.push(
  await passThrough(
    "wrong_engine_origin",
    eventFor(trimBody),
    contextFor(trimBody, trimMarks, trimNative, {
      origin: { plugin: "other-plugin", tier: "core" },
    }),
  ),
);
pass.push(
  await passThrough(
    "agent_request",
    eventFor(trimBody),
    contextFor(trimBody, trimMarks, trimNative, { main: false }),
  ),
);
for (const activeSteps of [0, 2]) {
  pass.push(
    await passThrough(
      `active_steps_${activeSteps}`,
      eventFor(trimBody),
      contextFor(trimBody, trimMarks, trimNative, { activeSteps }),
    ),
  );
}
pass.push(
  await passThrough(
    "disabled",
    eventFor(trimBody),
    contextFor(trimBody, trimMarks, trimNative, {
      settings: { loop: false, stall: false, stop: false },
    }),
  ),
);
pass.push(
  await passThrough(
    "loop_guard_disabled",
    eventFor(trimBody),
    contextFor(trimBody, trimMarks, trimNative, {
      settings: { loop: false, stall: true, stop: true },
    }),
  ),
);

{
  const native = clone(trimNative);
  native[3].content[0].text = "Changed native text.";
  pass.push(
    await passThrough(
      "native_text_mutation",
      eventFor(trimBody),
      contextFor(trimBody, trimMarks, native),
    ),
  );
}

{
  const marks = [clone(trimMarks[0])];
  marks[0].anchor = "foreign-anchor";
  pass.push(
    await passThrough(
      "wrong_anchor",
      eventFor(trimBody),
      contextFor(trimBody, marks, trimNative),
    ),
  );
}

{
  const marks = clone(trimMarks);
  for (const mark of marks) mark.owned = false;
  pass.push(
    await passThrough(
      "unowned_mark",
      eventFor(trimBody),
      contextFor(trimBody, marks, trimNative),
    ),
  );
}

pass.push(
  await passThrough(
    "method_not_post",
    eventFor(trimBody, { method: "GET" }),
    contextFor(trimBody, trimMarks, trimNative),
  ),
);
pass.push(
  await passThrough(
    "content_type_not_json",
    eventFor(trimBody, {
      headers: { "content-type": "text/plain", "accept": "text/event-stream" },
    }),
    contextFor(trimBody, trimMarks, trimNative),
  ),
);

{
  const event = eventFor(trimBody, { rawBody: clone(trimBody) });
  pass.push(
    await passThrough("object_body", event, contextFor(trimBody, trimMarks, trimNative)),
  );
}

{
  const event = eventFor(trimBody, { rawBody: "{not-json" });
  pass.push(
    await passThrough("invalid_json_body", event, contextFor(trimBody, trimMarks, trimNative)),
  );
}

const acceptedQuery = await matchesRequest(
  eventFor(trimBody, { url: `${serviceOrigin}/v1/messages?beta=true` }),
  contextFor(trimBody, trimMarks, trimNative),
);

async function badMark(name, mark) {
  const event = eventFor(trimBody);
  const before = JSON.stringify(event);
  const projected = await projectRequest(
    event,
    contextFor(trimBody, [mark], trimNative),
  );
  return {
    name,
    same_object: projected === event,
    event_unchanged: JSON.stringify(event) === before,
  };
}

const badMarks = [];
badMarks.push(
  await badMark("thinking_target", {
    kind: "trim",
    guard: "loop",
    messageIndex: 5,
    blockIndex: 0,
    expectedText: "signed fixture thought",
    role: "assistant",
    rowId: "5a7e9c10-2b3d-4e5f-8a6b-7c8d9e0f1122",
    owned: true,
    anchor: await prefixAnchor(trimBody.messages, 5, 0),
    trimAt: 7,
  }),
);
badMarks.push(
  await badMark("opaque_thinking_target", {
    kind: "trim",
    guard: "loop",
    messageIndex: 5,
    blockIndex: 1,
    expectedText: "opaque-transcript-wire",
    role: "assistant",
    rowId: "6b8f0d21-3c4e-4f60-9b7c-8d9e0f112233",
    owned: true,
    anchor: await prefixAnchor(trimBody.messages, 5, 1),
    trimAt: 3,
  }),
);
badMarks.push(
  await badMark("tool_use_target", {
    kind: "trim",
    guard: "loop",
    messageIndex: 5,
    blockIndex: 3,
    expectedText: "Read",
    role: "assistant",
    rowId: "7c9a1e32-4d5f-4061-8c8d-9e0f11223344",
    owned: true,
    anchor: await prefixAnchor(trimBody.messages, 5, 3),
    trimAt: 0,
  }),
);
badMarks.push(
  await badMark("tool_result_target", {
    kind: "trim",
    guard: "stall",
    messageIndex: 6,
    blockIndex: 0,
    expectedText: toolCopy,
    role: "user",
    rowId: "8dab2f43-5e60-4172-9d9e-0f1122334455",
    owned: true,
    anchor: await prefixAnchor(trimBody.messages, 6, 0),
    trimAt: 5,
  }),
);
badMarks.push(
  await badMark("out_of_range_target", {
    kind: "trim",
    guard: "loop",
    messageIndex: 3,
    blockIndex: 9,
    expectedText: "missing block",
    role: "assistant",
    rowId: "9ebc3054-6f71-4283-8e0f-112233445566",
    owned: true,
    anchor: await prefixAnchor(trimBody.messages, 3, 0),
    trimAt: 0,
  }),
);
badMarks.push(
  await badMark("role_mismatch", {
    kind: "trim",
    guard: "loop",
    messageIndex: 3,
    blockIndex: 0,
    expectedText: sharedText,
    role: "user",
    rowId: "afcd4165-7082-4394-9f10-223344556677",
    owned: true,
    anchor: await prefixAnchor(trimBody.messages, 3, 0),
    trimAt: sharedPrefix.length,
  }),
);

const cueText = "Stop hook additional context: [transcript-wire-cue-4b2c]";
const instructionText = "Resume the declared transcript work from the preserved prefix.";
const neighborText = "Keep the neighboring note.";

const userCueCopy = `User quotation: ${cueText}`;
const toolCueCopy = `Tool output: ${cueText}`;
const cueBody = {
  model,
  max_tokens: 4096,
  stream: true,
  metadata: {
    user_id: JSON.stringify({
      device_id: "device-transcript-wire",
      account_uuid: "",
      session_id: sessionId,
    }),
  },
  messages: [
    { role: "user", content: userCueCopy },
    { role: "assistant", content: [{ type: "text", text: "Base answer." }] },
    {
      role: "user",
      content: [{ type: "text", text: secondaryReminder }],
    },
    {
      role: "user",
      content: [
        { type: "text", text: cueText, cache_control: { type: "ephemeral" } },
        { type: "text", text: neighborText },
      ],
    },
    {
      role: "assistant",
      content: [
        {
          type: "tool_use",
          id: "toolu_cue_keep",
          name: "Read",
          input: { file_path: "/tmp/cue" },
        },
      ],
    },
    {
      role: "user",
      content: [
        {
          type: "tool_result",
          tool_use_id: "toolu_cue_keep",
          content: [{ type: "text", text: toolCueCopy }],
        },
      ],
    },
    { role: "assistant", content: [{ type: "text", text: "Current answer." }] },
  ],
};

const cueNative = canonicalShape(cueBody.messages);
const cueAnchor = await prefixAnchor(cueBody.messages, 3, 0);
const cueMark = {
  kind: "cue",
  guard: "stop",
  messageIndex: 3,
  blockIndex: 0,
  expectedText: cueText,
  role: "user",
  rowId: "b0de5276-8193-44a5-8011-334455667788",
  owned: true,
  anchor: cueAnchor,
  stepKey: "turn-transcript-wire/1",
  steer: instructionText,
};
const cueContext = contextFor(cueBody, [cueMark], cueNative, {
  stepKey: "turn-transcript-wire/1",
});
pass.push(
  await passThrough(
    "stop_guard_disabled",
    eventFor(cueBody),
    contextFor(cueBody, [cueMark], cueNative, {
      settings: { stop: false, loop: true, stall: true },
    }),
  ),
);

const retryTrimExpected = "Retry trim prefix.\nRETRY_TAIL_9c1";
const retryTrimPrefix = "Retry trim prefix.\n";
const retryBody = clone(cueBody);
retryBody.stream = false;
retryBody.messages[1].content = [{ type: "text", text: retryTrimExpected }];
const retryNative = canonicalShape(retryBody.messages);
const retryTrimAnchor = await prefixAnchor(retryBody.messages, 1, 0);
const retryCueAnchor = await prefixAnchor(retryBody.messages, 3, 0);
const retryCueMark = clone(cueMark);
retryCueMark.anchor = retryCueAnchor;
const retryMarks = [
  {
    kind: "trim",
    guard: "loop",
    messageIndex: 1,
    blockIndex: 0,
    expectedText: retryTrimExpected,
    role: "assistant",
    rowId: "c1ef6387-92a4-45b6-9122-445566778899",
    owned: true,
    anchor: retryTrimAnchor,
    trimAt: retryTrimPrefix.length,
    stepKey: "turn-transcript-wire/1",
  },
  retryCueMark,
];
const retryProof = {
  stepKey: "turn-transcript-wire/1",
  sessionId,
  model,
  endpoint: `${serviceOrigin}/v1/messages`,
  main: true,
  messages: clone(retryNative),
  nativeMessages: clone(retryNative),
};
const retryContext = contextFor(retryBody, retryMarks, retryNative, {
  retryOf: retryProof,
});
const retryEvent1 = eventFor(retryBody);
const retryEvent2 = eventFor(retryBody, {
  headers: {
    "content-type": "application/json",
    "accept": "text/event-stream",
    "x-stainless-retry-count": "1",
  },
});
const retryMatched = await matchesRequest(retryEvent1, retryContext);
const retryProjected1 = await projectRequest(retryEvent1, retryContext);
const retryProjected2 = await projectRequest(retryEvent2, retryContext);
const retryProjectedBody1 = parseProjected(retryProjected1);
const retryProjectedBody2 = parseProjected(retryProjected2);

const retryOmittedBody = clone(retryBody);
delete retryOmittedBody.stream;
const retryOmittedNative = canonicalShape(retryOmittedBody.messages);
const retryOmittedContext = contextFor(
  retryOmittedBody,
  retryMarks,
  retryOmittedNative,
  { retryOf: retryProof },
);
const retryOmittedEvent = eventFor(retryOmittedBody);
const retryOmittedMatched = await matchesRequest(retryOmittedEvent, retryOmittedContext);
const retryOmittedProjected = await projectRequest(retryOmittedEvent, retryOmittedContext);
const retryOmittedBodyProjected = parseProjected(retryOmittedProjected);

async function retryPass(name, proof, extra = {}) {
  pass.push(
    await passThrough(
      name,
      eventFor(retryBody),
      contextFor(retryBody, retryMarks, retryNative, { retryOf: proof, ...extra }),
    ),
  );
}
const retryNoProof = await passThrough(
  "nonstream_no_retryOf",
  eventFor(retryBody),
  contextFor(retryBody, retryMarks, retryNative),
);
pass.push(retryNoProof);
{
  const proof = clone(retryProof);
  proof.sessionId = "foreign-session-retry";
  await retryPass("retry_wrong_session", proof);
}
{
  const proof = clone(retryProof);
  proof.model = "claude-opus-4-6";
  await retryPass("retry_wrong_model", proof);
}
{
  const proof = clone(retryProof);
  proof.stepKey = "turn-transcript-wire/2";
  await retryPass("retry_wrong_step", proof);
}
{
  const proof = clone(retryProof);
  proof.endpoint = `${foreignOrigin}/v1/messages`;
  await retryPass("retry_wrong_endpoint", proof);
}
{
  const proof = clone(retryProof);
  proof.messages[1].content[0].text = "Changed retry history.";
  proof.nativeMessages[1].content[0].text = "Changed retry history.";
  await retryPass("retry_wrong_messages", proof);
}
{
  const proof = clone(retryProof);
  proof.main = false;
  await retryPass("retry_foreign_actor", proof);
}
const retryEventSurface = {
  original_url: retryEvent1.url,
  projected_url: retryProjected1.url,
  original_method: retryEvent1.init.method,
  projected_method: retryProjected1.init.method,
  original_headers: clone(retryEvent1.init.headers),
  projected_headers: clone(retryProjected1.init.headers),
  original_event_keys: Object.keys(retryEvent1).sort(),
  projected_event_keys: Object.keys(retryProjected1).sort(),
  original_init_keys: Object.keys(retryEvent1.init).sort(),
  projected_init_keys: Object.keys(retryProjected1.init).sort(),
};

const cueEvent1 = eventFor(cueBody);
const cueEvent2 = eventFor(cueBody, {
  headers: {
    "content-type": "application/json",
    "accept": "text/event-stream",
    "x-stainless-retry-count": "1",
  },
});
const cueMatched = await matchesRequest(cueEvent1, cueContext);
const cueProjected1 = await projectRequest(cueEvent1, cueContext);
const cueProjected2 = await projectRequest(cueEvent2, cueContext);

const cueLater = [];
for (const suffix of ["2", "3", "4"]) {
  const laterContext = contextFor(cueBody, [cueMark], cueNative, {
    stepKey: `turn-transcript-wire/${suffix}`,
  });
  const later = await projectRequest(eventFor(cueBody), laterContext);
  cueLater.push({
    stepKey: `turn-transcript-wire/${suffix}`,
    text: later.init.body,
    body: parseProjected(later),
  });
}

const summaryCue = "Stop hook additional context: [transcript-wire-summary-6d2]";
const summaryInstruction = "CRITICAL: Keep this host summary instruction separate. Do not infer ownership from this wording.";
const summaryUserCopy = `User quotation: ${summaryCue}`;
const summaryNative = [
  {
    role: "user",
    content: [
      { type: "text", text: summaryUserCopy, cache_control: { type: "ephemeral" } },
    ],
  },
  { role: "assistant", content: [{ type: "text", text: "Native answer before the cue." }] },
  {
    role: "user",
    content: [
      { type: "text", text: summaryCue, cache_control: { type: "ephemeral" } },
    ],
  },
  {
    role: "assistant",
    content: [{ type: "text", text: "The last native assistant row is omitted from a summary." }],
  },
];
const summaryBody = {
  model,
  max_tokens: 4096,
  stream: true,
  metadata: {
    user_id: JSON.stringify({
      device_id: "device-transcript-wire",
      account_uuid: "",
      session_id: sessionId,
    }),
  },
  messages: [
    clone(summaryNative[0]),
    clone(summaryNative[1]),
    {
      role: "user",
      content: [
        {
          type: "text",
          text: summaryCue + "\n",
          cache_control: { type: "ephemeral" },
        },
        { type: "text", text: summaryInstruction },
      ],
    },
  ],
};
const summaryMark = {
  kind: "cue",
  guard: "stop",
  messageIndex: 2,
  blockIndex: 0,
  expectedText: summaryCue,
  role: "user",
  rowId: "d2f07498-a3b5-46c7-8233-556677889900",
  owned: true,
  anchor: await prefixAnchor(summaryNative, 2, 0),
  stepKey: "turn-summary/0",
  steer: instructionText,
};
const summaryProof = {
  sessionId,
  model,
  activeCompactions: 1,
  main: true,
};
const summaryContext = contextFor(summaryBody, [summaryMark], summaryNative, {
  summaryOf: summaryProof,
});
const summaryEvent1 = eventFor(summaryBody);
const summaryEvent2 = eventFor(summaryBody, {
  headers: {
    "content-type": "application/json",
    "accept": "text/event-stream",
    "x-stainless-retry-count": "1",
  },
});
const summaryMatched = await matchesRequest(summaryEvent1, summaryContext);
const summaryProjected1 = await projectRequest(summaryEvent1, summaryContext);
const summaryProjected2 = await projectRequest(summaryEvent2, summaryContext);
const summaryProjectedBody1 = parseProjected(summaryProjected1);
const summaryProjectedBody2 = parseProjected(summaryProjected2);
const summaryEventSurface = {
  original_url: summaryEvent1.url,
  projected_url: summaryProjected1.url,
  original_method: summaryEvent1.init.method,
  projected_method: summaryProjected1.init.method,
  original_headers: clone(summaryEvent1.init.headers),
  projected_headers: clone(summaryProjected1.init.headers),
  original_event_keys: Object.keys(summaryEvent1).sort(),
  projected_event_keys: Object.keys(summaryProjected1).sort(),
  original_init_keys: Object.keys(summaryEvent1.init).sort(),
  projected_init_keys: Object.keys(summaryProjected1.init).sort(),
};

async function summaryPass(name, context) {
  pass.push(await passThrough(name, eventFor(summaryBody), context));
}
await summaryPass(
  "summary_no_proof",
  contextFor(summaryBody, [summaryMark], summaryNative),
);
{
  const proof = clone(summaryProof);
  proof.sessionId = "foreign-summary-session";
  await summaryPass(
    "summary_foreign_session",
    contextFor(summaryBody, [summaryMark], summaryNative, { summaryOf: proof }),
  );
}
{
  const proof = clone(summaryProof);
  proof.activeCompactions = 2;
  await summaryPass(
    "summary_wrong_active_compactions",
    contextFor(summaryBody, [summaryMark], summaryNative, { summaryOf: proof }),
  );
}
{
  const proof = clone(summaryProof);
  proof.main = false;
  await summaryPass(
    "summary_foreign_actor",
    contextFor(summaryBody, [summaryMark], summaryNative, { summaryOf: proof }),
  );
}
{
  const body = clone(summaryBody);
  body.messages[2].content.push({ type: "text", text: "Extra unverified summary suffix." });
  pass.push(
    await passThrough(
      "summary_extra_instruction",
      eventFor(body),
      contextFor(body, [summaryMark], summaryNative, { summaryOf: summaryProof }),
    ),
  );
}
{
  const body = clone(summaryBody);
  body.messages[2].content[0].text = summaryCue + " foreign\n";
  pass.push(
    await passThrough(
      "summary_marker_mutation",
      eventFor(body),
      contextFor(body, [summaryMark], summaryNative, { summaryOf: summaryProof }),
    ),
  );
}
{
  const native = clone(summaryNative);
  native[1].content[0].text = "Changed summary native text.";
  pass.push(
    await passThrough(
      "summary_native_mismatch",
      eventFor(summaryBody),
      contextFor(summaryBody, [summaryMark], native, { summaryOf: summaryProof }),
    ),
  );
}

const sameRoleNative = [
  { role: "user", content: [{ type: "text", text: "Same-role fixture." }] },
  { role: "assistant", content: [{ type: "text", text: "First assistant row." }] },
  { role: "user", content: [{ type: "text", text: cueText }] },
  { role: "assistant", content: [{ type: "text", text: "Second assistant row." }] },
];
const sameRoleBody = {
  model,
  max_tokens: 4096,
  stream: true,
  metadata: {
    user_id: JSON.stringify({
      device_id: "device-transcript-wire",
      account_uuid: "",
      session_id: sessionId,
    }),
  },
  messages: clone(sameRoleNative),
};
const sameRoleMark = {
  kind: "cue",
  guard: "stop",
  messageIndex: 2,
  blockIndex: 0,
  expectedText: cueText,
  role: "user",
  rowId: "e30185a9-b4c6-47d8-9344-667788990011",
  owned: true,
  anchor: await prefixAnchor(sameRoleNative, 2, 0),
  stepKey: "turn-same-role/1",
  steer: instructionText,
};
const sameRoleLaterContext = contextFor(sameRoleBody, [sameRoleMark], sameRoleNative, {
  stepKey: "turn-same-role/2",
});
const sameRoleProjected = await projectRequest(eventFor(sameRoleBody), sameRoleLaterContext);

process.stdout.write(
  JSON.stringify({
    markers: {
      shared: sharedText,
      prefix: sharedPrefix,
      tail: "HISTORIC_TAIL_7f3a",
      user_copy: userQuote,
      tool_copy: toolCopy,
      secondary: secondaryReminder,
      cue: cueText,
      instruction: instructionText,
      neighbor: neighborText,
      user_cue_copy: userCueCopy,
      tool_cue_copy: toolCueCopy,
      retry_trim: retryTrimExpected,
      retry_trim_prefix: retryTrimPrefix,
      retry_tail: "RETRY_TAIL_9c1",
      summary_cue: summaryCue,
      summary_instruction: summaryInstruction,
      summary_user_copy: summaryUserCopy,
    },
    anchors: {
      block: anchorBlock,
      string: anchorString,
      duplicate: anchorDuplicate,
      native_block: anchorNativeBlock,
      native_string: anchorNativeString,
    },
    trim: {
      original_body: trimBodyBefore,
      native: trimNative,
      original_text: trimEventSnapshot ? JSON.parse(trimEventSnapshot).init.body : null,
      projected_text: trimProjected.init.body,
      projected_body: trimProjectedBody,
      same_event: trimProjected === trimEvent,
      original_event_unchanged: JSON.stringify(trimEvent) === trimEventSnapshot,
      original_body_unchanged: JSON.stringify(trimBody) === trimBodySnapshot,
      native_unchanged: JSON.stringify(trimNative) === trimNativeBefore,
      event_surface: trimEventSurface,
    },
    unmodified: {
      matched: await matchesRequest(noMarksEvent, contextFor(trimBody, [], trimNative)),
      same_object: noMarksProjected === noMarksEvent,
      body_unchanged: noMarksEvent.init.body === JSON.stringify(trimBody),
    },
    accepted_query: acceptedQuery === true,
    native_cache_ignored:
      await matchesRequest(
        eventFor(trimBody),
        contextFor(trimBody, trimMarks, trimNativeNoCache),
      ) === true,
    object_session_matched:
      await matchesRequest(
        eventFor(objectSessionBody),
        contextFor(trimBody, trimMarks, trimNative),
      ) === true,
    summary: {
      original_body: summaryBody,
      native: summaryNative,
      matched: summaryMatched === true,
      first: {
        text: summaryProjected1.init.body,
        body: summaryProjectedBody1,
        same_event: summaryProjected1 === summaryEvent1,
      },
      second: {
        text: summaryProjected2.init.body,
        body: summaryProjectedBody2,
        same_event: summaryProjected2 === summaryEvent2,
      },
      event_surface: summaryEventSurface,
    },
    same_role: {
      original_body: sameRoleBody,
      native: sameRoleNative,
      text: sameRoleProjected.init.body,
      body: parseProjected(sameRoleProjected),
    },
    retry: {
      original_body: retryBody,
      native: retryNative,
      matched: retryMatched === true,
      first: {
        text: retryProjected1.init.body,
        body: retryProjectedBody1,
        same_event: retryProjected1 === retryEvent1,
      },
      second: {
        text: retryProjected2.init.body,
        body: retryProjectedBody2,
        same_event: retryProjected2 === retryEvent2,
      },
      omitted_stream: {
        matched: retryOmittedMatched === true,
        text: retryOmittedProjected.init.body,
        body: retryOmittedBodyProjected,
        same_event: retryOmittedProjected === retryOmittedEvent,
      },
      event_surface: retryEventSurface,
    },
    pass_through: pass,
    bad_marks: badMarks,
    cue: {
      original_body: cueBody,
      native: cueNative,
      matched: cueMatched === true,
      same_step: [
        {
          text: cueProjected1.init.body,
          body: parseProjected(cueProjected1),
          same_event: cueProjected1 === cueEvent1,
        },
        {
          text: cueProjected2.init.body,
          body: parseProjected(cueProjected2),
          same_event: cueProjected2 === cueEvent2,
        },
      ],
      later: cueLater,
    },
  }),
);
'''


def _fail(message: str) -> None:
    raise AssertionError(message)


def _content_blocks(content: Any) -> list[Mapping[str, Any]]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    if isinstance(content, list):
        return [block for block in content if isinstance(block, Mapping)]
    return []


def _canonical_content(content: Any) -> list[Any]:
    blocks = _content_blocks(content)
    result: list[Any] = []
    for block in blocks:
        copied = {key: value for key, value in block.items() if key != "cache_control"}
        result.append(copied)
    return result


def _canonical_message(message: Any) -> Any:
    if not isinstance(message, Mapping):
        return message
    copied = {key: value for key, value in message.items() if key != "cache_control"}
    if "content" in copied:
        copied["content"] = _canonical_content(copied["content"])
    return copied


def _canonical_messages(messages: Any) -> list[Any]:
    if not isinstance(messages, list):
        return []
    return [_canonical_message(message) for message in messages]


def _assert_native_match(messages: Any, native_messages: Any) -> None:
    if not isinstance(messages, list) or not isinstance(native_messages, list):
        _fail("native view comparison requires two message lists")
    if _canonical_messages(messages) != _canonical_messages(native_messages):
        _fail("native text or ordered native messages changed")


def _message_texts(message: Any) -> list[str]:
    if not isinstance(message, Mapping):
        return []
    content = message.get("content")
    if isinstance(content, str):
        return [content]
    texts: list[str] = []
    for block in _content_blocks(content):
        kind = block.get("type")
        if kind == "text" and isinstance(block.get("text"), str):
            texts.append(block["text"])
        elif kind == "tool_result":
            value = block.get("content")
            if isinstance(value, str):
                texts.append(value)
            else:
                for inner in _content_blocks(value):
                    if inner.get("type") == "text" and isinstance(inner.get("text"), str):
                        texts.append(inner["text"])
    return texts


def _body_user_texts(body: Mapping[str, Any]) -> list[str]:
    messages = body.get("messages") if isinstance(body, Mapping) else None
    if not isinstance(messages, list):
        return []
    result: list[str] = []
    for message in messages:
        if isinstance(message, Mapping) and message.get("role") == "user":
            result.extend(_message_texts(message))
    return result


def _all_text(body: Mapping[str, Any]) -> str:
    messages = body.get("messages") if isinstance(body, Mapping) else None
    if not isinstance(messages, list):
        return ""
    fragments: list[str] = []
    for message in messages:
        fragments.extend(_message_texts(message))
        for block in _content_blocks(message.get("content") if isinstance(message, Mapping) else None):
            if block.get("type") == "tool_use" and isinstance(block.get("id"), str):
                fragments.append(block["id"])
    return "\n".join(fragments)


def _without_messages(body: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in body.items() if key != "messages"}


def _only_targets_changed(
    original_body: Mapping[str, Any],
    projected_body: Mapping[str, Any],
    target_indices: Sequence[int],
) -> None:
    original_messages = original_body.get("messages")
    projected_messages = projected_body.get("messages")
    if not isinstance(original_messages, list) or not isinstance(projected_messages, list):
        _fail("projection changed the Messages shape")
    targets = set(target_indices)
    original_rest = [
        message for index, message in enumerate(original_messages) if index not in targets
    ]
    if len(projected_messages) == len(original_messages):
        projected_rest = [
            message for index, message in enumerate(projected_messages) if index not in targets
        ]
    elif len(projected_messages) == len(original_messages) - len(targets):
        projected_rest = projected_messages
    else:
        _fail(
            "projection changed non-target message count: "
            f"{len(original_messages)} -> {len(projected_messages)}"
        )
    if projected_rest != original_rest:
        _fail("projection changed copied text, unrelated reminders, tool pairs, or signed blocks")


def _target_texts(body: Mapping[str, Any], index: int) -> list[str]:
    messages = body.get("messages")
    if not isinstance(messages, list) or index >= len(messages):
        _fail(f"projected body lacks target message {index}")
    message = messages[index]
    if not isinstance(message, Mapping):
        _fail(f"projected target message {index} is not an object")
    return [
        block["text"]
        for block in _content_blocks(message.get("content"))
        if block.get("type") == "text" and isinstance(block.get("text"), str)
    ]


def _target_blocks(body: Mapping[str, Any], index: int) -> list[Mapping[str, Any]]:
    messages = body.get("messages")
    if not isinstance(messages, list) or index >= len(messages):
        _fail(f"projected body lacks target message {index}")
    message = messages[index]
    if not isinstance(message, Mapping):
        _fail(f"projected target message {index} is not an object")
    return _content_blocks(message.get("content"))


def _count_raw_text(body: Mapping[str, Any], value: str) -> int:
    return json.dumps(body, ensure_ascii=False, separators=(",", ":")).count(value)


def _nth_occurrence(text: str, value: str, count: int) -> int:
    position = -1
    for _ in range(count):
        position = text.find(value, position + 1)
        if position < 0:
            return -1
    return position


def _assert_trim_observations(result: Mapping[str, Any]) -> None:
    markers = result.get("markers")
    anchors = result.get("anchors")
    trim = result.get("trim")
    if not isinstance(markers, Mapping) or not isinstance(anchors, Mapping) or not isinstance(trim, Mapping):
        _fail("request component did not return trim observations")
    for key in ("block", "string", "duplicate", "native_block", "native_string"):
        value = anchors.get(key)
        if not isinstance(value, str) or not value:
            _fail(f"prefixAnchor returned no usable {key} identity: {value!r}")
    if anchors["block"] == anchors["duplicate"]:
        _fail("prefixAnchor did not distinguish two identical assistant texts by position")
    if anchors["block"] != anchors["native_block"]:
        _fail("prefixAnchor changed across canonical string/block native views")
    if anchors["string"] != anchors["native_string"]:
        _fail("prefixAnchor changed for a reserialized string target")

    original = trim.get("original_body")
    projected = trim.get("projected_body")
    native = trim.get("native")
    if not isinstance(original, Mapping) or not isinstance(projected, Mapping) or not isinstance(native, list):
        _fail("request component trim observation is incomplete")
    _assert_native_match(original.get("messages"), native)
    if trim.get("same_event") is not False:
        _fail("projectRequest did not return a changed copy for an owned trim")
    if trim.get("original_event_unchanged") is not True:
        _fail("projectRequest mutated its input event")
    if trim.get("original_body_unchanged") is not True:
        _fail("projectRequest mutated the parsed input body")
    if trim.get("native_unchanged") is not True:
        _fail("projectRequest mutated the supplied native view")
    if _without_messages(projected) != _without_messages(original):
        _fail("projection changed provider fields, model, metadata, or cache layout")
    surface = trim.get("event_surface")
    if not isinstance(surface, Mapping):
        _fail("request component did not capture the projected HTTP event surface")
    if surface.get("projected_url") != surface.get("original_url"):
        _fail("projection changed the HTTP event URL")
    if surface.get("projected_method") != surface.get("original_method"):
        _fail("projection changed the HTTP method")
    if surface.get("projected_headers") != surface.get("original_headers"):
        _fail("projection changed HTTP headers")
    if surface.get("projected_event_keys") != surface.get("original_event_keys"):
        _fail("projection changed the HTTP event top-level shape")
    if surface.get("projected_init_keys") != surface.get("original_init_keys"):
        _fail("projection changed the init shape instead of only init.body")

    shared = markers.get("shared")
    prefix = markers.get("prefix")
    tail = markers.get("tail")
    if not all(isinstance(value, str) for value in (shared, prefix, tail)):
        _fail("request component markers are malformed")
    if _target_texts(projected, 3) != [prefix]:
        _fail(f"owned block[] tail was not trimmed exactly: {_target_texts(projected, 3)!r}")
    if _target_texts(projected, 8) != [prefix]:
        _fail(f"owned string tail was not trimmed exactly: {_target_texts(projected, 8)!r}")
    _only_targets_changed(original, projected, (3, 8))

    original_text = trim.get("original_text")
    projected_text = trim.get("projected_text")
    if not isinstance(original_text, str) or not isinstance(projected_text, str):
        _fail("request component did not capture original and projected body bytes")
    first_owned = _nth_occurrence(original_text, tail, 3)
    if first_owned < 0 or projected_text[:first_owned] != original_text[:first_owned]:
        _fail("projection changed the byte prefix before the first owned trim")
    if _count_raw_text(projected, tail) != 3:
        _fail("projection changed a user/tool copy or failed to trim both owned tails")
    if _count_raw_text(projected, markers["secondary"]) != 1:
        _fail("projection changed the secondary hook reminder")


def _assert_passthrough_observations(result: Mapping[str, Any]) -> None:
    unmodified = result.get("unmodified")
    if not isinstance(unmodified, Mapping):
        _fail("request component did not return the unmodified-request observation")
    if unmodified.get("matched") is not True:
        _fail("matchesRequest rejected a valid request before any mark existed")
    if unmodified.get("same_object") is not True or unmodified.get("body_unchanged") is not True:
        _fail("projectRequest reconstructed an unmodified request")
    if result.get("accepted_query") is not True:
        _fail("matchesRequest rejected the exact Messages endpoint with a real query")
    if result.get("native_cache_ignored") is not True:
        _fail("matchesRequest did not ignore cache_control for native-view comparison")
    if result.get("object_session_matched") is not True:
        _fail("matchesRequest rejected an object metadata.user_id session")

    variants = result.get("pass_through")
    if not isinstance(variants, list):
        _fail("request component did not return pass-through variants")
    expected = {
        "unknown_session",
        "wrong_model",
        "not_streaming",
        "nonstream_no_retryOf",
        "retry_wrong_session",
        "retry_wrong_model",
        "retry_wrong_step",
        "retry_wrong_endpoint",
        "retry_wrong_messages",
        "retry_foreign_actor",
        "summary_no_proof",
        "summary_foreign_session",
        "summary_wrong_active_compactions",
        "summary_foreign_actor",
        "summary_extra_instruction",
        "summary_marker_mutation",
        "summary_native_mismatch",
        "count_tokens_endpoint",
        "extra_endpoint",
        "foreign_endpoint",
        "wrong_allowed_origin",
        "wrong_engine_origin",
        "agent_request",
        "active_steps_0",
        "active_steps_2",
        "disabled",
        "loop_guard_disabled",
        "stop_guard_disabled",
        "native_text_mutation",
        "wrong_anchor",
        "unowned_mark",
        "method_not_post",
        "content_type_not_json",
        "object_body",
        "invalid_json_body",
    }
    seen = {entry.get("name") for entry in variants if isinstance(entry, Mapping)}
    if seen != expected:
        _fail(f"request pass-through variants changed: {sorted(seen)!r}")
    mark_abstentions = {"wrong_anchor", "unowned_mark"}
    for entry in variants:
        if not isinstance(entry, Mapping):
            _fail("request pass-through observation is not an object")
        if entry.get("name") not in mark_abstentions and entry.get("matched") is not False:
            _fail(f"{entry.get('name')}: matchesRequest admitted an ineligible request")
        if entry.get("same_object") is not True:
            _fail(f"{entry.get('name')}: projectRequest did not return the original event")
        if entry.get("body_unchanged") is not True or entry.get("event_unchanged") is not True:
            _fail(f"{entry.get('name')}: pass-through changed request bytes")


def _assert_bad_mark_observations(result: Mapping[str, Any]) -> None:
    bad_marks = result.get("bad_marks")
    if not isinstance(bad_marks, list):
        _fail("request component did not return bad-mark observations")
    expected = {
        "thinking_target",
        "opaque_thinking_target",
        "tool_use_target",
        "tool_result_target",
        "out_of_range_target",
        "role_mismatch",
    }
    seen = {entry.get("name") for entry in bad_marks if isinstance(entry, Mapping)}
    if seen != expected:
        _fail(f"bad-mark controls changed: {sorted(seen)!r}")
    for entry in bad_marks:
        if entry.get("same_object") is not True or entry.get("event_unchanged") is not True:
            _fail(f"{entry.get('name')}: unsafe or mismatched mark changed the request")


def _assert_only_target_changed(
    original_body: Mapping[str, Any],
    projected_body: Mapping[str, Any],
    target_index: int,
) -> None:
    _only_targets_changed(original_body, projected_body, (target_index,))


def _assert_cue_bodies(
    original_body: Mapping[str, Any],
    same_step_bodies: Sequence[Mapping[str, Any]],
    later_bodies: Sequence[Mapping[str, Any]],
    *,
    cue: str,
    instruction: str,
    neighbor: str,
    target_index: int = 3,
    same_step_texts: Sequence[str] = (),
    later_texts: Sequence[str] = (),
) -> None:
    if not same_step_bodies or not later_bodies:
        _fail("cue lifecycle needs a retry and at least three later steps")
    if same_step_texts and len(same_step_texts) != len(same_step_bodies):
        _fail("cue retry byte observations are incomplete")
    if later_texts and len(later_texts) != len(later_bodies):
        _fail("cue later-step byte observations are incomplete")

    original_count = _count_raw_text(original_body, cue)
    expected_foreign = max(0, original_count - 1)
    if expected_foreign < 1:
        _fail("cue fixture lacks an unrelated user or tool copy")

    first_same = same_step_bodies[0]
    _assert_only_target_changed(original_body, first_same, target_index)
    first_texts = _target_texts(first_same, target_index)
    if first_texts != [instruction, neighbor]:
        _fail(f"owned cue was not replaced by the exact recovery instruction: {first_texts!r}")
    if _count_raw_text(first_same, instruction) != 1:
        _fail("recovery instruction was duplicated or placed in a foreign copy")
    if _count_raw_text(first_same, cue) != expected_foreign:
        _fail("recovery step retained the owned cue or removed a user/tool copy")
    original_target_blocks = _target_blocks(original_body, target_index)
    same_target_blocks = _target_blocks(first_same, target_index)
    if (
        original_target_blocks
        and original_target_blocks[0].get("cache_control")
        != same_target_blocks[0].get("cache_control")
    ):
        _fail("recovery instruction changed the owned block's cache_control")

    for body in same_step_bodies[1:]:
        if body != first_same:
            _fail("a repeated transport attempt received different cue bytes")
    if same_step_texts and any(text != same_step_texts[0] for text in same_step_texts[1:]):
        _fail("a repeated transport attempt received different serialized cue bytes")

    first_later = later_bodies[0]
    _assert_only_target_changed(original_body, first_later, target_index)
    later_target_texts = _target_texts(first_later, target_index)
    if later_target_texts != [neighbor]:
        _fail(f"historical cue was not removed while preserving its neighbor: {later_target_texts!r}")
    if _count_raw_text(first_later, instruction) != 0:
        _fail("recovery instruction leaked into a later logical step")
    if _count_raw_text(first_later, cue) != expected_foreign:
        _fail("a later step retained the historical cue or removed a user/tool copy")

    for body in later_bodies[1:]:
        if body != first_later:
            _fail("historical cue removal differed across later steps")
    if later_texts and any(text != later_texts[0] for text in later_texts[1:]):
        _fail("later logical steps were not byte-identical after cue removal")


def _assert_cue_observations(result: Mapping[str, Any]) -> None:
    markers = result.get("markers")
    cue = result.get("cue")
    if not isinstance(markers, Mapping) or not isinstance(cue, Mapping):
        _fail("request component did not return cue observations")
    original = cue.get("original_body")
    same = cue.get("same_step")
    later = cue.get("later")
    if not isinstance(original, Mapping) or not isinstance(same, list) or not isinstance(later, list):
        _fail("request component cue observation is incomplete")
    if cue.get("matched") is not True:
        _fail("matchesRequest rejected a valid cue projection request")
    if len(same) != 2 or len(later) != 3:
        _fail("request component did not measure one retry and three later steps")
    same_bodies: list[Mapping[str, Any]] = []
    same_texts: list[str] = []
    for entry in same:
        if not isinstance(entry, Mapping) or not isinstance(entry.get("body"), Mapping):
            _fail("same-step cue observation is malformed")
        if entry.get("same_event") is not False:
            _fail("projectRequest did not change a valid cue request")
        same_bodies.append(entry["body"])
        same_texts.append(str(entry.get("text")))
    later_bodies: list[Mapping[str, Any]] = []
    later_texts: list[str] = []
    for entry in later:
        if not isinstance(entry, Mapping) or not isinstance(entry.get("body"), Mapping):
            _fail("later-step cue observation is malformed")
        later_bodies.append(entry["body"])
        later_texts.append(str(entry.get("text")))
    _assert_cue_bodies(
        original,
        same_bodies,
        later_bodies,
        cue=markers["cue"],
        instruction=markers["instruction"],
        neighbor=markers["neighbor"],
        same_step_texts=same_texts,
        later_texts=later_texts,
    )




def _assert_retry_observations(result: Mapping[str, Any]) -> None:
    markers = result.get("markers")
    retry = result.get("retry")
    if not isinstance(markers, Mapping) or not isinstance(retry, Mapping):
        _fail("request component did not return attested nonstream retry observations")
    original = retry.get("original_body")
    native = retry.get("native")
    first = retry.get("first")
    second = retry.get("second")
    omitted = retry.get("omitted_stream")
    if (
        not isinstance(original, Mapping)
        or not isinstance(native, list)
        or not isinstance(first, Mapping)
        or not isinstance(second, Mapping)
        or not isinstance(omitted, Mapping)
    ):
        _fail("request component nonstream retry observation is incomplete")
    if retry.get("matched") is not True:
        _fail("matchesRequest rejected an attested non-streaming retry")
    if first.get("same_event") is not False or second.get("same_event") is not False:
        _fail("projectRequest did not change an attested nonstream retry")
    if first.get("body") != second.get("body") or first.get("text") != second.get("text"):
        _fail("two copies of one logical nonstream retry received different bytes")
    _assert_native_match(original.get("messages"), native)
    _only_targets_changed(original, first["body"], (1, 3))
    if _target_texts(first["body"], 1) != [markers["retry_trim_prefix"]]:
        _fail("attested nonstream retry did not apply its trim")
    if _target_texts(first["body"], 3) != [markers["instruction"], markers["neighbor"]]:
        _fail("attested nonstream retry did not apply its cue")
    if _count_raw_text(first["body"], markers["retry_tail"]) != 0:
        _fail("attested nonstream retry retained the trimmed tail")
    if _count_raw_text(first["body"], markers["cue"]) != 2:
        _fail("attested nonstream retry changed a user or tool cue copy")

    if omitted.get("matched") is not True or omitted.get("same_event") is not False:
        _fail("omitted-stream retry was not admitted and projected by its retryOf proof")
    omitted_body = omitted.get("body")
    if not isinstance(omitted_body, Mapping):
        _fail("omitted-stream retry body is missing")
    _only_targets_changed(original, omitted_body, (1, 3))
    if _target_texts(omitted_body, 1) != [markers["retry_trim_prefix"]]:
        _fail("omitted-stream retry did not apply the same trim")
    if _target_texts(omitted_body, 3) != [markers["instruction"], markers["neighbor"]]:
        _fail("omitted-stream retry did not apply the same cue")

    surface = retry.get("event_surface")
    if not isinstance(surface, Mapping):
        _fail("nonstream retry event surface is missing")
    if surface.get("projected_url") != surface.get("original_url"):
        _fail("nonstream retry projection changed the URL")
    if surface.get("projected_method") != surface.get("original_method"):
        _fail("nonstream retry projection changed the method")
    if surface.get("projected_headers") != surface.get("original_headers"):
        _fail("nonstream retry projection changed headers")
    if surface.get("projected_event_keys") != surface.get("original_event_keys"):
        _fail("nonstream retry projection changed the event shape")
    if surface.get("projected_init_keys") != surface.get("original_init_keys"):
        _fail("nonstream retry projection changed the init shape")



def _assert_summary_observations(result: Mapping[str, Any]) -> None:
    markers = result.get("markers")
    summary = result.get("summary")
    if not isinstance(markers, Mapping) or not isinstance(summary, Mapping):
        _fail("request component did not return summary projection observations")
    original = summary.get("original_body")
    native = summary.get("native")
    first = summary.get("first")
    second = summary.get("second")
    if (
        not isinstance(original, Mapping)
        or not isinstance(native, list)
        or not isinstance(first, Mapping)
        or not isinstance(second, Mapping)
    ):
        _fail("request component summary projection observation is incomplete")
    if summary.get("matched") is not True:
        _fail("matchesRequest rejected a certified summary projection")
    if first.get("same_event") is not False or second.get("same_event") is not False:
        _fail("projectRequest did not change a certified summary projection")
    first_body = first.get("body")
    second_body = second.get("body")
    if not isinstance(first_body, Mapping) or not isinstance(second_body, Mapping):
        _fail("summary projection did not return a decoded body")
    if first_body != second_body or first.get("text") != second.get("text"):
        _fail("two physical summary POSTs received different projected bytes")
    _only_targets_changed(original, first_body, (2,))
    original_messages = original.get("messages")
    projected_messages = first_body.get("messages")
    if not isinstance(original_messages, list) or not isinstance(projected_messages, list):
        _fail("summary projection changed the Messages shape")
    if len(projected_messages) != 3:
        _fail(f"summary projection sent {len(projected_messages)} rows; expected three")
    if projected_messages[:2] != original_messages[:2]:
        _fail("summary projection changed the native prefix")
    blocks = _target_blocks(first_body, 2)
    if len(blocks) != 2:
        _fail(f"summary projection changed the host suffix block count: {len(blocks)}")
    if blocks[0].get("text") != "\n":
        _fail(f"summary projection did not retain the measured delimiter LF: {blocks[0].get('text')!r}")
    if blocks[0].get("cache_control") != {"type": "ephemeral"}:
        _fail("summary projection changed the historical block cache_control")
    if blocks[1].get("text") != markers["summary_instruction"]:
        _fail("summary projection changed the host summary instruction")
    if _count_raw_text(first_body, markers["summary_cue"]) != 1:
        _fail("summary projection changed a copied cue")
    if _count_raw_text(first_body, markers["summary_instruction"]) != 1:
        _fail("summary projection duplicated or removed the host instruction")

    surface = summary.get("event_surface")
    if not isinstance(surface, Mapping):
        _fail("summary event surface is missing")
    if surface.get("projected_url") != surface.get("original_url"):
        _fail("summary projection changed the URL")
    if surface.get("projected_method") != surface.get("original_method"):
        _fail("summary projection changed the method")
    if surface.get("projected_headers") != surface.get("original_headers"):
        _fail("summary projection changed headers")
    if surface.get("projected_event_keys") != surface.get("original_event_keys"):
        _fail("summary projection changed the event shape")
    if surface.get("projected_init_keys") != surface.get("original_init_keys"):
        _fail("summary projection changed the init shape")


def _assert_same_role_observations(result: Mapping[str, Any]) -> None:
    same = result.get("same_role")
    if not isinstance(same, Mapping):
        _fail("request component did not return the same-role cue removal observation")
    original = same.get("original_body")
    projected = same.get("body")
    if not isinstance(original, Mapping) or not isinstance(projected, Mapping):
        _fail("same-role cue removal body is missing")
    _only_targets_changed(original, projected, (2,))
    messages = projected.get("messages")
    if not isinstance(messages, list):
        _fail("same-role cue removal changed the Messages shape")
    if [message.get("role") for message in messages] != ["user", "assistant", "assistant"]:
        _fail(f"same-role cue removal produced invalid role order: {messages!r}")
    if messages[0] != original["messages"][0] or messages[1] != original["messages"][1]:
        _fail("same-role cue removal changed the native prefix")
    if messages[2] != original["messages"][3]:
        _fail("same-role cue removal did not preserve the second assistant row")

def _assert_component_result(result: Any) -> None:
    if not isinstance(result, Mapping):
        _fail("request component result is not an object")
    _assert_trim_observations(result)
    _assert_passthrough_observations(result)
    _assert_bad_mark_observations(result)
    _assert_retry_observations(result)
    _assert_cue_observations(result)
    _assert_summary_observations(result)
    _assert_same_role_observations(result)


# ---------------------------------------------------------------------------
# Installed-CLI evidence


def _oracle_trace(trace: Mapping[str, Any]) -> dict[str, Any]:
    """Convert driver frame dictionaries to the oracle's (name, payload) pairs."""

    view = copy.deepcopy(dict(trace))
    for request in view.get("requests", []):
        if not isinstance(request, dict):
            continue
        frames = request.get("events_sent")
        if not isinstance(frames, list):
            continue
        normalized: list[Any] = []
        for frame in frames:
            if isinstance(frame, Mapping) and "event" in frame and "data" in frame:
                normalized.append((frame["event"], frame["data"]))
            else:
                normalized.append(frame)
        request["events_sent"] = normalized
    return view


def _require_plugin(plugin: str | Path) -> Path:
    path = Path(plugin).expanduser().resolve()
    manifest = path / ".claude-plugin" / "plugin.json"
    register = path / "hooks" / "register.js"
    if not manifest.is_file() or not register.is_file():
        raise RuntimeError(
            "installed request projection is unavailable: packaged plugin is missing "
            f"{manifest} or {register}"
        )
    return path


def _stall_respond(body: Mapping[str, Any], index: int, workspace: Path) -> Mapping[str, Any]:
    if index == 0:
        return {"events": text_events(_STALL_TEXT, finish="end_turn")}
    if index == 1:
        return {
            "events": tool_events(
                "Bash",
                {"command": f"printf '%s\\n' {_INSTALLED_EFFECT} >> effects.txt"},
                tool_id=_INSTALLED_TOOL_ID,
            )
        }
    return {"events": text_events("The continuation is complete.", finish="end_turn")}


def _request_body(request: Mapping[str, Any]) -> Mapping[str, Any]:
    body = request.get("body")
    if not isinstance(body, Mapping):
        _fail("captured POST lacks a decoded Messages body")
    return body


def _request_messages(request: Mapping[str, Any]) -> list[Any]:
    messages = _request_body(request).get("messages")
    if not isinstance(messages, list):
        _fail("captured POST lacks a Messages list")
    return messages


def _new_user_texts(earlier: Sequence[Any], later: Sequence[Any]) -> list[str]:
    earlier_set = set(_body_user_texts({"messages": list(earlier)}))
    later_texts = _body_user_texts({"messages": list(later)})
    return [text for text in later_texts if text not in earlier_set]


def _tool_use_ids(messages: Sequence[Any]) -> list[str]:
    result: list[str] = []
    for message in messages:
        if not isinstance(message, Mapping):
            continue
        for block in _content_blocks(message.get("content")):
            if block.get("type") == "tool_use" and isinstance(block.get("id"), str):
                result.append(block["id"])
    return result


def _tool_result_ids(messages: Sequence[Any]) -> list[str]:
    result: list[str] = []
    for message in messages:
        if not isinstance(message, Mapping):
            continue
        for block in _content_blocks(message.get("content")):
            if block.get("type") == "tool_result" and isinstance(block.get("tool_use_id"), str):
                result.append(block["tool_use_id"])
    return result


def _installed_request_flow(plugin: Path) -> list[str]:
    trace = run_session(
        _stall_respond,
        plugin=plugin,
        prompt=_INSTALLED_PROMPT,
        tools=("Bash",),
        extra_args=("--max-turns", "10"),
        timeout=28,
    )
    if trace.get("timed_out"):
        _fail("installed request flow timed out")
    if trace.get("errors"):
        _fail(f"installed request flow reported driver errors: {trace['errors'][0]}")
    requests = trace.get("requests") or []
    if len(requests) < 3:
        raise AssertionError(
            "transcript-and-wire installed: stall recovery did not produce an "
            f"observable tool-result continuation (received {len(requests)} POSTs); "
            "the mandatory stall/Stop request projection is absent or unsafe"
        )
    if trace.get("exit") != 0:
        _fail(
            "installed request flow exited "
            f"{trace.get('exit')}: {str(trace.get('stderr') or '')[-800:]}"
        )
    if trace.get("effects") != [_INSTALLED_EFFECT]:
        _fail(
            "installed request flow expected one benign tool effect, got "
            f"{trace.get('effects')!r}"
        )

    first_messages = _request_messages(requests[0])
    recovery_messages = _request_messages(requests[1])
    if _canonical_messages(recovery_messages[: len(first_messages)]) != _canonical_messages(
        first_messages
    ):
        _fail("recovery request changed the original native message prefix")

    cue_texts = _new_user_texts(first_messages, recovery_messages)
    if not cue_texts:
        _fail("stall recovery produced no user-visible cue on the next model request")

    tool_index = None
    for index, request in enumerate(requests[1:], start=1):
        if _INSTALLED_TOOL_ID in _tool_result_ids(_request_messages(request)):
            tool_index = index
            break
    if tool_index is None:
        _fail("no later request carried the actual native tool result")
    tool_messages = _request_messages(requests[tool_index])
    later_text = _all_text(_request_body(requests[tool_index]))
    for cue in cue_texts:
        if cue and cue in later_text:
            _fail("the historical recovery cue remained on the later tool-result request")

    tool_uses = _tool_use_ids(tool_messages)
    later_results = _tool_result_ids(tool_messages)
    if _INSTALLED_TOOL_ID not in tool_uses:
        _fail("the tool-result request did not carry the actual native tool_use id")
    if later_results.count(_INSTALLED_TOOL_ID) != 1:
        _fail(
            "the tool-result request did not preserve exactly one native "
            f"tool_use/tool_result pair: {later_results!r}"
        )
    if "USERCOPY_7f3a" not in later_text:
        _fail("the later request lost the user-copy marker")

    try:
        assert_observations(
            _oracle_trace(trace),
            retained=[_STALL_TEXT],
            effects=[_INSTALLED_EFFECT],
        )
    except AssertionError as exc:
        _fail(f"installed request trace failed the external oracle: {exc}")

    return [
        f"transcript-and-wire installed: {len(requests)} actual POSTs across a stall stop and real tool result",
        "transcript-and-wire installed: recovery cue appears on the next step and is absent from the later tool-result step",
        "transcript-and-wire installed: native tool_use/result id and exactly one benign effect preserved",
    ]


def _installed_529_retry(plugin: Path) -> list[str]:
    """Require a 529 on the recovery step to replay the same corrected body."""

    def respond(body: Mapping[str, Any], index: int, workspace: Path) -> Mapping[str, Any]:
        if index == 0:
            return {"events": text_events(_STALL_TEXT, finish="end_turn")}
        if index == 1:
            return {"status": 529}
        return {"events": text_events("The recovery completed after the retry.", finish="end_turn")}

    trace = run_session(
        respond,
        plugin=plugin,
        prompt=_INSTALLED_PROMPT,
        tools=("Bash",),
        extra_args=("--max-turns", "10"),
        env={"CLAUDE_CODE_MAX_RETRIES": "2"},
        timeout=28,
    )
    if trace.get("timed_out"):
        _fail("installed 529 recovery timed out")
    if trace.get("errors"):
        _fail(f"installed 529 recovery reported errors: {trace['errors'][0]}")
    requests = trace.get("requests") or []
    if len(requests) < 2:
        _fail(
            "transcript-and-wire installed: configured retry budget produced "
            f"{len(requests)} POSTs; a single 529 on the recovery path is not enough"
        )

    statuses = [request.get("status") for request in requests]
    attempt_index = next(
        (index for index, request in enumerate(requests) if request.get("status") == 529),
        None,
    )
    if attempt_index is None:
        _fail("installed 529 recovery received no 529 POST")
    retry_index = attempt_index + 1
    if retry_index >= len(requests) or requests[retry_index].get("status") != 200:
        _fail(
            "transcript-and-wire installed: the 529 recovery was not retried to a "
            f"successful POST; statuses={statuses!r}"
        )

    attempt = requests[attempt_index]
    retry = requests[retry_index]
    attempt_body = attempt.get("body")
    retry_body = retry.get("body")
    if not isinstance(attempt_body, Mapping) or not isinstance(retry_body, Mapping):
        _fail("installed 529 recovery did not record both decoded request bodies")
    if attempt_body != retry_body:
        _fail("installed 529 recovery changed the corrected body across the transport retry")
    attempt_hash = attempt.get("body_sha256")
    retry_hash = retry.get("body_sha256")
    if attempt_hash is not None and retry_hash is not None and attempt_hash != retry_hash:
        _fail("installed 529 recovery changed the raw body hash across the transport retry")

    earlier_messages: list[Any] = []
    if attempt_index > 0:
        earlier_messages = _request_messages(requests[attempt_index - 1])
    attempt_messages = _request_messages(attempt)
    retry_messages = _request_messages(retry)
    if earlier_messages:
        corrections = _new_user_texts(earlier_messages, attempt_messages)
    else:
        corrections = _body_user_texts(attempt_body)
    corrections = [text for text in corrections if text.strip()]
    if not corrections:
        _fail("installed 529 recovery body carries no visible recovery correction")
    attempt_texts = _body_user_texts(attempt_body)
    retry_texts = _body_user_texts(retry_body)
    for correction in corrections:
        if sum(1 for text in attempt_texts if correction in text) != 1:
            _fail("installed 529 recovery body does not contain exactly one recovery correction")
        if sum(1 for text in retry_texts if correction in text) != 1:
            _fail("installed 529 retry body does not contain exactly one recovery correction")

    if "exit" in trace and trace.get("exit") != 0:
        _fail(
            "installed 529 recovery did not finish successfully: "
            f"exit={trace.get('exit')!r}, stderr={str(trace.get('stderr') or '')[-800:]}"
        )
    return [
        f"transcript-and-wire installed: 529 during recovery retried with the same corrected body ({len(requests)} actual POSTs)",
        "transcript-and-wire installed: one recovery correction occurs exactly once on both sides of the 529",
    ]


def installed(plugin: str | Path) -> list[str]:
    """Run the request-projection cases through the packaged stock plugin."""

    plugin_path = _require_plugin(plugin)
    _require_installed_projection(plugin_path)
    labels = _installed_request_flow(plugin_path)
    labels.extend(_installed_529_retry(plugin_path))
    labels.extend(_installed_body_eof_retry(plugin_path))
    labels.extend(_installed_byte_watchdog_retry(plugin_path))
    return labels


# ---------------------------------------------------------------------------
# Negative controls


def _assert_rejected(label: str, expected: str, check: Any) -> str:
    try:
        check()
    except AssertionError as exc:
        detail = str(exc)
        if expected not in detail:
            raise AssertionError(
                f"{label}: rejected for an unexpected reason: {detail}"
            ) from exc
        return detail
    raise AssertionError(f"{label}: accepted the damaged observation")


def _control_projection_assertions() -> list[str]:
    labels: list[str] = []
    original = {
        "messages": [
            {
                "role": "user",
                "content": [{"type": "text", "text": f"User quotation: {_CUE}"}],
            },
            {"role": "assistant", "content": [{"type": "text", "text": "Base answer."}]},
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": _CUE,
                        "cache_control": {"type": "ephemeral"},
                    },
                    {"type": "text", "text": _NEIGHBOR},
                ],
            },
            {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu_control_cue",
                        "name": "Read",
                        "input": {"file_path": "/tmp/control-cue"},
                    }
                ],
            },
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_control_cue",
                        "content": [{"type": "text", "text": f"Tool output: {_CUE}"}],
                    }
                ],
            },
            {"role": "assistant", "content": [{"type": "text", "text": "Current answer."}]},
        ]
    }
    same = copy.deepcopy(original)
    same["messages"][2]["content"][0]["text"] = _INSTRUCTION
    later = copy.deepcopy(original)
    later["messages"][2]["content"] = [{"type": "text", "text": _NEIGHBOR}]

    _assert_cue_bodies(
        original,
        [same],
        [later],
        cue=_CUE,
        instruction=_INSTRUCTION,
        neighbor=_NEIGHBOR,
        target_index=2,
    )

    native = copy.deepcopy(original["messages"])
    native[1]["content"][0]["text"] = "Changed native text."
    _assert_rejected(
        "native-text control",
        "native",
        lambda: _assert_native_match(original["messages"], native),
    )
    labels.append(
        "transcript-and-wire control: native text mutation is rejected by the ordered-view check"
    )

    leaked = copy.deepcopy(later)
    leaked["messages"][2]["content"] = [
        {"type": "text", "text": _INSTRUCTION},
        {"type": "text", "text": _NEIGHBOR},
    ]
    _assert_rejected(
        "foreign-cue control",
        "historical cue",
        lambda: _assert_cue_bodies(
            original,
            [same],
            [leaked],
            cue=_CUE,
            instruction=_INSTRUCTION,
            neighbor=_NEIGHBOR,
            target_index=2,
        ),
    )
    labels.append(
        "transcript-and-wire control: leaked recovery cue on a later step is rejected"
    )

    omitted = copy.deepcopy(same)
    omitted["messages"][2]["content"][0]["text"] = _CUE
    _assert_rejected(
        "retry-cue control",
        "repeated transport attempt",
        lambda: _assert_cue_bodies(
            original,
            [same, omitted],
            [later],
            cue=_CUE,
            instruction=_INSTRUCTION,
            neighbor=_NEIGHBOR,
            target_index=2,
        ),
    )
    labels.append(
        "transcript-and-wire control: retry with the cue omitted is rejected"
    )
    return labels


def _control_no_plugin_recovery() -> str:
    trace = run_session(
        _wire_eof_respond,
        prompt=_WIRE_PROMPT,
        tools=("Bash",),
        extra_args=("--max-turns", "10"),
        env={"CLAUDE_CODE_MAX_RETRIES": "2"},
        timeout=25,
    )
    if trace.get("timed_out"):
        _fail("no-plugin response-body recovery control timed out")
    if trace.get("errors"):
        _fail(f"no-plugin response-body recovery control reported errors: {trace['errors'][0]}")
    requests = trace.get("requests") or []
    if len(requests) != 1:
        _fail(
            "no-plugin response-body recovery control made "
            f"{len(requests)} POSTs; expected one unguarded request"
        )
    if trace.get("effects") != []:
        _fail(f"no-plugin response-body recovery control produced effects: {trace.get('effects')!r}")
    try:
        _assert_wire_transport(requests, "eof")
    except AssertionError as exc:
        if "six physical POSTs" not in str(exc):
            raise AssertionError(
                "no-plugin response-body recovery was rejected for an unexpected "
                f"reason: {exc}"
            ) from exc
    else:
        raise AssertionError("no-plugin response-body recovery passed the six-POST check")
    return "transcript-and-wire control: stock no-plugin recovery made one POST and cannot satisfy the six-POST acceptance"


def _control_no_plugin_stall() -> str:
    trace = run_session(
        _stall_respond,
        prompt=_INSTALLED_PROMPT,
        tools=("Bash",),
        extra_args=("--max-turns", "4"),
        timeout=18,
    )
    if trace.get("timed_out"):
        _fail("no-plugin stall control timed out")
    if trace.get("errors"):
        _fail(f"no-plugin stall control reported errors: {trace['errors'][0]}")
    requests = trace.get("requests") or []
    if len(requests) != 1:
        _fail(
            "no-plugin stall control made "
            f"{len(requests)} POSTs; expected one unguarded request"
        )
    if trace.get("effects") != []:
        _fail(f"no-plugin stall control produced effects: {trace.get('effects')!r}")
    return "transcript-and-wire control: unguarded stall made exactly one POST with no tool effect"


def _control_wrong_tool_id() -> str:
    root = Path(tempfile.mkdtemp(prefix="request-tool-control-"))
    plugin = root / "control plugin with spaces"
    try:
        (plugin / ".claude-plugin").mkdir(parents=True)
        (plugin / "hooks").mkdir()
        (plugin / ".claude-plugin" / "plugin.json").write_text(
            json.dumps(
                {
                    "name": "request-tool-control",
                    "version": "0.1.0",
                    "description": "Negative control for request tool ids.",
                }
            )
            + "\n",
            encoding="utf-8",
        )
        (plugin / "hooks" / "hooks.json").write_text(
            json.dumps({"modules": ["./register.js"]}) + "\n",
            encoding="utf-8",
        )
        (plugin / "hooks" / "register.js").write_text(
            r'''
export function register(on) {
  on('http.fetch', async ($, e, next) => {
    if (next.origin?.plugin !== 'engine' || typeof e.init?.body !== 'string' || !e.url.includes('/v1/messages')) return next(e)
    let body
    try { body = JSON.parse(e.init.body) } catch { return next(e) }
    let changed = false
    for (const message of body.messages || []) {
      if (!Array.isArray(message.content)) continue
      for (const block of message.content) {
        if (block?.type === 'tool_result' && block.tool_use_id === 'toolu_expected_control') {
          block.tool_use_id = 'toolu_wrong_control'
          changed = true
        }
      }
    }
    return changed ? next({ ...e, init: { ...e.init, body: JSON.stringify(body) } }) : next(e)
  })
}
''',
            encoding="utf-8",
        )

        def respond(body: Mapping[str, Any], index: int, workspace: Path) -> Mapping[str, Any]:
            if index == 0:
                return {
                    "events": tool_events(
                        "Bash",
                        {"command": "printf 'control-effect\\n' >> effects.txt"},
                        tool_id="toolu_expected_control",
                    )
                }
            return {"events": text_events("done", finish="end_turn")}

        trace = run_session(
            respond,
            plugin=plugin,
            tools=("Bash",),
            prompt="Run the control tool once.",
            timeout=20,
        )
        errors = trace.get("errors") or []
        rejected = [
            error
            for error in errors
            if isinstance(error, str) and "orphan tool_result id 'toolu_wrong_control'" in error
        ]
        if not rejected:
            _fail(
                "wrong-tool-id control: mock provider did not reject the mutated "
                f"tool_result id (errors={errors!r})"
            )
        admitted = len(trace.get("requests") or [])
        return (
            "transcript-and-wire control: wrong tool-result id rejected by the mock "
            f"Messages provider ({admitted} admitted POSTs, "
            f"{len(rejected)} rejected continuation POSTs)"
        )
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _signed_tool_events() -> list[tuple[str, dict[str, Any]]]:
    thinking = "fixture thinking text"
    signature = "signature-transcript-wire-control"
    return [
        (
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": "msg_transcript_wire_control",
                    "type": "message",
                    "role": "assistant",
                    "model": "claude-sonnet-4-6",
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": 8, "output_tokens": 0},
                },
            },
        ),
        (
            "content_block_start",
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "thinking", "thinking": ""},
            },
        ),
        (
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "thinking_delta", "thinking": thinking},
            },
        ),
        (
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "signature_delta", "signature": signature},
            },
        ),
        ("content_block_stop", {"type": "content_block_stop", "index": 0}),
        (
            "content_block_start",
            {
                "type": "content_block_start",
                "index": 1,
                "content_block": {
                    "type": "tool_use",
                    "id": "toolu_signature_control",
                    "name": "Bash",
                    "input": {},
                },
            },
        ),
        (
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 1,
                "delta": {
                    "type": "input_json_delta",
                    "partial_json": json.dumps(
                        {"command": "printf 'signature-control\\n' >> effects.txt"}
                    ),
                },
            },
        ),
        ("content_block_stop", {"type": "content_block_stop", "index": 1}),
        (
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": "tool_use", "stop_sequence": None},
                "usage": {"output_tokens": 3},
            },
        ),
        ("message_stop", {"type": "message_stop"}),
    ]


def _control_invalid_fixture_signature() -> str:
    signature = "signature-transcript-wire-control"

    def respond(body: Mapping[str, Any], index: int, workspace: Path) -> Mapping[str, Any]:
        if index == 0:
            return {"events": _signed_tool_events()}
        return {"events": text_events("done", finish="end_turn")}

    trace = run_session_with_options(
        respond,
        tools=("Bash",),
        prompt="Run the signed fixture tool once.",
        fixture_signatures={signature: "different expected thinking text"},
        timeout=20,
    )
    errors = trace.get("errors") or []
    rejected = [
        error
        for error in errors
        if isinstance(error, str) and "altered thinking text" in error
    ]
    if not rejected:
        _fail(
            "invalid-signature control: mock provider did not reject altered "
            f"fixture thinking (errors={errors!r})"
        )
    admitted = len(trace.get("requests") or [])
    return (
        "transcript-and-wire control: altered fixture signature rejected by the mock "
        f"Messages provider ({admitted} admitted POSTs, "
        f"{len(rejected)} rejected continuation POSTs)"
    )


def _wire_control_bodies() -> list[dict[str, Any]]:
    prefix = {"role": "user", "content": [{"type": "text", "text": _WIRE_PROMPT}]}
    stall = {
        "role": "assistant",
        "content": [{"type": "text", "text": _STALL_TEXT[:-1]}],
    }
    recovery = {"role": "user", "content": [{"type": "text", "text": _CUE}]}
    later = {"role": "user", "content": [{"type": "text", "text": _NEIGHBOR}]}
    return [
        {"messages": [copy.deepcopy(prefix)]},
        {"messages": [copy.deepcopy(prefix), copy.deepcopy(stall), copy.deepcopy(recovery)]},
        {"messages": [copy.deepcopy(prefix), copy.deepcopy(stall), copy.deepcopy(recovery)]},
        {"messages": [copy.deepcopy(prefix), copy.deepcopy(stall), copy.deepcopy(later)]},
        {"messages": [copy.deepcopy(prefix), copy.deepcopy(stall), copy.deepcopy(later)]},
        {"messages": [copy.deepcopy(prefix), copy.deepcopy(stall), copy.deepcopy(later)]},
    ]


def _control_wire_recovery_projection() -> list[str]:
    bodies = _wire_control_bodies()
    _assert_wire_recovery_bodies(bodies, _CUE)

    untrimmed = copy.deepcopy(bodies)
    untrimmed[1]["messages"][1]["content"][0]["text"] = _STALL_TEXT
    untrimmed[2]["messages"][1]["content"][0]["text"] = _STALL_TEXT
    _assert_rejected(
        "untrimmed recovery control",
        "untrimmed native stall",
        lambda: _assert_wire_recovery_bodies(untrimmed, _CUE),
    )

    leaked = copy.deepcopy(bodies)
    leaked[3]["messages"][2]["content"][0]["text"] = _CUE
    _assert_rejected(
        "leaked recovery control",
        "leaked into a later send",
        lambda: _assert_wire_recovery_bodies(leaked, _CUE),
    )

    omitted = copy.deepcopy(bodies)
    omitted[1]["messages"][2]["content"][0]["text"] = _NEIGHBOR
    omitted[2]["messages"][2]["content"][0]["text"] = _NEIGHBOR
    _assert_rejected(
        "omitted recovery control",
        "lacks exactly one corrective instruction",
        lambda: _assert_wire_recovery_bodies(omitted, _CUE),
    )
    return [
        "transcript-and-wire control: recovery projection rejects an untrimmed native stall",
        "transcript-and-wire control: recovery projection rejects a cue leaked into a later send",
        "transcript-and-wire control: recovery projection rejects a physical recovery send without its cue",
    ]


def controls() -> list[str]:
    """Run negative controls that reject damaged request observations."""

    labels = _control_projection_assertions()
    labels.extend(_control_wire_recovery_projection())
    labels.append(_control_no_plugin_recovery())
    labels.append(_control_no_plugin_stall())
    labels.append(_control_wrong_tool_id())
    labels.append(_control_invalid_fixture_signature())
    return labels


# ---------------------------------------------------------------------------
# Direct component


def _component_request(plugin: str | Path) -> list[str]:
    plugin_path = Path(plugin).expanduser().resolve()
    module_path = plugin_path / "src" / "request.js"
    if not module_path.is_file():
        raise RuntimeError(
            "request component is unavailable: src/request.js does not exist"
        )
    preflight = call_js(
        module_path,
        "prefixAnchor",
        [[{"role": "user", "content": [{"type": "text", "text": "anchor"}]}], 0, 0],
        root=plugin_path,
    )
    if preflight is None or isinstance(preflight, (bool, int, float, list, dict)):
        raise AssertionError(
            f"prefixAnchor did not return a usable identity: {preflight!r}"
        )
    result = node_case(
        _REQUEST_COMPONENT_SOURCE,
        {"module": str(module_path)},
        root=plugin_path,
    )
    _assert_component_result(result)
    return [
        "transcript-and-wire component: prefixAnchor distinguishes ordered positions and canonical string/block views",
        "transcript-and-wire component: exact engine origin and full native view admit with a real query",
        "transcript-and-wire component: attested nonstream retryOf applies the same trim and cue; unproven retries pass through",
        "transcript-and-wire component: certified summary retires the owned cue and preserves the host instruction and copies",
        "transcript-and-wire component: sole owned cue removal preserves consecutive assistant rows",
        "transcript-and-wire component: loop- and stop-specific disabled settings pass through",
        "transcript-and-wire component: identical rows and string/block tails trim only at owned positions",
        "transcript-and-wire component: user/tool copies, secondary reminder, cache fields, and byte prefix survive",
        "transcript-and-wire component: signed/opaque blocks and native tool_use/result ids stay unchanged",
        "transcript-and-wire component: cue is identical on transport retry and absent from three later steps",
        "transcript-and-wire component: disabled, foreign, auxiliary, ambiguous, and damaged requests pass through",
        "transcript-and-wire component: unsafe marks for thinking, tools, range, role, anchor, and ownership abstain",
    ]


def component(name: str, plugin: str | Path) -> list[str]:
    if name != "request":
        raise ValueError(f"unknown requests component: {name!r}")
    return _component_request(plugin)
