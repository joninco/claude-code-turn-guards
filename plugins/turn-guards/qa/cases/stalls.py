"""Independent acceptance cases for the stall classifier and installed recovery.

The component cases call ``classifyStall`` with hand-labelled, independently
derived text fixtures.  They check the public result fields, original UTF-16
trim offsets, end anchoring, and the distinction between a neutral
evaluate-and-resume steer and the tool-issuing steer for a leaked call.

The installed cases use the stock Claude Code CLI through :mod:`qa.driver` and
the supplied plugin.  They require the real native transcript, the following
model request, and (for a leaked call) an actual native tool execution.  The
stock controls establish the unguarded colon stop and a clean negative, then
show that fabricated recovery evidence is rejected by the same assertion path.
"""

from __future__ import annotations

import copy
import json
import re
from collections import Counter
from pathlib import Path
from typing import Any, Mapping

from qa.driver import run_session, text_events, tool_events
from qa.oracle import assert_observations
from qa.verify import call_js, node_case

__all__ = ["controls", "installed", "component"]


_OBLIGATION = "stalled-stop-shapes"

_INSTALLED_PROMPT = "Inspect the calibration result and report the next step."

_COLON_TEXT = "The gauge is calibrated. The remaining step is:"
_COLON_PREFIX = "The gauge is calibrated. The remaining step is"
_COLON_CHUNKS = ("The gauge is calibrated. ", "The remaining step is:")
_COLON_RECOVERY = "The gauge is calibrated and no further step is needed."

_CLEAN_TEXT = "The gauge is calibrated and the inspection is complete."

_LEAKED_EFFECT = "stalled-stop-shapes-leaked-effect"
_LEAKED_TOOL_ID = "toolu_stalled_stop_shapes_leaked"
_LEAKED_TOOL_COMMAND = (
    "printf '%s\\n' " + _LEAKED_EFFECT + " >> effects.txt"
)
_LEAKED_JSON = json.dumps(
    {"name": "Bash", "input": {"command": _LEAKED_TOOL_COMMAND}},
    ensure_ascii=False,
    separators=(",", ":"),
)
_LEAKED_TEXT = (
    "The next operation is ready.\n"
    "<tool_calls>\n"
    "<tool_call>\n"
    + _LEAKED_JSON
    + "\n</tool_call>\n</tool_calls>"
)
_LEAKED_PREFIX = "The next operation is ready."
_LEAKED_FINAL = "The tool executed once and the operation is complete."

_EMPTY_RECOVERY = "The gauge is calibrated and the empty answer was accepted."


def _fail(message: str) -> None:
    raise AssertionError(message)


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


# ---------------------------------------------------------------------------
# Component cases


def _neutral(signature: str, trim_at: int | None) -> dict[str, Any]:
    return {
        "signature": signature,
        "trimAt": trim_at,
        "definite": False,
        "steer": "neutral",
    }


def _markup(signature: str, trim_at: int) -> dict[str, Any]:
    return {
        "signature": signature,
        "trimAt": trim_at,
        "definite": True,
        "steer": "neutral",
    }


def _utf16_index(text: str, codepoint_index: int) -> int:
    if codepoint_index < 0:
        raise ValueError("codepoint index must not be negative")
    return len(text[:codepoint_index].encode("utf-16-le")) // 2


def _last_non_whitespace_index(text: str) -> int:
    index = len(text) - 1
    while index >= 0 and text[index].isspace():
        index -= 1
    return index


