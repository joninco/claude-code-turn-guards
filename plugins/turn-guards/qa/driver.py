"""Standalone host driver for scripted Claude Messages API responses.

The driver starts a loopback HTTP server that behaves like the Messages API
endpoint for one stock Claude Code CLI process.  A caller supplies a
``respond`` callback; the driver decodes every request, records it, and emits
the Server-Sent Events (SSE) or non-streaming JSON response the callback
scripts.

Public entry points
-------------------

``run_session(respond, *, plugin=None, prompt=..., tools=(), extra_args=(),
env=None, timeout=18, interactive=False)``
    Run one CLI session against the scripted server and return the collected
    evidence as a dictionary.

``text_events(text_or_list, *, model=..., finish=...)``
    Build a complete Messages SSE event list containing one text block.

``tool_events(name, arguments, *, tool_id=..., model=...)``
    Build a complete Messages SSE event list containing one tool-use block.

The callback is invoked for each main ``POST /v1/messages`` request with
``(body, index, workspace)``.  ``index`` is zero based and ``workspace`` is a
fresh temporary :class:`pathlib.Path`.  The callback returns a dictionary:

``events``
    Iterable of ``(event_name, payload_dict)`` pairs.  Each pair is emitted as
    one SSE frame.  Omitting events, interleaving blocks, or omitting the
    terminal ``message_stop`` are all valid.
``status``
    HTTP status; defaults to 200.  Non-200 values produce a Messages JSON
    error response.
``delay``
    Seconds to sleep between events.
``hold_open``
    Seconds to keep the connection open after the events.  While waiting the
    driver detects a peer FIN or reset and reports ``peer_closed`` when that
    happened before a terminal ``message_stop``.
``eof`` / ``immediate_eof``
    When true, send no events and close the stream immediately.
``json_response``
    A JSON-serializable response value.  It is sent verbatim as one ordinary
    HTTP JSON response only when the request has ``stream: false`` or omits
    ``stream``.  It cannot be combined with ``events``.  A successful write
    records the delivered JSON value as ``json_sent``; the request keeps an
    empty ``events_sent`` and ``terminal_sent: false`` because no SSE frame or
    terminal event is sent.  ``delay`` and ``hold_open`` do not apply to this
    path because no SSE event stream is open.

All state in the returned dictionary is collected from observed behavior: a
request is recorded before its response is dispatched, and ``peer_closed`` is
only set after the driver observes a transport close rather than inferring it
from the callback output.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import pty
import re
import select
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import uuid
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence
from urllib.parse import urlsplit

from qa.oracle import validate_messages

__all__ = ["run_session", "run_session_with_options", "text_events", "tool_events"]

DEFAULT_MODEL = "claude-sonnet-4-6"
DEFAULT_PROMPT = "Guard qualification"
DEFAULT_MAX_TURNS = "6"

_MAIN_PATH = "/v1/messages"
_COUNT_TOKENS_PATH = "/v1/messages/count_tokens"

_ERROR_TYPES = {
    400: "invalid_request_error",
    401: "authentication_error",
    403: "permission_error",
    404: "not_found_error",
    413: "request_too_large",
    429: "rate_limit_error",
    500: "api_error",
    529: "overloaded_error",
}


# ---------------------------------------------------------------------------
# Scripted event builders


def _message_id() -> str:
    """Return a fresh Messages id for one assistant response."""

    return "msg_" + uuid.uuid4().hex


def _message_start(model: str) -> tuple[str, dict[str, Any]]:
    return (
        "message_start",
        {
            "type": "message_start",
            "message": {
                "id": _message_id(),
                "type": "message",
                "role": "assistant",
                "model": model,
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": 8, "output_tokens": 0},
            },
        },
    )


def _finish_events(finish: str | None, output_tokens: int) -> list[tuple[str, dict[str, Any]]]:
    return [
        (
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": finish, "stop_sequence": None},
                "usage": {"output_tokens": output_tokens},
            },
        ),
        ("message_stop", {"type": "message_stop"}),
    ]


def text_events(
    text_or_list: str | Sequence[str] | Iterable[str] | None,
    *,
    model: str = DEFAULT_MODEL,
    finish: str | None = "end_turn",
) -> list[tuple[str, dict[str, Any]]]:
    """Return a complete Messages SSE event stream with one text block.

    ``text_or_list`` may be one string or an iterable of strings.  A list is
    emitted as one ``text_delta`` per item, which lets a case split a response
    across several SSE frames.  The returned list is mutable so a case author
    can remove the terminal events, reorder blocks, or hold the last event
    until the peer disconnects.
    """

    if text_or_list is None:
        chunks: list[str] = []
    elif isinstance(text_or_list, str):
        chunks = [text_or_list]
    else:
        chunks = [str(chunk) for chunk in text_or_list]

    events: list[tuple[str, dict[str, Any]]] = [
        _message_start(model),
        (
            "content_block_start",
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""},
            },
        ),
    ]
    for chunk in chunks:
        events.append(
            (
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": chunk},
                },
            )
        )
    events.append(
        (
            "content_block_stop",
            {"type": "content_block_stop", "index": 0},
        )
    )
    events.extend(_finish_events(finish, len(chunks)))
    return events


def tool_events(
    name: str,
    arguments: Mapping[str, Any] | None,
    *,
    tool_id: str = "toolu_case1",
    model: str = DEFAULT_MODEL,
) -> list[tuple[str, dict[str, Any]]]:
    """Return a complete Messages SSE event stream with one tool-use block.

    ``tool_id`` names the scripted tool-use block.  Fixture signatures apply
    to synthetic thinking blocks, not to tool-use ids.
    """

    arguments = arguments or {}
    content_block: dict[str, Any] = {
        "type": "tool_use",
        "id": tool_id,
        "name": name,
        "input": {},
    }
    events: list[tuple[str, dict[str, Any]]] = [
        _message_start(model),
        (
            "content_block_start",
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": content_block,
            },
        ),
        (
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {
                    "type": "input_json_delta",
                    "partial_json": json.dumps(arguments, ensure_ascii=False),
                },
            },
        ),
        (
            "content_block_stop",
            {"type": "content_block_stop", "index": 0},
        ),
    ]
    events.extend(_finish_events("tool_use", 1))
    return events


# ---------------------------------------------------------------------------
# Request validation


class _InvalidRequest(ValueError):
    """A structurally invalid Messages API request."""


def _normalise_fixture_signatures(signatures: Mapping[str, str] | None) -> dict[str, str]:
    """Normalise a synthetic thinking-signature mapping.

    Keys are signatures carried on thinking blocks; values are the exact
    thinking text each signature must accompany.  Tool-use ids are never part
    of this mapping.
    """

    if signatures is None:
        return {}
    if not isinstance(signatures, Mapping):
        raise TypeError(
            "fixture_signatures must map thinking signatures to thinking text"
        )
    result: dict[str, str] = {}
    for key, value in signatures.items():
        if not isinstance(key, str) or not key:
            raise TypeError("fixture_signatures keys must be non-empty signature strings")
        if not isinstance(value, str):
            raise TypeError("fixture_signatures values must be thinking text strings")
        result[key] = value
    return result


def _iter_message_blocks(
    messages: Sequence[Any],
) -> Iterable[tuple[int, int, Mapping[str, Any]]]:
    """Yield content blocks that belong to a decoded Messages history."""

    for message_index, message in enumerate(messages):
        if not isinstance(message, Mapping):
            continue
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for block_index, block in enumerate(content):
            if isinstance(block, Mapping):
                yield message_index, block_index, block


def _signed_thinking_blocks(
    messages: Sequence[Any],
) -> dict[str, list[Mapping[str, Any]]]:
    """Map each supplied thinking signature to its thinking blocks."""

    signatures: dict[str, list[Mapping[str, Any]]] = {}
    for _, _, block in _iter_message_blocks(messages):
        if block.get("type") != "thinking":
            continue
        signature = block.get("signature")
        if isinstance(signature, str) and signature:
            signatures.setdefault(signature, []).append(block)
    return signatures


def _historical_content(content: Any) -> Any:
    """Normalize only content shape used to compare conversation lineage."""

    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    if not isinstance(content, list):
        return content
    normalized: list[Any] = []
    for block in content:
        if not isinstance(block, Mapping):
            normalized.append(block)
            continue
        outer = dict(block)
        outer.pop("cache_control", None)
        normalized.append(outer)
    return normalized


def _historical_message(message: Any) -> Any:
    """Copy a message with only known outer cache metadata removed."""

    if not isinstance(message, Mapping):
        return message
    historical = dict(message)
    historical.pop("cache_control", None)
    if "content" in historical:
        historical["content"] = _historical_content(historical["content"])
    return historical


def _message_key(message: Any) -> str:
    """Return a stable branch identity for one decoded request message.

    The stock client can move an outer prompt-cache breakpoint between an
    initial request and its continuation.  Cache metadata and a string versus
    a single plain text block are therefore normalized for identity only; the
    recorded body, raw bytes, emitted content, and tool inputs are unchanged.
    """

    return json.dumps(
        _historical_message(message),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )


def _message_content_blocks(message: Any) -> list[Mapping[str, Any]]:
    """Return content blocks for a message, including string text content."""

    if not isinstance(message, Mapping):
        return []
    content = message.get("content")
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    if not isinstance(content, list):
        return []
    return [block for block in content if isinstance(block, Mapping)]


def _summarise_delivered_response(events_sent: Sequence[Any]) -> dict[str, Any]:
    """Reconstruct the assistant content emitted by one SSE response.

    The returned content is the response's original assistant row.  Signed
    thinking blocks are also listed separately so later validation can attach
    each echo obligation to that row instead of to any occurrence of the same
    signature in the request.
    """

    blocks: dict[int, dict[str, Any]] = {}
    order: list[int] = []
    message_id: str | None = None

    def block_for(index: int) -> dict[str, Any]:
        if index not in blocks:
            blocks[index] = {
                "type": None,
                "start": {},
                "thinking": "",
                "signature": "",
                "text": "",
                "tool_id": None,
                "tool_name": None,
                "tool_input": {},
                "partial_json": "",
            }
            order.append(index)
        return blocks[index]

    for item in events_sent:
        if not isinstance(item, Mapping):
            continue
        name = item.get("event")
        data = item.get("data")
        if not isinstance(data, Mapping):
            continue
        if name == "message_start":
            message = data.get("message")
            if isinstance(message, Mapping):
                value = message.get("id")
                if isinstance(value, str) and value:
                    message_id = value
            continue
        index = data.get("index")
        if name == "content_block_start" and isinstance(index, int):
            content_block = data.get("content_block")
            if not isinstance(content_block, Mapping):
                continue
            block = block_for(index)
            block["type"] = content_block.get("type")
            block["start"] = dict(content_block)
            if block["type"] == "thinking":
                thinking = content_block.get("thinking")
                signature = content_block.get("signature")
                block["thinking"] = thinking if isinstance(thinking, str) else ""
                block["signature"] = signature if isinstance(signature, str) else ""
            elif block["type"] == "tool_use":
                tool_id = content_block.get("id")
                tool_name = content_block.get("name")
                tool_input = content_block.get("input")
                block["tool_id"] = tool_id if isinstance(tool_id, str) else None
                block["tool_name"] = tool_name if isinstance(tool_name, str) else None
                block["tool_input"] = (
                    dict(tool_input) if isinstance(tool_input, Mapping) else {}
                )
            elif block["type"] == "text":
                text = content_block.get("text")
                block["text"] = text if isinstance(text, str) else ""
        elif name == "content_block_delta" and isinstance(index, int):
            delta = data.get("delta")
            if not isinstance(delta, Mapping):
                continue
            block = block_for(index)
            kind = delta.get("type")
            if kind == "thinking_delta":
                thinking = delta.get("thinking")
                if isinstance(thinking, str):
                    block["thinking"] += thinking
            elif kind == "signature_delta":
                signature = delta.get("signature")
                if isinstance(signature, str):
                    block["signature"] += signature
            elif kind == "text_delta":
                text = delta.get("text")
                if isinstance(text, str):
                    block["text"] += text
            elif kind == "input_json_delta":
                partial = delta.get("partial_json")
                if isinstance(partial, str):
                    block["partial_json"] += partial

    content: list[dict[str, Any]] = []
    signed_blocks: list[dict[str, str]] = []
    signatures: dict[str, str] = {}
    tool_ids: list[str] = []
    texts: list[str] = []
    for index in order:
        block = blocks[index]
        kind = block["type"]
        if kind == "thinking":
            rendered = {
                "type": "thinking",
                "thinking": block["thinking"],
                "signature": block["signature"],
            }
            if block["signature"]:
                signatures[block["signature"]] = block["thinking"]
                signed_blocks.append(
                    {
                        "signature": block["signature"],
                        "thinking": block["thinking"],
                    }
                )
        elif kind == "tool_use" and block["tool_id"]:
            tool_input = block["tool_input"]
            if block["partial_json"]:
                try:
                    parsed = json.loads(block["partial_json"])
                except ValueError:
                    parsed = None
                if isinstance(parsed, Mapping):
                    tool_input = dict(parsed)
            rendered = {
                "type": "tool_use",
                "id": block["tool_id"],
                "name": block["tool_name"],
                "input": tool_input,
            }
            tool_ids.append(block["tool_id"])
        elif kind == "text":
            rendered = {"type": "text", "text": block["text"]}
            if block["text"].strip():
                texts.append(block["text"])
        elif kind:
            rendered = dict(block["start"])
            rendered["type"] = kind
        else:
            continue
        content.append(rendered)

    return {
        "message_id": message_id,
        "content": content,
        "signed_blocks": signed_blocks,
        "signatures": signatures,
        "tool_ids": tool_ids,
        "texts": texts,
    }


def _summarise_json_response(message: Any) -> dict[str, Any]:
    """Reconstruct the assistant content delivered by one JSON response.

    A non-streaming Messages response carries its complete content directly.
    The summary uses the same fields as ``_summarise_delivered_response`` so
    signed-history validation can apply to either transport without inventing
    SSE events.
    """

    content: list[dict[str, Any]] = []
    signed_blocks: list[dict[str, str]] = []
    signatures: dict[str, str] = {}
    tool_ids: list[str] = []
    texts: list[str] = []
    message_id: str | None = None

    if isinstance(message, Mapping):
        value = message.get("id")
        if isinstance(value, str) and value:
            message_id = value
        for block in _message_content_blocks(message):
            kind = block.get("type")
            if kind == "thinking":
                thinking = block.get("thinking")
                signature = block.get("signature")
                thinking_text = thinking if isinstance(thinking, str) else ""
                signature_text = signature if isinstance(signature, str) else ""
                rendered = {
                    "type": "thinking",
                    "thinking": thinking_text,
                    "signature": signature_text,
                }
                if signature_text:
                    signatures[signature_text] = thinking_text
                    signed_blocks.append(
                        {
                            "signature": signature_text,
                            "thinking": thinking_text,
                        }
                    )
            elif kind == "tool_use":
                tool_id = block.get("id")
                if isinstance(tool_id, str) and tool_id:
                    tool_name = block.get("name")
                    tool_input = block.get("input")
                    input_value = (
                        dict(tool_input) if isinstance(tool_input, Mapping) else {}
                    )
                    rendered = {
                        "type": "tool_use",
                        "id": tool_id,
                        "name": tool_name if isinstance(tool_name, str) else None,
                        "input": input_value,
                    }
                    tool_ids.append(tool_id)
                else:
                    rendered = dict(block)
            elif kind == "text":
                text = block.get("text")
                text_value = text if isinstance(text, str) else ""
                rendered = {"type": "text", "text": text_value}
                if text_value.strip():
                    texts.append(text_value)
            elif kind:
                rendered = dict(block)
            else:
                continue
            content.append(rendered)

    return {
        "message_id": message_id,
        "content": content,
        "signed_blocks": signed_blocks,
        "signatures": signatures,
        "tool_ids": tool_ids,
        "texts": texts,
    }


def _row_match_score(message: Any, turn: Mapping[str, Any]) -> int:
    """Score how specifically a request row identifies a delivered response."""

    if not isinstance(message, Mapping) or message.get("role") != "assistant":
        return 0
    row_blocks = _message_content_blocks(message)
    delivered = turn.get("content")
    if not isinstance(delivered, list):
        delivered = []
        raw_signatures = turn.get("signatures")
        if isinstance(raw_signatures, Mapping):
            for signature, thinking in raw_signatures.items():
                if isinstance(signature, str) and isinstance(thinking, str):
                    delivered.append(
                        {
                            "type": "thinking",
                            "signature": signature,
                            "thinking": thinking,
                        }
                    )
        raw_tool_ids = turn.get("tool_ids")
        if isinstance(raw_tool_ids, (list, tuple)):
            for tool_id in raw_tool_ids:
                if isinstance(tool_id, str):
                    delivered.append({"type": "tool_use", "id": tool_id})
        raw_texts = turn.get("texts")
        if isinstance(raw_texts, (list, tuple)):
            for text in raw_texts:
                if isinstance(text, str):
                    delivered.append({"type": "text", "text": text})

    score = 0
    message_id = turn.get("message_id")
    id_match = isinstance(message_id, str) and message.get("id") == message_id
    if id_match:
        score += 100

    def values(
        block_list: Sequence[Mapping[str, Any]], kind: str, field: str
    ) -> set[str]:
        return {
            value
            for block in block_list
            if block.get("type") == kind
            for value in (block.get(field),)
            if isinstance(value, str) and value
        }

    row_signatures = values(row_blocks, "thinking", "signature")
    delivered_signatures = values(delivered, "thinking", "signature")
    row_thoughts = values(row_blocks, "thinking", "thinking")
    delivered_thoughts = values(delivered, "thinking", "thinking")

    score += 8 * len(
        values(row_blocks, "tool_use", "id") & values(delivered, "tool_use", "id")
    )
    score += 4 * len(
        values(row_blocks, "text", "text") & values(delivered, "text", "text")
    )
    score += 2 * len(row_signatures & delivered_signatures)
    score += len(row_thoughts & delivered_thoughts)
    return score


def _signed_blocks_for_turn(turn: Mapping[str, Any]) -> list[tuple[str, str]]:
    """Return the immutable signed blocks associated with a delivered turn."""

    result: list[tuple[str, str]] = []
    raw_blocks = turn.get("signed_blocks")
    if isinstance(raw_blocks, list):
        for block in raw_blocks:
            if not isinstance(block, Mapping):
                continue
            signature = block.get("signature")
            thinking = block.get("thinking")
            if isinstance(signature, str) and signature and isinstance(thinking, str):
                result.append((signature, thinking))
        if result:
            return result
    raw_signatures = turn.get("signatures")
    if isinstance(raw_signatures, Mapping):
        for signature, thinking in raw_signatures.items():
            if isinstance(signature, str) and signature and isinstance(thinking, str):
                result.append((signature, thinking))
    return result


def _validate_delivered_row(
    messages: Sequence[Any], row_index: int, turn: Mapping[str, Any]
) -> None:
    """Require one delivered or witnessed history row to keep signed bytes."""

    blocks = _message_content_blocks(messages[row_index])
    for signature, delivered_text in _signed_blocks_for_turn(turn):
        occurrences = [
            block
            for block in blocks
            if block.get("type") == "thinking" and block.get("signature") == signature
        ]
        if not occurrences:
            raise _InvalidRequest(
                "fixture_signatures: missing previously delivered fixture "
                f"signature(s): {signature!r}"
            )
        if any(block.get("thinking") != delivered_text for block in occurrences):
            raise _InvalidRequest(
                f"fixture_signatures: fixture signature {signature!r} has "
                "altered thinking text"
            )


def _expected_signature_text(
    signature: str,
    fixture_signatures: Mapping[str, str],
    announced_signatures: Mapping[str, str],
) -> str | None:
    """Return the declared expected text for a signature, if any."""

    if signature in fixture_signatures:
        return fixture_signatures[signature]
    return announced_signatures.get(signature)


def _validate_fixture_history(
    messages: Sequence[Any],
    fixture_signatures: Mapping[str, str] | None,
    announced_signatures: Mapping[str, str] | None,
    delivered_turns: Sequence[Mapping[str, Any]],
    history_witnesses: Sequence[Mapping[str, Any]] = (),
) -> None:
    """Validate synthetic thinking signatures against supplied history.

    A declared or announced signature is an expected value for occurrences,
    not a requirement that the signature appear.  This lets a fixture declare
    several future responses without requiring all of them on an initial
    request or an earlier branch.  A completed response creates echo
    obligations only for its signed blocks.  Those obligations apply only when
    the request descends from the delivered response's originating history and
    carries that response's original assistant row; unrelated branches do not
    share the row.  The delivered bytes remain authoritative for the row even
    if a later unsigned response announces replacement text.

    A declaration-matching signed block accepted in a request creates a
    scoped witness for that assistant row and its normalized prefix.  A later
    request on the same branch cannot replace that witnessed signature merely
    because the unsigned row text stayed the same.  Observed delivered turns
    take precedence over witnesses on the same row, so a genuinely different
    response is not forced to satisfy an earlier branch's witness.
    """

    declared = fixture_signatures or {}
    announced = announced_signatures or {}
    blocks = _signed_thinking_blocks(messages)

    for signature, occurrences in blocks.items():
        expected = _expected_signature_text(signature, declared, announced)
        if expected is not None and any(
            block.get("thinking") != expected for block in occurrences
        ):
            raise _InvalidRequest(
                f"fixture_signatures: fixture signature {signature!r} has "
                "altered thinking text"
            )

    message_keys = tuple(_message_key(message) for message in messages)

    def row_candidates(
        entries: Sequence[Mapping[str, Any]], *, allow_fallback: bool
    ) -> dict[int, list[tuple[int, Mapping[str, Any]]]]:
        candidates: dict[int, list[tuple[int, Mapping[str, Any]]]] = {}
        for turn in entries:
            row_index = turn.get("assistant_index")
            prefix = turn.get("request_message_keys")
            if isinstance(row_index, int) and prefix is not None:
                if row_index < 0 or row_index >= len(message_keys):
                    continue
                prefix_keys = (
                    tuple(prefix) if isinstance(prefix, (list, tuple)) else ()
                )
                if tuple(message_keys[:row_index]) != prefix_keys:
                    continue
                score = _row_match_score(messages[row_index], turn)
                if score:
                    candidates.setdefault(row_index, []).append((score, turn))
                continue
            if not allow_fallback:
                continue
            # Direct helper use without branch metadata: match the response in
            # every assistant row that carries specific evidence of it.
            for index, message in enumerate(messages):
                score = _row_match_score(message, turn)
                if score:
                    candidates.setdefault(index, []).append((score, turn))
        return candidates

    def enforce(
        candidates: dict[int, list[tuple[int, Mapping[str, Any]]]]
    ) -> None:
        for row_index, row_items in candidates.items():
            best = max(score for score, _ in row_items)
            for score, turn in row_items:
                if score == best:
                    _validate_delivered_row(messages, row_index, turn)

    delivered_candidates = row_candidates(delivered_turns, allow_fallback=True)
    enforce(delivered_candidates)
    witnessed_candidates = row_candidates(history_witnesses, allow_fallback=False)
    enforce(
        {
            row_index: items
            for row_index, items in witnessed_candidates.items()
            if row_index not in delivered_candidates
        }
    )


def _validate_messages_envelope(
    body: Any,
    fixture_signatures: Mapping[str, str] | None = None,
    announced_signatures: Mapping[str, str] | None = None,
    delivered_turns: Sequence[Mapping[str, Any]] = (),
    history_witnesses: Sequence[Mapping[str, Any]] = (),
) -> None:
    """Validate the Messages envelope and the decoded conversation.

    Structural envelope checks and the accepted ``qa.oracle`` structural and
    tool-pair checks run here.  Fixture thinking signatures are then checked
    against declared expected values and against signed responses that were
    actually delivered.  Every rejection raises ``_InvalidRequest`` so the
    handler reports one stable diagnostic per rejected request.
    """

    if not isinstance(body, Mapping):
        raise _InvalidRequest("request body must be a JSON object")
    model = body.get("model")
    if not isinstance(model, str) or not model.strip():
        raise _InvalidRequest("request body must contain a non-empty model")
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        raise _InvalidRequest("request body must contain a non-empty messages list")

    max_tokens = body.get("max_tokens")
    if (
        isinstance(max_tokens, bool)
        or not isinstance(max_tokens, int)
        or max_tokens <= 0
    ):
        raise _InvalidRequest("max_tokens must be a positive integer")
    stream = body.get("stream")
    if stream is not None and not isinstance(stream, bool):
        raise _InvalidRequest("stream must be a boolean")
    tools = body.get("tools")
    if tools is not None:
        if not isinstance(tools, list):
            raise _InvalidRequest("tools must be a list")
        for index, tool in enumerate(tools):
            if not isinstance(tool, Mapping):
                raise _InvalidRequest(f"tools[{index}] must be an object")
            name = tool.get("name")
            if not isinstance(name, str) or not name:
                raise _InvalidRequest(f"tools[{index}] must have a non-empty name")
            schema = tool.get("input_schema")
            if schema is not None and not isinstance(schema, Mapping):
                raise _InvalidRequest(f"tools[{index}].input_schema must be an object")

    try:
        validate_messages(messages)
    except ValueError as exc:
        raise _InvalidRequest(str(exc)) from exc
    _validate_fixture_history(
        messages,
        fixture_signatures,
        announced_signatures,
        delivered_turns,
        history_witnesses,
    )


# ---------------------------------------------------------------------------
# Shared session state


class _SessionState:
    """State shared by the server threads and the supervising thread."""

    def __init__(
        self,
        respond: Callable[[dict[str, Any], int, Path], Any],
        workspace: Path,
        *,
        fixture_signatures: Mapping[str, str] | None = None,
        validator: Callable[[dict[str, Any]], Any] | None = None,
    ):
        self.respond = respond
        self.workspace = workspace
        self.lock = threading.RLock()
        self.next_index = 0
        self.requests: list[dict[str, Any]] = []
        self.aux_requests: list[dict[str, Any]] = []
        self.diagnostics: list[str] = []
        self.fixture_signatures = _normalise_fixture_signatures(fixture_signatures)
        self.announced_signatures: dict[str, str] = {}
        self.delivered_turns: list[dict[str, Any]] = []
        self.history_witnesses: list[dict[str, Any]] = []
        self._history_witness_keys: set[tuple[Any, ...]] = set()
        self.validator = validator
        self.terminal_event = threading.Event()
        self._active_handlers = 0
        self._handler_condition = threading.Condition()

    def handler_started(self) -> None:
        with self._handler_condition:
            self._active_handlers += 1

    def handler_finished(self) -> None:
        with self._handler_condition:
            self._active_handlers -= 1
            self._handler_condition.notify_all()

    def wait_for_handlers(self, seconds: float) -> None:
        with self._handler_condition:
            self._handler_condition.wait_for(
                lambda: self._active_handlers <= 0, timeout=seconds
            )

    def record_diagnostic(self, message: str) -> None:
        with self.lock:
            self.diagnostics.append(message)

    def validation_snapshot(
        self,
    ) -> tuple[dict[str, str], dict[str, str], list[dict[str, Any]]]:
        """Copy declared values and delivered obligations before validation."""

        declared, announced, delivered, _ = (
            self.validation_snapshot_with_witnesses()
        )
        return declared, announced, delivered

    def validation_snapshot_with_witnesses(
        self,
    ) -> tuple[
        dict[str, str],
        dict[str, str],
        list[dict[str, Any]],
        list[dict[str, Any]],
    ]:
        """Copy declarations, deliveries, and witnessed rows before validation."""

        with self.lock:
            declared = _normalise_fixture_signatures(self.fixture_signatures)
            announced = dict(self.announced_signatures)
            delivered = [dict(turn) for turn in self.delivered_turns]
            witnesses = [dict(witness) for witness in self.history_witnesses]
        return declared, announced, delivered, witnesses

    def register_history_witnesses(self, body: Any) -> None:
        """Retain accepted declaration-matching signed rows for their branch.

        A witness is scoped by the normalized messages before that assistant
        row and by the row index.  It is evidence that this branch already
        carried the expected signature, not a global reservation of the
        expected thinking text.
        """

        if not isinstance(body, Mapping):
            return
        messages = body.get("messages")
        if not isinstance(messages, list):
            return
        message_keys = tuple(_message_key(message) for message in messages)
        with self.lock:
            declared = _normalise_fixture_signatures(self.fixture_signatures)
            announced = dict(self.announced_signatures)
            for row_index, message in enumerate(messages):
                if (
                    not isinstance(message, Mapping)
                    or message.get("role") != "assistant"
                ):
                    continue
                row_blocks = _message_content_blocks(message)
                signed_blocks: list[dict[str, str]] = []
                for block in row_blocks:
                    if block.get("type") != "thinking":
                        continue
                    signature = block.get("signature")
                    thinking = block.get("thinking")
                    if not isinstance(signature, str) or not signature:
                        continue
                    if not isinstance(thinking, str):
                        continue
                    expected = _expected_signature_text(
                        signature, declared, announced
                    )
                    if expected is not None and thinking == expected:
                        signed_blocks.append(
                            {"signature": signature, "thinking": thinking}
                        )
                if not signed_blocks:
                    continue
                prefix = tuple(message_keys[:row_index])
                witness_key = (
                    row_index,
                    prefix,
                    tuple(
                        (block["signature"], block["thinking"])
                        for block in signed_blocks
                    ),
                )
                if witness_key in self._history_witness_keys:
                    continue
                self._history_witness_keys.add(witness_key)
                message_id = message.get("id")
                self.history_witnesses.append(
                    {
                        "assistant_index": row_index,
                        "request_message_keys": prefix,
                        "content": [dict(block) for block in row_blocks],
                        "signed_blocks": signed_blocks,
                        "signatures": {
                            block["signature"]: block["thinking"]
                            for block in signed_blocks
                        },
                        "tool_ids": [
                            block["id"]
                            for block in row_blocks
                            if block.get("type") == "tool_use"
                            and isinstance(block.get("id"), str)
                        ],
                        "texts": [
                            block["text"]
                            for block in row_blocks
                            if block.get("type") == "text"
                            and isinstance(block.get("text"), str)
                        ],
                        "message_id": message_id
                        if isinstance(message_id, str)
                        else None,
                    }
                )

    def register_delivery(
        self, record: Mapping[str, Any], spec: Mapping[str, Any]
    ) -> None:
        """Record a dispatched response's declarations and signed evidence.

        Expected values describe occurrences; they do not make every declared
        signature mandatory.  Only a terminal SSE response or a successfully
        delivered JSON response that carries signed thinking installs text for
        later signature checks.  The first delivered bytes for a signature
        remain immutable: later unsigned announcements cannot replace them.
        The originating message keys and assistant row index scope echo
        obligations to that response's branch.
        """

        if record.get("status") != 200:
            return
        declared = _normalise_fixture_signatures(spec.get("fixture_signatures"))
        summary: dict[str, Any] | None = None
        if "json_sent" in record:
            summary = _summarise_json_response(record.get("json_sent"))
        elif record.get("terminal_sent"):
            summary = _summarise_delivered_response(record.get("events_sent") or ())
        turn: dict[str, Any] | None = None
        if summary is not None and summary["content"]:
            summary["request_index"] = record.get("index")
            summary["request_message_keys"] = tuple(
                record.get("request_message_keys") or ()
            )
            summary["assistant_index"] = record.get("assistant_index")
            turn = summary
        with self.lock:
            if turn is not None:
                self.delivered_turns.append(turn)
                signed_blocks = turn.get("signed_blocks") or ()
                if signed_blocks:
                    # Declarations are checked first so a response that
                    # announces bytes different from what it emitted is still
                    # caught on the next request.  A signature that already
                    # has delivered bytes is never overwritten.
                    for signature, text in declared.items():
                        self.announced_signatures.setdefault(signature, text)
                    for block in signed_blocks:
                        signature = block.get("signature")
                        text = block.get("thinking")
                        if (
                            isinstance(signature, str)
                            and signature
                            and isinstance(text, str)
                        ):
                            self.announced_signatures.setdefault(signature, text)

    def collect(self, body: Any, body_sha256: str) -> tuple[dict[str, Any], dict[str, Any]]:
        """Record a main request and materialize the fixture response.

        The lock serializes callback invocation, request numbering, and
        materialization of the scripted events.  Event dispatch happens after
        this method returns, so an early peer disconnect cannot erase the
        request evidence or interrupt the fixture callback.
        """

        with self.lock:
            index = self.next_index
            self.next_index += 1
            record: dict[str, Any] = {
                "index": index,
                "body": body,
                "body_sha256": body_sha256,
                "events_sent": [],
                "terminal_sent": False,
                "peer_closed": False,
                "status": 200,
            }
            messages = body.get("messages") if isinstance(body, Mapping) else None
            if isinstance(messages, list):
                record["request_message_keys"] = tuple(
                    _message_key(message) for message in messages
                )
                record["assistant_index"] = len(messages)
            else:
                record["request_message_keys"] = ()
                record["assistant_index"] = 0
            self.requests.append(record)

            try:
                spec = self.respond(body, index, self.workspace)
            except Exception as exc:  # fixture failure must not kill the server
                return self._fixture_error(
                    record,
                    f"fixture callback failed for request {index}: "
                    f"{type(exc).__name__}: {exc}",
                )

            if not isinstance(spec, Mapping):
                return self._fixture_error(
                    record,
                    f"fixture callback returned {type(spec).__name__} for request "
                    f"{index}; expected a mapping",
                )

            try:
                status = int(spec.get("status", 200) or 200)
                if not 100 <= status <= 599:
                    raise ValueError(f"status {status} is outside 100..599")
                record["status"] = status

                delay = float(spec.get("delay", 0) or 0)
                if delay < 0:
                    raise ValueError("delay must not be negative")
                hold_open = float(spec.get("hold_open", 0) or 0)
                if hold_open < 0:
                    raise ValueError("hold_open must not be negative")

                if status != 200:
                    return record, {
                        "status": status,
                        "error": spec.get("error"),
                        "message": spec.get("message"),
                        "diagnostic": spec.get("diagnostic"),
                    }

                has_events = "events" in spec
                has_json_response = "json_response" in spec
                if has_events and has_json_response:
                    raise ValueError(
                        "fixture callback cannot return both json_response and events"
                    )

                if has_json_response:
                    stream = body.get("stream") if isinstance(body, Mapping) else None
                    if stream is True:
                        raise ValueError(
                            "json_response cannot answer a streaming request"
                        )
                    json_payload = json.dumps(
                        spec.get("json_response"),
                        ensure_ascii=False,
                        separators=(",", ":"),
                        allow_nan=False,
                    ).encode("utf-8")
                    json_value = json.loads(json_payload)
                    try:
                        signatures = _normalise_fixture_signatures(
                            spec.get("fixture_signatures")
                        )
                    except TypeError as exc:
                        raise ValueError(str(exc)) from exc
                    record["event_count"] = 0
                    return record, {
                        "status": 200,
                        "json_payload": json_payload,
                        "json_value": json_value,
                        "delay": delay,
                        "hold_open": hold_open,
                        "fixture_signatures": signatures,
                    }

                raw_events = list(spec.get("events") or ())
                events: list[tuple[str, dict[str, Any]]] = []
                for item in raw_events:
                    if not isinstance(item, (tuple, list)) or len(item) != 2:
                        raise ValueError(
                            "each event must be a (event_name, payload_dict) pair"
                        )
                    event_name, payload = item
                    if not isinstance(event_name, str) or not isinstance(payload, Mapping):
                        raise ValueError(
                            "each event must be a (str, mapping) pair"
                        )
                    if "\n" in event_name or "\r" in event_name:
                        raise ValueError("event names cannot contain newlines")
                    event_payload = dict(payload)
                    event_payload.setdefault("type", event_name)
                    json.dumps(event_payload, ensure_ascii=False)
                    events.append((event_name, event_payload))

                try:
                    signatures = _normalise_fixture_signatures(
                        spec.get("fixture_signatures")
                    )
                except TypeError as exc:
                    raise ValueError(str(exc)) from exc

                if spec.get("eof") or spec.get("immediate_eof"):
                    events = []

                record["event_count"] = len(events)
                return record, {
                    "status": 200,
                    "events": events,
                    "delay": delay,
                    "hold_open": hold_open,
                    "fixture_signatures": signatures,
                }
            except Exception as exc:
                return self._fixture_error(
                    record,
                    f"fixture callback returned invalid response for request "
                    f"{index}: {type(exc).__name__}: {exc}",
                )

    def _fixture_error(
        self, record: dict[str, Any], message: str
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        self.diagnostics.append(message)
        record["status"] = 500
        record["error"] = message
        return record, {"status": 500, "diagnostic": message}


# ---------------------------------------------------------------------------
# HTTP / SSE server


def _json_error(status: int, message: str | None = None) -> bytes:
    kind = _ERROR_TYPES.get(status, "api_error")
    payload = {
        "type": "error",
        "error": {
            "type": kind,
            "message": message or f"Scripted HTTP {status} response",
        },
    }
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def _read_chunked(rfile: Any) -> bytes:
    chunks: list[bytes] = []
    while True:
        line = rfile.readline(65537)
        if not line:
            break
        line = line.strip()
        if not line:
            continue
        try:
            size = int(line.split(b";", 1)[0], 16)
        except ValueError:
            break
        if size == 0:
            # Consume optional trailers.
            while True:
                trailer = rfile.readline(65537)
                if trailer in (b"", b"\r\n", b"\n"):
                    break
            break
        remaining = size
        pieces: list[bytes] = []
        while remaining > 0:
            piece = rfile.read(remaining)
            if not piece:
                break
            pieces.append(piece)
            remaining -= len(piece)
        chunks.append(b"".join(pieces))
        rfile.read(2)  # trailing CRLF
    return b"".join(chunks)


def _decode_content(raw: bytes, encoding: str | None) -> bytes:
    if not encoding:
        return raw
    encodings = [item.strip().lower() for item in encoding.split(",") if item.strip()]
    data = raw
    # Encodings are listed in the order they were applied.
    for item in reversed(encodings):
        if item in ("gzip", "x-gzip"):
            data = gzip.decompress(data)
        elif item == "deflate":
            try:
                data = zlib.decompress(data)
            except zlib.error:
                data = zlib.decompress(data, -zlib.MAX_WBITS)
        elif item == "identity":
            continue
        else:
            # The driver only advertises gzip/deflate support; preserve raw
            # bytes for anything else so the request body remains evidence.
            continue
    return data


class _MessagesHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    driver_state: _SessionState

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003 - stdlib name
        if os.environ.get("CLAUDE_DRIVER_DEBUG"):
            super().log_message(fmt, *args)

    # -- request plumbing -------------------------------------------------

    def _read_request_body(self) -> bytes:
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            raw = _read_chunked(self.rfile)
        else:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
        return _decode_content(raw, self.headers.get("Content-Encoding"))

    def _send_json(self, status: int, payload: bytes) -> bool:
        delivered = False
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "close")
            self.end_headers()
            written = self.wfile.write(payload)
            self.wfile.flush()
            delivered = written is None or written == len(payload)
        except (BrokenPipeError, ConnectionResetError, OSError):
            delivered = False
        finally:
            self.close_connection = True
        return delivered

    def _send_sse_headers(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        self.wfile.flush()

    def _wait_for_peer_close(self, seconds: float) -> bool:
        deadline = time.monotonic() + seconds
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            try:
                readable, _, _ = select.select([self.connection], [], [], remaining)
            except (OSError, ValueError):
                return True
            if not readable:
                return False
            try:
                data = self.connection.recv(1)
            except (ConnectionResetError, BrokenPipeError, OSError):
                return True
            if data == b"":
                return True
            # Unexpected client data means the connection is still alive.
            continue

    # -- HTTP verbs -------------------------------------------------------

    def do_POST(self) -> None:  # noqa: N802 - stdlib name
        self.driver_state.handler_started()
        try:
            self._do_post()
        finally:
            self.driver_state.handler_finished()

    def _do_post(self) -> None:
        path = urlsplit(self.path).path.rstrip("/") or "/"
        try:
            body_bytes = self._read_request_body()
        except Exception as exc:
            message = f"failed to read request body: {type(exc).__name__}: {exc}"
            self.driver_state.record_diagnostic(message)
            self._send_json(400, _json_error(400, message))
            return

        body_sha256 = hashlib.sha256(body_bytes).hexdigest()

        if path == _COUNT_TOKENS_PATH or path.endswith("/count_tokens"):
            # Token counting is auxiliary and must never consume a scripted
            # reply.  Record it for diagnostics but do not call the fixture.
            with self.driver_state.lock:
                self.driver_state.aux_requests.append(
                    {
                        "path": self.path,
                        "kind": "count_tokens",
                        "body_sha256": body_sha256,
                    }
                )
            self._send_json(200, b'{"input_tokens":42}')
            return

        if path != _MAIN_PATH:
            # The CLI may probe ancillary endpoints.  They are recorded but
            # never allowed to consume a scripted Messages reply.
            with self.driver_state.lock:
                self.driver_state.aux_requests.append(
                    {"path": self.path, "kind": "auxiliary", "body_sha256": body_sha256}
                )
            self._send_json(200, b'{"input_tokens":42}')
            return

        try:
            body = json.loads(body_bytes) if body_bytes else {}
        except Exception as exc:
            message = f"request body is not valid JSON: {type(exc).__name__}: {exc}"
            self.driver_state.record_diagnostic(message)
            self._send_json(400, _json_error(400, message))
            return

        try:
            declared, announced, delivered, witnesses = (
                self.driver_state.validation_snapshot_with_witnesses()
            )
            _validate_messages_envelope(
                body, declared, announced, delivered, witnesses
            )
            validator = self.driver_state.validator
            if validator is not None:
                verdict = validator(body)
                if verdict is False:
                    raise _InvalidRequest("custom request validator rejected the request")
                if isinstance(verdict, str):
                    raise _InvalidRequest(verdict)
            self.driver_state.register_history_witnesses(body)
        except _InvalidRequest as exc:
            message = f"rejected Messages request: {exc}"
            self.driver_state.record_diagnostic(message)
            self._send_json(400, _json_error(400, message))
            return
        except Exception as exc:
            message = f"request validator failed: {type(exc).__name__}: {exc}"
            self.driver_state.record_diagnostic(message)
            self._send_json(500, _json_error(500, message))
            return

        # Every physical POST is a separate scripted exchange, even when a
        # retry carries identical bytes.  Recording completes before dispatch
        # so an early disconnect cannot erase the request evidence.
        record, spec = self.driver_state.collect(body, body_sha256)
        self._dispatch(record, spec)
        try:
            self.driver_state.register_delivery(record, spec)
        except Exception as exc:
            self.driver_state.record_diagnostic(
                f"failed to record fixture delivery for request "
                f"{record.get('index')}: {type(exc).__name__}: {exc}"
            )

    def do_GET(self) -> None:  # noqa: N802 - stdlib name
        with self.driver_state.lock:
            self.driver_state.aux_requests.append(
                {"path": self.path, "kind": "get", "body_sha256": None}
            )
        self._send_json(200, b'{"input_tokens":42}')

    # -- event dispatch ---------------------------------------------------

    def _dispatch(self, record: dict[str, Any], spec: Mapping[str, Any]) -> None:
        status = int(spec.get("status", 200) or 200)
        if status != 200:
            diagnostic = spec.get("error") or spec.get("message") or spec.get("diagnostic")
            if isinstance(diagnostic, Mapping):
                diagnostic = diagnostic.get("message")
            self._send_json(status, _json_error(status, diagnostic if isinstance(diagnostic, str) else None))
            return

        if "json_payload" in spec:
            payload = spec.get("json_payload")
            if isinstance(payload, bytes) and self._send_json(200, payload):
                record["json_sent"] = spec.get("json_value")
                return
            record["peer_closed"] = True
            state = getattr(self, "driver_state", None)
            if state is not None:
                state.record_diagnostic(
                    f"failed to deliver JSON response for request "
                    f"{record['index']}"
                )
            return

        events = list(spec.get("events") or [])
        delay = float(spec.get("delay", 0) or 0)
        hold_open = float(spec.get("hold_open", 0) or 0)
        terminal_sent = False
        peer_closed = False

        try:
            self._send_sse_headers()
        except (BrokenPipeError, ConnectionResetError, OSError) as exc:
            peer_closed = True
            events = []
            state = getattr(self, "driver_state", None)
            if state is not None:
                state.record_diagnostic(
                    f"peer closed before stream for request {record['index']}: "
                    f"{type(exc).__name__}: {exc}"
                )

        # A terminal message_stop is withheld until hold_open expires or the
        # peer disconnects, so a case can measure a guard that abandons a
        # stream before its terminal event.
        split = len(events)
        for index, (name, _) in enumerate(events):
            if name == "message_stop":
                split = index
                break
        immediate = events[:split]
        withheld = events[split:]

        def emit(event_list: list[tuple[str, dict[str, Any]]]) -> None:
            nonlocal terminal_sent
            for position, (event_name, payload) in enumerate(event_list):
                if position and delay > 0:
                    time.sleep(delay)
                data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
                frame_text = f"event: {event_name}\ndata: {data}\n\n"
                frame = frame_text.encode("utf-8")
                self.wfile.write(frame)
                self.wfile.flush()
                record["events_sent"].append(
                    {"event": event_name, "data": payload, "raw": frame_text}
                )
                if event_name == "message_stop":
                    terminal_sent = True
                    record["terminal_sent"] = True
                    state = getattr(self, "driver_state", None)
                    if state is not None:
                        state.terminal_event.set()

        try:
            emit(immediate)
        except (BrokenPipeError, ConnectionResetError, OSError) as exc:
            if not terminal_sent:
                peer_closed = True
            withheld = []
            state = getattr(self, "driver_state", None)
            if state is not None:
                state.record_diagnostic(
                    f"peer closed during stream for request {record['index']}: "
                    f"{type(exc).__name__}: {exc}"
                )

        if withheld and not peer_closed:
            if hold_open > 0:
                if self._wait_for_peer_close(hold_open):
                    peer_closed = True
                else:
                    try:
                        emit(withheld)
                    except (BrokenPipeError, ConnectionResetError, OSError) as exc:
                        if not terminal_sent:
                            peer_closed = True
                        state = getattr(self, "driver_state", None)
                        if state is not None:
                            state.record_diagnostic(
                                f"peer closed during stream for request {record['index']}: "
                                f"{type(exc).__name__}: {exc}"
                            )
            else:
                try:
                    emit(withheld)
                except (BrokenPipeError, ConnectionResetError, OSError) as exc:
                    if not terminal_sent:
                        peer_closed = True
                    state = getattr(self, "driver_state", None)
                    if state is not None:
                        state.record_diagnostic(
                            f"peer closed during stream for request {record['index']}: "
                            f"{type(exc).__name__}: {exc}"
                        )
        elif hold_open > 0 and not peer_closed and not withheld:
            # No terminal event was scripted.  Hold the open stream so a
            # disconnect can be observed; after the window, close it.
            if self._wait_for_peer_close(hold_open):
                peer_closed = True

        if peer_closed:
            record["peer_closed"] = True


def _make_server(state: _SessionState) -> ThreadingHTTPServer:
    handler = type("SessionMessagesHandler", (_MessagesHandler,), {"driver_state": state})

    class _Server(ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = True
        block_on_close = False

    return _Server(("127.0.0.1", 0), handler)


# ---------------------------------------------------------------------------
# Process environment and command line


def _clean_env(config_dir: Path, home: Path, temp_dir: Path, session_id: str, base_url: str) -> dict[str, str]:
    path = os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")
    env: dict[str, str] = {
        "PATH": path,
        "HOME": str(home),
        "USER": os.environ.get("USER", "driver"),
        "LOGNAME": os.environ.get("LOGNAME", os.environ.get("USER", "driver")),
        "SHELL": "/bin/sh",
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "LC_ALL": os.environ.get("LC_ALL", "C.UTF-8"),
        "TMPDIR": str(temp_dir),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "XDG_DATA_HOME": str(home / ".local" / "share"),
        "CLAUDE_CONFIG_DIR": str(config_dir),
        "CLAUDE_CODE_TMPDIR": str(temp_dir),
        "CLAUDE_CODE_TASK_LIST_ID": session_id,
        "CLAUDE_CODE_FORCE_SESSION_PERSISTENCE": "1",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "CLAUDE_CODE_ENABLE_TELEMETRY": "0",
        "CLAUDE_CODE_MAX_RETRIES": "0",
        "CLAUDE_CODE_DISABLE_AUTO_UPDATE": "1",
        "DISABLE_AUTOUPDATER": "1",
        "DISABLE_TELEMETRY": "1",
        "OTEL_SDK_DISABLED": "true",
        "ANTHROPIC_API_KEY": "local-test-key",
        "ANTHROPIC_BASE_URL": base_url,
        "NO_PROXY": "127.0.0.1,localhost",
        "no_proxy": "127.0.0.1,localhost",
        "TERM": "dumb",
    }
    return env


def _build_command(
    executable: str,
    session_id: str,
    prompt: str,
    tools: Sequence[str],
    plugin: Path | None,
    extra_args: Sequence[str],
    interactive: bool,
) -> list[str]:
    args = [executable]
    if not interactive:
        args += ["-p", prompt, "--output-format", "json"]
    args += [
        "--model", DEFAULT_MODEL,
        "--session-id", session_id,
        "--setting-sources", "user",
    ]
    # Interactive sessions with no tools do not need bypass permissions, and
    # omitting the mode avoids an extra acknowledgement dialog.  Non-interactive
    # sessions and interactive sessions that name tools keep the bypass mode so
    # the isolated workspace can execute those named tools without prompts.
    if not interactive or tools:
        args += [
            "--settings", json.dumps({"permissions": {"defaultMode": "bypassPermissions"}}),
            "--permission-mode", "bypassPermissions",
        ]
    args += [
        "--strict-mcp-config",
        "--no-chrome",
        "--tools", ",".join(tools),
        "--max-turns", DEFAULT_MAX_TURNS,
    ]
    if plugin is not None:
        args += ["--plugin-dir", str(plugin)]
    args += list(extra_args)
    return args


def _terminate_process_group(proc: subprocess.Popen[Any], grace: float = 2.0) -> None:
    if proc.poll() is not None:
        return
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return
    try:
        proc.wait(timeout=grace)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        return
    try:
        proc.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        pass


def _run_noninteractive(
    command: Sequence[str], cwd: Path, env: Mapping[str, str], timeout: float
) -> tuple[int | None, str, str, bool]:
    proc = subprocess.Popen(
        list(command),
        cwd=str(cwd),
        env=dict(env),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        start_new_session=True,
    )
    timed_out = False
    try:
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            _terminate_process_group(proc)
            try:
                stdout, stderr = proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                stdout, stderr = "", ""
    finally:
        if proc.poll() is None:
            _terminate_process_group(proc)
    return proc.returncode, stdout or "", stderr or "", timed_out


def _set_pty_size(fd: int) -> None:
    try:
        import fcntl
        import struct
        import termios

        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 100, 0, 0))
    except Exception:
        pass


def _normalise_pty_output(text: str) -> str:
    """Render the terminal's cursor movements as readable plaintext."""

    text = re.sub(r"\x1b\][^\x07]*(?:\x07|\x1b\\)", " ", text)
    text = re.sub(r"\x1b\[[0-9;?]*[ -/]*[@-~]", " ", text)
    text = re.sub(r"\x1b[@-_]", " ", text)
    text = text.replace("\r", "\n")
    return " ".join(text.split())


