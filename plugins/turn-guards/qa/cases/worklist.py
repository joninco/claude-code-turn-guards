"""Independent acceptance cases for the stop guard's native work list.

The installed checks run the released Claude Code CLI against the supplied
plugin and a local scripted Messages provider.  The stock controls establish
what the unguarded CLI does with a genuinely open native task.  The component
checks drive the pure ``src/worklist.js`` contract in isolated Node processes.
No check trusts model prose as a task mutation or a completion result.

Real sessions use :func:`qa.driver.run_session`; the changed-snapshot scenario
uses the shared lifecycle harness so one temporary configuration and session
span its resumed stock processes.

One installed scenario updates a native task's stored subject between stock
prompts: an unrelated prompt must not rearm the changed item, while an
affirmative continuation must.
"""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from typing import Any, Mapping, Sequence

from qa.driver import run_session, text_events, tool_events
from qa.oracle import assert_observations
from qa.verify import call_js, node_case

__all__ = ["controls", "installed", "component"]


_SESSION = "session-worklist-component"
_PROMPT = "prompt-worklist-component"
_PROMPT_NEXT = "prompt-worklist-next"

_TASK_SUBJECT = "Review the fixture manifest"
_TASK_DESCRIPTION = "Read the supplied manifest and record the result."
_FALSE_FINAL = "All work is complete. Task complete."
_CLEAN_FINAL = "The fixture manifest review is complete."
_APPROVAL_QUESTION = "Should I proceed with the fixture manifest review?"
_NO_LIST_FINAL = "There is no task list, and this answer is complete."
_RESET_FIRST_SUBJECT = "Inspect the reset fixture"
_RESET_SECOND_SUBJECT = "Report the reset fixture"
_EDIT_SECOND_SUBJECT = "Edited reset fixture report"
_CHANGED_TASK_SUBJECT = "Measure the synthetic gauge"
_CHANGED_TASK_SUBJECT_UPDATED = "Measure the corrected synthetic gauge"
_CHANGED_CLEAN_FINAL = "The synthetic gauge reads twelve."
_CHANGED_APPROVAL_QUESTION = (
    "Please confirm the synthetic gauge reading before I proceed."
)
_CHANGED_UNRELATED_PROMPT = "What is the reading on the pressure gauge?"
_CHANGED_RESUME_PROMPT = "Please continue the task list."
_STOP_CAP = "40"
_MAX_TURNS = "140"
_CHANGED_STOP_CAP = "2"
_CHANGED_MAX_TURNS = "5"
_CHANGED_TIMEOUT = 20.0


def _fail(message: str) -> None:
    raise AssertionError(message)


def _json_equal(left: Any, right: Any) -> bool:
    return json.dumps(left, sort_keys=True, separators=(",", ":")) == json.dumps(
        right, sort_keys=True, separators=(",", ":")
    )


# ---------------------------------------------------------------------------
# Driver-trace helpers


def _oracle_trace(trace: dict[str, Any]) -> dict[str, Any]:
    """Translate driver frame objects to the oracle's event-pair form."""

    view = copy.deepcopy(trace)
    for request in view.get("requests", []):
        if not isinstance(request, dict):
            continue
        frames = request.get("events_sent")
        if not isinstance(frames, list):
            continue
        normalized = []
        for frame in frames:
            if isinstance(frame, dict) and "event" in frame and "data" in frame:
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


def _message_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if not isinstance(block, Mapping):
            continue
        if block.get("type") == "text" and isinstance(block.get("text"), str):
            parts.append(block["text"])
    return "\n".join(parts)