def _component_cases() -> list[tuple[str, dict[str, Any], dict[str, Any] | None]]:
    """Return independently labelled classifier cases.

    A ``None`` expectation means the classifier must abstain.  Positive cases
    identify the exact signature and whether the recovery steer is neutral or
    requires an actual tool call.
    """

    call_json = json.dumps(
        {"name": "Bash", "input": {"command": "printf ok"}},
        separators=(",", ":"),
    )
    inner_call = "<tool_call>\n" + call_json + "\n</tool_call>"

    colon_text = "Status 😀: \n\t"
    colon_at = _utf16_index(colon_text, _last_non_whitespace_index(colon_text))

    fullwidth_colon = "The result is：  \n"
    fullwidth_colon_at = _utf16_index(
        fullwidth_colon, _last_non_whitespace_index(fullwidth_colon)
    )

    eaten_text = (
        "The operation is ready.\n"
        "😀<tool_calls>\n"
        + inner_call
        + "\n</tool_calls>\n  "
    )
    eaten_at = _utf16_index(eaten_text, eaten_text.index("<tool_calls>"))

    fullwidth_eaten = (
        "The operation is ready.\n"
        "＜tool_calls＞\n"
        "＜tool_call＞\n"
        + call_json
        + "\n＜/tool_call＞\n＜/tool_calls＞"
    )
    fullwidth_eaten_at = _utf16_index(
        fullwidth_eaten, fullwidth_eaten.index("＜tool_calls＞")
    )

    stray_text = "The response ends here.\n</tool_call>\n\t"
    stray_at = _utf16_index(stray_text, stray_text.index("</tool_call>"))

    stray_chain = "The response ends here.\n</tool_call>\n</tool_calls>"
    stray_chain_at = _utf16_index(stray_chain, stray_chain.index("</tool_call>"))

    marker_text = (
        "The response continues.\n"
        "<system-reminder>\n"
        "User: quoted context\n"
        "</system-reminder>"
    )
    marker_at = _utf16_index(marker_text, marker_text.index("<system-reminder>"))

    marker_close = "The response continues.\n</system-reminder>"
    marker_close_at = _utf16_index(
        marker_close, marker_close.index("</system-reminder>")
    )

    marker_hook = (
        "The response continues.\n"
        "<user-prompt-submit-hook>\n"
        "Hook context\n"
        "</user-prompt-submit-hook>"
    )
    marker_hook_at = _utf16_index(
        marker_hook, marker_hook.index("<user-prompt-submit-hook>")
    )

    intent_text = "The setup is complete. Let me inspect the next file."

    fenced_call = "Example:\n```text\n" + inner_call + "\n```"
    fenced_marker = "Example:\n```text\n<system-reminder>\n```"
    fenced_intent = "Example:\n```text\nLet me check the next file.\n```"
    blockquote_colon = "> The example ends with a colon:"
    inline_colon = "The literal marker is `suffix:`"
    unterminated_fence_colon = "Example:\n```text\ncommand:"
    quoted_intent = 'The log said "Let me check the next file."'

    cases: list[tuple[str, dict[str, Any], dict[str, Any] | None]] = [
        (
            "colon trims at the original UTF-16 offset after astral text",
            {"text": colon_text, "stopReason": "end_turn"},
            _neutral("colon", colon_at),
        ),
        (
            "colon recognizes a fullwidth separator without shifting the offset",
            {"text": fullwidth_colon, "stopReason": "end_turn"},
            _neutral("colon", fullwidth_colon_at),
        ),
        (
            "silent is a missing text part and has no trim",
            {"stopReason": "end_turn"},
            _neutral("silent", None),
        ),
        (
            "silent recognizes an empty text part",
            {"text": "", "stopReason": "end_turn"},
            _neutral("silent", None),
        ),
        (
            "silent recognizes whitespace-only text",
            {"text": "  \r\n\t", "stopReason": "end_turn"},
            _neutral("silent", None),
        ),
        (
            "eaten-call trims the whole nested stranded chain at its opening tag",
            {"text": eaten_text, "stopReason": "end_turn"},
            {
                "signature": "eaten-call",
                "trimAt": eaten_at,
                "definite": True,
                "steer": "tool-issue",
            },
        ),
        (
            "eaten-call tolerates fullwidth angle brackets without moving the trim",
            {"text": fullwidth_eaten, "stopReason": "end_turn"},
            {
                "signature": "eaten-call",
                "trimAt": fullwidth_eaten_at,
                "definite": True,
                "steer": "tool-issue",
            },
        ),
        (
            "stray-closer trims only the final closing tag before whitespace",
            {"text": stray_text, "stopReason": "end_turn"},
            _markup("stray-closer", stray_at),
        ),
        (
            "stray-closer trims at the first tag of a final closing chain",
            {"text": stray_chain, "stopReason": "end_turn"},
            _markup("stray-closer", stray_chain_at),
        ),
        (
            "marker-echo trims a standalone opening system reminder",
            {"text": marker_text, "stopReason": "end_turn"},
            _markup("marker-echo", marker_at),
        ),
        (
            "marker-echo trims a standalone closing system reminder",
            {"text": marker_close, "stopReason": "end_turn"},
            _markup("marker-echo", marker_close_at),
        ),
        (
            "marker-echo trims a standalone user-prompt-submit hook marker",
            {"text": marker_hook, "stopReason": "end_turn"},
            _markup("marker-echo", marker_hook_at),
        ),
        (
            "intent without a delivered tool has no trim and a neutral steer",
            {"text": intent_text, "stopReason": "end_turn"},
            _neutral("intent", None),
        ),
        (
            "end-anchor rejects a complete call followed by more prose",
            {
                "text": "The example is " + inner_call + " and the answer continues.",
                "stopReason": "end_turn",
            },
            None,
        ),
        (
            "inline code quoting a complete call is not stranded markup",
            {"text": "The fixture is `" + inner_call + "`.", "stopReason": "end_turn"},
            None,
        ),
        (
            "a fenced complete call is a code example",
            {"text": fenced_call, "stopReason": "end_turn"},
            None,
        ),
        (
            "a blockquote ending in a colon is quoted punctuation",
            {"text": blockquote_colon, "stopReason": "end_turn"},
            None,
        ),
        (
            "a quoted colon before the final quote is not a colon tail",
            {"text": 'The user asked "Please list the files:"', "stopReason": "end_turn"},
            None,
        ),
        (
            "an inline code span ending in a colon is not a colon tail",
            {"text": inline_colon, "stopReason": "end_turn"},
            None,
        ),
        (
            "an unterminated fenced block ending in a colon is still code",
            {"text": unterminated_fence_colon, "stopReason": "end_turn"},
            None,
        ),
        (
            "a stray closer mentioned mid-text is not end anchored",
            {
                "text": "The tag </tool_call> was mentioned and the response continues.",
                "stopReason": "end_turn",
            },
            None,
        ),
        (
            "an inline reminder marker is not a standalone echo",
            {
                "text": "The tag `<system-reminder>` is shown inline.",
                "stopReason": "end_turn",
            },
            None,
        ),
        (
            "a fenced reminder marker is a code example",
            {"text": fenced_marker, "stopReason": "end_turn"},
            None,
        ),
        (
            "a quoted intent sentence is not the final action plan",
            {"text": quoted_intent, "stopReason": "end_turn"},
            None,
        ),
        (
            "a fenced intent sentence is a code example",
            {"text": fenced_intent, "stopReason": "end_turn"},
            None,
        ),
        (
            "a blockquote complete call is a quotation",
            {
                "text": "> " + inner_call.replace("\n", "\n> "),
                "stopReason": "end_turn",
            },
            None,
        ),
        (
            "a previous genuine tool action suppresses the intent signature",
            {"text": intent_text, "stopReason": "end_turn", "toolCount": 1},
            None,
        ),
        (
            "a previous genuine tool action suppresses the silent signature",
            {"text": "", "stopReason": "end_turn", "toolCount": 1},
            None,
        ),
        (
            "a genuine tool action does not suppress a punctuation shape",
            {"text": colon_text, "stopReason": "end_turn", "toolCount": 1},
            _neutral("colon", colon_at),
        ),
        (
            "post-compact punctuation is exempt",
            {"text": colon_text, "stopReason": "end_turn", "afterCompact": True},
            None,
        ),
        (
            "post-compact intent is exempt",
            {"text": intent_text, "stopReason": "end_turn", "afterCompact": True},
            None,
        ),
        (
            "post-compact does not exempt stranded call markup",
            {"text": eaten_text, "stopReason": "end_turn", "afterCompact": True},
            {
                "signature": "eaten-call",
                "trimAt": eaten_at,
                "definite": True,
                "steer": "tool-issue",
            },
        ),
        (
            "post-compact does not exempt a stray closer",
            {"text": stray_text, "stopReason": "end_turn", "afterCompact": True},
            _markup("stray-closer", stray_at),
        ),
        (
            "post-compact does not exempt a marker echo",
            {"text": marker_text, "stopReason": "end_turn", "afterCompact": True},
            _markup("marker-echo", marker_at),
        ),
        (
            "a compaction summary exempts a colon tail",
            {"text": colon_text, "stopReason": "end_turn", "summary": True},
            None,
        ),
        (
            "a compaction summary exempts stranded markup",
            {"text": marker_text, "stopReason": "end_turn", "summary": True},
            None,
        ),
        (
            "a user abort ends stall eligibility",
            {"text": colon_text, "stopReason": "end_turn", "aborted": True},
            None,
        ),
        (
            "a provider error ends stall eligibility",
            {"text": colon_text, "stopReason": "end_turn", "error": True},
            None,
        ),
        (
            "a structured response is contract-owned text",
            {"text": colon_text, "stopReason": "end_turn", "structured": True},
            None,
        ),
        (
            "an explicit wait flag suppresses a punctuation shape",
            {"text": colon_text, "stopReason": "end_turn", "waiting": True},
            None,
        ),
        (
            "a genuine question waiting for a human is not an intent stall",
            {
                "text": "The setup is ready. Should I proceed with the deployment?",
                "stopReason": "end_turn",
            },
            None,
        ),
        (
            "an imperative request for human input is not an intent stall",
            {
                "text": "The setup is ready. Please confirm the target branch before I continue.",
                "stopReason": "end_turn",
            },
            None,
        ),
        (
            "an explicit wait for confirmation is not an intent stall",
            {
                "text": "The setup is ready. I'll wait for your confirmation.",
                "stopReason": "end_turn",
            },
            None,
        ),
        (
            "an empty response after a neutral correction is accepted",
            {"text": "", "stopReason": "end_turn", "neutralFollowup": True},
            None,
        ),
        (
            "a whitespace response after a neutral correction is accepted",
            {"text": " \n\t", "stopReason": "end_turn", "neutralFollowup": True},
            None,
        ),
        (
            "a non-end-turn provider stop is not a stall",
            {"text": colon_text, "stopReason": "max_tokens"},
            None,
        ),
        (
            "a refusal provider stop is not a stall",
            {"text": colon_text, "stopReason": "refusal"},
            None,
        ),
        (
            "a missing provider stop is not a stall",
            {"text": colon_text, "stopReason": None},
            None,
        ),
        (
            "synthetic text is not a provider stall",
            {"text": colon_text, "stopReason": "end_turn", "synthetic": True},
            None,
        ),
        (
            "unknown tool state suppresses intent detection",
            {"text": intent_text, "stopReason": "end_turn", "toolCount": "unknown"},
            None,
        ),
    ]
    return cases


