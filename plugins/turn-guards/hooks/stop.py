#!/usr/bin/env python3
"""Native hook boundary and command entry for turn guards.

The classic hooks in hooks.json forward SessionStart, UserPromptSubmit, Stop,
PostToolUse, and StopFailure through this file. No hooks/state/bridge.py means
every known native event is a no-op. The command mode answers /turn-guards from
the same entry.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import runpy
import sys
import time
from pathlib import Path

TAG = "turn-guards-native"
EVENTS = frozenset({"SessionStart", "UserPromptSubmit", "Stop", "PostToolUse", "StopFailure"})
GUARDS = frozenset({"loop", "stall", "stop"})
HERE = Path(__file__).resolve().parent
BRIDGE = HERE / "state" / "bridge.py"
USAGE = (
    "Usage: /turn-guards status | /turn-guards loop on|off | "
    "/turn-guards stall on|off | /turn-guards stop on|off"
)
STATUS_INACTIVE = (
    "inactive: /turn-guards status reports capability only. The loop, stall, and "
    "stop guards are inactive because the guard state bridge, policy, and "
    "adapters are not installed; native hook events pass through."
)


def _read_json():
    try:
        value = json.load(sys.stdin)
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _write_json(value):
    sys.stdout.write(json.dumps(value, separators=(",", ":")) + "\n")


def _abs_path(value):
    return isinstance(value, str) and value != "" and os.path.isabs(value)


def _event_id(value):
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _call_bridge(request):
    if not BRIDGE.is_file():
        return None
    output = io.StringIO()
    old_stdin, old_stdout, old_stderr, old_argv = sys.stdin, sys.stdout, sys.stderr, sys.argv
    old_path = list(sys.path)
    try:
        sys.stdin = io.StringIO(json.dumps(request, separators=(",", ":")))
        sys.stdout = output
        sys.stderr = io.StringIO()
        sys.argv = [str(BRIDGE)]
        sys.path.insert(0, str(BRIDGE.parent))
        try:
            runpy.run_path(str(BRIDGE), run_name="__main__")
        except SystemExit:
            pass
        except Exception:
            return None
    finally:
        sys.stdin, sys.stdout, sys.stderr, sys.argv = old_stdin, old_stdout, old_stderr, old_argv
        sys.path[:] = old_path
    text = output.getvalue().strip()
    if text == "":
        return None
    try:
        value = json.loads(text)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _last_assistant_text(transcript_path, session_id):
    if not isinstance(transcript_path, str) or transcript_path == "":
        return None
    last = None
    try:
        with open(transcript_path, "r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict) or row.get("type") != "assistant":
                    continue
                if isinstance(session_id, str) and session_id != "":
                    if row.get("sessionId") not in (None, "", session_id):
                        continue
                message = row.get("message")
                if not isinstance(message, dict):
                    continue
                content = message.get("content")
                if isinstance(content, str):
                    last = content
                    continue
                if not isinstance(content, list):
                    continue
                texts = [
                    block.get("text")
                    for block in content
                    if isinstance(block, dict)
                    and block.get("type") == "text"
                    and isinstance(block.get("text"), str)
                ]
                last = "".join(texts)
    except OSError:
        return None
    return last


def _requests_user_input(text):
    if not isinstance(text, str):
        return False
    trimmed = text.rstrip()
    while trimmed and trimmed[-1] in "*_`\"')]}":
        trimmed = trimmed[:-1].rstrip()
    if trimmed.endswith("?"):
        return True
    return bool(re.search(
        r"\b(?:please\s+(?:confirm|approve|choose|provide)|"
        r"need\s+your\s+(?:approval|input|decision)|"
        r"awaiting\s+(?:your\s+)?(?:approval|input|decision))\b",
        text.lower(),
    ))



def _transcript_generation(path):
    try:
        stat = os.stat(path)
        return f"{stat.st_size}:{stat.st_mtime_ns}"
    except (OSError, TypeError, ValueError):
        return "missing"


def _managed_restriction():
    path = Path("/etc/claude-code/managed-settings.json")
    try:
        return path.is_file() and not path.is_symlink()
    except OSError:
        return False


def _bridge_event(native):
    event_type = native.get("hook_event_name")
    if event_type not in EVENTS:
        return None
    transcript = native.get("transcript_path")
    basis = native.get("tool_use_id")
    if not isinstance(basis, str) or basis == "":
        basis = _event_id(native)
    event_id = basis
    if event_type == "Stop":
        # Stop input has no turn or step field. The native transcript changes
        # when a distinct step completes, while duplicate delivery of one Stop
        # sees the same generation.
        event_id = f"{basis}:{_transcript_generation(transcript)}"
    event = {
        "sessionId": native.get("session_id"),
        "promptId": native.get("prompt_id"),
        "type": event_type,
        "id": event_id,
    }
    event.update(native)
    return {
        "transcriptPath": transcript if _abs_path(transcript) else None,
        "event": event,
    }


def _native():
    native = _read_json()
    if native is None:
        return
    if native.get("hook_event_name") == "Stop" and (
        native.get("agent_id") in (None, "", "main")
    ):
        if _managed_restriction():
            # The policy file establishes the restriction; the bridge, not this
            # process, checks whether the exact active main step was observed.
            native["managedEngineAccessRequired"] = True
        text = _last_assistant_text(
            native.get("transcript_path"), native.get("session_id")
        )
        if _requests_user_input(text):
            # A direct question is an observed human wait in any profile.
            native["waiting"] = True
            native["userWaiting"] = True
    request = _bridge_event(native)
    if request is None:
        return
    response = _call_bridge(request)
    event_type = native["hook_event_name"]
    # Only Stop may deliver a continuation. The other native hooks still reach
    # the bridge to update state, but a pending or misrouted steer is ignored.
    if event_type != "Stop" or not isinstance(response, dict):
        return
    action = response.get("action")
    if not isinstance(action, dict) or action.get("kind") != "steer":
        return
    instruction = action.get("steer")
    if not isinstance(instruction, str) or instruction.strip() == "":
        return
    if action.get("guard") == "stop":
        subject = _singular_unreceipted_task_subject(response.get("state"), action, instruction)
        if subject is not None:
            instruction = (
                f"A verified authoritative task remains open: {subject}. "
                "Continue that task before finishing."
            )
    _write_json({
        "hookSpecificOutput": {
            "hookEventName": "Stop",
            "additionalContext": instruction,
        }
    })


ACTIVE_TASK_STATUSES = frozenset({
    "pending", "in_progress", "open", "todo", "not_started", "active",
    "started", "working",
})


def _singular_unreceipted_task_subject(state, action, instruction):
    """Name the sole active task only for an uncommitted generic continuation.

    A policy-selected action with a receipt is rendered verbatim. This fallback
    exists for an unreceipted ``Continue`` action with exactly one active task;
    it never ranks or chooses among competing tasks.
    """
    for key in ("cueReceipt", "actionReceipt", "originReceipt", "receipt"):
        value = action.get(key) if isinstance(action, dict) else None
        if isinstance(value, str) and value != "":
            return None
    if not re.fullmatch(
        r"continue(?:\s+(?:the|this|that)\s+(?:task|work|item|request))?[.!]?",
        instruction.strip(),
        re.IGNORECASE,
    ):
        return None
    worklist = state.get("worklist") if isinstance(state, dict) else None
    items = worklist.get("items") if isinstance(worklist, dict) else None
    if not isinstance(items, list):
        return None
    active = []
    for item in items:
        if not isinstance(item, dict):
            continue
        status = str(item.get("status") or "").strip().lower()
        subject = item.get("subject")
        if status not in ACTIVE_TASK_STATUSES:
            continue
        if not isinstance(subject, str) or subject.strip() == "":
            continue
        active.append(subject.strip())
    if len(active) != 1 or active[0] in instruction:
        return None
    return active[0]


def _command_request(payload):
    controls = payload.get("controls")
    if not isinstance(controls, dict):
        return None
    kind = controls.get("kind")
    if kind not in {"status", "toggle"}:
        return None
    if kind == "toggle":
        guard = controls.get("guard")
        enabled = controls.get("enabled")
        if guard not in GUARDS or not isinstance(enabled, bool):
            return None
        event = {
            "sessionId": None,
            "promptId": payload.get("promptId"),
            "type": "toggle",
            "id": f"toggle:{time.time_ns()}:{_event_id(controls)}",
            "guard": guard,
            "enabled": enabled,
        }
    else:
        event = {
            "sessionId": None,
            "promptId": payload.get("promptId"),
            "type": "status",
            "id": f"status:{time.time_ns()}:{_event_id({'promptId': payload.get('promptId')})}",
        }
    transcript = payload.get("transcriptPath")
    if isinstance(transcript, str) and transcript != "":
        event["sessionId"] = Path(transcript).stem
        event["transcriptPath"] = transcript
    return {
        "transcriptPath": transcript if _abs_path(transcript) else None,
        "event": event,
    }


def _settings_values(state):
    if not isinstance(state, dict):
        return None
    settings = state.get("settings")
    if not isinstance(settings, dict):
        return None
    values = {}
    for guard in ("loop", "stall", "stop"):
        value = settings.get(guard)
        if not isinstance(value, bool):
            return None
        values[guard] = value
    return values


def _settings_text(values):
    return " ".join(
        f"{guard}={'on' if values[guard] else 'off'}"
        for guard in ("loop", "stall", "stop")
    )


def _engine_diagnostic(turn):
    access = turn.get("engineAccess")
    status = access.get("status") if isinstance(access, dict) else None
    if status == "observed":
        return "engineAccess=observed"
    if status == "unobserved":
        return "engineAccess=unobserved; engine request projection unavailable on this step"
    return "engineAccess=unknown"


def _state_diagnostic(state):
    turn = state.get("turn") if isinstance(state, dict) else None
    if not isinstance(turn, dict):
        turn = {}
    pending = turn.get("pending")
    pending_kind = pending.get("kind") if isinstance(pending, dict) else None
    terminal = "yes" if turn.get("terminal") is True else "no"
    unconsumed = ""
    if (
        turn.get("terminal") is not True
        and pending_kind in ("loop", "stall")
        and isinstance(pending.get("cueReceipt"), str)
        and pending.get("cueReceipt") != ""
    ):
        unconsumed = "; cut=unconsumed; recovery=incomplete"
    reason = turn.get("terminalReason")
    if not isinstance(reason, str) or reason == "":
        reason = "none"
    host_cap = turn.get("hostCap")
    if isinstance(host_cap, bool) or not isinstance(host_cap, int) or host_cap < 0:
        host_cap = 8
    return (
        f"pending={pending_kind or 'none'}{unconsumed}; terminal={terminal}; reason={reason}; "
        f"{_engine_diagnostic(turn)}; "
        f"loopHits={_count(turn.get('loopHits'))} stallHits={_count(turn.get('stallHits'))} "
        f"continuations={_count(turn.get('continuations'))}/110 "
        f"compactions={_count(turn.get('compactions'))} "
        f"host={_count(turn.get('hostConsecutive'))}/{host_cap}"
    )


def _count(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    if value < 0:
        return 0
    return int(value)


def _command(payload):
    controls = payload.get("controls")
    if not isinstance(controls, dict) or controls.get("kind") not in {"status", "toggle"}:
        print(USAGE)
        return 2
    if controls.get("kind") == "toggle":
        guard = controls.get("guard")
        enabled = controls.get("enabled")
        if guard not in GUARDS or not isinstance(enabled, bool):
            print(USAGE)
            return 2

    if not BRIDGE.is_file():
        if controls["kind"] == "toggle":
            action = "enabled" if controls["enabled"] else "disabled"
            print(
                f"unavailable: the {controls['guard']} guard was not {action} because the "
                "guard state bridge, policy, and adapters are not installed. "
                "No guard setting changed."
            )
            return 1
        print(STATUS_INACTIVE)
        return 0

    request = _command_request(payload)
    if request is None:
        print(USAGE)
        return 2
    response = _call_bridge(request)
    if not isinstance(response, dict):
        print("unavailable: the guard state bridge did not return a state.")
        return 1
    values = _settings_values(response.get("state"))
    if values is None:
        print("unavailable: the guard state bridge returned no qualified settings.")
        return 1
    settings = _settings_text(values)
    if controls["kind"] == "toggle":
        if values[controls["guard"]] != controls["enabled"]:
            print(f"unavailable: the {controls['guard']} guard setting did not change.")
            return 1
        print(f"applied: {controls['guard']}={'on' if controls['enabled'] else 'off'}; {settings}")
        return 0
    print(f"capability: state bridge answered; {settings}; {_state_diagnostic(response.get('state'))}")
    return 0


def main(argv):
    if len(argv) < 2 or argv[1] != TAG:
        return 0
    if len(argv) == 2:
        _native()
        return 0
    if len(argv) == 3 and argv[2] == "command":
        payload = _read_json()
        if payload is None:
            print(USAGE)
            return 2
        return _command(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
