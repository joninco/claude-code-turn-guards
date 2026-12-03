"""Independent evidence checks for Claude Code guard qualification traces.

This module deliberately depends only on the Python standard library and the
data handed to it.  It does not import the plugin, its driver, or any other
product module.  ``validate_messages`` validates a decoded Messages API
history.  ``assert_observations`` validates a captured host trace and checks a
small set of externally observable facts about that trace.

The checks are intentionally conservative.  Unknown provider content blocks are
treated as opaque unless they use one of the content types whose shape is
defined here.  Synthetic fixture signatures are checked only against the
caller-supplied ``fixture_signatures`` mapping; this module never claims to
verify a real provider signature.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


__all__ = ["assert_observations", "validate_messages"]


_ROLES = frozenset({"user", "assistant"})


def _message_error(where: str, detail: str) -> ValueError:
    return ValueError(f"{where}: {detail}")


def _nonempty_string(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _is_blank(value: str) -> bool:
    return not value.strip()


def _validate_text_block(block: Mapping[str, Any], where: str) -> None:
    text = block.get("text")
    if not isinstance(text, str):
        raise _message_error(where, "text block requires a string 'text'")
    if _is_blank(text):
        raise _message_error(where, "blank text block is not valid model content")


def _validate_tool_result_content(content: object, where: str) -> None:
    if isinstance(content, str):
        # A tool can legitimately have no output.  Empty tool-result text is
        # evidence of that, not an empty model-authored content block.
        return
    if not isinstance(content, list) or not content:
        raise _message_error(
            where, "tool_result 'content' must be a string or nonempty array"
        )
    for index, block in enumerate(content):
        block_where = f"{where}.content[{index}]"
        if not isinstance(block, dict):
            raise _message_error(block_where, "content block must be an object")
        kind = block.get("type")
        if not _nonempty_string(kind):
            raise _message_error(block_where, "content block requires a string 'type'")
        if kind == "text":
            _validate_text_block(block, block_where)
        elif kind in {"tool_use", "tool_result", "thinking", "redacted_thinking"}:
            raise _message_error(
                block_where, f"'{kind}' is not valid inside a tool_result"
            )
        # Other provider blocks (images, documents, and opaque signed blocks)
        # are accepted without pretending to inspect their provider payload.


def _validate_message_block(block: object, role: str, where: str) -> None:
    if not isinstance(block, dict):
        raise _message_error(where, "content block must be an object")
    kind = block.get("type")
    if not _nonempty_string(kind):
        raise _message_error(where, "content block requires a string 'type'")

    if kind == "text":
        _validate_text_block(block, where)
    elif kind == "tool_use":
        if role != "assistant":
            raise _message_error(where, "tool_use is only valid in assistant content")
        if not _nonempty_string(block.get("id")):
            raise _message_error(where, "tool_use requires a nonempty string 'id'")
        if not _nonempty_string(block.get("name")):
            raise _message_error(where, "tool_use requires a nonempty string 'name'")
        if not isinstance(block.get("input"), dict):
            raise _message_error(where, "tool_use requires an object 'input'")
    elif kind == "tool_result":
        if role != "user":
            raise _message_error(where, "tool_result is only valid in user content")
        if not _nonempty_string(block.get("tool_use_id")):
            raise _message_error(
                where, "tool_result requires a nonempty string 'tool_use_id'"
            )
        if "content" not in block:
            raise _message_error(where, "tool_result requires 'content'")
        _validate_tool_result_content(block["content"], where)
    elif kind in {"thinking", "redacted_thinking"}:
        # Thinking and redacted-thinking payloads are provider-signed and
        # opaque.  Their signatures are not verified here.  Fixture signatures,
        # when supplied, are checked separately against their expected text.
        pass
    # Unknown provider block types are kept opaque and accepted.  Rejecting
    # them here would make the oracle sensitive to provider vocabulary changes.


def _validate_message_content(content: object, role: str, where: str) -> None:
    if isinstance(content, str):
        if _is_blank(content):
            raise _message_error(where, "message content must be nonempty")
        return
    if not isinstance(content, list) or not content:
        raise _message_error(
            where, "message content must be a nonempty string or nonempty array"
        )
    for index, block in enumerate(content):
        _validate_message_block(block, role, f"{where}.content[{index}]")


def _content_blocks(content: object) -> list[Mapping[str, Any]]:
    """Return the block list for an already validated content value."""
    if isinstance(content, list):
        return [block for block in content if isinstance(block, dict)]
    return []


def _validate_tool_pairs(messages: list[Mapping[str, Any]]) -> None:
    use_indices: dict[str, int] = {}
    result_indices: dict[str, int] = {}

    for index, message in enumerate(messages):
        for block_index, block in enumerate(_content_blocks(message["content"])):
            kind = block.get("type")
            if kind == "tool_use":
                tool_id = block["id"]
                if tool_id in use_indices:
                    raise _message_error(
                        f"messages[{index}].content[{block_index}]",
                        f"duplicate tool_use id {tool_id!r}",
                    )
                use_indices[tool_id] = index
            elif kind == "tool_result":
                tool_id = block["tool_use_id"]
                if tool_id not in use_indices:
                    raise _message_error(
                        f"messages[{index}].content[{block_index}]",
                        f"orphan tool_result id {tool_id!r}",
                    )
                if tool_id in result_indices:
                    raise _message_error(
                        f"messages[{index}].content[{block_index}]",
                        f"duplicate tool_result id {tool_id!r}",
                    )
                result_indices[tool_id] = index

    last_index = len(messages) - 1
    for tool_id, use_index in use_indices.items():
        # A final assistant tool call is pending execution, not a continued
        # history.  Once any later message exists, its result must immediately
        # follow the calling assistant message.
        if use_index == last_index:
            continue
        result_index = result_indices.get(tool_id)
        if result_index is None:
            raise _message_error(
                f"messages[{use_index}]",
                f"tool_use id {tool_id!r} has no immediate tool_result",
            )
        if result_index != use_index + 1:
            raise _message_error(
                f"messages[{result_index}]",
                f"tool_result id {tool_id!r} does not immediately follow its tool_use",
            )


def _validate_fixture_signatures(
    messages: list[Mapping[str, Any]], fixture_signatures: object
) -> None:
    if fixture_signatures is None:
        return
    if not isinstance(fixture_signatures, Mapping):
        raise _message_error("fixture_signatures", "must be a mapping")
    for signature, expected in fixture_signatures.items():
        if not _nonempty_string(signature):
            raise _message_error(
                "fixture_signatures", "signature keys must be nonempty strings"
            )
        if not isinstance(expected, str):
            raise _message_error(
                "fixture_signatures", "signature values must be thinking text strings"
            )

    found: set[str] = set()
    for message_index, message in enumerate(messages):
        for block_index, block in enumerate(_content_blocks(message["content"])):
            if block.get("type") != "thinking":
                continue
            signature = block.get("signature")
            if not isinstance(signature, str) or signature not in fixture_signatures:
                continue
            expected = fixture_signatures[signature]
            if block.get("thinking") != expected:
                raise _message_error(
                    f"messages[{message_index}].content[{block_index}]",
                    f"fixture signature {signature!r} has altered thinking text",
                )
            found.add(signature)

    missing = sorted(set(fixture_signatures) - found)
    if missing:
        raise _message_error(
            "fixture_signatures",
            f"missing fixture signature(s): {', '.join(repr(item) for item in missing)}",
        )


def validate_messages(messages: object, *, fixture_signatures: object = None) -> None:
    """Validate a decoded Messages API history without changing it.

    ``ValueError`` is raised for malformed content, duplicate or orphan tool
    identifiers, and a continued history whose assistant tool call is not
    immediately followed by that call's result.  A final assistant tool call is
    accepted as a pending call.

    ``fixture_signatures`` maps a synthetic thinking signature to its expected
    thinking text.  When supplied, every declared signature must occur with
    that text; signatures not named in the mapping stay opaque.  This check
    establishes fixture byte integrity only.
    """

    if not isinstance(messages, list) or not messages:
        raise _message_error("messages", "must be a nonempty list")

    for index, message in enumerate(messages):
        where = f"messages[{index}]"
        if not isinstance(message, dict):
            raise _message_error(where, "must be an object")
        role = message.get("role")
        if role not in _ROLES:
            raise _message_error(where, "role must be 'user' or 'assistant'")
        if "content" not in message:
            raise _message_error(where, "requires 'content'")
        _validate_message_content(message["content"], role, where)

    _validate_tool_pairs(messages)
    _validate_fixture_signatures(messages, fixture_signatures)
    return None


def _observation_error(detail: str) -> AssertionError:
    return AssertionError(detail)


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _event_is_message_stop(name: str, payload: Mapping[str, Any]) -> bool:
    return name == "message_stop" or payload.get("type") == "message_stop"


def _validate_event_pair(event: object, where: str) -> tuple[str, Mapping[str, Any]]:
    if not isinstance(event, (list, tuple)) or len(event) != 2:
        raise _observation_error(f"{where}: event must be a (name, payload) pair")
    name, payload = event
    if not _nonempty_string(name):
        raise _observation_error(f"{where}: event name must be a nonempty string")
    if not isinstance(payload, dict):
        raise _observation_error(f"{where}: event payload must be an object")
    return name, payload


def _validate_request(request: object, index: int) -> None:
    where = f"requests[{index}]"
    if not isinstance(request, dict):
        raise _observation_error(f"{where}: must be an object")

    body = request.get("body")
    if not isinstance(body, dict):
        raise _observation_error(f"{where}.body: must be a decoded JSON object")
    messages = body.get("messages")
    if not isinstance(messages, list):
        raise _observation_error(f"{where}.body.messages: must be a list")
    try:
        validate_messages(messages)
    except ValueError as error:
        raise _observation_error(f"{where}.body: {error}") from error

    if "body_sha256" in request and not _nonempty_string(request["body_sha256"]):
        raise _observation_error(
            f"{where}.body_sha256: must be a nonempty string digest"
        )

    events = request.get("events_sent")
    if not isinstance(events, list):
        raise _observation_error(f"{where}.events_sent: must be a list")
    stop_count = 0
    for event_index, event in enumerate(events):
        name, payload = _validate_event_pair(
            event, f"{where}.events_sent[{event_index}]"
        )
        if _event_is_message_stop(name, payload):
            stop_count += 1
    if stop_count > 1:
        raise _observation_error(f"{where}.events_sent: duplicate message_stop")

    terminal_sent = request.get("terminal_sent")
    if not isinstance(terminal_sent, bool):
        raise _observation_error(f"{where}.terminal_sent: must be a boolean")
    if terminal_sent != bool(stop_count):
        raise _observation_error(
            f"{where}: terminal_sent must agree with the sent message_stop event"
        )

    peer_closed = request.get("peer_closed")
    if not isinstance(peer_closed, bool):
        raise _observation_error(f"{where}.peer_closed: must be a boolean")


def _validate_assistant_transcript_row(row: Mapping[str, Any], where: str) -> None:
    message = row.get("message")
    if not isinstance(message, dict):
        raise _observation_error(f"{where}.message: assistant row requires an object")
    if "role" in message and message["role"] != "assistant":
        raise _observation_error(
            f"{where}.message.role: assistant row must have the assistant role"
        )
    if "content" not in message:
        raise _observation_error(f"{where}.message: requires 'content'")
    content = message["content"]
    if isinstance(content, str):
        return
    if not isinstance(content, list):
        raise _observation_error(
            f"{where}.message.content: must be a string or array"
        )
    for index, block in enumerate(content):
        if not isinstance(block, dict):
            raise _observation_error(
                f"{where}.message.content[{index}]: must be an object"
            )
        if not _nonempty_string(block.get("type")):
            raise _observation_error(
                f"{where}.message.content[{index}]: requires a string 'type'"
            )
        if block.get("type") == "text" and not isinstance(block.get("text"), str):
            raise _observation_error(
                f"{where}.message.content[{index}]: text block requires string 'text'"
            )


def _validate_trace(trace: object) -> Mapping[str, Any]:
    if not isinstance(trace, dict):
        raise _observation_error("trace: must be an object")

    requests = trace.get("requests")
    if not isinstance(requests, list) or not requests:
        raise _observation_error("trace.requests: must be a nonempty list")
    for index, request in enumerate(requests):
        _validate_request(request, index)

    transcript = trace.get("transcript")
    if not isinstance(transcript, list):
        raise _observation_error("trace.transcript: must be a list")
    for index, row in enumerate(transcript):
        where = f"trace.transcript[{index}]"
        if not isinstance(row, dict):
            raise _observation_error(f"{where}: must be an object")
        if not _nonempty_string(row.get("type")):
            raise _observation_error(f"{where}: requires a string 'type'")
        if row.get("type") == "assistant":
            _validate_assistant_transcript_row(row, where)

    if "effects" in trace:
        effects = trace["effects"]
        if not isinstance(effects, list) or not all(
            isinstance(line, str) for line in effects
        ):
            raise _observation_error("trace.effects: must be a list of strings")

    if "exit" in trace and trace["exit"] is not None and not _is_int(trace["exit"]):
        raise _observation_error("trace.exit: must be an integer or None")
    if "timed_out" in trace and not isinstance(trace["timed_out"], bool):
        raise _observation_error("trace.timed_out: must be a boolean")

    return trace


def _assistant_text_fragments(transcript: list[Mapping[str, Any]]) -> list[str]:
    fragments: list[str] = []
    for row in transcript:
        if row.get("type") != "assistant":
            continue
        message = row.get("message")
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if isinstance(content, list):
            for block in content:
                if (
                    isinstance(block, dict)
                    and block.get("type") == "text"
                    and isinstance(block.get("text"), str)
                ):
                    fragments.append(block["text"])
    return fragments


def _tool_result_text_fragments(content: object) -> list[str]:
    if isinstance(content, str):
        return [content]
    fragments: list[str] = []
    if isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text" and isinstance(block.get("text"), str):
                fragments.append(block["text"])
    return fragments


def _request_text_fragments(request: Mapping[str, Any]) -> list[str]:
    """Return text the model can read in the request's messages.

    The request envelope is deliberately excluded: system prompt text, metadata,
    tool names, and tool-call JSON do not satisfy a content assertion.  Message
    content may be a string or an array, and tool-result content may itself be a
    string or an array of text blocks.
    """

    fragments: list[str] = []
    body = request["body"]
    for message in body["messages"]:
        content = message["content"]
        if isinstance(content, str):
            fragments.append(content)
            continue
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            kind = block.get("type")
            if kind == "text" and isinstance(block.get("text"), str):
                fragments.append(block["text"])
            elif kind == "tool_result":
                fragments.extend(_tool_result_text_fragments(block.get("content")))
            elif kind == "thinking" and isinstance(block.get("thinking"), str):
                fragments.append(block["thinking"])
    return fragments


def _string_sequence(value: object, where: str) -> list[str]:
    if not isinstance(value, (list, tuple)):
        raise _observation_error(f"{where}: must be a sequence of strings")
    result: list[str] = []
    for index, item in enumerate(value):
        if not isinstance(item, str):
            raise _observation_error(f"{where}[{index}]: must be a string")
        if not item:
            raise _observation_error(f"{where}[{index}]: must not be empty")
        result.append(item)
    return result


def _request_index(value: object, where: str) -> int:
    if _is_int(value):
        return value
    if isinstance(value, str) and value.isascii() and value.isdigit():
        index = int(value)
        if str(index) == value:
            return index
    raise _observation_error(f"{where}: request index must be an integer")


def _normalize_request_expectations(
    requests: object, request_count: int
) -> dict[int, tuple[list[str], list[str]]]:
    if requests is None:
        return {}
    if not isinstance(requests, Mapping):
        raise _observation_error("requests: must be a mapping by request index")

    normalized: dict[int, tuple[list[str], list[str]]] = {}
    for raw_index, expectation in requests.items():
        index = _request_index(raw_index, "requests")
        if index < 0 or index >= request_count:
            raise _observation_error(
                f"requests[{index}]: index is outside the captured requests"
            )
        if index in normalized:
            raise _observation_error(f"requests[{index}]: duplicate request index")
        if not isinstance(expectation, dict):
            raise _observation_error(f"requests[{index}]: expectation must be an object")
        unexpected = set(expectation) - {"contains", "absent"}
        if unexpected:
            raise _observation_error(
                f"requests[{index}]: unknown key(s) "
                f"{sorted(repr(key) for key in unexpected)!r}"
            )
        if not expectation:
            raise _observation_error(
                f"requests[{index}]: needs 'contains' or 'absent'"
            )
        contains = _string_sequence(
            expectation.get("contains", []), f"requests[{index}].contains"
        )
        absent = _string_sequence(
            expectation.get("absent", []), f"requests[{index}].absent"
        )
        normalized[index] = (contains, absent)
    return normalized


def _normalize_retained(retained: object) -> list[str]:
    return _string_sequence(retained, "retained")


def assert_observations(
    trace: object,
    *,
    disconnect_at: object = None,
    retained: object = (),
    requests: object = None,
    effects: object = None,
) -> None:
    """Assert independently observable facts about a captured guard trace.

    - ``disconnect_at``: the request index whose peer closed before a terminal
      SSE event.  That request's record must show ``peer_closed`` and must not
      show ``message_stop`` or a true ``terminal_sent`` flag.
    - ``retained``: strings that must occur inside native assistant text blocks
      in the transcript.  User text, tool-result echoes, thinking blocks, and
      tool-call JSON do not count.
    - ``requests``: request-index mapping to ``contains``/``absent`` string
      sequences, checked only inside the request's model-facing messages.
    - ``effects``: the exact ordered list of lines from independently observed
      benign executions.  An expected empty list still requires the trace to
      include an ``effects`` list; a missing list is not proof of no effect.

    Malformed trace input and every failed observation raise ``AssertionError``.
    The input is not modified.
    """

    validated = _validate_trace(trace)
    captured_requests = validated["requests"]
    transcript = validated["transcript"]

    expected_effects = None
    if effects is not None:
        if not isinstance(effects, list) or not all(
            isinstance(line, str) for line in effects
        ):
            raise _observation_error("effects: expected value must be a list of strings")
        expected_effects = effects

    expected_retained = _normalize_retained(retained)
    request_expectations = _normalize_request_expectations(
        requests, len(captured_requests)
    )

    if disconnect_at is not None:
        if not _is_int(disconnect_at):
            raise _observation_error("disconnect_at: must be an integer request index")
        if disconnect_at < 0 or disconnect_at >= len(captured_requests):
            raise _observation_error(
                "disconnect_at: request index is outside the captured requests"
            )
        disconnected = captured_requests[disconnect_at]
        if disconnected["peer_closed"] is not True:
            raise _observation_error(
                f"disconnect_at={disconnect_at}: trace does not show peer_closed"
            )
        if disconnected["terminal_sent"] is not False:
            raise _observation_error(
                f"disconnect_at={disconnect_at}: terminal frame was sent"
            )
        for event in disconnected["events_sent"]:
            name, payload = _validate_event_pair(event, "events_sent")
            if _event_is_message_stop(name, payload):
                raise _observation_error(
                    f"disconnect_at={disconnect_at}: message_stop was sent"
                )

    if expected_retained:
        fragments = _assistant_text_fragments(transcript)
        for expected in expected_retained:
            if not any(expected in fragment for fragment in fragments):
                raise _observation_error(
                    f"retained: {expected!r} is absent from native assistant text"
                )

    for index, (contains, absent) in sorted(request_expectations.items()):
        fragments = _request_text_fragments(captured_requests[index])
        for expected in contains:
            if not any(expected in fragment for fragment in fragments):
                raise _observation_error(
                    f"requests[{index}].contains: {expected!r} is absent from message text"
                )
        for expected in absent:
            if any(expected in fragment for fragment in fragments):
                raise _observation_error(
                    f"requests[{index}].absent: {expected!r} occurs in message text"
                )

    if expected_effects is not None:
        if "effects" not in validated:
            raise _observation_error(
                "effects: trace does not supply an effects list, so no effect "
                "claim is provable"
            )
        actual_effects = validated["effects"]
        if actual_effects != expected_effects:
            raise _observation_error(
                f"effects: expected {expected_effects!r}, got {actual_effects!r}"
            )

    return None