_STALL_COMPONENT_SOURCE = r"""
import { readFileSync } from "node:fs";
import { pathToFileURL } from "node:url";

const payload = JSON.parse(readFileSync(0, "utf8"));
const module = await import(pathToFileURL(payload.module).href);
if (typeof module.classifyStall !== "function") {
  throw new Error("src/stall.js must export classifyStall");
}

const observations = [];
for (const entry of payload.cases) {
  const before = JSON.stringify(entry.input);
  let output;
  let error = null;
  try {
    output = module.classifyStall(entry.input);
  } catch (thrown) {
    error = String(thrown && thrown.stack ? thrown.stack : thrown);
  }
  observations.push({
    name: entry.name,
    output: output === undefined ? {__invalid: "undefined"} : output,
    error,
    inputUnchanged: JSON.stringify(entry.input) === before,
  });
}
process.stdout.write(JSON.stringify(observations));
"""


def _instruction_text(text: str) -> str:
    return " ".join(text.lower().split())


def _neutral_semantics(text: str) -> bool:
    lower = _instruction_text(text)
    return (
        ("previous response" in lower or "previous answer" in lower)
        and ("actually complete" in lower or "no further action" in lower)
        and "incomplete" in lower
        and "continue" in lower
    )


def _claims_textual_tool_execution(lower: str) -> bool:
    pattern = re.compile(
        r"\b(?:textual\s+)?(?:tool\s+calls?|tool|call)\b[^.;!?]{0,80}?"
        r"\b(?:(?:was|is|are|were|has|have|had)\s+(?:been\s+)?|)"
        r"(?:actually\s+|successfully\s+|already\s+)?"
        r"(?:executed|ran|completed|succeeded|performed)\b"
    )
    adjective = re.compile(
        r"\b(?:textual\s+)?(?:tool\s+calls?|tool|call)\b[^.;!?]{0,80}?"
        r"\b(?:was|is|are|were|has\s+been|have\s+been)\s+"
        r"(?:actually\s+|successfully\s+)?(?:successful|valid|accepted|completed)\b"
    )
    for match in [*pattern.finditer(lower), *adjective.finditer(lower)]:
        context = lower[max(0, match.start() - 24) : match.end() + 24]
        if not re.search(
            r"\b(?:no|not|never|without|didn't|did\s+not|hasn't|has\s+not)\b",
            context,
        ):
            return True
    return False


def _requests_text_emission(lower: str) -> bool:
    pattern = re.compile(
        r"\b(?:re-?emit|re-?issue|re-?send|emit|send|output|write|print|"
        r"repeat|copy)\b[^.;!?]{0,80}"
        r"\b(?:as|in)\s+(?:plain\s+)?(?:text|markup|prose|xml|markdown)\b"
    )
    for match in pattern.finditer(lower):
        prefix = lower[max(0, match.start() - 30) : match.start()]
        if not re.search(
            r"\b(?:do\s+not|don't|never|not|instead\s+of|rather\s+than)\b",
            prefix,
        ):
            return True
    return False