def _run_interactive(
    command: Sequence[str],
    cwd: Path,
    env: Mapping[str, str],
    prompt: str,
    timeout: float,
    *,
    terminal_event: threading.Event | None = None,
    interrupt_event: threading.Event | None = None,
) -> tuple[int | None, str, str, bool]:
    master_fd, slave_fd = pty.openpty()
    _set_pty_size(slave_fd)
    try:
        proc = subprocess.Popen(
            list(command),
            cwd=str(cwd),
            env=dict(env),
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            close_fds=True,
            start_new_session=True,
        )
    except Exception:
        os.close(master_fd)
        os.close(slave_fd)
        raise
    os.close(slave_fd)

    output = bytearray()
    started = time.monotonic()
    prompt_sent = False
    exit_sent = False
    handled_api_key = False
    handled_bypass = False
    dialog_until = started
    last_output = started
    prompt_at = started
    output_after_prompt = 0
    timed_out = False
    try:
        while True:
            now = time.monotonic()
            if now - started > timeout:
                timed_out = True
                break

            rendered = bytes(output).lower()
            if not handled_api_key and b"do you want to use this api key?" in rendered:
                try:
                    os.write(master_fd, b"\x1b[B\r")
                except OSError:
                    pass
                handled_api_key = True
                dialog_until = now + 1.0
            if not handled_bypass and b"bypass permissions mode" in rendered:
                try:
                    os.write(master_fd, b"\x1b[B\r")
                except OSError:
                    pass
                handled_bypass = True
                dialog_until = now + 1.0

            if not prompt_sent and now - started >= 2.0 and now >= dialog_until:
                try:
                    os.write(master_fd, (prompt + "\r").encode("utf-8"))
                except OSError:
                    pass
                prompt_sent = True
                prompt_at = now
                last_output = now

            if prompt_sent and not exit_sent:
                interrupted = interrupt_event is not None and interrupt_event.is_set()
                terminal_seen = terminal_event is not None and terminal_event.is_set()
                idle_after_response = output_after_prompt > 0 and now - last_output >= 1.5
                response_observed = terminal_seen and idle_after_response
                fallback = now - prompt_at >= 12.0
                if interrupted or response_observed or fallback:
                    try:
                        os.write(master_fd, b"/exit\r")
                    except OSError:
                        pass
                    exit_sent = True

            try:
                readable, _, _ = select.select([master_fd], [], [], 0.1)
            except (OSError, ValueError):
                break
            if readable:
                try:
                    chunk = os.read(master_fd, 65536)
                except OSError:
                    chunk = b""
                if not chunk:
                    break
                output.extend(chunk)
                if prompt_sent:
                    output_after_prompt += len(chunk)
                last_output = time.monotonic()

            if proc.poll() is not None:
                # Drain what the terminal already delivered.
                while True:
                    try:
                        readable, _, _ = select.select([master_fd], [], [], 0)
                    except (OSError, ValueError):
                        break
                    if not readable:
                        break
                    try:
                        chunk = os.read(master_fd, 65536)
                    except OSError:
                        break
                    if not chunk:
                        break
                    output.extend(chunk)
                break
    finally:
        if proc.poll() is None:
            _terminate_process_group(proc)
        try:
            os.close(master_fd)
        except OSError:
            pass

    return proc.returncode, output.decode("utf-8", errors="replace"), "", timed_out