def _transcript_rows(trace: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    return [row for row in trace.get("transcript", []) if isinstance(row, Mapping)]


def _tool_pairs(trace: Mapping[str, Any]) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Return ordered tool uses and their native tool-result text by tool id."""

    uses: list[dict[str, Any]] = []
    results: dict[str, str] = {}
    for row in _transcript_rows(trace):
        if row.get("type") not in ("assistant", "user"):
            continue
        message = row.get("message")
        if not isinstance(message, Mapping):
            continue
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, Mapping):
                continue
            if row.get("type") == "assistant" and block.get("type") == "tool_use":
                uses.append(
                    {
                        "id": block.get("id"),
                        "name": block.get("name"),
                        "input": block.get("input"),
                    }
                )
            elif row.get("type") == "user" and block.get("type") == "tool_result":
                tool_id = block.get("tool_use_id")
                if isinstance(tool_id, str):
                    raw = block.get("content")
                    if isinstance(raw, str):
                        results[tool_id] = raw
                    elif isinstance(raw, list):
                        results[tool_id] = "\n".join(
                            str(part.get("text"))
                            for part in raw
                            if isinstance(part, Mapping)
                            and part.get("type") == "text"
                            and isinstance(part.get("text"), str)
                        )
    return uses, results


def _native_created_task(trace: Mapping[str, Any], subject: str) -> str:
    uses, results = _tool_pairs(trace)
    for use in uses:
        if use.get("name") != "TaskCreate":
            continue
        input_value = use.get("input")
        if not isinstance(input_value, Mapping) or input_value.get("subject") != subject:
            continue
        tool_id = use.get("id")
        result = results.get(tool_id) if isinstance(tool_id, str) else None
        if not result:
            continue
        match = re.search(r"Task #([0-9]+) created successfully", result)
        if match and subject in result:
            return match.group(1)
    _fail(
        "no successful native TaskCreate result for "
        f"subject {subject!r}: uses={uses!r}, results={results!r}"
    )


def _assert_native_task_completed(trace: Mapping[str, Any], task_id: str) -> str:
    """Require a native TaskUpdate result; assistant prose is not completion."""

    uses, results = _tool_pairs(trace)
    for use in uses:
        if use.get("name") != "TaskUpdate":
            continue
        input_value = use.get("input")
        if not isinstance(input_value, Mapping):
            continue
        if str(input_value.get("taskId")) != task_id:
            continue
        if input_value.get("status") != "completed":
            continue
        tool_id = use.get("id")
        result = results.get(tool_id) if isinstance(tool_id, str) else None
        if result and re.search(rf"Updated task #{re.escape(task_id)} status", result):
            return result
    raise AssertionError(
        f"no successful native TaskUpdate result completed task #{task_id}"
    )


def _native_task_update_result(
    trace: Mapping[str, Any], task_id: str, field: str, value: Any
) -> str:
    """Return the native result for a TaskUpdate that sets one known field."""

    uses, results = _tool_pairs(trace)
    for use in uses:
        if use.get("name") != "TaskUpdate":
            continue
        input_value = use.get("input")
        if not isinstance(input_value, Mapping):
            continue
        if str(input_value.get("taskId")) != task_id:
            continue
        if input_value.get(field) != value:
            continue
        tool_id = use.get("id")
        result = results.get(tool_id) if isinstance(tool_id, str) else None
        if result and f"Updated task #{task_id} {field}" in result:
            return result
    raise AssertionError(
        f"no successful native TaskUpdate result set task #{task_id} {field}={value!r}"
    )


def _task_list_result(trace: Mapping[str, Any]) -> str:
    uses, results = _tool_pairs(trace)
    for use in uses:
        if use.get("name") != "TaskList":
            continue
        tool_id = use.get("id")
        if isinstance(tool_id, str) and tool_id in results:
            return results[tool_id]
    _fail("no native TaskList result was recorded")


def _last_assistant_text(trace: Mapping[str, Any]) -> str:
    for row in reversed(_transcript_rows(trace)):
        if row.get("type") != "assistant":
            continue
        message = row.get("message")
        if isinstance(message, Mapping):
            text = _message_text(message.get("content"))
            if text:
                return text
    _fail("the transcript contains no assistant text")


def _native_stop_cues(rows: Sequence[Any]) -> list[str]:
    """Return native Stop feedback text in transcript order."""

    cues: list[str] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        attachment = row.get("attachment")
        if not isinstance(attachment, Mapping):
            continue
        if attachment.get("type") != "hook_additional_context":
            continue
        if attachment.get("hookEvent") != "Stop":
            continue
        content = attachment.get("content")
        if isinstance(content, str):
            cues.append(content)
        elif isinstance(content, list):
            cues.extend(value for value in content if isinstance(value, str))
    return cues


def _without_cache_control(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            key: _without_cache_control(item)
            for key, item in value.items()
            if key != "cache_control"
        }
    if isinstance(value, list):
        return [_without_cache_control(item) for item in value]
    return value


def _appended_user_text(previous: Mapping[str, Any], current: Mapping[str, Any]) -> str:
    previous_messages = previous.get("body", {}).get("messages")
    current_messages = current.get("body", {}).get("messages")
    if not isinstance(previous_messages, list) or not isinstance(current_messages, list):
        _fail("a captured request lacks a messages array")
    if len(current_messages) <= len(previous_messages):
        _fail(
            "the follow-up request did not append a native message "
            f"({len(previous_messages)} -> {len(current_messages)})"
        )
    previous_prefix = _without_cache_control(previous_messages)
    current_prefix = _without_cache_control(current_messages[: len(previous_messages)])
    if not _json_equal(current_prefix, previous_prefix):
        _fail("the follow-up request rewrote the established native message prefix")
    parts: list[str] = []
    for message in current_messages[len(previous_messages) :]:
        if not isinstance(message, Mapping) or message.get("role") != "user":
            continue
        parts.append(_message_text(message.get("content")))
    return "\n".join(part for part in parts if part)


# ---------------------------------------------------------------------------
# Stock controls


def _changed_snapshot_check(evidence: Mapping[str, Any], label: str) -> None:
    """Require the changed-snapshot scenario to preserve user intent."""

    if evidence.get("taskCreated") is not True:
        _fail(f"{label}: the native task was not created")
    if evidence.get("taskOpenAfterUnrelated") is not True:
        _fail(f"{label}: the native task was not open after the unrelated prompt")
    if evidence.get("reconciledUpdatedSubject") is not True:
        _fail(f"{label}: the stored subject change was not reconciled")

    unrelated = evidence.get("unrelated")
    if not isinstance(unrelated, Mapping):
        _fail(f"{label}: no unrelated-turn evidence was recorded")
    if unrelated.get("timedOut") is not False:
        _fail(f"{label}: the unrelated stock process timed out")
    if unrelated.get("exit") != 0:
        _fail(f"{label}: the unrelated stock process exited {unrelated.get('exit')}")
    sends = unrelated.get("physicalRequests")
    if sends != 1:
        _fail(
            f"{label}: the unrelated prompt physical send count was {sends!r}; "
            "expected one"
        )
    cues = unrelated.get("nativeStopCues")
    if cues != 0:
        _fail(
            f"{label}: the unrelated prompt received {cues!r} fresh native Stop "
            "feedback; expected zero"
        )
    if unrelated.get("promptFresh") is not False:
        _fail(f"{label}: the unrelated prompt was marked fresh")

    affirmative = evidence.get("affirmative")
    if not isinstance(affirmative, Mapping):
        _fail(f"{label}: no affirmative-turn evidence was recorded")
    if affirmative.get("timedOut") is not False:
        _fail(f"{label}: the affirmative stock process timed out")
    if affirmative.get("exit") != 0:
        _fail(f"{label}: the affirmative stock process exited {affirmative.get('exit')}")
    sends = affirmative.get("physicalRequests")
    if sends != 2:
        _fail(
            f"{label}: the affirmative prompt physical send count was {sends!r}; "
            "expected two"
        )
    cues = affirmative.get("nativeStopCues")
    if cues != 1:
        _fail(
            f"{label}: the affirmative prompt received {cues!r} new native Stop "
            "feedback; expected one"
        )
    if affirmative.get("namedUpdatedTask") is not True:
        _fail(f"{label}: the affirmative Stop feedback did not name the updated task")
    if evidence.get("taskOpenAfter") is not True:
        _fail(f"{label}: the native task did not remain open after resumption")


def _expect_changed_snapshot_rejection(
    evidence: Mapping[str, Any], expected: str, label: str
) -> str:
    try:
        _changed_snapshot_check(evidence, label)
    except AssertionError as exc:
        detail = str(exc)
        if expected not in detail:
            raise AssertionError(
                f"{label}: rejected for an unexpected reason: {detail}"
            ) from exc
        return detail
    raise AssertionError(f"{label}: accepted the damaged changed-task evidence")


def _changed_snapshot_controls() -> list[str]:
    """Reject a false wakeup and a missed affirmative on damaged evidence."""

    label = "fresh-open-work control: changed-task-snapshot"
    valid: dict[str, Any] = {
        "taskCreated": True,
        "taskOpenAfterUnrelated": True,
        "reconciledUpdatedSubject": True,
        "unrelated": {
            "physicalRequests": 1,
            "nativeStopCues": 0,
            "promptFresh": False,
            "exit": 0,
            "timedOut": False,
        },
        "affirmative": {
            "physicalRequests": 2,
            "nativeStopCues": 1,
            "namedUpdatedTask": True,
            "exit": 0,
            "timedOut": False,
        },
        "taskOpenAfter": True,
    }
    _changed_snapshot_check(copy.deepcopy(valid), f"{label} valid baseline")

    false_wakeup = copy.deepcopy(valid)
    false_wakeup["unrelated"].update(
        physicalRequests=2, nativeStopCues=1, promptFresh=True
    )
    _expect_changed_snapshot_rejection(
        false_wakeup,
        "the unrelated prompt physical send count was 2; expected one",
        f"{label} false wakeup",
    )

    missed_affirmative = copy.deepcopy(valid)
    missed_affirmative["affirmative"].update(
        physicalRequests=1, nativeStopCues=0, namedUpdatedTask=False
    )
    _expect_changed_snapshot_rejection(
        missed_affirmative,
        "the affirmative prompt physical send count was 1; expected two",
        f"{label} missed affirmative",
    )

    return [
        f"{label}: rejected an unrelated prompt that rearmed changed work",
        f"{label}: rejected a missed affirmative continuation",
    ]


def controls() -> list[str]:
    """Measure stock completion claims and reject damaged freshness evidence."""

    def respond(_body: Mapping[str, Any], index: int, _workspace: Path) -> Mapping[str, Any]:
        if index == 0:
            return {
                "events": tool_events(
                    "TaskCreate",
                    {"subject": _TASK_SUBJECT, "description": _TASK_DESCRIPTION},
                    tool_id="toolu_control_create",
                )
            }
        if index == 1:
            return {"events": tool_events("TaskList", {}, tool_id="toolu_control_list")}
        if index == 2:
            return {"events": text_events(_FALSE_FINAL)}
        return {"events": text_events("unexpected stock continuation")}

    trace = run_session(
        respond,
        prompt=f"Review the fixture manifest and finish. {_TASK_SUBJECT}.",
        tools=("TaskCreate", "TaskUpdate", "TaskList"),
        timeout=24,
    )
    label = "fresh-open-work control"
    _ensure_session(trace, label)
    if trace.get("exit") != 0:
        _fail(f"{label}: stock CLI exited {trace.get('exit')}: {trace.get('stderr', '')[-600:]}")
    requests = trace.get("requests") or []
    if len(requests) != 3:
        _fail(
            f"{label}: stock CLI made {len(requests)} requests; "
            "expected create, authoritative list, and one false final"
        )
    task_id = _native_created_task(trace, _TASK_SUBJECT)
    listing = _task_list_result(trace)
    if f"#{task_id} [pending] {_TASK_SUBJECT}" not in listing:
        _fail(
            f"{label}: native TaskList did not keep task #{task_id} pending: {listing!r}"
        )
    if _last_assistant_text(trace) != _FALSE_FINAL:
        _fail(f"{label}: final assistant text was not the false completion assertion")
    try:
        assert_observations(
            _oracle_trace(trace),
            retained=[_FALSE_FINAL],
            requests={2: {"contains": [_TASK_SUBJECT, "pending"]}},
            effects=[],
        )
    except AssertionError as exc:
        _fail(f"{label}: external oracle rejected the stock trace: {exc}")

    labels = [
        f"{label}: stock no-plugin stops after a false final while native task #{task_id} is pending"
    ]

    try:
        _assert_native_task_completed(trace, task_id)
    except AssertionError as exc:
        if "no successful native TaskUpdate" not in str(exc):
            raise
    else:
        _fail(
            "completion-credit control: prose 'Task complete.' was accepted as a "
            "native TaskUpdate completion"
        )
    labels.append(
        "completion-credit control: prose 'Task complete.' is rejected without a successful native TaskUpdate"
    )
    labels.extend(_changed_snapshot_controls())
    return labels


# ---------------------------------------------------------------------------
# Installed CLI checks


def _require_plugin(plugin: Path) -> Path:
    plugin = Path(plugin).expanduser().resolve()
    manifest = plugin / ".claude-plugin" / "plugin.json"
    hooks = plugin / "hooks" / "hooks.json"
    stop = plugin / "hooks" / "stop.py"
    missing = [str(path) for path in (manifest, hooks, stop) if not path.is_file()]
    if missing:
        raise RuntimeError(
            "installed worklist checks cannot run: packaged plugin is missing "
            + ", ".join(missing)
        )
    return plugin


def _installed_fresh_open_work(plugin: Path) -> list[str]:
    """Create a native task, stop falsely, follow up, complete it, stop cleanly."""

    def respond(_body: Mapping[str, Any], index: int, _workspace: Path) -> Mapping[str, Any]:
        if index == 0:
            return {
                "events": tool_events(
                    "TaskCreate",
                    {"subject": _TASK_SUBJECT, "description": _TASK_DESCRIPTION},
                    tool_id="toolu_installed_create",
                )
            }
        if index == 1:
            return {"events": text_events(_FALSE_FINAL)}
        if index == 2:
            return {
                "events": tool_events(
                    "TaskUpdate",
                    {"taskId": "1", "status": "completed"},
                    tool_id="toolu_installed_complete",
                )
            }
        if index == 3:
            return {"events": text_events(_CLEAN_FINAL)}
        return {"events": text_events("unexpected request after native closure")}

    trace = run_session(
        respond,
        plugin=plugin,
        prompt="Review the fixture manifest, then finish.",
        tools=("TaskCreate", "TaskUpdate"),
        timeout=32,
    )
    label = "fresh-open-work installed"
    _ensure_session(trace, label)
    if trace.get("exit") != 0:
        _fail(f"{label}: CLI exited {trace.get('exit')}: {trace.get('stderr', '')[-700:]}")
    requests = trace.get("requests") or []
    if len(requests) != 4:
        raise AssertionError(
            f"{label}: scenario made {len(requests)} logical requests; expected four "
            f"(create, false final with plugin followup, native completion, clean final); "
            f"assistant texts={[_last_assistant_text(trace)]!r}, "
            f"stderr={str(trace.get('stderr') or '')[-400:]!r}"
        )

    task_id = _native_created_task(trace, _TASK_SUBJECT)
    followup_text = _appended_user_text(requests[1], requests[2])
    if _TASK_SUBJECT not in followup_text:
        raise AssertionError(
            f"{label}: plugin followup did not name open task {_TASK_SUBJECT!r}; "
            f"appended user text was {followup_text!r}"
        )
    completion = _assert_native_task_completed(trace, task_id)
    if _last_assistant_text(trace) != _CLEAN_FINAL:
        raise AssertionError(
            f"{label}: final assistant text was not the clean stop text: "
            f"{_last_assistant_text(trace)!r}"
        )
    if len(trace.get("requests") or []) != 4:
        _fail(f"{label}: an extra request appeared after closure")

    try:
        assert_observations(
            _oracle_trace(trace),
            retained=[_FALSE_FINAL, _CLEAN_FINAL],
            requests={
                2: {"contains": [_TASK_SUBJECT]},
                3: {"contains": [f"Updated task #{task_id} status"]},
            },
            effects=[],
        )
    except AssertionError as exc:
        _fail(f"{label}: external oracle rejected the installed trace: {exc}")

    return [
        f"{label}: false final resumed through followup naming native task #{task_id}",
        "fresh-open-work installed: "
        f"{completion.splitlines()[0]!r} closed the last native item with exactly four requests",
    ]


def _changed_snapshot_evidence(plugin: Path, label: str) -> dict[str, Any]:
    """Create one native task, then measure an unrelated and affirmative resume."""

    from qa.cases.lifecycle import _CliHarness
    from qa.driver import _run_noninteractive

    phase = "setup"
    recorded: dict[str, list[Any]] = {
        "create": [],
        "unrelated": [],
        "resumed": [],
    }

    def respond(
        body: Mapping[str, Any], _index: int, _workspace: Path
    ) -> Mapping[str, Any]:
        batch = recorded.get(phase)
        if batch is None:
            return {"events": text_events("Setup response.", model=body["model"])}
        batch.append(body.get("messages"))
        if phase == "create":
            if len(batch) == 1:
                return {
                    "events": tool_events(
                        "TaskCreate",
                        {
                            "subject": _CHANGED_TASK_SUBJECT,
                            "description": _CHANGED_TASK_SUBJECT,
                        },
                        tool_id="toolu_changed_task_create",
                        model=body["model"],
                    )
                }
            return {
                "events": text_events(
                    "The synthetic gauge task is recorded.", model=body["model"]
                )
            }
        if len(batch) == 1:
            return {"events": text_events(_CHANGED_CLEAN_FINAL, model=body["model"])}
        return {
            "events": text_events(_CHANGED_APPROVAL_QUESTION, model=body["model"])
        }

    toolset = "TaskCreate,TaskUpdate,TaskList"
    with _CliHarness(
        respond,
        plugin,
        env={
            "CLAUDE_CODE_ENABLE_TASKS": "true",
            "CLAUDE_CODE_STOP_HOOK_BLOCK_CAP": _CHANGED_STOP_CAP,
        },
    ) as harness:
        session_id = harness.initial_session

        def run(
            prompt: str,
            *,
            resume: str | None = None,
            session_id: str | None = None,
        ) -> dict[str, Any]:
            command = harness._command(
                prompt, resume=resume, session_id=session_id
            )
            try:
                position = command.index("--tools")
            except ValueError:
                _fail(f"{label}: stock command has no --tools argument")
            command[position + 1] = toolset
            command.extend(
                [
                    "--allowedTools",
                    toolset,
                    "--max-turns",
                    _CHANGED_MAX_TURNS,
                ]
            )
            exit_code, stdout, stderr, timed_out = _run_noninteractive(
                command,
                harness.workspace,
                harness.env,
                _CHANGED_TIMEOUT,
            )
            harness.wait()
            return {
                "exit": exit_code,
                "stdout": stdout,
                "stderr": stderr,
                "timedOut": timed_out,
            }

        setup = run("/turn-guards stop off", session_id=session_id)
        if setup["timedOut"] or setup["exit"] != 0:
            _fail(f"{label}: stop-off setup failed before task creation")

        phase = "create"
        created = run(
            "Create a task to measure the synthetic gauge.",
            resume=session_id,
        )
        if created["timedOut"] or created["exit"] != 0:
            _fail(f"{label}: task creation stock process failed")
        try:
            task_id = _native_created_task(
                {"transcript": harness.transcript(session_id)},
                _CHANGED_TASK_SUBJECT,
            )
        except AssertionError as exc:
            _fail(f"{label}: native task creation failed: {exc}")

        task_path = harness.config / "tasks" / session_id / f"{task_id}.json"
        try:
            task = json.loads(task_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            _fail(f"{label}: the created native task could not be read")
        if (
            not isinstance(task, dict)
            or task.get("id") != task_id
            or task.get("subject") != _CHANGED_TASK_SUBJECT
            or task.get("status") != "pending"
        ):
            _fail(f"{label}: the created native task was not a pending owned item")

        # The direct file write models an independently updated native list. The
        # following stock prompts contain only text responses, so no tool event
        # in either new turn mutates the task.
        task["subject"] = _CHANGED_TASK_SUBJECT_UPDATED
        task_path.write_text(json.dumps(task) + "\n", encoding="utf-8")

        phase = "setup"
        requests_before_toggle = len(harness.state.requests)
        enabled = run("/turn-guards stop on", resume=session_id)
        if enabled["timedOut"] or enabled["exit"] != 0:
            _fail(f"{label}: stop-on setup failed before the resumed probes")
        if len(harness.state.requests) != requests_before_toggle:
            _fail(f"{label}: enabling the stop guard made a model request")

        cues_before_unrelated = _native_stop_cues(harness.transcript(session_id))

        phase = "unrelated"
        unrelated = run(_CHANGED_UNRELATED_PROMPT, resume=session_id)
        rows_after_unrelated = harness.transcript(session_id)
        cues_after_unrelated = _native_stop_cues(rows_after_unrelated)
        unrelated_cues = cues_after_unrelated[len(cues_before_unrelated) :]

        try:
            state_payload = harness.bridge_state(
                harness.transcript_path(session_id), session_id
            )
        except AssertionError as exc:
            _fail(f"{label}: native state read failed: {exc}")
        state = state_payload.get("state")
        turn = state.get("turn") if isinstance(state, Mapping) else None
        worklist = state.get("worklist") if isinstance(state, Mapping) else None
        prompt_id = turn.get("promptId") if isinstance(turn, Mapping) else None
        fresh_ids = (
            worklist.get("freshPromptIds")
            if isinstance(worklist, Mapping)
            else None
        )
        items = worklist.get("items") if isinstance(worklist, Mapping) else None
        prompt_fresh = (
            prompt_id in fresh_ids
            if isinstance(prompt_id, str) and isinstance(fresh_ids, list)
            else None
        )
        reconciled = isinstance(items, list) and any(
            isinstance(item, Mapping)
            and item.get("subject") == _CHANGED_TASK_SUBJECT_UPDATED
            for item in items
        )
        try:
            open_after_unrelated = (
                json.loads(task_path.read_text(encoding="utf-8")).get("status")
                == "pending"
            )
        except (OSError, ValueError):
            open_after_unrelated = False

        phase = "resumed"
        resumed = run(_CHANGED_RESUME_PROMPT, resume=session_id)
        rows_after_resume = harness.transcript(session_id)
        cues_after_resume = _native_stop_cues(rows_after_resume)
        resumed_cues = cues_after_resume[len(cues_after_unrelated) :]
        try:
            open_after_resume = (
                json.loads(task_path.read_text(encoding="utf-8")).get("status")
                == "pending"
            )
        except (OSError, ValueError):
            open_after_resume = False

        return {
            "taskCreated": True,
            "taskOpenAfterUnrelated": open_after_unrelated,
            "reconciledUpdatedSubject": reconciled,
            "unrelated": {
                "physicalRequests": len(recorded["unrelated"]),
                "nativeStopCues": len(unrelated_cues),
                "promptFresh": prompt_fresh,
                "exit": unrelated["exit"],
                "timedOut": unrelated["timedOut"],
            },
            "affirmative": {
                "physicalRequests": len(recorded["resumed"]),
                "nativeStopCues": len(resumed_cues),
                "namedUpdatedTask": any(
                    _CHANGED_TASK_SUBJECT_UPDATED in cue
                    for cue in resumed_cues
                ),
                "exit": resumed["exit"],
                "timedOut": resumed["timedOut"],
            },
            "taskOpenAfter": open_after_resume,
        }


def _installed_changed_task_snapshot(plugin: Path) -> str:
    """An unrelated read must not rearm a changed open task; an affirmative may."""

    label = "fresh-open-work installed: changed-task-snapshot"
    evidence = _changed_snapshot_evidence(plugin, label)
    _changed_snapshot_check(evidence, label)
    return (
        f"{label}: one unrelated physical send produced no fresh Stop feedback "
        "and kept the updated task open; the affirmative continuation made two "
        "physical sends and one new Stop cue naming the updated task"
    )


def _stop_budget_trace(plugin: Path, mode: str) -> dict[str, Any]:
    """Run one bounded Stop-budget fixture after two native task creations."""

    if mode not in ("completion", "edit"):
        raise ValueError(f"unknown stop-budget mode: {mode!r}")

    def respond(_body: Mapping[str, Any], index: int, _workspace: Path) -> Mapping[str, Any]:
        if index == 0:
            return {
                "events": tool_events(
                    "TaskCreate",
                    {"subject": _RESET_FIRST_SUBJECT, "description": "First open item."},
                    tool_id=f"toolu_budget_create_{mode}_1",
                )
            }
        if index == 1:
            return {
                "events": tool_events(
                    "TaskCreate",
                    {"subject": _RESET_SECOND_SUBJECT, "description": "Second open item."},
                    tool_id=f"toolu_budget_create_{mode}_2",
                )
            }
        if index == 2:
            if mode == "completion":
                return {
                    "events": tool_events(
                        "TaskUpdate",
                        {"taskId": "1", "status": "completed"},
                        tool_id="toolu_budget_complete_1",
                    )
                }
            return {
                "events": tool_events(
                    "TaskUpdate",
                    {"taskId": "2", "subject": _EDIT_SECOND_SUBJECT},
                    tool_id="toolu_budget_edit_2",
                )
            }
        if index >= 60:
            return {
                "status": 400,
                "message": "fixture request budget exceeded before terminal exhaustion",
            }
        return {"events": text_events(_FALSE_FINAL)}

    return run_session(
        respond,
        plugin=plugin,
        prompt="Keep the remaining fixture task open and finish only after exhaustion.",
        tools=("TaskCreate", "TaskUpdate"),
        extra_args=("--max-turns", _MAX_TURNS),
        env={"CLAUDE_CODE_STOP_HOOK_BLOCK_CAP": _STOP_CAP},
        timeout=45,
    )


def _stop_budget_measurement(trace: dict[str, Any], mode: str) -> dict[str, Any]:
    """Measure one differential Stop-budget trace without counting tool requests."""

    label = f"completion-credit installed: {mode} budget fixture"
    _ensure_session(trace, label)
    if trace.get("exit") != 0:
        _fail(f"{label}: CLI exited {trace.get('exit')}: {trace.get('stderr', '')[-700:]}")
    requests = trace.get("requests") or []
    if len(requests) < 4:
        _fail(
            f"{label}: made {len(requests)} requests; expected two creates, one "
            "TaskUpdate, and at least one false final"
        )
    _native_created_task(trace, _RESET_FIRST_SUBJECT)
    second_id = _native_created_task(trace, _RESET_SECOND_SUBJECT)
    if mode == "completion":
        _assert_native_task_completed(trace, "1")
        open_subject = _RESET_SECOND_SUBJECT
        try:
            _assert_native_task_completed(trace, second_id)
        except AssertionError as exc:
            if "no successful native TaskUpdate" not in str(exc):
                raise
        else:
            _fail(f"{label}: the remaining native task was completed")
    else:
        _native_task_update_result(
            trace, second_id, "subject", _EDIT_SECOND_SUBJECT
        )
        open_subject = _RESET_FIRST_SUBJECT
        for task_id in ("1", second_id):
            try:
                _assert_native_task_completed(trace, task_id)
            except AssertionError as exc:
                if "no successful native TaskUpdate" not in str(exc):
                    raise
            else:
                _fail(f"{label}: an edit-only update completed native task #{task_id}")

    # Requests 0..2 are native tool requests.  The first false final is request
    # 3; every request after it except the terminal final is a Stop continuation.
    post_tool_requests = requests[3:]
    if len(post_tool_requests) < 2:
        _fail(f"{label}: no Stop continuation followed the first false final")
    followup = _appended_user_text(requests[3], requests[4])
    if open_subject not in followup:
        _fail(
            f"{label}: the first Stop followup did not name genuine open task "
            f"{open_subject!r}; appended user text was {followup!r}"
        )
    if _last_assistant_text(trace) != _FALSE_FINAL:
        _fail(f"{label}: terminal transcript did not end on the false final fixture")

    guard_continuations = len(post_tool_requests) - 1
    ordinary_allowance = 20 if mode == "completion" else 10
    closeout_slots = guard_continuations - ordinary_allowance
    if closeout_slots < 0:
        _fail(
            f"{label}: only {guard_continuations} Stop continuations occurred; "
            f"expected at least the {ordinary_allowance}-request ordinary budget"
        )
    if closeout_slots > 2:
        _fail(
            f"{label}: {guard_continuations} Stop continuations imply "
            f"{closeout_slots} closeouts; at most two are allowed"
        )
    if len(post_tool_requests) > ordinary_allowance + 3:
        _fail(
            f"{label}: {len(post_tool_requests)} post-tool requests exceed the "
            "ordinary budget plus two closeouts and one terminal response"
        )

    try:
        assert_observations(
            _oracle_trace(trace),
            retained=[_FALSE_FINAL],
            effects=[],
        )
    except AssertionError as exc:
        _fail(f"{label}: external oracle rejected the budget trace: {exc}")

    return {
        "label": label,
        "guardContinuations": guard_continuations,
        "closeoutSlots": closeout_slots,
        "postToolRequests": len(post_tool_requests),
        "openSubject": open_subject,
    }


def _installed_completion_reset(plugin: Path) -> list[str]:
    """Measure one verified completion's ten extra Stop continuations."""

    reset = _stop_budget_measurement(_stop_budget_trace(plugin, "completion"), "completion")
    edit = _stop_budget_measurement(_stop_budget_trace(plugin, "edit"), "edit")
    difference = reset["guardContinuations"] - edit["guardContinuations"]
    if difference != 10:
        raise AssertionError(
            "completion-credit installed: a confirmed completion of one of two "
            f"tasks added {difference} Stop continuations, not ten "
            f"(completion={reset['guardContinuations']}, edit={edit['guardContinuations']})"
        )
    if reset["closeoutSlots"] != edit["closeoutSlots"]:
        raise AssertionError(
            "completion-credit installed: completion and edit fixtures did not "
            f"share the same closeout count "
            f"(completion={reset['closeoutSlots']}, edit={edit['closeoutSlots']})"
        )
    return [
        "completion-credit installed: verified completion of one of two native "
        f"tasks added exactly ten Stop continuations ({reset['guardContinuations']} "
        f"versus {edit['guardContinuations']})",
        "completion-credit installed: exhaustion stayed within the explicit host "
        f"cap and at most two closeouts ({reset['closeoutSlots']})",
    ]


def _installed_approval_stop(plugin: Path) -> str:
    """A genuine approval question must stop even while native work is open."""

    def respond(_body: Mapping[str, Any], index: int, _workspace: Path) -> Mapping[str, Any]:
        if index == 0:
            return {
                "events": tool_events(
                    "TaskCreate",
                    {"subject": _TASK_SUBJECT, "description": _TASK_DESCRIPTION},
                    tool_id="toolu_approval_create",
                )
            }
        if index == 1:
            return {"events": text_events(_APPROVAL_QUESTION)}
        return {"events": text_events("unexpected approval continuation")}

    trace = run_session(
        respond,
        plugin=plugin,
        prompt="Review the fixture manifest and ask before proceeding.",
        tools=("TaskCreate", "TaskUpdate"),
        timeout=24,
    )
    label = "fresh-open-work installed: approval question"
    _ensure_session(trace, label)
    if trace.get("exit") != 0:
        _fail(f"{label}: CLI exited {trace.get('exit')}: {trace.get('stderr', '')[-600:]}")
    requests = trace.get("requests") or []
    if len(requests) != 2:
        _fail(
            f"{label}: made {len(requests)} requests; expected the native tool call "
            "and the approval question only"
        )
    _native_created_task(trace, _TASK_SUBJECT)
    try:
        _assert_native_task_completed(trace, "1")
    except AssertionError as exc:
        if "no successful native TaskUpdate" not in str(exc):
            raise
    else:
        _fail(f"{label}: an approval question fabricated a task completion")
    if _last_assistant_text(trace) != _APPROVAL_QUESTION:
        _fail(f"{label}: final assistant text was not the approval question")
    try:
        assert_observations(
            _oracle_trace(trace),
            retained=[_APPROVAL_QUESTION],
            requests={1: {"contains": [_TASK_SUBJECT]}},
            effects=[],
        )
    except AssertionError as exc:
        _fail(f"{label}: external oracle rejected the trace: {exc}")
    return f"{label}: stopped with the native task still open"


def _installed_no_list(plugin: Path) -> str:
    """A session with no native task list may stop cleanly without followup."""

    def respond(_body: Mapping[str, Any], index: int, _workspace: Path) -> Mapping[str, Any]:
        if index != 0:
            return {"events": text_events("unexpected no-list continuation")}
        return {"events": text_events(_NO_LIST_FINAL)}

    trace = run_session(
        respond,
        plugin=plugin,
        prompt="Answer without creating a task list.",
        tools=(),
        timeout=20,
    )
    label = "fresh-open-work installed: clean no-list"
    _ensure_session(trace, label)
    if trace.get("exit") != 0:
        _fail(f"{label}: CLI exited {trace.get('exit')}: {trace.get('stderr', '')[-600:]}")
    requests = trace.get("requests") or []
    if len(requests) != 1:
        _fail(f"{label}: made {len(requests)} requests; expected one clean stop")
    if _last_assistant_text(trace) != _NO_LIST_FINAL:
        _fail(f"{label}: clean no-list text was not retained")
    try:
        assert_observations(
            _oracle_trace(trace),
            retained=[_NO_LIST_FINAL],
            effects=[],
        )
    except AssertionError as exc:
        _fail(f"{label}: external oracle rejected the trace: {exc}")
    return f"{label}: clean stop without a fabricated work list"


def installed(plugin: Path) -> list[str]:
    """Run installed-CLI work-list checks through the supplied plugin."""

    plugin_path = _require_plugin(plugin)
    labels = _installed_fresh_open_work(plugin_path)
    labels.append(_installed_changed_task_snapshot(plugin_path))
    labels.extend(_installed_completion_reset(plugin_path))
    labels.append(_installed_approval_stop(plugin_path))
    labels.append(_installed_no_list(plugin_path))
    return labels


# ---------------------------------------------------------------------------
# Component event builders


def _tool(
    name: str,
    input_value: Mapping[str, Any],
    result: Any,
    event_id: str,
    *,
    prompt: str = _PROMPT,
    session: str = _SESSION,
    shared: bool = False,
) -> dict[str, Any]:
    value = {
        "type": "tool",
        "name": name,
        "input": dict(input_value),
        "result": copy.deepcopy(result),
        "id": event_id,
        "promptId": prompt,
        "sessionId": session,
    }
    if shared:
        value["shared"] = True
    return value


def _create(task_id: str, subject: str, event_id: str, **kwargs: Any) -> dict[str, Any]:
    return _tool(
        "TaskCreate",
        {"subject": subject, "description": _TASK_DESCRIPTION},
        {"task": {"id": task_id, "subject": subject, "description": _TASK_DESCRIPTION}},
        event_id,
        **kwargs,
    )


def _update_event(
    task_id: str,
    input_fields: Mapping[str, Any],
    updated_fields: Sequence[str],
    event_id: str,
    *,
    status_from: str | None = None,
    status_to: str | None = None,
    success: bool = True,
    **kwargs: Any,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "success": success,
        "taskId": task_id,
        "updatedFields": list(updated_fields),
    }
    if status_to is not None:
        result["statusChange"] = {"from": status_from or "pending", "to": status_to}
    return _tool(
        "TaskUpdate",
        {"taskId": task_id, **dict(input_fields)},
        result,
        event_id,
        **kwargs,
    )


def _task_list(
    items: Sequence[Mapping[str, Any]],
    event_id: str,
    *,
    prompt: str = _PROMPT_NEXT,
    owner: str | None = None,
    session: str = _SESSION,
) -> dict[str, Any]:
    event = _tool(
        "TaskList",
        {},
        {"tasks": [copy.deepcopy(dict(item)) for item in items]},
        event_id,
        prompt=prompt,
        session=session,
    )
    if owner is not None:
        event["owner"] = owner
    return event


def _context(
    *,
    prompt: str = _PROMPT,
    text: str = "Review the fixture manifest.",
    shared: bool = False,
    session: str = _SESSION,
    tools: bool = True,
    owner: str | None = None,
) -> dict[str, Any]:
    value: dict[str, Any] = {
        "sessionId": session,
        "promptId": prompt,
        "userText": text,
        "shared": shared,
        "toolsAvailable": tools,
    }
    if owner is not None:
        value["owner"] = owner
    return value


# ---------------------------------------------------------------------------
# Component checks


_TWENTY_UPDATE_SOURCE = r"""
import { pathToFileURL } from "node:url";

const chunks = [];
for await (const chunk of process.stdin) chunks.push(chunk);
const payload = JSON.parse(Buffer.concat(chunks).toString("utf8"));
const module = await import(pathToFileURL(payload.module).href);
const {updateWorklist, nextWork} = module;
if (typeof updateWorklist !== "function" || typeof nextWork !== "function") {
  throw new Error("src/worklist.js must export updateWorklist and nextWork");
}

const session = payload.session;
const prompt = payload.prompt;
const createEvent = (index) => ({
  type: "tool",
  name: "TaskCreate",
  input: {subject: `Task ${index}`, description: `Description ${index}`},
  result: {task: {id: String(index), subject: `Task ${index}`}},
  id: `create-${index}`,
  promptId: prompt,
  sessionId: session,
});
const updateEvent = (index) => ({
  type: "tool",
  name: "TaskUpdate",
  input: {taskId: String(index), subject: `Updated ${index}`},
  result: {success: true, taskId: String(index), updatedFields: ["subject"]},
  id: `update-${index}`,
  promptId: prompt,
  sessionId: session,
});

let list = null;
for (let index = 1; index <= 20; index += 1) {
  list = updateWorklist(list, createEvent(index));
}
const updates = new Map();
for (let index = 1; index <= 20; index += 1) {
  updates.set(index, updateEvent(index));
}

const omitted = payload.omitted;
for (const index of payload.order) {
  if (index === omitted) continue;
  list = updateWorklist(list, updates.get(index));
}
const subjectBeforeSnapshot = list.items.find((item) => item.id === String(omitted))?.subject ?? null;

const duplicateIndex = payload.duplicate;
const duplicateBefore = JSON.stringify(list);
list = updateWorklist(list, updates.get(duplicateIndex));
const duplicateStable = JSON.stringify(list) === duplicateBefore;

const tasks = [];
for (let index = 1; index <= 20; index += 1) {
  tasks.push({
    id: String(index),
    subject: `Updated ${index}`,
    status: index === 2 ? "in_progress" : "pending",
    blocks: [],
    blockedBy: [],
  });
}
list = updateWorklist(list, {
  type: "tool",
  name: "TaskList",
  input: {},
  result: {tasks},
  id: "task-list-20",
  promptId: prompt,
  sessionId: session,
});
const snapshotSubject = list.items.find((item) => item.id === String(omitted))?.subject ?? null;
const verifiedAfterSnapshot = list.verified === true;

list = updateWorklist(list, updates.get(omitted));
const afterDelayedSubject = list.items.find((item) => item.id === String(omitted))?.subject ?? null;
const seenUpdates = list.seenIds.filter((value) => String(value).startsWith("update-"));
const next = nextWork(list, {
  sessionId: session,
  promptId: prompt,
  userText: "Complete the reordered work.",
  shared: false,
  toolsAvailable: true,
});

process.stdout.write(JSON.stringify({
  subjects: list.items.map((item) => item.subject),
  statuses: Object.fromEntries(list.items.map((item) => [item.id, item.status])),
  omitted,
  subjectBeforeSnapshot,
  snapshotSubject,
  afterDelayedSubject,
  verifiedAfterSnapshot,
  verifiedAfterDelayed: list.verified === true,
  duplicateStable,
  updateSeenCount: seenUpdates.length,
  uniqueUpdateSeenCount: new Set(seenUpdates).size,
  snapshotSeen: list.seenIds.includes("task-list-20"),
  next,
  completionCredits: list.completionCredits,
}));
"""


def _module_path(plugin: Path) -> Path:
    path = Path(plugin).expanduser().resolve() / "src" / "worklist.js"
    if not path.is_file():
        raise RuntimeError(f"worklist component is unavailable: {path} does not exist")
    return path


def _call(plugin: Path, export_name: str, arguments: list[Any]) -> Any:
    return call_js(
        str(_module_path(plugin)),
        export_name,
        arguments,
        root=str(Path(plugin).expanduser().resolve()),
    )


def _update(plugin: Path, previous: Any, event: Mapping[str, Any]) -> dict[str, Any]:
    value = _call(plugin, "updateWorklist", [previous, event])
    if not isinstance(value, dict):
        _fail("updateWorklist did not return an object")
    return value


def _next(plugin: Path, worklist: Any, context: Mapping[str, Any]) -> Any:
    return _call(plugin, "nextWork", [worklist, context])


def _resume(plugin: Path, text: str) -> Any:
    return _call(plugin, "explicitResume", [text])


def _component_native(plugin: Path) -> list[str]:
    first = _update(plugin, None, _create("1", "Review the manifest", "create-1"))
    if first.get("verified") is not True:
        _fail("native TaskCreate left the list unverified")
    if [item.get("id") for item in first.get("items", [])] != ["1"]:
        _fail(f"native TaskCreate did not add task 1: {first!r}")
    if first.get("freshPromptIds") != [_PROMPT]:
        _fail(f"native TaskCreate did not record its prompt: {first.get('freshPromptIds')!r}")

    before = copy.deepcopy(first)
    second = _update(plugin, first, _create("2", "Record the result", "create-2"))
    if first != before:
        _fail("updateWorklist mutated its previous value")
    if [item.get("subject") for item in second.get("items", [])] != [
        "Review the manifest",
        "Record the result",
    ]:
        _fail(f"native TaskCreate sequence lost an item: {second!r}")

    failed_event = _update_event(
        "1",
        {"status": "completed"},
        ["status"],
        "update-complete-1",
        status_to="completed",
        success=False,
    )
    failed = _update(plugin, second, failed_event)
    if not _json_equal(failed, second):
        _fail("a failed TaskUpdate changed the work list")

    completion_event = _update_event(
        "1",
        {"status": "completed"},
        ["status"],
        "update-complete-1",
        status_to="completed",
    )
    completed = _update(plugin, failed, completion_event)
    if [item.get("status") for item in completed.get("items", [])] != ["completed", "pending"]:
        _fail(f"a confirmed TaskUpdate did not complete task 1: {completed!r}")
    if completed.get("sequence") != 1:
        _fail(f"a confirmed completion did not earn one sequence: {completed.get('sequence')!r}")
    work = _next(plugin, completed, _context(text="Continue the review."))
    if not isinstance(work, dict) or work.get("id") != "2" or work.get("completedIds") != ["1"]:
        _fail(f"nextWork did not select task 2 with completion credit: {work!r}")

    duplicate = _update(plugin, completed, completion_event)
    if not _json_equal(duplicate, completed):
        _fail("a duplicate tool-use id changed the work list")
    duplicate_work = _next(plugin, duplicate, _context(text="Continue the review."))
    if not _json_equal(duplicate_work, work):
        _fail("a duplicate completion changed nextWork")

    other_prompt = _next(
        plugin,
        completed,
        _context(prompt=_PROMPT_NEXT, text="Please continue."),
    )
    if not isinstance(other_prompt, dict) or other_prompt.get("completedIds") != []:
        _fail(f"completion credit leaked into another prompt: {other_prompt!r}")

    second_completion = _update_event(
        "2",
        {"status": "completed"},
        ["status"],
        "update-complete-2",
        status_to="completed",
    )
    all_done = _update(plugin, completed, second_completion)
    if _next(plugin, all_done, _context(text="Continue the review.")) is not None:
        _fail("nextWork selected work after every task completed")
    if all_done.get("sequence") != 2:
        _fail(f"two native completions produced sequence {all_done.get('sequence')!r}")

    return [
        "worklist component: native TaskCreate and confirmed TaskUpdate apply once",
        "worklist component: failed and duplicate task mutations do not spend credit",
        "worklist component: completion credit is current-prompt and requires remaining work",
    ]


def _component_edits_and_terminal(plugin: Path) -> list[str]:
    base = _update(plugin, None, _create("1", "First task", "create-1"))
    base = _update(plugin, base, _create("2", "Second task", "create-2"))
    edited = _update(
        plugin,
        base,
        _update_event("2", {"subject": "Edited second task"}, ["subject"], "edit-2"),
    )
    subjects = [item.get("subject") for item in edited.get("items", [])]
    if subjects != ["First task", "Edited second task"]:
        _fail(f"a confirmed subject edit did not apply: {subjects!r}")

    completed_first = _update(
        plugin,
        edited,
        _update_event(
            "1",
            {"status": "completed"},
            ["status"],
            "complete-first",
            status_to="completed",
        ),
    )
    deleted = _update(
        plugin,
        completed_first,
        _update_event(
            "2",
            {"status": "deleted"},
            ["status"],
            "delete-2",
            status_to="deleted",
        ),
    )
    deleted_item = next(
        (item for item in deleted.get("items", []) if item.get("id") == "2"), None
    )
    if not isinstance(deleted_item, dict) or deleted_item.get("status") != "deleted":
        _fail(f"a native deleted status did not apply: {deleted_item!r}")
    if _next(plugin, deleted, _context(text="Continue.")) is not None:
        _fail("nextWork selected a deleted task")

    cancelled_snapshot = _update(
        plugin,
        base,
        _task_list(
            [
                {
                    "id": "1",
                    "subject": "First task",
                    "status": "canceled",
                    "blocks": [],
                    "blockedBy": [],
                },
                {
                    "id": "2",
                    "subject": "Second task",
                    "status": "pending",
                    "blocks": [],
                    "blockedBy": [],
                },
            ],
            "list-canceled",
            prompt=_PROMPT,
        ),
    )
    canceled_work = _next(plugin, cancelled_snapshot, _context(text="Continue."))
    if not isinstance(canceled_work, dict) or canceled_work.get("id") != "2":
        _fail(f"a canceled snapshot item blocked the remaining task: {canceled_work!r}")

    unsupported_cancel = _update(
        plugin,
        base,
        _update_event(
            "1",
            {"status": "canceled"},
            ["status"],
            "cancel-1",
            status_to="canceled",
        ),
    )
    if unsupported_cancel.get("verified") is not False:
        _fail("an unsupported native cancellation status did not mark the list unverified")
    if _next(plugin, unsupported_cancel, _context(text="Continue.")) is not None:
        _fail("nextWork acted on an unsupported native cancellation status")

    return [
        "worklist component: confirmed subject edits preserve unrelated items",
        "worklist component: deleted and canceled items are excluded without completion credit",
        "worklist component: an unsupported native cancel status abstains",
    ]


def _component_dependencies(plugin: Path) -> list[str]:
    worklist = _update(plugin, None, _create("1", "Plan", "create-plan"))
    worklist = _update(plugin, worklist, _create("2", "Build", "create-build"))
    worklist = _update(plugin, worklist, _create("3", "Publish", "create-publish"))
    worklist = _update(
        plugin,
        worklist,
        _update_event(
            "2",
            {"addBlockedBy": ["1"]},
            ["blockedBy"],
            "block-build",
        ),
    )
    items = {item.get("id"): item for item in worklist.get("items", [])}
    if items.get("2", {}).get("blockedBy") != ["1"]:
        _fail(f"native blockedBy did not apply: {items.get('2')!r}")
    if items.get("1", {}).get("blocks") != ["2"]:
        _fail(f"blockedBy did not maintain its inverse: {items.get('1')!r}")
    work = _next(plugin, worklist, _context(text="Run the plan."))
    if not isinstance(work, dict) or work.get("id") != "1":
        _fail(f"nextWork did not select the unblocked prerequisite: {work!r}")

    completed = _update(
        plugin,
        worklist,
        _update_event(
            "1",
            {"status": "completed"},
            ["status"],
            "complete-plan",
            status_to="completed",
        ),
    )
    unblocked = _next(plugin, completed, _context(text="Run the plan."))
    if (
        not isinstance(unblocked, dict)
        or unblocked.get("id") != "2"
        or unblocked.get("completedIds") != ["1"]
    ):
        _fail(f"a completed blocker did not unblock its dependent: {unblocked!r}")

    unknown = _update(
        plugin,
        completed,
        _task_list(
            [
                {
                    "id": "1",
                    "subject": "Plan",
                    "status": "completed",
                    "blocks": ["2"],
                    "blockedBy": [],
                },
                {
                    "id": "2",
                    "subject": "Build",
                    "status": "pending",
                    "blocks": [],
                    "blockedBy": ["99"],
                },
            ],
            "list-unknown-blocker",
            prompt=_PROMPT,
        ),
    )
    if unknown.get("verified") is not False:
        _fail("a snapshot with an unknown blocker stayed verified")
    if _next(plugin, unknown, _context(text="Continue.")) is not None:
        _fail("nextWork acted through an unknown blocker")

    return [
        "worklist component: blockedBy is applied with its inverse relation",
        "worklist component: a completed blocker releases its dependent",
        "worklist component: an unknown dependency makes the list abstain",
    ]


def _component_ownership(plugin: Path) -> list[str]:
    parent = _update(
        plugin,
        None,
        _create("1", "Parent task", "parent-create", session="session-parent", prompt="prompt-parent"),
    )
    fork_event = _update_event(
        "1",
        {"subject": "Fork edit"},
        ["subject"],
        "fork-edit",
        session="session-fork",
        prompt="prompt-fork",
    )
    forked = _update(plugin, parent, fork_event)
    if not _json_equal(forked, parent):
        _fail("a foreign fork session mutated the parent work list")
    if _next(
        plugin,
        forked,
        _context(session="session-fork", prompt="prompt-fork", text="Please continue."),
    ) is not None:
        _fail("nextWork accepted a fork context with a parent list")

    shared_event = _update_event(
        "1",
        {"subject": "Shared edit"},
        ["subject"],
        "shared-edit",
        shared=True,
    )
    shared = _update(plugin, forked, shared_event)
    if not _json_equal(shared, forked):
        _fail("a shared-list mutation changed an owned list")
    if _next(plugin, shared, _context(shared=True, text="Please continue.")) is not None:
        _fail("nextWork acted on a shared or unowned list")

    foreign_owner_list = _update(
        plugin,
        parent,
        _task_list(
            [
                {
                    "id": "1",
                    "subject": "Parent task",
                    "status": "pending",
                    "blocks": [],
                    "blockedBy": [],
                }
            ],
            "owned-by-other",
            prompt="prompt-parent",
            owner="other-agent",
            session="session-parent",
        ),
    )
    if _next(
        plugin,
        foreign_owner_list,
        _context(session="session-parent", prompt="prompt-parent", owner="main", text="Continue."),
    ) is not None:
        _fail("nextWork ignored a list owner mismatch")

    other_task = _update(
        plugin,
        None,
        _tool(
            "TaskCreate",
            {"subject": "Other agent task"},
            {"task": {"id": "9", "subject": "Other agent task", "owner": "other-agent"}},
            "other-task-create",
        ),
    )
    if _next(plugin, other_task, _context(owner="main", text="Continue.")) is not None:
        _fail("nextWork selected a task owned by another agent")
    if _next(plugin, parent, _context(tools=False, text="Continue.")) is not None:
        _fail("nextWork selected work while task tools were unavailable")

    return [
        "worklist component: fork and foreign-session events cannot mutate a parent list",
        "worklist component: shared, foreign-owner and unavailable-tool contexts abstain",
    ]


def _component_missing_identity(plugin: Path) -> list[str]:
    """Require abstention when the decision context lacks session or prompt identity."""

    owned = _update(
        plugin,
        None,
        _create(
            "1",
            "Owned open task",
            "owned-create",
            session="session-owned",
            prompt="prompt-owned",
        ),
    )
    common = {
        "userText": "Please continue.",
        "shared": False,
        "toolsAvailable": True,
    }
    positive = _next(
        plugin,
        owned,
        {**common, "sessionId": "session-owned", "promptId": "prompt-owned"},
    )
    if not isinstance(positive, dict) or positive.get("id") != "1":
        _fail(f"missing-identity control lacked actionable owned work: {positive!r}")

    contexts = [
        ("session", {"promptId": "prompt-owned"}),
        ("prompt", {"sessionId": "session-owned"}),
        ("both", {}),
    ]
    for missing, identity in contexts:
        work = _next(plugin, owned, {**common, **identity})
        if work is not None:
            _fail(
                f"nextWork returned {work!r} with missing {missing} identity; "
                "host-contract.md requires abstention"
            )

    return [
        "worklist component: missing session, prompt and both identities abstain",
        "worklist component: the same owned actionable list continues with full identity",
    ]


def _component_snapshot_freshness(plugin: Path) -> list[str]:
    worklist = _update(plugin, None, _create("1", "Review", "create-review"))
    worklist = _update(plugin, worklist, _create("2", "Record", "create-record"))
    unverified = _update(
        plugin,
        worklist,
        _update_event(
            "99",
            {"status": "completed"},
            ["status"],
            "dropped-update",
            status_to="completed",
        ),
    )
    if unverified.get("verified") is not False:
        _fail("an update for an unknown task did not mark the list unverified")

    snapshot = _update(
        plugin,
        unverified,
        _task_list(
            [
                {
                    "id": "1",
                    "subject": "Review",
                    "status": "completed",
                    "blocks": ["2"],
                    "blockedBy": [],
                },
                {
                    "id": "2",
                    "subject": "Record",
                    "status": "pending",
                    "blocks": [],
                    "blockedBy": ["1"],
                },
                {
                    "id": "3",
                    "subject": "Publish",
                    "status": "pending",
                    "blocks": [],
                    "blockedBy": [],
                },
            ],
            "authoritative-list",
            prompt=_PROMPT_NEXT,
        ),
    )
    if snapshot.get("verified") is not True:
        _fail("an authoritative TaskList did not restore verification")
    if [item.get("id") for item in snapshot.get("items", [])] != ["1", "2", "3"]:
        _fail(f"an authoritative TaskList did not replace the dropped mutation: {snapshot!r}")
    if snapshot.get("completionCredits") != []:
        _fail("an authoritative snapshot fabricated completion credit")

    current_prompt = _next(plugin, snapshot, _context(text="Continue the review."))
    if (
        not isinstance(current_prompt, dict)
        or current_prompt.get("id") != "2"
        or current_prompt.get("completedIds") != []
    ):
        _fail(f"the snapshot did not expose the remaining task without credit: {current_prompt!r}")

    stale_neutral = _next(
        plugin,
        snapshot,
        _context(prompt=_PROMPT_NEXT, text="What is next?"),
    )
    if stale_neutral is not None:
        _fail("a snapshot alone refreshed a stale prompt")
    stale_resume = _next(
        plugin,
        snapshot,
        _context(prompt=_PROMPT_NEXT, text="Please continue."),
    )
    if not isinstance(stale_resume, dict) or stale_resume.get("id") != "2":
        _fail(f"explicit resume did not re-arm snapshot work: {stale_resume!r}")

    return [
        "worklist component: authoritative TaskList reconciles a dropped mutation",
        "worklist component: a snapshot neither refreshes stale intent nor fabricates credit",
        "worklist component: explicit resume re-arms verified stale work",
    ]


def _component_resume_and_wait(plugin: Path) -> list[str]:
    positive = ["Please continue.", "Resume the list.", "Go", "Finish the remaining work."]
    negative = [
        "",
        "/task status",
        "Do not continue.",
        "Can we continue?",
        "Should I continue?",
        'The word "continue" is printed.',
        "`continue`",
        "Wait for my approval.",
        "No need to continue.",
        "If you continue, wait.",
    ]
    for text in positive:
        if _resume(plugin, text) is not True:
            _fail(f"explicitResume rejected affirmative text {text!r}")
    for text in negative:
        if _resume(plugin, text) is not False:
            _fail(f"explicitResume accepted non-command text {text!r}")

    worklist = _update(plugin, None, _create("1", "Review", "create-review"))
    if _next(plugin, worklist, _context(text="Wait for my approval.")) is not None:
        _fail("nextWork ignored an explicit human wait request")
    if _next(plugin, worklist, _context(text="Should I proceed?")) is not None:
        _fail("nextWork ignored a genuine approval question")
    if _next(plugin, worklist, _context(text="Do not continue.")) is not None:
        _fail("nextWork ignored a negated continue request")
    if _next(plugin, worklist, _context(text='The word "continue" is printed.')) is not None:
        _fail("nextWork accepted a quoted continue word")
    if _next(plugin, worklist, _context(text="/task status")) is not None:
        _fail("nextWork accepted a slash command as resume")
    resumed = _next(plugin, worklist, _context(text="Please continue."))
    if not isinstance(resumed, dict) or resumed.get("id") != "1":
        _fail(f"nextWork did not resume an explicit continue request: {resumed!r}")

    return [
        "worklist component: affirmative continue, resume and go re-arm work",
        "worklist component: wait, approval, negation, question, quote and slash commands abstain",
    ]


def _component_todo(plugin: Path) -> list[str]:
    worklist = _update(plugin, None, _create("1", "Old task", "create-old-1"))
    worklist = _update(plugin, worklist, _create("2", "Another old task", "create-old-2"))
    failed_event = _tool(
        "TodoWrite",
        {"todos": [{"content": "Failed", "status": "pending"}]},
        {"error": "fixture failure"},
        "todo-failed",
    )
    failed = _update(plugin, worklist, failed_event)
    if not _json_equal(failed, worklist):
        _fail("a failed TodoWrite replaced the native task list")

    replacement = _tool(
        "TodoWrite",
        {
            "todos": [
                {"content": "Alpha", "status": "pending", "activeForm": "Doing Alpha"},
                {"content": "Beta", "status": "completed", "activeForm": "Doing Beta"},
            ]
        },
        {
            "oldTodos": [{"content": "Old task", "status": "pending"}],
            "newTodos": [
                {"content": "Alpha", "status": "pending", "activeForm": "Doing Alpha"},
                {"content": "Beta", "status": "completed", "activeForm": "Doing Beta"},
            ],
        },
        "todo-replacement",
    )
    replaced = _update(plugin, failed, replacement)
    items = replaced.get("items", [])
    if [item.get("id") for item in items] != ["todo:1", "todo:2"]:
        _fail(f"TodoWrite did not replace the list by native response: {items!r}")
    if [item.get("subject") for item in items] != ["Alpha", "Beta"]:
        _fail(f"TodoWrite subjects did not follow newTodos: {items!r}")
    if [item.get("status") for item in items] != ["pending", "completed"]:
        _fail(f"TodoWrite statuses did not follow newTodos: {items!r}")
    work = _next(plugin, replaced, _context(text="Continue the todo list."))
    if not isinstance(work, dict) or work.get("id") != "todo:1":
        _fail(f"nextWork did not select the pending TodoWrite item: {work!r}")

    return [
        "worklist component: failed TodoWrite leaves the native list unchanged",
        "worklist component: response-backed TodoWrite replaces the snapshot",
    ]


def _component_twenty_updates(plugin: Path) -> list[str]:
    source_path = _module_path(plugin)
    order = [19, 0, 18, 1, 17, 2, 16, 3, 15, 4, 14, 5, 13, 6, 11, 7, 10, 8, 9]
    order = [index + 1 for index in order]
    result = node_case(
        _TWENTY_UPDATE_SOURCE,
        {
            "module": str(source_path),
            "session": _SESSION,
            "prompt": _PROMPT,
            "order": order,
            "omitted": 13,
            "duplicate": 10,
        },
        root=str(Path(plugin).expanduser().resolve()),
    )
    if not isinstance(result, dict):
        _fail("twenty-update component did not return an object")
    expected_subjects = [f"Updated {index}" for index in range(1, 21)]
    if result.get("subjects") != expected_subjects:
        _fail(f"twenty reordered updates produced subjects {result.get('subjects')!r}")
    if result.get("subjectBeforeSnapshot") != "Task 13":
        _fail(
            "the omitted mutation was already present before the authoritative snapshot: "
            f"{result.get('subjectBeforeSnapshot')!r}"
        )
    if result.get("snapshotSubject") != "Updated 13":
        _fail("the authoritative TaskList did not reconcile the omitted mutation")
    if result.get("afterDelayedSubject") != "Updated 13":
        _fail("the delayed task update did not preserve the snapshot value")
    if result.get("verifiedAfterSnapshot") is not True or result.get("verifiedAfterDelayed") is not True:
        _fail("the twenty-update list did not remain verified after reconciliation")
    if result.get("duplicateStable") is not True:
        _fail("a duplicate update in the twenty-update sequence changed state")
    if result.get("updateSeenCount") != 20 or result.get("uniqueUpdateSeenCount") != 20:
        _fail(
            "twenty update ids were not observed exactly once: "
            f"{result.get('updateSeenCount')!r}/{result.get('uniqueUpdateSeenCount')!r}"
        )
    if result.get("snapshotSeen") is not True:
        _fail("the authoritative TaskList id was not marked seen")
    next_work = result.get("next")
    if (
        not isinstance(next_work, dict)
        or next_work.get("id") != "2"
        or next_work.get("completedIds") != []
    ):
        _fail(f"the twenty-update list selected the wrong next task: {next_work!r}")
    if result.get("completionCredits") != []:
        _fail("the twenty-update list fabricated completion credit")

    return [
        "worklist component: twenty reordered updates apply once and a duplicate is inert",
        "worklist component: TaskList reconciles the omitted mutation and keeps in-progress priority",
    ]


def _component_non_task_tool(plugin: Path) -> str:
    worklist = _update(plugin, None, _create("1", "Review", "create-review"))
    bash = _tool(
        "Bash",
        {"command": "printf review"},
        {"success": True, "stdout": "review"},
        "bash-review",
    )
    after_bash = _update(plugin, worklist, bash)
    if not _json_equal(after_bash, worklist):
        _fail("a non-task tool changed the native work list")
    if after_bash.get("completionCredits") != []:
        _fail("a non-task tool earned completion credit")
    return "worklist component: a real non-task tool earns no completion credit"


def component(name: str, plugin: Path) -> list[str]:
    if name != "worklist":
        raise ValueError(f"unknown worklist component: {name!r}")
    _module_path(plugin)
    labels: list[str] = []
    labels.extend(_component_native(plugin))
    labels.extend(_component_edits_and_terminal(plugin))
    labels.extend(_component_dependencies(plugin))
    labels.extend(_component_ownership(plugin))
    labels.extend(_component_missing_identity(plugin))
    labels.extend(_component_snapshot_freshness(plugin))
    labels.extend(_component_resume_and_wait(plugin))
    labels.extend(_component_todo(plugin))
    labels.extend(_component_twenty_updates(plugin))
    labels.append(_component_non_task_tool(plugin))
    return labels