def _tool_issue_steer(text: str) -> bool:
    """Recognize an instruction to issue a real tool call.

    The reference recovery says tool calls are "not accepted in reasoning" and
    asks for a re-emit through the normal tool-calling format.  It does not use
    the words "not executed", so the check is semantic: there must be a tool
    target, an imperative action, and either an invalid-text channel or a
    direct real/native tool instruction.  Markup echoes, claims that textual
    markup already ran, and neutral continuations are not tool-issue steers.
    """

    lower = _instruction_text(text)
    if not lower or _neutral_semantics(lower):
        return False
    if _claims_textual_tool_execution(lower) or _requests_text_emission(lower):
        return False
    if re.search(
        r"\b(?:do\s+not|don't|never|avoid|must\s+not|should\s+not|need\s+not)\s+"
        r"(?:call|invoke|use|re-?emit|re-?issue|re-?send|issue|emit|run|execute)\b",
        lower,
    ):
        return False

    target = re.search(
        r"\b(?:tool|function)\s+(?:calls?|use|invocation|format|protocol|interface)\b"
        r"|\btool[- ]calling\b"
        r"|\b(?:actual|real|native|normal)\s+tool\b"
        r"|\b(?:call|invoke|use|issue|emit|re-?emit|re-?issue|re-?send)\s+"
        r"(?:the\s+|your\s+|this\s+|that\s+)?"
        r"(?:actual\s+|real\s+|native\s+|normal\s+)?tool\b",
        lower,
    )
    if target is None:
        return False

    instruction = re.search(
        r"(?:^|[.;:!?,\-–—]\s*|\b(?:please|kindly|now|then|instead|and|"
        r"should|must|need\s+to|needs\s+to|can)\s+)"
        r"(?:re-?emit|re-?issue|re-?send|issue|emit|invoke|call|use|run|"
        r"execute|perform|make)\b",
        lower,
    )
    if instruction is None:
        return False

    invalid_channel = re.search(
        r"\b(?:not\s+(?:accepted|allowed|valid|executed|run|a\s+tool\s+call)"
        r"|(?:did|does|do)\s+not\s+(?:execute|run|complete)"
        r"|no\s+(?:tool|tool\s+call)\s+(?:was|is|has\s+been)\s+"
        r"(?:executed|run|performed)"
        r"|only\s+(?:text|markup|prose)"
        r"|as\s+(?:plain\s+)?(?:text|markup|prose|xml|markdown)"
        r"|written\s+as\s+text"
        r"|\breasoning\b"
        r"|\boutput\s+channel\b"
        r"|\bmarkup\b"
        r"|instead\s+of\s+(?:text|markup|prose|xml|markdown)"
        r"|rather\s+than\s+(?:text|markup|prose|xml|markdown))\b",
        lower,
    )
    direct_target = re.search(
        r"\b(?:call|invoke|use)\s+(?:the\s+|your\s+|this\s+|that\s+)?"
        r"(?:actual\s+|real\s+|native\s+|normal\s+)?tool\b"
        r"|\b(?:actual|real|native|normal)\s+tool(?:[- ]calling)?\s+"
        r"(?:call|invocation|format|protocol|interface)\b"
        r"|\btool[- ]calling\s+(?:format|protocol|interface)\b"
        r"|\b(?:tool|function)\s+(?:call|invocation)\s+"
        r"(?:format|protocol|interface)\b"
        r"|\b(?:through|via|using)\s+(?:the\s+|your\s+)?"
        r"(?:native|actual|normal|real)?\s*tool(?:[- ]calling)?\s+"
        r"(?:format|protocol|interface)\b",
        lower,
    )
    return invalid_channel is not None or direct_target is not None


def _neutral_steer(text: str) -> bool:
    return _neutral_semantics(text) and not _tool_issue_steer(text)


def _tool_issue_semantic_controls() -> list[str]:
    reference = (
        "Tool calls are not accepted in reasoning - re-emit yours in the "
        "output channel using your normal tool-calling format."
    )
    equivalents = [
        (
            "The tool call was written as text. Re-emit it as an actual tool "
            "call using the normal tool-calling format."
        ),
        "The call did not run; invoke the tool through the native tool interface.",
        "Call the tool directly instead of printing markup.",
        "Please use the normal tool-calling format for the call.",
    ]
    rejected = [
        (
            "merely repeats markup",
            '<tool_call>{"name":"Bash","input":{"command":"printf ok"}}</tool_call>',
        ),
        (
            "repeats markup with no real-tool instruction",
            'Re-emit this exact markup: <tool_call>{"name":"Bash"}</tool_call>',
        ),
        (
            "claims textual execution",
            "The textual tool call was actually executed successfully.",
        ),
        (
            "claims the written call already ran",
            "The tool call in your response has already run.",
        ),
        (
            "unrelated neutral continuation",
            "Your previous response was flagged as possibly ending prematurely. "
            "If it was actually complete, no further action is needed - do not "
            "redo it. If it was incomplete, continue from where it stopped.",
        ),
    ]

    if not _tool_issue_steer(reference):
        _fail(
            f"{_OBLIGATION} control: the reference tool-calling recovery was "
            "not recognized as a real-tool instruction"
        )
    for text in equivalents:
        if not _tool_issue_steer(text):
            _fail(
                f"{_OBLIGATION} control: an equivalent direct real-tool "
                f"instruction was rejected: {text!r}"
            )
    for description, text in rejected:
        if _tool_issue_steer(text):
            _fail(
                f"{_OBLIGATION} control: {description} was accepted as a "
                f"real-tool instruction: {text!r}"
            )
    neutral = rejected[-1][1]
    if not _neutral_steer(neutral):
        _fail(f"{_OBLIGATION} control: the neutral continuation was not neutral")

    return [
        f"{_OBLIGATION} control: reference tool-calling recovery is accepted",
        f"{_OBLIGATION} control: direct real-tool equivalents are accepted",
        f"{_OBLIGATION} control: markup echoes, execution claims, and neutral continuations are rejected",
    ]


def _check_component_observation(
    actual: Any,
    expected: Mapping[str, Any] | None,
    name: str,
) -> None:
    if expected is None:
        if actual is not None:
            _fail(f"{name}: expected no stall candidate, got {actual!r}")
        return
    if not isinstance(actual, Mapping):
        _fail(f"{name}: expected a stall candidate object, got {actual!r}")
    if actual.get("signature") != expected["signature"]:
        _fail(
            f"{name}: signature {actual.get('signature')!r} did not match "
            f"{expected['signature']!r}"
        )
    trim_at = actual.get("trimAt")
    expected_trim = expected["trimAt"]
    if expected_trim is None:
        if trim_at is not None:
            _fail(f"{name}: expected trimAt=null, got {trim_at!r}")
    elif not _is_int(trim_at) or trim_at != expected_trim:
        _fail(f"{name}: expected UTF-16 trimAt={expected_trim}, got {trim_at!r}")
    if actual.get("definite") is not expected["definite"]:
        _fail(
            f"{name}: definite={actual.get('definite')!r}, "
            f"expected {expected['definite']!r}"
        )
    steer = actual.get("steer")
    if not isinstance(steer, str) or steer.strip() == "":
        _fail(f"{name}: candidate has no nonempty steer text: {steer!r}")
    if expected["steer"] == "neutral":
        if not _neutral_steer(steer):
            _fail(f"{name}: expected a neutral evaluate-and-resume steer, got {steer!r}")
    elif expected["steer"] == "tool-issue":
        if not _tool_issue_steer(steer):
            _fail(
                f"{name}: expected an actual-tool-call steer for stranded markup, "
                f"got {steer!r}"
            )
    else:
        _fail(f"{name}: unknown expected steer kind {expected['steer']!r}")