# ---------------------------------------------------------------------------
# Evidence extraction


def _read_transcript(config_dir: Path, session_id: str) -> list[Any]:
    rows: list[Any] = []
    candidates: list[Path] = []
    for attempt in range(10):
        candidates = sorted(
            config_dir.rglob(f"{session_id}.jsonl"),
            key=lambda path: str(path),
        )
        if candidates:
            break
        time.sleep(0.05)
    for path in candidates:
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            if not line.strip():
                continue
            try:
                rows.append(json.loads(line))
            except ValueError:
                rows.append(line)
    return rows


def _read_effects(workspace: Path) -> list[str]:
    path = workspace / "effects.txt"
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []


def _prepare_config(config_dir: Path, workspace: Path) -> None:
    """Pre-accept the isolated workspace so interactive mode starts cleanly."""

    payload = {
        "hasCompletedOnboarding": True,
        "theme": "dark",
        "customApiKeyResponses": {
            "approved": ["local-test-key", "local-dummy"],
            "rejected": [],
        },
        "projects": {
            str(workspace): {"hasTrustDialogAccepted": True}
        },
    }
    try:
        (config_dir / ".claude.json").write_text(json.dumps(payload), encoding="utf-8")
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Public session runner


def run_session(
    respond: Callable[[dict[str, Any], int, Path], Any],
    *,
    plugin: str | os.PathLike[str] | None = None,
    prompt: str = DEFAULT_PROMPT,
    tools: Sequence[str] | str = (),
    extra_args: Sequence[str] = (),
    env: Mapping[str, str] | None = None,
    timeout: float = 18,
    interactive: bool = False,
) -> dict[str, Any]:
    """Run one stock CLI session against scripted Messages API responses."""

    return run_session_with_options(
        respond,
        plugin=plugin,
        prompt=prompt,
        tools=tools,
        extra_args=extra_args,
        env=env,
        timeout=timeout,
        interactive=interactive,
    )