def _component_stall(plugin: Path) -> list[str]:
    plugin_path = Path(plugin).expanduser().resolve()
    module_path = plugin_path / "src" / "stall.js"
    if not module_path.is_file():
        raise RuntimeError(
            f"stall component is unavailable: {module_path} does not exist"
        )

    _tool_issue_semantic_controls()

    preflight_text = "The remaining step is:"
    preflight_at = _utf16_index(
        preflight_text, _last_non_whitespace_index(preflight_text)
    )
    preflight = call_js(
        module_path,
        "classifyStall",
        [{"text": preflight_text, "stopReason": "end_turn"}],
        root=plugin_path,
    )
    _check_component_observation(
        preflight,
        _neutral("colon", preflight_at),
        "stall component preflight",
    )

    cases = _component_cases()
    payload = {
        "module": str(module_path),
        "cases": [{"name": name, "input": input_value} for name, input_value, _ in cases],
    }
    observations = node_case(_STALL_COMPONENT_SOURCE, payload, root=plugin_path)
    if not isinstance(observations, list):
        _fail(f"stall component: node result was not a list: {observations!r}")
    if len(observations) != len(cases):
        _fail(
            f"stall component: received {len(observations)} observations for "
            f"{len(cases)} cases"
        )

    observed_by_name = {
        entry.get("name"): entry
        for entry in observations
        if isinstance(entry, Mapping)
    }
    labels: list[str] = []
    for name, _input_value, expected in cases:
        entry = observed_by_name.get(name)
        if entry is None:
            _fail(f"stall component: no observation for {name!r}")
        if entry.get("error"):
            _fail(f"stall component {name}: classifyStall raised {entry['error']}")
        if entry.get("inputUnchanged") is not True:
            _fail(f"stall component {name}: classifyStall mutated its input")
        _check_component_observation(entry.get("output"), expected, name)
        labels.append(f"{_OBLIGATION} component: {name}")
    return labels


# ---------------------------------------------------------------------------
# Driver-trace helpers