def run_session_with_options(
    respond: Callable[[dict[str, Any], int, Path], Any],
    *,
    plugin: str | os.PathLike[str] | None = None,
    prompt: str = DEFAULT_PROMPT,
    tools: Sequence[str] | str = (),
    extra_args: Sequence[str] = (),
    env: Mapping[str, str] | None = None,
    timeout: float = 18,
    interactive: bool = False,
    fixture_signatures: Mapping[str, str] | None = None,
    validator: Callable[[dict[str, Any]], Any] | None = None,
    interrupt_event: Any | None = None,
) -> dict[str, Any]:
    """Run one stock CLI session with optional fixture extension hooks.

    The return value always contains ``requests``, ``transcript``,
    ``effects``, ``exit``, ``stdout``, ``stderr``, and ``timed_out``.  A
    failure to launch or a fixture callback error is reported through
    ``errors`` plus stderr/stdout instead of raising out of the driver.

    ``fixture_signatures`` maps a synthetic thinking signature to the exact
    thinking text the fixture expects for it.  A declaration does not require
    that signature on an initial request with no signed history; signed blocks
    that are supplied must use the declared text.  Once a complete scripted
    response delivers signed thinking, later requests that carry that turn
    must repeat it unchanged.  ``validator`` runs after envelope validation
    and may return ``False`` or an error string to reject a request.
    ``interrupt_event`` is a threading event; in interactive mode, setting it
    sends the explicit ``/exit`` input instead of waiting for idle terminal
    output.
    """

    if not callable(respond):
        raise TypeError("respond must be callable")
    normalised_signatures = _normalise_fixture_signatures(fixture_signatures)
    if validator is not None and not callable(validator):
        raise TypeError("validator must be callable")
    if interrupt_event is not None and not hasattr(interrupt_event, "is_set"):
        raise TypeError("interrupt_event must provide is_set()")

    if isinstance(tools, str):
        tool_names = [item.strip() for item in tools.split(",") if item.strip()]
    else:
        tool_names = [str(item).strip() for item in tools if str(item).strip()]
    plugin_path = Path(plugin).expanduser().resolve() if plugin is not None else None
    timeout_seconds = float(timeout)

    root = Path(tempfile.mkdtemp(prefix="claude-host-driver-"))
    workspace = root / "workspace"
    config_dir = root / "config"
    home_dir = root / "home"
    temp_dir = root / "tmp"
    for directory in (workspace, config_dir, home_dir, temp_dir):
        directory.mkdir(parents=True, exist_ok=True)
    _prepare_config(config_dir, workspace)

    session_id = str(uuid.uuid4())
    state = _SessionState(
        respond,
        workspace,
        fixture_signatures=normalised_signatures,
        validator=validator,
    )
    server: ThreadingHTTPServer | None = None
    server_thread: threading.Thread | None = None
    server_started = False

    executable = shutil.which("claude")
    command: list[str] = []
    proc_env: dict[str, str] = {}
    errors: list[str] = []
    exit_status: int | None = None
    stdout = ""
    raw_stdout = ""
    stderr = ""
    timed_out = False

    try:
        try:
            server = _make_server(state)
            server_thread = threading.Thread(
                target=server.serve_forever,
                kwargs={"poll_interval": 0.05},
                daemon=True,
            )
        except Exception as exc:
            server = None
            server_thread = None
            errors.append(
                f"loopback server unavailable: {type(exc).__name__}: {exc}"
            )

        if executable is None:
            errors.append("stock CLI not found on PATH: claude")
        elif server is None or server_thread is None:
            pass
        else:
            server_thread.start()
            server_started = True
            base_url = f"http://127.0.0.1:{server.server_port}"
            proc_env = _clean_env(config_dir, home_dir, temp_dir, session_id, base_url)
            caller_env = (
                {str(key): str(value) for key, value in env.items()} if env else {}
            )
            if caller_env:
                proc_env.update(caller_env)
            # The loopback endpoint and temporary credential store are not
            # caller-overridable, even when an env mapping is supplied.
            protected_env = {
                "ANTHROPIC_BASE_URL": base_url,
                "ANTHROPIC_API_KEY": "local-test-key",
                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                "CLAUDE_CODE_ENABLE_TELEMETRY": "0",
                "CLAUDE_CONFIG_DIR": str(config_dir),
                "HOME": str(home_dir),
                "XDG_CONFIG_HOME": str(home_dir / ".config"),
                "XDG_CACHE_HOME": str(home_dir / ".cache"),
                "XDG_DATA_HOME": str(home_dir / ".local" / "share"),
                "TMPDIR": str(temp_dir),
                "CLAUDE_CODE_TMPDIR": str(temp_dir),
                "DISABLE_AUTOUPDATER": "1",
                "DISABLE_TELEMETRY": "1",
                "OTEL_SDK_DISABLED": "true",
                "NO_PROXY": "127.0.0.1,localhost",
                "no_proxy": "127.0.0.1,localhost",
            }
            proc_env.update(protected_env)
            # Zero remains the isolated default.  A caller may raise only this
            # retry budget to exercise native retries; the host's own setting
            # is never inherited.
            retry_budget = caller_env.get("CLAUDE_CODE_MAX_RETRIES", "").strip()
            proc_env["CLAUDE_CODE_MAX_RETRIES"] = (
                retry_budget
                if retry_budget.isascii() and retry_budget.isdigit()
                else "0"
            )
            for protected_key in (
                "ANTHROPIC_AUTH_TOKEN",
                "CLAUDE_CODE_OAUTH_TOKEN",
                "HTTP_PROXY",
                "HTTPS_PROXY",
                "ALL_PROXY",
                "http_proxy",
                "https_proxy",
                "all_proxy",
            ):
                proc_env.pop(protected_key, None)
            if interactive and tool_names:
                proc_env["CLAUDE_CODE_EVEN_MORE_DANGEROUSLY_SKIP_PERMISSIONS"] = "1"
            command = _build_command(
                executable,
                session_id,
                prompt,
                tool_names,
                plugin_path,
                list(extra_args),
                interactive,
            )
            if interactive:
                exit_status, raw_stdout, stderr, timed_out = _run_interactive(
                    command,
                    workspace,
                    proc_env,
                    prompt,
                    timeout_seconds,
                    terminal_event=state.terminal_event,
                    interrupt_event=interrupt_event,
                )
                stdout = _normalise_pty_output(raw_stdout)
            else:
                exit_status, stdout, stderr, timed_out = _run_noninteractive(
                    command, workspace, proc_env, timeout_seconds
                )
    except Exception as exc:
        errors.append(f"session launch failed: {type(exc).__name__}: {exc}")
    finally:
        if server is not None:
            if server_started:
                try:
                    server.shutdown()
                except Exception:
                    pass
            try:
                server.server_close()
            except Exception:
                pass
        if server_thread is not None and server_thread.is_alive():
            server_thread.join(timeout=2.0)
        # Give in-flight handlers a moment to observe a peer close before the
        # evidence snapshot; handlers are daemons and the wait is bounded.
        state.wait_for_handlers(3.0)

    try:
        transcript = _read_transcript(config_dir, session_id)
        effects = _read_effects(workspace)
        requests_snapshot = sorted(state.requests, key=lambda item: item.get("index", 0))
        aux_snapshot = list(state.aux_requests)
        diagnostics = list(state.diagnostics)
        diagnostics.extend(errors)
        if diagnostics:
            diagnostic_text = "\n".join(
                f"driver diagnostic: {item}" for item in diagnostics
            )
            stderr = (stderr.rstrip() + "\n" + diagnostic_text).lstrip("\n")

        result: dict[str, Any] = {
            "session_id": session_id,
            "requests": requests_snapshot,
            "aux_requests": aux_snapshot,
            "transcript": transcript,
            "effects": effects,
            "exit": exit_status,
            "stdout": stdout,
            "stdout_raw": raw_stdout,
            "stderr": stderr,
            "timed_out": timed_out,
            "errors": diagnostics,
            "interactive": bool(interactive),
            "command": command,
        }
    finally:
        shutil.rmtree(root, ignore_errors=True)
    return result