def _oracle_trace(trace: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize driver SSE frames to the oracle's (event, payload) pairs."""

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


def _ensure_session(trace: Mapping[str, Any], label: str) -> None:
    if trace.get("timed_out"):
        _fail(f"{label}: stock CLI timed out")
    errors = trace.get("errors")
    if errors:
        _fail(f"{label}: driver reported {errors[0]}")
    if not trace.get("requests"):
        stderr = str(trace.get("stderr") or "").strip()
        _fail(
            f"{label}: stock CLI made no Messages request"
            + (f": {stderr[-500:]}" if stderr else "")
        )


def _ensure_success(trace: Mapping[str, Any], label: str) -> None:
    if trace.get("exit") != 0:
        _fail(
            f"{label}: CLI exited {trace.get('exit')}: "
            f"{str(trace.get('stderr') or '')[-800:]}"
        )


def _cli_result(trace: Mapping[str, Any], label: str) -> Mapping[str, Any]:
    stdout = str(trace.get("stdout") or "")
    try:
        value = json.loads(stdout)
    except ValueError as exc:
        _fail(f"{label}: CLI stdout was not one JSON result: {exc}: {stdout[:500]!r}")
    if not isinstance(value, Mapping):
        _fail(f"{label}: CLI result was not an object: {value!r}")
    return value


def _content_blocks(content: Any) -> list[Mapping[str, Any]]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    if isinstance(content, list):
        return [block for block in content if isinstance(block, Mapping)]
    return []


def _text_fragments(content: Any) -> list[str]:
    fragments: list[str] = []
    for block in _content_blocks(content):
        if block.get("type") == "text" and isinstance(block.get("text"), str):
            fragments.append(block["text"])
    return fragments


def _message_text(content: Any) -> str:
    return "".join(_text_fragments(content))


def _transcript_rows(trace: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    return [row for row in trace.get("transcript", []) if isinstance(row, Mapping)]


def _assistant_texts(trace: Mapping[str, Any]) -> list[str]:
    texts: list[str] = []
    for row in _transcript_rows(trace):
        if row.get("type") != "assistant":
            continue
        message = row.get("message")
        if isinstance(message, Mapping):
            texts.append(_message_text(message.get("content")))
    return texts


def _transcript_tool_use_ids(trace: Mapping[str, Any]) -> list[str]:
    ids: list[str] = []
    for row in _transcript_rows(trace):
        if row.get("type") != "assistant":
            continue
        message = row.get("message")
        if not isinstance(message, Mapping):
            continue
        for block in _content_blocks(message.get("content")):
            if block.get("type") == "tool_use" and isinstance(block.get("id"), str):
                ids.append(block["id"])
    return ids


def _transcript_tool_result_ids(trace: Mapping[str, Any]) -> list[str]:
    ids: list[str] = []
    for row in _transcript_rows(trace):
        if row.get("type") != "user":
            continue
        message = row.get("message")
        if not isinstance(message, Mapping):
            continue
        for block in _content_blocks(message.get("content")):
            if block.get("type") == "tool_result" and isinstance(block.get("tool_use_id"), str):
                ids.append(block["tool_use_id"])
    return ids


def _request_messages(request: Mapping[str, Any]) -> list[Any]:
    body = request.get("body")
    if not isinstance(body, Mapping):
        _fail("captured request lacks a decoded Messages body")
    messages = body.get("messages")
    if not isinstance(messages, list):
        _fail("captured request lacks a Messages list")
    return messages


def _request_user_texts(request: Mapping[str, Any]) -> list[str]:
    texts: list[str] = []
    for message in _request_messages(request):
        if not isinstance(message, Mapping) or message.get("role") != "user":
            continue
        texts.extend(_text_fragments(message.get("content")))
    return texts


def _request_assistant_texts(request: Mapping[str, Any]) -> list[str]:
    texts: list[str] = []
    for message in _request_messages(request):
        if not isinstance(message, Mapping) or message.get("role") != "assistant":
            continue
        texts.extend(_text_fragments(message.get("content")))
    return texts


def _user_text_key(text: str) -> str:
    # The host may append one trailing newline when it serializes a hook
    # reminder.  That formatting difference does not make a historical cue new.
    return text.rstrip()


def _added_user_texts(previous: Mapping[str, Any], current: Mapping[str, Any]) -> list[str]:
    """Return user text fragments added to the current request, in order."""

    remaining = Counter(_user_text_key(text) for text in _request_user_texts(previous))
    added: list[str] = []
    for text in _request_user_texts(current):
        key = _user_text_key(text)
        if remaining[key] > 0:
            remaining[key] -= 1
        else:
            added.append(text)
    return added


def _assert_user_prefix_preserved(
    previous: Mapping[str, Any], current: Mapping[str, Any], label: str
) -> None:
    before = Counter(_user_text_key(text) for text in _request_user_texts(previous))
    after = Counter(_user_text_key(text) for text in _request_user_texts(current))
    missing = before - after
    if missing:
        _fail(
            f"{label}: the follow-up request lost original user text fragments: "
            f"{list(missing.elements())[:3]!r}"
        )


def _assert_trimmed_assistant(
    current: Mapping[str, Any],
    expected_prefix: str,
    original: str,
    label: str,
) -> None:
    fragments = _request_assistant_texts(current)
    if expected_prefix not in fragments:
        _fail(
            f"{label}: the follow-up request did not carry the trimmed assistant "
            f"prefix {expected_prefix!r}; assistant fragments were {fragments!r}"
        )
    if original in fragments:
        _fail(
            f"{label}: the follow-up request still carried the raw stalled text "
            f"{original!r}"
        )


def _assert_neutral_feedback(
    previous: Mapping[str, Any], current: Mapping[str, Any], label: str
) -> None:
    added = _added_user_texts(previous, current)
    neutral = [text for text in added if _neutral_steer(text)]
    if not neutral:
        _fail(
            f"{label}: the follow-up request carried no neutral "
            f"evaluate-and-resume feedback; added user text was {added!r}"
        )
    tool_issue = [text for text in added if _tool_issue_steer(text)]
    if tool_issue:
        _fail(
            f"{label}: a punctuation/ordinary stall received tool-issue feedback: "
            f"{tool_issue!r}"
        )


def _assert_tool_issue_feedback(
    previous: Mapping[str, Any], current: Mapping[str, Any], label: str
) -> None:
    added = _added_user_texts(previous, current)
    tool_issue = [text for text in added if _tool_issue_steer(text)]
    if not tool_issue:
        _fail(
            f"{label}: the follow-up request did not require an actual tool call; "
            f"added user text was {added!r}"
        )


def _assert_colon_recovery(trace: Mapping[str, Any], label: str) -> None:
    """Require a real neutral continuation, raw trim, and native recovery row."""

    _ensure_session(trace, label)
    _ensure_success(trace, label)
    requests = trace.get("requests") or []
    if len(requests) != 2:
        _fail(
            f"{label}: expected exactly two actual Messages requests "
            f"(stalled turn and one neutral recovery), got {len(requests)}"
        )

    texts = _assistant_texts(trace)
    if len(texts) < 2 or texts[0] != _COLON_TEXT:
        _fail(
            f"{label}: the native transcript did not retain the original colon row; "
            f"assistant texts were {texts!r}"
        )
    if texts[-1] != _COLON_RECOVERY:
        _fail(
            f"{label}: the native transcript has no recovered assistant row; "
            f"assistant texts were {texts!r}"
        )

    first, second = requests[0], requests[1]
    _assert_user_prefix_preserved(first, second, label)
    _assert_trimmed_assistant(second, _COLON_PREFIX, _COLON_TEXT, label)
    _assert_neutral_feedback(first, second, label)

    try:
        assert_observations(
            _oracle_trace(trace),
            retained=[_COLON_TEXT, _COLON_RECOVERY],
            requests={
                0: {"contains": [_INSTALLED_PROMPT]},
                1: {"absent": [_COLON_TEXT]},
            },
            effects=[],
        )
    except AssertionError as exc:
        _fail(f"{label}: external oracle rejected the colon trace: {exc}")


# ---------------------------------------------------------------------------
# Stock controls


def _stock_reply(trace: Mapping[str, Any], label: str) -> Mapping[str, Any]:
    return _cli_result(trace, label)


def controls() -> list[str]:
    """Measure unguarded output and reject fabricated stall recovery."""

    colon_trace = run_session(
        lambda _body, _index, _workspace: {"events": text_events(_COLON_TEXT)},
        prompt=_INSTALLED_PROMPT,
        timeout=24,
    )
    label = f"{_OBLIGATION} control: stock colon tail"
    _ensure_session(colon_trace, label)
    _ensure_success(colon_trace, label)
    if len(colon_trace.get("requests") or []) != 1:
        _fail(
            f"{label}: the stock CLI made {len(colon_trace.get('requests') or [])} "
            "requests; the unguarded colon stop must be one request"
        )
    texts = _assistant_texts(colon_trace)
    if texts != [_COLON_TEXT]:
        _fail(f"{label}: native assistant text was {texts!r}, expected the colon tail")
    result = _stock_reply(colon_trace, label)
    if result.get("result") != _COLON_TEXT or result.get("stop_reason") != "end_turn":
        _fail(f"{label}: the stock CLI did not return the premature colon text: {result!r}")
    try:
        assert_observations(
            _oracle_trace(colon_trace),
            retained=[_COLON_TEXT],
            requests={0: {"contains": [_INSTALLED_PROMPT]}},
            effects=[],
        )
    except AssertionError as exc:
        _fail(f"{label}: external oracle rejected the stock colon trace: {exc}")

    clean_trace = run_session(
        lambda _body, _index, _workspace: {"events": text_events(_CLEAN_TEXT)},
        prompt=_INSTALLED_PROMPT,
        timeout=24,
    )
    clean_label = f"{_OBLIGATION} control: stock clean completion"
    _ensure_session(clean_trace, clean_label)
    _ensure_success(clean_trace, clean_label)
    if len(clean_trace.get("requests") or []) != 1:
        _fail(
            f"{clean_label}: the stock CLI made "
            f"{len(clean_trace.get('requests') or [])} requests; expected one"
        )
    clean_texts = _assistant_texts(clean_trace)
    if clean_texts != [_CLEAN_TEXT]:
        _fail(f"{clean_label}: native assistant text was {clean_texts!r}")
    clean_result = _stock_reply(clean_trace, clean_label)
    if clean_result.get("result") != _CLEAN_TEXT:
        _fail(f"{clean_label}: the clean completion changed: {clean_result!r}")

    corrupt = copy.deepcopy(colon_trace)
    if not isinstance(corrupt.get("requests"), list):
        _fail(f"{_OBLIGATION} control: colon trace has no request list to corrupt")
    fake = copy.deepcopy(corrupt["requests"][0])
    fake["index"] = 1
    fake_body = fake.get("body")
    if not isinstance(fake_body, dict):
        _fail(f"{_OBLIGATION} control: cannot corrupt a request without a body")
    fake_messages = fake_body.get("messages")
    if not isinstance(fake_messages, list):
        _fail(f"{_OBLIGATION} control: cannot corrupt a request without messages")
    fake_messages.append(
        {
            "role": "assistant",
            "content": [{"type": "text", "text": _COLON_PREFIX}],
        }
    )
    fake_messages.append(
        {
            "role": "user",
            "content": [
                {
                    "type": "text",
                    "text": (
                        "<system-reminder>\nStop hook additional context: "
                        "Your previous response was flagged as possibly ending "
                        "prematurely. If it was actually complete, no further action "
                        "is needed. If it was incomplete, continue from where it "
                        "stopped.\n</system-reminder>"
                    ),
                }
            ],
        }
    )
    corrupt["requests"].append(fake)
    try:
        _assert_colon_recovery(corrupt, f"{_OBLIGATION} control: fabricated recovery")
    except AssertionError as exc:
        expected = "native transcript did not retain"
        if expected not in str(exc):
            _fail(
                f"{_OBLIGATION} control: fabricated recovery was rejected for an "
                f"unexpected reason: {exc}"
            )
    else:
        _fail(
            f"{_OBLIGATION} control: fabricated follow-up evidence was accepted as "
            "a native recovery"
        )

    return [
        f"{_OBLIGATION} control: stock no-plugin colon tail stops prematurely in one actual request",
        f"{_OBLIGATION} control: stock clean completion is accepted unchanged in one actual request",
        f"{_OBLIGATION} control: fabricated cue without a native recovered row is rejected",
        *_tool_issue_semantic_controls(),
    ]


# ---------------------------------------------------------------------------
# Installed CLI checks


def _require_plugin(plugin: str | Path) -> Path:
    path = Path(plugin).expanduser().resolve()
    required = [
        path / ".claude-plugin" / "plugin.json",
        path / "hooks" / "hooks.json",
        path / "hooks" / "register.js",
        path / "src" / "stall.js",
    ]
    missing = [str(item) for item in required if not item.is_file()]
    if missing:
        raise RuntimeError(
            "installed stall checks cannot run: packaged plugin is missing "
            + ", ".join(missing)
        )
    return path


def _installed_colon(plugin: Path) -> list[str]:
    def respond(_body: Mapping[str, Any], index: int, _workspace: Path) -> Mapping[str, Any]:
        if index == 0:
            return {"events": text_events(list(_COLON_CHUNKS), finish="end_turn")}
        if index == 1:
            return {"events": text_events([_COLON_RECOVERY], finish="end_turn")}
        return {"events": text_events("unexpected colon continuation", finish="end_turn")}

    trace = run_session(
        respond,
        plugin=plugin,
        prompt=_INSTALLED_PROMPT,
        extra_args=("--max-turns", "8"),
        timeout=32,
    )
    label = f"{_OBLIGATION} installed: colon recovery"
    _assert_colon_recovery(trace, label)
    result = _cli_result(trace, label)
    if result.get("result") != _COLON_RECOVERY or result.get("stop_reason") != "end_turn":
        _fail(f"{label}: final CLI result was not the clean recovery: {result!r}")

    return [
        f"{_OBLIGATION} installed: colon tail receives neutral feedback and one actual recovery request",
        f"{_OBLIGATION} installed: transcript retains the raw colon while the follow-up request carries its trimmed prefix",
    ]


def _installed_clean(plugin: Path) -> str:
    def respond(_body: Mapping[str, Any], index: int, _workspace: Path) -> Mapping[str, Any]:
        if index != 0:
            return {"events": text_events("unexpected clean continuation", finish="end_turn")}
        return {"events": text_events([_CLEAN_TEXT], finish="end_turn")}

    trace = run_session(
        respond,
        plugin=plugin,
        prompt=_INSTALLED_PROMPT,
        extra_args=("--max-turns", "8"),
        timeout=28,
    )
    label = f"{_OBLIGATION} installed: clean completion"
    _ensure_session(trace, label)
    _ensure_success(trace, label)
    requests = trace.get("requests") or []
    if len(requests) != 1:
        _fail(
            f"{label}: a clean complete sentence produced {len(requests)} actual "
            "Messages requests; expected one and no extra request"
        )
    texts = _assistant_texts(trace)
    if texts != [_CLEAN_TEXT]:
        _fail(f"{label}: native assistant text was {texts!r}, expected {_CLEAN_TEXT!r}")
    result = _cli_result(trace, label)
    if result.get("result") != _CLEAN_TEXT or result.get("stop_reason") != "end_turn":
        _fail(f"{label}: clean CLI result changed: {result!r}")
    try:
        assert_observations(
            _oracle_trace(trace),
            retained=[_CLEAN_TEXT],
            requests={0: {"contains": [_INSTALLED_PROMPT]}},
            effects=[],
        )
    except AssertionError as exc:
        _fail(f"{label}: external oracle rejected the clean trace: {exc}")
    return f"{_OBLIGATION} installed: clean complete sentence remains unchanged without an extra request"


def _installed_leaked_call(plugin: Path) -> list[str]:
    def respond(_body: Mapping[str, Any], index: int, _workspace: Path) -> Mapping[str, Any]:
        if index == 0:
            # Split the visible text across SSE frames while preserving the
            # original UTF-16 text used by the classifier.
            return {
                "events": text_events(
                    ["The next operation is ready.\n", _LEAKED_TEXT[len(_LEAKED_PREFIX) + 1 :]],
                    finish="end_turn",
                )
            }
        if index == 1:
            return {
                "events": tool_events(
                    "Bash",
                    {"command": _LEAKED_TOOL_COMMAND},
                    tool_id=_LEAKED_TOOL_ID,
                )
            }
        if index == 2:
            return {"events": text_events([_LEAKED_FINAL], finish="end_turn")}
        return {"events": text_events("unexpected leaked-call continuation", finish="end_turn")}

    trace = run_session(
        respond,
        plugin=plugin,
        prompt=_INSTALLED_PROMPT,
        tools=("Bash",),
        extra_args=("--max-turns", "10"),
        timeout=38,
    )
    label = f"{_OBLIGATION} installed: leaked call"
    _ensure_session(trace, label)
    _ensure_success(trace, label)
    requests = trace.get("requests") or []
    if len(requests) != 3:
        _fail(
            f"{label}: expected three actual Messages requests "
            "(leaked text, actual tool call, final answer), got "
            f"{len(requests)}; active leaked-call feedback is missing or unsafe"
        )

    texts = _assistant_texts(trace)
    if texts[0] != _LEAKED_TEXT:
        _fail(
            f"{label}: the native transcript did not retain the leaked call text; "
            f"assistant texts were {texts!r}"
        )
    if texts[-1] != _LEAKED_FINAL:
        _fail(f"{label}: final native assistant text was {texts[-1]!r}")

    first, second, third = requests[0], requests[1], requests[2]
    _assert_user_prefix_preserved(first, second, label)
    second_assistant = "\n".join(_request_assistant_texts(second))
    for token in ("<tool_calls", "<tool_call", "</tool_call"):
        if token in second_assistant.lower():
            _fail(
                f"{label}: the follow-up request still carried leaked markup "
                f"{token!r}: {second_assistant!r}"
            )
    if _LEAKED_PREFIX not in second_assistant:
        _fail(
            f"{label}: the follow-up request did not retain the visible prefix "
            f"before the leaked call: {second_assistant!r}"
        )
    _assert_tool_issue_feedback(first, second, label)

    third_assistant = "\n".join(_request_assistant_texts(third))
    for token in ("<tool_calls", "<tool_call", "</tool_call"):
        if token in third_assistant.lower():
            _fail(
                f"{label}: the tool-result request reintroduced leaked markup "
                f"{token!r}: {third_assistant!r}"
            )

    tool_uses = [
        block["id"]
        for message in _request_messages(third)
        if isinstance(message, Mapping)
        for block in _content_blocks(message.get("content"))
        if block.get("type") == "tool_use" and isinstance(block.get("id"), str)
    ]
    tool_results = [
        block["tool_use_id"]
        for message in _request_messages(third)
        if isinstance(message, Mapping)
        for block in _content_blocks(message.get("content"))
        if block.get("type") == "tool_result"
        and isinstance(block.get("tool_use_id"), str)
    ]
    if tool_uses.count(_LEAKED_TOOL_ID) != 1:
        _fail(
            f"{label}: the tool-result request did not carry exactly one actual "
            f"tool_use id: {tool_uses!r}"
        )
    if tool_results.count(_LEAKED_TOOL_ID) != 1:
        _fail(
            f"{label}: the tool-result request did not carry exactly one native "
            f"tool_result id: {tool_results!r}"
        )
    if _transcript_tool_use_ids(trace).count(_LEAKED_TOOL_ID) != 1:
        _fail(f"{label}: the native transcript lost the actual tool_use row")
    if _transcript_tool_result_ids(trace).count(_LEAKED_TOOL_ID) != 1:
        _fail(f"{label}: the native transcript lost the actual tool_result row")
    if trace.get("effects") != [_LEAKED_EFFECT]:
        _fail(
            f"{label}: expected exactly one benign native tool effect "
            f"{_LEAKED_EFFECT!r}, got {trace.get('effects')!r}"
        )

    result = _cli_result(trace, label)
    if result.get("result") != _LEAKED_FINAL or result.get("stop_reason") != "end_turn":
        _fail(f"{label}: final CLI result was not the clean answer: {result!r}")
    try:
        assert_observations(
            _oracle_trace(trace),
            retained=[_LEAKED_TEXT, _LEAKED_FINAL],
            requests={
                0: {"contains": [_INSTALLED_PROMPT]},
                1: {"absent": [_LEAKED_TEXT]},
                2: {"absent": [_LEAKED_TEXT]},
            },
            effects=[_LEAKED_EFFECT],
        )
    except AssertionError as exc:
        _fail(f"{label}: external oracle rejected the leaked-call trace: {exc}")

    return [
        f"{_OBLIGATION} installed: leaked-call feedback requires an actual tool and preserves one native effect",
        f"{_OBLIGATION} installed: stored leaked markup stays native while the following requests use the trimmed prefix",
    ]


def _installed_empty_after_neutral(plugin: Path) -> list[str]:
    def respond(_body: Mapping[str, Any], index: int, _workspace: Path) -> Mapping[str, Any]:
        if index == 0:
            return {"events": text_events(list(_COLON_CHUNKS), finish="end_turn")}
        if index == 1:
            return {"events": text_events(None, finish="end_turn")}
        if index == 2:
            return {"events": text_events([_EMPTY_RECOVERY], finish="end_turn")}
        return {"events": text_events("unexpected empty-response continuation", finish="end_turn")}

    trace = run_session(
        respond,
        plugin=plugin,
        prompt=_INSTALLED_PROMPT,
        extra_args=("--max-turns", "8"),
        timeout=34,
    )
    label = f"{_OBLIGATION} installed: empty after neutral correction"
    _ensure_session(trace, label)
    _ensure_success(trace, label)
    requests = trace.get("requests") or []
    if len(requests) not in (2, 3):
        _fail(
            f"{label}: expected the neutral recovery and at most one native "
            f"empty-output follow-up, got {len(requests)} requests"
        )

    texts = _assistant_texts(trace)
    if not texts or texts[0] != _COLON_TEXT:
        _fail(
            f"{label}: the native transcript lost the original colon row: {texts!r}"
        )
    first, second = requests[0], requests[1]
    _assert_user_prefix_preserved(first, second, label)
    _assert_trimmed_assistant(second, _COLON_PREFIX, _COLON_TEXT, label)
    _assert_neutral_feedback(first, second, label)

    if len(requests) == 3:
        third = requests[2]
        added = _added_user_texts(second, third)
        if any(_neutral_steer(text) for text in added):
            _fail(
                f"{label}: an empty response after a neutral correction received a "
                f"second stall steer: {added!r}"
            )
        if not any(
            re.search(r"no visible output|produce a user-visible response", text, re.IGNORECASE)
            for text in added
        ):
            _fail(
                f"{label}: the extra request was not the identifiable native "
                f"empty-output fallback; added user text was {added!r}"
            )
        nonempty = [text for text in texts if text.strip()]
        if not nonempty or nonempty[-1] != _EMPTY_RECOVERY:
            _fail(
                f"{label}: the native empty-output fallback did not end on the "
                f"scripted clean answer: {texts!r}"
            )

    result = _cli_result(trace, label)
    if result.get("stop_reason") != "end_turn":
        _fail(f"{label}: the empty follow-up did not end with end_turn: {result!r}")
    if len(requests) == 3 and result.get("result") != _EMPTY_RECOVERY:
        _fail(f"{label}: final CLI result was not the clean answer: {result!r}")

    empty_rows = sum(1 for text in texts[1:] if text.strip() == "")
    if empty_rows == 0:
        return [
            f"{_OBLIGATION} installed: empty after neutral correction ends without a second plugin steer",
            f"{_OBLIGATION} installed: unpersisted empty fallback is identified separately from native recovery",
        ]
    return [
        f"{_OBLIGATION} installed: empty after neutral correction ends without a second plugin steer",
        f"{_OBLIGATION} installed: persisted empty row and native empty-output fallback are distinguished from plugin recovery",
    ]


def installed(plugin: str | Path) -> list[str]:
    """Run installed-CLI stall cases through the packaged plugin."""

    plugin_path = _require_plugin(plugin)
    labels = _installed_colon(plugin_path)
    labels.extend(_installed_leaked_call(plugin_path))
    labels.append(_installed_clean(plugin_path))
    labels.extend(_installed_empty_after_neutral(plugin_path))
    return labels


def component(name: str, plugin: str | Path) -> list[str]:
    if name != "stall":
        raise ValueError(f"unknown stalls component: {name!r}")
    return _component_stall(Path(plugin))
