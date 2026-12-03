#!/usr/bin/env python3
"""Atomic SQLite bridge between native Claude hooks and the pure recovery policy.

The bridge reads one JSON object ``{"transcriptPath": ..., "event": ...}`` from
standard input. It validates that the path is a native session transcript under
the configured ``projects`` root, then applies one event in a SQLite
``BEGIN IMMEDIATE`` transaction. State lives in a private per-session sibling
directory; native transcript files are opened read-only and never changed.

Native ``SessionStart`` with ``source=fork`` can arrive before inherited rows
are flushed. While that exact lineage is unresolved, ``state.turn.forkPending``
is true; registration must withhold projection that depends on inherited guard
enablement until it is false. A later ``begin``, ``status``, local ``toggle``,
or ``Stop`` validates the complete native lineage once and clears the flag. The
field is present as a boolean in every stored state and is false when no fork
lineage is pending.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[2]
BRIDGE = Path(__file__).resolve()
TRANSITION = BRIDGE.parent / "transition.mjs"
STOP_HOOK = ROOT / "hooks" / "stop.py"
TAG = "turn-guards-native"
DEFAULT_HOST_CAP = 8
MAX_EVENT_BYTES = 1_000_000
MAX_STATE_BYTES = 1_000_000
MAX_TRANSCRIPT_BYTES = 16_000_000
BUSY_TIMEOUT_MS = 15_000
NODE_TIMEOUT_SECONDS = 12
NATIVE_TYPES = {
    "UserPromptSubmit", "Stop", "PostToolUse", "StopFailure", "SessionStart",
}
PURE_TYPES = {
    "prompt", "begin", "engineAccess", "cut", "finish", "stop", "tool",
    "snapshot", "compacted", "compaction", "compact", "failure", "interrupt",
    "toggle", "status", "fork", "session_start", "sessionStart",
}
GUARDS = {"loop", "stall", "stop"}
NATIVE_ASSISTANT_RECEIPT = "native-stop-assistant:"
NATIVE_PENDING_RECEIPT = "native-stop-pending-cut:"
FORK_RECONCILE_SECONDS = 0.25
FORK_RECONCILE_INTERVAL_SECONDS = 0.01
FORK_RESOLVE_EVENTS = frozenset({
    "begin", "status", "toggle", "SessionStart", "Stop", "stop", "cut",
})
FORK_ACTION_EVENTS = frozenset({"cut", "Stop", "stop"})
JS_TRIM_CHARS = (
    "\u0009\u000a\u000b\u000c\u000d\u0020\u00a0\u1680"
    "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008"
    "\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
)


class BridgeError(RuntimeError):
    """Input or storage is unsafe; callers must not infer a guard decision."""


def _emit(value: Mapping[str, Any]) -> None:
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    sys.stdout.write(text + "\n")


def _fail(message: str, code: int = 1) -> "NoReturn":
    sys.stderr.write(f"turn-guards bridge: {message}\n")
    raise SystemExit(code)


def _load_input() -> dict[str, Any]:
    try:
        raw = sys.stdin.read(MAX_EVENT_BYTES + 1)
    except OSError as exc:
        raise BridgeError(f"could not read stdin: {exc}") from exc
    if len(raw.encode("utf-8", "replace")) > MAX_EVENT_BYTES:
        raise BridgeError("event input is too large")
    try:
        value = json.loads(raw)
    except ValueError as exc:
        raise BridgeError(f"invalid JSON input: {exc.msg}") from exc
    if not isinstance(value, dict):
        raise BridgeError("input must be one JSON object")
    return value


def _canonical_uuid(value: Any) -> str | None:
    if not isinstance(value, str) or value == "":
        return None
    try:
        parsed = uuid.UUID(value)
    except (ValueError, AttributeError, TypeError):
        return None
    canonical = str(parsed)
    if value.lower() != canonical:
        return None
    return canonical


def _config_root() -> Path:
    raw = os.environ.get("CLAUDE_CONFIG_DIR")
    if raw is None or raw == "":
        home = os.environ.get("HOME")
        if not home:
            raise BridgeError("CLAUDE_CONFIG_DIR is not set")
        raw = str(Path(home) / ".claude")
    path = Path(raw).expanduser()
    if not path.is_absolute():
        raise BridgeError("CLAUDE_CONFIG_DIR must be absolute")
    try:
        resolved = path.resolve(strict=True)
    except OSError as exc:
        raise BridgeError(f"configuration root is unavailable: {exc}") from exc
    if not resolved.is_dir():
        raise BridgeError("configuration root is not a directory")
    projects = resolved / "projects"
    try:
        info = os.stat(projects, follow_symlinks=False)
    except FileNotFoundError:
        # The stock interactive host may not create this directory until after
        # the first UserPromptSubmit hook. A validated transcript path may
        # create it later; unresolved input must not create it.
        return resolved
    except OSError as exc:
        raise BridgeError(f"configuration projects root is unavailable: {exc}") from exc
    if stat.S_ISLNK(info.st_mode):
        raise BridgeError("configuration projects root must not be a symbolic link")
    if not stat.S_ISDIR(info.st_mode):
        raise BridgeError("configuration projects root is unsafe")
    return resolved


def _assert_no_symlink_components(root: Path, target: Path) -> None:
    """Reject symlinks in the unexpanded path from a trusted root to target."""
    try:
        relative = target.relative_to(root)
    except ValueError as exc:
        raise BridgeError("transcriptPath escapes the configuration projects root") from exc
    current = root
    for part in relative.parts:
        if part in ("", ".", ".."):
            raise BridgeError("transcriptPath contains an unsafe component")
        current = current / part
        try:
            if current.is_symlink():
                raise BridgeError("transcriptPath contains a symbolic link")
            if current.exists() and current != target and not current.is_dir():
                raise BridgeError("transcriptPath has a non-directory parent")
        except OSError as exc:
            raise BridgeError(f"could not inspect transcriptPath: {exc}") from exc


def _session_paths(transcript: Any, declared_session: Any) -> tuple[str, Path, Path]:
    if not isinstance(transcript, str) or transcript == "":
        raise BridgeError("trustworthy transcriptPath is required")
    raw = Path(transcript)
    if not raw.is_absolute():
        raise BridgeError("transcriptPath must be absolute")
    if ".." in raw.parts:
        raise BridgeError("transcriptPath contains traversal")
    if raw.suffix != ".jsonl":
        raise BridgeError("transcriptPath must name a .jsonl native transcript")
    session = _canonical_uuid(raw.stem)
    if session is None:
        raise BridgeError("transcript filename must be a canonical session UUID")
    if declared_session not in (None, ""):
        declared = _canonical_uuid(declared_session)
        if declared is None or declared != session:
            raise BridgeError("event sessionId does not match transcriptPath")

    config = _config_root()
    projects = config / "projects"
    project_dir = raw.parent
    if project_dir == projects or project_dir.parent != projects:
        raise BridgeError("transcriptPath must be a direct child of the projects root")
    _assert_no_symlink_components(projects, project_dir)
    if project_dir.exists():
        if project_dir.is_symlink() or not project_dir.is_dir():
            raise BridgeError("transcript project directory is unsafe")
    if raw.exists():
        if raw.is_symlink() or not raw.is_file():
            raise BridgeError("transcriptPath must name a regular native transcript")
    try:
        resolved_parent = project_dir.resolve(strict=False)
    except OSError as exc:
        raise BridgeError(f"could not resolve transcript parent: {exc}") from exc
    if resolved_parent.parent != projects or resolved_parent == projects:
        raise BridgeError("transcriptPath must be a direct child of the projects root")
    return session, resolved_parent / raw.name, resolved_parent


def _directory_identity(info: os.stat_result) -> tuple[int, int]:
    return info.st_dev, info.st_ino


def _open_native_directory(path: Path, label: str) -> int:
    """Open one validated directory without following its final component."""
    try:
        descriptor = os.open(
            path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        )
    except OSError as exc:
        raise BridgeError(f"{label} is unavailable: {exc}") from exc
    try:
        info = os.fstat(descriptor)
    except OSError as exc:
        os.close(descriptor)
        raise BridgeError(f"could not inspect {label}: {exc}") from exc
    if not stat.S_ISDIR(info.st_mode):
        os.close(descriptor)
        raise BridgeError(f"{label} is not a directory")
    return descriptor


def _path_names_descriptor(path: Path, descriptor: int) -> bool:
    """Return whether ``path`` still names the directory open as ``descriptor``."""
    try:
        current = os.open(
            path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        )
    except OSError:
        return False
    try:
        expected = os.fstat(descriptor)
        actual = os.fstat(current)
        return _directory_identity(expected) == _directory_identity(actual)
    except OSError:
        return False
    finally:
        os.close(current)


def _ensure_directory_at(
    parent_fd: int, name: str, label: str
) -> int | None:
    """Create or open one child directory through its validated parent handle."""
    if name in ("", ".", "..") or "/" in name or os.sep in name:
        raise BridgeError(f"{label} has an unsafe name")
    created: os.stat_result | None = None
    try:
        os.mkdir(name, 0o700, dir_fd=parent_fd)
    except FileExistsError:
        pass
    except OSError as exc:
        raise BridgeError(f"could not create {label}: {exc}") from exc
    else:
        try:
            created = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        except OSError as exc:
            raise BridgeError(f"could not inspect the new {label}: {exc}") from exc
        if not stat.S_ISDIR(created.st_mode):
            raise BridgeError(f"{label} is not a directory")

    try:
        descriptor = os.open(
            name,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
            dir_fd=parent_fd,
        )
    except OSError as exc:
        raise BridgeError(f"{label} is unavailable: {exc}") from exc
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISDIR(info.st_mode):
            raise BridgeError(f"{label} is not a directory")
        if created is not None:
            if _directory_identity(info) != _directory_identity(created):
                os.close(descriptor)
                return None
            os.fchmod(descriptor, 0o700)
        return descriptor
    except OSError as exc:
        os.close(descriptor)
        raise BridgeError(f"could not secure the new {label}: {exc}") from exc
    except BaseException:
        os.close(descriptor)
        raise


def _ensure_native_directory(path: Path, label: str) -> bool:
    """Create one missing native directory and leave existing modes untouched."""
    parent_fd = _open_native_directory(path.parent, f"{label} parent")
    try:
        descriptor = _ensure_directory_at(parent_fd, path.name, label)
        if descriptor is None:
            return False
        try:
            return _path_names_descriptor(path, descriptor)
        finally:
            os.close(descriptor)
    finally:
        os.close(parent_fd)


def _ensure_project_dir(path: Path) -> bool:
    return _ensure_native_directory(path, "native project directory")


def _prepare_native_project(config: Path, project_dir: Path) -> int:
    """Create and validate the native project hierarchy, returning its handle."""
    config_fd = _open_native_directory(config, "configuration root")
    try:
        projects = config / "projects"
        projects_fd = _ensure_directory_at(
            config_fd, projects.name, "configuration projects root"
        )
        if projects_fd is None:
            raise BridgeError("configuration projects root changed during creation")
        try:
            if not _path_names_descriptor(projects, projects_fd):
                raise BridgeError("configuration projects root changed during creation")
            project_fd = _ensure_directory_at(
                projects_fd, project_dir.name, "native project directory"
            )
            if project_fd is None:
                raise BridgeError("native project directory changed during creation")
            try:
                if not _path_names_descriptor(project_dir, project_fd):
                    raise BridgeError("native project directory changed during creation")
            except BaseException:
                os.close(project_fd)
                raise
            return project_fd
        finally:
            os.close(projects_fd)
    finally:
        os.close(config_fd)


def _private_dir(path: Path) -> None:
    if path.is_symlink():
        raise BridgeError("state path is a symbolic link")
    try:
        path.mkdir(mode=0o700, parents=False, exist_ok=True)
    except FileExistsError as exc:
        raise BridgeError(f"state path is not a directory: {path}") from exc
    except OSError as exc:
        raise BridgeError(f"could not create state directory: {exc}") from exc
    if path.is_symlink() or not path.is_dir():
        raise BridgeError("state path is not a private directory")
    try:
        os.chmod(path, 0o700)
    except OSError as exc:
        raise BridgeError(f"could not secure state directory: {exc}") from exc


def _state_directory(project_dir: Path, session: str) -> Path:
    # Keep the store beside, but distinct from, the native transcript. This is
    # safe before the transcript or its project directory exists.
    return project_dir / f".turn-guards-{session}"


def _connect(db_path: Path) -> sqlite3.Connection:
    if db_path.is_symlink():
        raise BridgeError("state store must not be a symbolic link")
    if db_path.exists() and not db_path.is_file():
        raise BridgeError("state store must be a regular file")
    try:
        connection = sqlite3.connect(
            str(db_path), timeout=BUSY_TIMEOUT_MS / 1000.0, isolation_level=None
        )
    except sqlite3.Error as exc:
        raise BridgeError(f"could not open state store: {exc}") from exc
    connection.row_factory = sqlite3.Row
    try:
        connection.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA synchronous=FULL")
        connection.execute("PRAGMA foreign_keys=ON")
        info = os.stat(db_path, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode):
            raise BridgeError("state store must be a regular file")
        os.chmod(db_path, 0o600)
        for suffix in ("-wal", "-shm"):
            sidecar = Path(str(db_path) + suffix)
            if sidecar.is_symlink():
                raise BridgeError("state store sidecar must not be a symbolic link")
            if sidecar.exists():
                if not sidecar.is_file():
                    raise BridgeError("state store sidecar must be a regular file")
                os.chmod(sidecar, 0o600)
    except BridgeError:
        connection.close()
        raise
    except (sqlite3.Error, OSError) as exc:
        connection.close()
        raise BridgeError(f"could not configure state store: {exc}") from exc
    return connection


def _connect_with_retry(db_path: Path) -> sqlite3.Connection:
    """Wait out a concurrent first-open WAL transition on the state store."""
    deadline = time.monotonic() + BUSY_TIMEOUT_MS / 1000.0
    while True:
        try:
            return _connect(db_path)
        except BridgeError as exc:
            cause = exc.__cause__
            locked = (
                isinstance(cause, sqlite3.OperationalError)
                and any(word in str(cause).lower() for word in ("locked", "busy"))
            )
            if not locked or time.monotonic() >= deadline:
                raise
            time.sleep(0.02)


def _schema(connection: sqlite3.Connection) -> None:
    # ``executescript`` would implicitly commit the surrounding BEGIN IMMEDIATE
    # on older Python drivers, so issue each statement explicitly.
    statements = (
        """
        CREATE TABLE IF NOT EXISTS session_state (
            session_id TEXT PRIMARY KEY,
            source TEXT NOT NULL,
            state_json TEXT NOT NULL,
            updated_at_ms INTEGER NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS event_receipts (
            session_id TEXT NOT NULL,
            prompt_id TEXT NOT NULL,
            event_id TEXT NOT NULL,
            created_at_ms INTEGER NOT NULL,
            PRIMARY KEY (session_id, prompt_id, event_id)
        ) WITHOUT ROWID
        """,
        """
        CREATE INDEX IF NOT EXISTS event_receipts_age
            ON event_receipts (session_id, created_at_ms DESC)
        """,
        """
        CREATE TABLE IF NOT EXISTS native_step_finishes (
            session_id TEXT NOT NULL,
            prompt_id TEXT NOT NULL,
            step_key TEXT NOT NULL,
            row_uuid TEXT NOT NULL,
            text_hash TEXT,
            rendered_hash TEXT,
            updated_at_ms INTEGER NOT NULL,
            PRIMARY KEY (session_id, step_key)
        ) WITHOUT ROWID
        """,
        """
        CREATE INDEX IF NOT EXISTS native_step_finishes_age
            ON native_step_finishes (session_id, updated_at_ms DESC)
        """,
        """
        CREATE INDEX IF NOT EXISTS native_step_finishes_row
            ON native_step_finishes (session_id, row_uuid)
        """,
    )
    for statement in statements:
        connection.execute(statement)
    columns = {
        row["name"] for row in connection.execute(
            "PRAGMA table_info(native_step_finishes)"
        )
    }
    if "rendered_hash" not in columns:
        connection.execute(
            "ALTER TABLE native_step_finishes ADD COLUMN rendered_hash TEXT"
        )


def _get_state(connection: sqlite3.Connection, session: str) -> dict[str, Any] | None:
    row = connection.execute(
        "SELECT state_json FROM session_state WHERE session_id = ?", (session,)
    ).fetchone()
    if row is None:
        return None
    try:
        value = json.loads(row["state_json"])
    except (TypeError, ValueError) as exc:
        raise BridgeError(f"stored state is not valid JSON: {exc}") from exc
    if not isinstance(value, dict):
        raise BridgeError("stored state is not an object")
    return value


def _record_native_finish(
    connection: sqlite3.Connection,
    session: str,
    prompt: str,
    step: str,
    row_uuid: Any,
    text_hash: Any,
    rendered_hash: Any,
) -> None:
    connection.execute(
        "DELETE FROM native_step_finishes WHERE session_id=? AND step_key=?",
        (session, step),
    )
    if isinstance(row_uuid, str) and row_uuid:
        connection.execute(
            "INSERT INTO native_step_finishes "
            "(session_id, prompt_id, step_key, row_uuid, text_hash, "
            "rendered_hash, updated_at_ms) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(session_id, step_key) DO UPDATE SET "
            "prompt_id=excluded.prompt_id, row_uuid=excluded.row_uuid, "
            "text_hash=excluded.text_hash, rendered_hash=excluded.rendered_hash, "
            "updated_at_ms=excluded.updated_at_ms",
            (
                session, prompt, step, row_uuid,
                text_hash if isinstance(text_hash, str) and text_hash else None,
                rendered_hash if isinstance(rendered_hash, str) and rendered_hash else None,
                int(time.time() * 1000),
            ),
        )
    connection.execute(
        "DELETE FROM native_step_finishes WHERE session_id=? AND step_key IN ("
        "SELECT step_key FROM native_step_finishes WHERE session_id=? "
        "ORDER BY updated_at_ms DESC, step_key DESC LIMIT -1 OFFSET 512)",
        (session, session),
    )


def _read_native_finish(
    connection: sqlite3.Connection, session: str, prompt: str, step: str
) -> dict[str, str | None] | None:
    row = connection.execute(
        "SELECT row_uuid, text_hash, rendered_hash FROM native_step_finishes "
        "WHERE session_id=? AND prompt_id=? AND step_key=?",
        (session, prompt, step),
    ).fetchone()
    if row is None:
        return None
    row_uuid = row["row_uuid"]
    if not isinstance(row_uuid, str) or not row_uuid:
        return None
    text_hash = row["text_hash"]
    rendered_hash = row["rendered_hash"]
    return {
        "rowUuid": row_uuid,
        "textHash": text_hash if isinstance(text_hash, str) and text_hash else None,
        "renderedHash": rendered_hash if isinstance(rendered_hash, str) and rendered_hash else None,
    }


def _native_finish_steps(
    connection: sqlite3.Connection, session: str, prompt: str, row_uuid: str
) -> set[str]:
    rows = connection.execute(
        "SELECT step_key FROM native_step_finishes "
        "WHERE session_id=? AND prompt_id=? AND row_uuid=?",
        (session, prompt, row_uuid),
    ).fetchall()
    return {
        row["step_key"] for row in rows
        if isinstance(row["step_key"], str) and row["step_key"]
    }


def _event_identity(event: Mapping[str, Any], state: Mapping[str, Any] | None) -> tuple[str, str]:
    native = event.get("_bridgeReceiptId") if event.get("type") == "stop" else None
    raw = native if isinstance(native, str) and native else event.get("id")
    if isinstance(raw, str) and raw:
        event_id = raw
    elif isinstance(raw, (int, float)):
        event_id = str(raw)
    else:
        encoded = json.dumps(event, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        event_id = "sha256:" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()
    prompt = event.get("promptId") or event.get("prompt_id")
    if not isinstance(prompt, str):
        turn = state.get("turn") if isinstance(state, dict) else None
        prompt = turn.get("promptId") if isinstance(turn, dict) else None
    prompt_key = prompt if isinstance(prompt, str) else ""
    return event_id, prompt_key


def _receipt_seen(connection: sqlite3.Connection, session: str, prompt: str, event_id: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM event_receipts WHERE session_id=? AND prompt_id=? AND event_id=?",
        (session, prompt, event_id),
    ).fetchone()
    return row is not None


def _record_receipt(connection: sqlite3.Connection, session: str, prompt: str, event_id: str) -> None:
    now = int(time.time() * 1000)
    connection.execute(
        "INSERT OR IGNORE INTO event_receipts "
        "(session_id, prompt_id, event_id, created_at_ms) VALUES (?, ?, ?, ?)",
        (session, prompt, event_id, now),
    )
    connection.execute(
        "DELETE FROM event_receipts WHERE session_id=? AND event_id IN ("
        "SELECT event_id FROM event_receipts WHERE session_id=? "
        "ORDER BY created_at_ms DESC, event_id DESC LIMIT -1 OFFSET 4096)",
        (session, session),
    )


def _state_size(state: Mapping[str, Any]) -> int:
    return len(json.dumps(state, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _store_state(connection: sqlite3.Connection, session: str, source: str, state: Mapping[str, Any]) -> None:
    if _state_size(state) > MAX_STATE_BYTES:
        raise BridgeError("transition state exceeds the bounded store limit")
    payload = json.dumps(state, ensure_ascii=False, separators=(",", ":"))
    connection.execute(
        "INSERT INTO session_state (session_id, source, state_json, updated_at_ms) "
        "VALUES (?, ?, ?, ?) "
        "ON CONFLICT(session_id) DO UPDATE SET source=excluded.source, "
        "state_json=excluded.state_json, updated_at_ms=excluded.updated_at_ms",
        (session, source, payload, int(time.time() * 1000)),
    )


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    if path.is_symlink():
        raise BridgeError("native transcript is a symbolic link")
    try:
        if path.stat().st_size > MAX_TRANSCRIPT_BYTES:
            raise BridgeError("native transcript is too large to inspect safely")
        rows: list[dict[str, Any]] = []
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    value = json.loads(line)
                except ValueError:
                    continue
                if isinstance(value, dict):
                    rows.append(value)
        return rows
    except OSError as exc:
        raise BridgeError(f"could not read native transcript: {exc}") from exc


def _content_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if not isinstance(value, list):
        return ""
    parts: list[str] = []
    for block in value:
        if isinstance(block, dict) and block.get("type") == "text":
            text = block.get("text")
            if isinstance(text, str):
                parts.append(text)
    return "\n".join(parts)


def _text_fingerprint(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    return "sha256:" + hashlib.sha256(value.encode("utf-8")).hexdigest()


def _classic_stop_render(value: Any) -> str | None:
    """Return the stock Stop hook's trimmed view of one assistant text value.

    The stock CLI builds ``last_assistant_message`` from the final assistant
    content with JavaScript ``trim()``. This alternate view is recorded only
    behind the qualified synthetic-cut finish path below.
    """
    if not isinstance(value, str):
        return None
    rendered = value.strip(JS_TRIM_CHARS)
    return rendered or None


def _last_assistant_message(event: Mapping[str, Any]) -> str | None:
    for key in ("last_assistant_message", "lastAssistantMessage"):
        value = event.get(key)
        if isinstance(value, str):
            return value
    return None


def _stop_failure(event: Mapping[str, Any]) -> bool:
    status = event.get("status")
    return (
        event.get("aborted") is True
        or event.get("error") is True
        or event.get("failure") is True
        or event.get("interrupted") is True
        or event.get("userAbort") is True
        or (isinstance(status, str)
            and status.lower() in {"aborted", "failed", "error", "interrupted"})
    )


def _prompt_row(rows: list[dict[str, Any]], prompt_id: str | None) -> dict[str, Any] | None:
    for row in reversed(rows):
        if row.get("type") != "user" or row.get("isSidechain") is True:
            continue
        message = row.get("message")
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        if prompt_id is not None and row.get("promptId") != prompt_id:
            continue
        if _content_text(message.get("content")) == "":
            continue
        return row
    return None


def _row_in_session(row: Mapping[str, Any], session: str | None) -> bool:
    value = row.get("sessionId")
    return value in (None, "", session)


def _main_user_prompt(row: Mapping[str, Any], session: str | None) -> bool:
    if row.get("type") != "user" or row.get("isSidechain") is True:
        return False
    if not _row_in_session(row, session):
        return False
    message = row.get("message")
    if not isinstance(message, dict) or message.get("role") != "user":
        return False
    if isinstance(row.get("pluginPrompt"), dict):
        return True
    return _content_text(message.get("content")).strip() != ""


def _prompt_bounds(
    rows: list[dict[str, Any]], prompt_id: str | None, session: str | None
) -> tuple[int, int] | None:
    if prompt_id is None:
        return None
    start = next(
        (
            index for index, row in enumerate(rows)
            if _main_user_prompt(row, session) and row.get("promptId") == prompt_id
        ),
        None,
    )
    if start is None:
        return None
    end = len(rows)
    for index in range(start + 1, len(rows)):
        row = rows[index]
        if _main_user_prompt(row, session) and row.get("promptId") not in (None, prompt_id):
            end = index
            break
    return start, end


def _own_assistant_row(
    row: Mapping[str, Any], prompt_id: str | None, session: str | None
) -> bool:
    if row.get("type") != "assistant" or row.get("isSidechain") is True:
        return False
    if not _row_in_session(row, session):
        return False
    if row.get("madeBy") not in (None, "model"):
        return False
    row_prompt = row.get("promptId")
    if row_prompt not in (None, prompt_id):
        return False
    request_session = row.get("requestSessionId")
    if request_session not in (None, "", session):
        # An inherited parent assistant row is not this session's finish.
        return False
    message = row.get("message")
    return isinstance(message, dict)


def _assistant_view(row: Mapping[str, Any], index: int) -> dict[str, Any]:
    message = row["message"]
    result = dict(row)
    result["_text"] = _content_text(message.get("content"))
    result["_rowIndex"] = index
    return result


def _last_assistant(
    rows: list[dict[str, Any]], prompt_id: str | None, session: str | None
) -> dict[str, Any] | None:
    """Return the last main assistant row strictly inside ``prompt_id``.

    Native assistant rows usually omit promptId. Their prompt boundary comes
    from the genuine user row that started the prompt. Rows before that user
    row, and rows after the next different user prompt, cannot own the finish.
    """
    bounds = _prompt_bounds(rows, prompt_id, session)
    if bounds is None:
        return None
    start, end = bounds
    for index in range(end - 1, start, -1):
        row = rows[index]
        if not _own_assistant_row(row, prompt_id, session):
            continue
        return _assistant_view(row, index)
    return None


def _assistant_by_uuid(
    rows: list[dict[str, Any]], prompt_id: str | None, session: str | None, row_uuid: str
) -> dict[str, Any] | None:
    bounds = _prompt_bounds(rows, prompt_id, session)
    if bounds is None:
        return None
    by_uuid = _rows_by_uuid(rows)
    if by_uuid is None or row_uuid not in by_uuid:
        return None
    index, row = by_uuid[row_uuid]
    start, end = bounds
    if not start <= index < end or not _own_assistant_row(row, prompt_id, session):
        return None
    return _assistant_view(row, index)


def _prompt_details(rows: list[dict[str, Any]], prompt_id: str | None) -> tuple[str, str, str | None, str | None]:
    row = _prompt_row(rows, prompt_id)
    if row is None:
        return "", "composer", None, None
    message = row.get("message") if isinstance(row.get("message"), dict) else {}
    text = _content_text(message.get("content"))
    origin_data = row.get("origin")
    origin = "composer"
    if isinstance(origin_data, dict) and origin_data.get("kind") == "plugin":
        origin = "plugin"
    elif row.get("pluginPrompt") or row.get("promptSource") == "system" and isinstance(origin_data, dict):
        if isinstance(origin_data, dict) and origin_data.get("kind") == "plugin":
            origin = "plugin"
    handoff_from = None
    if origin == "plugin":
        plugin_prompt = row.get("pluginPrompt")
        if isinstance(plugin_prompt, dict) and isinstance(plugin_prompt.get("text"), str):
            text = plugin_prompt["text"]
    row_uuid = row.get("uuid") if isinstance(row.get("uuid"), str) else None
    return text, origin, handoff_from, row_uuid


def _qualified_rendered_hash(
    event: Mapping[str, Any],
    state: Mapping[str, Any] | None,
    prompt: str | None,
    step: str,
    row_uuid: str | None,
    text: Any,
) -> str | None:
    """Return a digest for the classic render only at a proven synthetic cut.

    A normal or unsolicited finish must not create an alternate text identity.
    The reserved loop cut, active step and prompt, main actor, and synthetic
    finish together authorize the stock trim view as a second digest. Raw text
    hashing remains the finish's primary identity.
    """
    turn = state.get("turn") if isinstance(state, dict) else None
    if event.get("synthetic") is not True:
        return None
    if event.get("main") is False:
        return None
    if not _agent_is_main(event):
        return None
    if isinstance(turn, dict) and turn.get("main") is False:
        return None
    if not isinstance(prompt, str) or not prompt:
        return None
    if not isinstance(row_uuid, str) or not row_uuid:
        return None
    if _pending_cut_receipt(state, prompt, step) is None:
        return None
    rendered = _classic_stop_render(text)
    if rendered is None or rendered == text:
        return None
    return _text_fingerprint(rendered)


def _finish_message_matches(
    value: str, text_hash: str | None, rendered_hash: str | None
) -> bool:
    fingerprint = _text_fingerprint(value)
    return fingerprint is not None and (
        fingerprint == text_hash
        or (rendered_hash is not None and fingerprint == rendered_hash)
    )


def _finish_identity(
    event: Mapping[str, Any], state: Mapping[str, Any] | None
) -> dict[str, str | None] | None:
    turn = state.get("turn") if isinstance(state, dict) else None
    active_step = turn.get("stepKey") if isinstance(turn, dict) else None
    step = event.get("stepKey")
    if not isinstance(step, str) or not step or step != active_step:
        return None
    if event.get("aborted") is True or event.get("error") is True or event.get("waiting") is True:
        return None
    row_uuid = None
    for key in ("rowUuid", "row_uuid", "assistantRowUuid", "assistant_row_uuid"):
        value = event.get(key)
        if isinstance(value, str) and value:
            row_uuid = value
            break
    prompt = event.get("promptId")
    if not isinstance(prompt, str):
        prompt = turn.get("promptId") if isinstance(turn, dict) else None
    text = event.get("text")
    prompt_value = prompt if isinstance(prompt, str) else ""
    return {
        "stepKey": step,
        "promptId": prompt_value,
        "rowUuid": row_uuid,
        "textHash": _text_fingerprint(text) if isinstance(text, str) else None,
        "renderedHash": _qualified_rendered_hash(
            event, state, prompt_value, step, row_uuid, text
        ),
    }


def _pending_cut_receipt(
    state: Mapping[str, Any] | None, prompt_id: str | None, step: str | None
) -> str | None:
    turn = state.get("turn") if isinstance(state, dict) else None
    if not isinstance(turn, dict) or not isinstance(step, str) or not step:
        return None
    active_prompt = turn.get("promptId")
    if prompt_id is not None and active_prompt is not None and prompt_id != active_prompt:
        return None
    pending = turn.get("pending")
    if not isinstance(pending, dict) or pending.get("kind") != "loop":
        return None
    if pending.get("stepKey") != step:
        return None
    receipt = pending.get("cueReceipt", pending.get("receipt"))
    if not isinstance(receipt, str) or not receipt:
        return None
    return NATIVE_PENDING_RECEIPT + receipt


def _retire_pending_trim(
    state: dict[str, Any], step: Any, receipt: str
) -> None:
    """Retire the loop trim mark consumed by an unverified native Stop."""
    marks = state.get("marks")
    if not isinstance(marks, list):
        return
    for mark in marks:
        if not isinstance(mark, dict) or mark.get("retired") is True:
            continue
        if mark.get("kind") != "trim":
            continue
        if mark.get("ownerGuard", mark.get("guard")) != "loop":
            continue
        if not isinstance(step, str) or mark.get("stepKey") != step:
            continue
        mark_receipt = mark.get("cueReceipt", mark.get("receipt"))
        if mark_receipt != receipt:
            continue
        mark["retired"] = True
        mark["owned"] = False
        mark["eligible"] = False
        mark["projectable"] = False
        mark["evidenceOnly"] = True


def _native_stop_identity(
    event: Mapping[str, Any],
    state: Mapping[str, Any] | None,
    session: str,
    rows: list[dict[str, Any]],
    connection: sqlite3.Connection,
    prompt_id: str | None,
    step: str | None,
) -> dict[str, Any]:
    """Resolve a native Stop to one committed assistant row or pending cut.

    The handler's outer delivery id is not a model-finish identity. A finish
    recorded by the bridge identifies the row that the current step must use;
    otherwise the last own assistant row is considered only when the stock
    payload's message agrees with the transcript. TEXT is never used as the
    receipt identity by itself. A qualified synthetic-cut finish may also carry
    a digest of the stock Stop hook's trimmed render; matching either digest
    still binds the finish's reported row UUID, never a text-derived UUID.
    """
    turn = state.get("turn") if isinstance(state, dict) else None
    message = _last_assistant_message(event)
    prompt_key = prompt_id if isinstance(prompt_id, str) else (
        turn.get("promptId") if isinstance(turn, dict) and isinstance(turn.get("promptId"), str)
        else ""
    )
    finish = None
    if isinstance(step, str) and step:
        finish = _read_native_finish(connection, session, prompt_key, step)
    pending_receipt = _pending_cut_receipt(state, prompt_id, step)
    disk = _last_assistant(rows, prompt_id, session)
    disk_uuid = disk.get("uuid") if disk is not None and isinstance(disk.get("uuid"), str) else None
    disk_text = disk.get("_text") if disk is not None else None
    assistant: dict[str, Any] | None = None
    assistant_uuid: str | None = None
    text: str | None = None
    unflushed = False
    conflict: str | None = None

    if finish is not None:
        expected_uuid = finish["rowUuid"]
        finish_hash = finish["textHash"]
        rendered_hash = finish.get("renderedHash")
        exact = _assistant_by_uuid(rows, prompt_id, session, expected_uuid)
        if exact is not None:
            exact_hash = _text_fingerprint(exact.get("_text"))
            if finish_hash is not None and exact_hash != finish_hash:
                conflict = "confirmed finish and native row disagree"
            elif (message is not None and finish_hash is not None
                  and not _finish_message_matches(message, finish_hash, rendered_hash)):
                conflict = "native finish and handler message disagree"
            elif message is not None and finish_hash is None and message != exact.get("_text"):
                conflict = "native finish and handler message disagree"
            else:
                assistant = exact
                assistant_uuid = expected_uuid
                text = exact.get("_text")
        elif any(row.get("uuid") == expected_uuid for row in rows):
            conflict = "confirmed native finish is outside the native assistant scope"
        elif (message is not None and finish_hash is not None
              and _finish_message_matches(message, finish_hash, rendered_hash)):
            assistant_uuid = expected_uuid
            text = message
            unflushed = True
        else:
            conflict = "confirmed native finish is not observable"
    elif disk is not None:
        committed_steps = (
            _native_finish_steps(connection, session, prompt_key, disk_uuid)
            if isinstance(disk_uuid, str) and disk_uuid else set()
        )
        if any(committed != step for committed in committed_steps):
            conflict = "native assistant row belongs to an earlier committed step"
        elif message is not None and message != disk_text:
            conflict = "handler message and transcript row disagree"
        else:
            assistant = disk
            assistant_uuid = disk_uuid
            text = disk_text

    row_receipt = (
        NATIVE_ASSISTANT_RECEIPT + assistant_uuid
        if isinstance(assistant_uuid, str) and assistant_uuid else None
    )
    row_seen = bool(
        row_receipt
        and _receipt_seen(connection, session, prompt_key, row_receipt)
    )
    pending_seen = bool(
        pending_receipt
        and _receipt_seen(connection, session, prompt_key, pending_receipt)
    )

    finish_bound = bool(
        finish is not None and (assistant is not None or unflushed)
    )
    primary: str | None = None
    aliases: list[str] = []
    use_assistant: dict[str, Any] | None = None
    use_text: str | None = None
    use_unflushed = False

    if pending_seen:
        # A cut for this step was already consumed. A later disk row or a
        # different outer delivery id cannot make that delivery new.
        primary = pending_receipt
    elif pending_receipt is not None and not finish_bound:
        # A committed cut identifies the active step. Without a finished row
        # that matches it, the transcript can only contain a previous step.
        # An exact unflushed finish is still a positive same-step identity.
        primary = pending_receipt
    elif row_seen and pending_receipt is not None:
        primary = pending_receipt
    elif row_seen:
        primary = row_receipt
    elif row_receipt is not None:
        primary = row_receipt
        use_assistant = assistant
        use_text = text
        use_unflushed = unflushed
        if pending_receipt is not None and not pending_seen:
            aliases.append(pending_receipt)
    elif pending_receipt is not None:
        primary = pending_receipt

    if primary is None:
        reason = conflict or "no verified native assistant row or pending cut"
        return {"abstain": reason}
    retire_cut_receipt = None
    if (primary == pending_receipt and pending_receipt is not None
            and not finish_bound):
        retire_cut_receipt = pending_receipt[len(NATIVE_PENDING_RECEIPT):]
    return {
        "receiptId": primary,
        "aliases": aliases,
        "assistant": use_assistant,
        "assistantUuid": assistant_uuid if use_assistant is not None or use_unflushed else None,
        "text": use_text,
        "unflushed": use_unflushed,
        "retireCutReceipt": retire_cut_receipt,
        "abstain": None,
    }


def _begin_assistant(
    connection: sqlite3.Connection,
    state: Mapping[str, Any] | None,
    session: str,
    rows: list[dict[str, Any]],
    prompt_id: str | None,
) -> dict[str, Any] | None:
    """Reconcile the previous step's row without claiming an equal earlier body.

    When a finish was recorded for the active step, only its exact in-scope row
    may be used. If that row has not reached the transcript yet, the previous
    assistant row is not evidence for it.
    """
    turn = state.get("turn") if isinstance(state, dict) else None
    step = turn.get("stepKey") if isinstance(turn, dict) else None
    prompt_key = prompt_id if isinstance(prompt_id, str) else ""
    if isinstance(step, str) and step:
        finish = _read_native_finish(connection, session, prompt_key, step)
        if finish is not None:
            expected_uuid = finish["rowUuid"]
            exact = _assistant_by_uuid(rows, prompt_id, session, expected_uuid)
            if exact is None:
                return None
            finish_hash = finish["textHash"]
            if (finish_hash is not None
                    and _text_fingerprint(exact.get("_text")) != finish_hash):
                return None
            return exact
    return _last_assistant(rows, prompt_id, session)


def _plugin_root() -> Path:
    raw = os.environ.get("CLAUDE_PLUGIN_ROOT")
    root = Path(raw).expanduser() if raw else ROOT
    try:
        return root.resolve(strict=True)
    except OSError as exc:
        raise BridgeError(f"plugin root is unavailable: {exc}") from exc


def _registration_matches(root: Path) -> list[dict[str, Any]]:
    hooks_path = root / "hooks" / "hooks.json"
    try:
        manifest = json.loads(hooks_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    hooks = manifest.get("hooks") if isinstance(manifest, dict) else None
    groups = hooks.get("Stop") if isinstance(hooks, dict) else None
    if not isinstance(groups, list):
        return []
    matches: list[dict[str, Any]] = []
    for group in groups:
        if not isinstance(group, dict):
            continue
        entries = group.get("hooks")
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("type") != "command":
                continue
            command = entry.get("command")
            args = entry.get("args")
            tokens = []
            if isinstance(command, str):
                tokens.append(command)
            if isinstance(args, list):
                tokens.extend(value for value in args if isinstance(value, str))
            if not any(TAG == token for token in tokens):
                continue
            script = None
            for token in tokens:
                replaced = token.replace("${CLAUDE_PLUGIN_ROOT}", str(root))
                if "hooks/stop.py" in replaced:
                    script = Path(replaced)
                    break
            if script is None:
                continue
            try:
                if script.resolve(strict=False) != (root / "hooks" / "stop.py").resolve(strict=False):
                    continue
            except OSError:
                continue
            matches.append(entry)
    return matches


def _registered_stop_commands(root: Path) -> list[str]:
    commands: list[str] = []
    for entry in _registration_matches(root):
        tokens: list[str] = []
        command = entry.get("command")
        args = entry.get("args")
        if isinstance(command, str):
            tokens.append(command)
        if isinstance(args, list):
            tokens.extend(value for value in args if isinstance(value, str))
        if not tokens:
            continue
        raw = " ".join(tokens)
        commands.append(raw)
        commands.append(raw.replace("${CLAUDE_PLUGIN_ROOT}", str(root)))
    return sorted({value for value in commands if value})


def _verify_stop_registration() -> tuple[bool, str | None]:
    try:
        root = _plugin_root()
        matches = _registration_matches(root)
        if len(matches) != 1:
            return False, "stop-handler-not-unique"
        stop_file = root / "hooks" / "stop.py"
        if stop_file.is_symlink() or not stop_file.is_file():
            return False, "stop-handler-missing"
        try:
            source = stop_file.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return False, "stop-handler-unreadable"
        if TAG not in source:
            return False, "stop-handler-tag-missing"
        for required in (BRIDGE, TRANSITION, root / "src" / "recovery.js"):
            if required.is_symlink() or not required.is_file():
                return False, "state-bridge-missing"
        return True, None
    except BridgeError as exc:
        return False, str(exc)


def _host_cap(event: Mapping[str, Any]) -> int:
    value = event.get("hostCap")
    cap = value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None
    raw = os.environ.get("CLAUDE_CODE_STOP_HOOK_BLOCK_CAP")
    if raw is not None and raw != "":
        try:
            configured = int(raw, 10)
            if configured >= 0:
                cap = configured if cap is None else min(cap, configured)
        except ValueError:
            pass
    return DEFAULT_HOST_CAP if cap is None else cap


def _agent_is_main(raw: Mapping[str, Any]) -> bool:
    value = raw.get("agent_id", raw.get("agentId"))
    return value in (None, "", "main")


def _native_tasks(config: Path, session: str) -> tuple[list[dict[str, Any]], str] | None:
    tasks_root = config / "tasks"
    directory = tasks_root / session
    if not directory.exists():
        return None
    if tasks_root.is_symlink() or directory.is_symlink() or not directory.is_dir():
        return None
    try:
        if directory.resolve().parent != tasks_root.resolve():
            return None
        # Native task files are named by their numeric task id, and TaskList
        # presents those ids in ascending numeric order.
        numbered: list[tuple[int, Path]] = []
        for file in directory.glob("*.json"):
            stem = file.stem
            if (
                not stem.isascii()
                or not stem.isdecimal()
                or str(int(stem)) != stem
            ):
                return None
            numbered.append((int(stem), file))
        files = [file for _, file in sorted(numbered)]
    except OSError:
        return None
    items: list[dict[str, Any]] = []
    for file in files:
        if file.is_symlink() or not file.is_file():
            return None
        try:
            value = json.loads(file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(value, dict):
            return None
        if value.get("id") != file.stem:
            return None
        if value.get("shared") is True or value.get("isShared") is True:
            return None
        owner = value.get("owner", value.get("assignee"))
        if owner not in (None, "", session, "main", "primary"):
            # A human or foreign assignee is not this session's own work.
            return None
        item = {
            key: value[key] for key in (
                "id", "subject", "status", "blocks", "blockedBy", "owner", "assignee"
            ) if key in value
        }
        for key in ("owner", "assignee"):
            if item.get(key) in ("main", "primary"):
                item.pop(key, None)
        items.append(item)
    if not items:
        return None
    # Native session task files are authoritative for this main session. The
    # owner context is the native session; explicit foreign owners never reach
    # this point, and the task objects themselves are not rewritten.
    return items, session


def _message_fingerprint(message: Any) -> str | None:
    if not isinstance(message, dict):
        return None
    encoded = json.dumps(message, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _read_parent_state(config: Path, project_dir: Path, parent: str) -> dict[str, Any] | None:
    state_dir = project_dir / f".turn-guards-{parent}"
    db_path = state_dir / "state.sqlite3"
    if state_dir.is_symlink() or not state_dir.is_dir():
        return None
    if db_path.is_symlink() or not db_path.is_file():
        return None
    try:
        if state_dir.resolve().parent != project_dir.resolve():
            return None
        if db_path.resolve().parent != state_dir.resolve():
            return None
        mode = db_path.stat().st_mode & 0o777
        if mode & 0o077:
            return None
        uri = "file:" + quote(str(db_path), safe="") + "?mode=ro"
        connection = sqlite3.connect(uri, uri=True, timeout=BUSY_TIMEOUT_MS / 1000.0)
    except (OSError, sqlite3.Error):
        return None
    try:
        connection.row_factory = sqlite3.Row
        row = connection.execute(
            "SELECT state_json FROM session_state WHERE session_id = ?", (parent,)
        ).fetchone()
        if row is None:
            return None
        value = json.loads(row["state_json"])
        if not isinstance(value, dict) or value.get("sessionId") != parent:
            return None
        return value
    except (sqlite3.Error, TypeError, ValueError):
        return None
    finally:
        connection.close()


def _rows_by_uuid(rows: list[dict[str, Any]]) -> dict[str, tuple[int, Mapping[str, Any]]] | None:
    result: dict[str, tuple[int, Mapping[str, Any]]] = {}
    for index, row in enumerate(rows):
        uuid_value = row.get("uuid")
        if not isinstance(uuid_value, str) or not uuid_value:
            continue
        if uuid_value in result:
            return None
        result[uuid_value] = (index, row)
    return result


def _attachment_context_text(row: Mapping[str, Any]) -> str | None:
    attachment = row.get("attachment")
    if not isinstance(attachment, dict) or attachment.get("type") != "hook_additional_context":
        return None
    content = attachment.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list) and len(content) == 1 and isinstance(content[0], str):
        return content[0]
    return None


def _hook_success_context(row: Mapping[str, Any]) -> str | None:
    attachment = row.get("attachment")
    if not isinstance(attachment, dict) or attachment.get("type") != "hook_success":
        return None
    stdout = attachment.get("stdout")
    try:
        value = json.loads(stdout) if isinstance(stdout, str) else None
    except ValueError:
        return None
    output = value.get("hookSpecificOutput") if isinstance(value, dict) else None
    context = output.get("additionalContext") if isinstance(output, dict) else None
    return context if isinstance(context, str) and context.strip() else None


def _cue_attachment_verified(
    mark: Mapping[str, Any],
    parent_rows: list[dict[str, Any]],
    child_rows: list[dict[str, Any]],
    parent_session: str,
    child_session: str,
    assistant_uuid: str,
    registered_commands: set[str],
) -> bool:
    hook_uuid = mark.get("hookRowUuid")
    context_uuid = mark.get("attachmentUuid")
    tool_use = mark.get("toolUseID")
    command = mark.get("hookCommand")
    context_hash = mark.get("contextHash")
    if not all(isinstance(value, str) and value for value in (
        hook_uuid, context_uuid, tool_use, command, context_hash
    )):
        return False
    if command not in registered_commands:
        return False
    parent = _rows_by_uuid(parent_rows)
    child = _rows_by_uuid(child_rows)
    if parent is None or child is None:
        return False
    if hook_uuid not in parent or context_uuid not in parent:
        return False
    if hook_uuid not in child or context_uuid not in child:
        return False
    _, parent_success = parent[hook_uuid]
    _, parent_context = parent[context_uuid]
    _, child_success = child[hook_uuid]
    _, child_context = child[context_uuid]
    for row in (parent_success, child_success):
        attachment = row.get("attachment")
        if not isinstance(attachment, dict) or attachment.get("type") != "hook_success":
            return False
        if attachment.get("toolUseID") != tool_use or attachment.get("command") != command:
            return False
    for row in (parent_context, child_context):
        attachment = row.get("attachment")
        if not isinstance(attachment, dict) or attachment.get("type") != "hook_additional_context":
            return False
        if attachment.get("toolUseID") != tool_use:
            return False
    parent_text = _attachment_context_text(parent_context)
    child_text = _attachment_context_text(child_context)
    if parent_text is None or child_text is None or parent_text != child_text:
        return False
    if _hook_success_context(parent_success) != parent_text:
        return False
    if _hook_success_context(child_success) != child_text:
        return False
    expected_hash = "sha256:" + hashlib.sha256(parent_text.encode("utf-8")).hexdigest()
    if context_hash != expected_hash:
        return False
    if parent_success.get("parentUuid") != child_success.get("parentUuid"):
        return False
    if parent_context.get("parentUuid") != child_context.get("parentUuid"):
        return False
    if parent_context.get("parentUuid") != parent_success.get("uuid"):
        return False
    if child_context.get("parentUuid") != child_success.get("uuid"):
        return False
    if not _parent_chain_reaches_assistant(
        parent_rows, parent_success.get("parentUuid"), assistant_uuid, parent_session, None
    ):
        return False
    if not _parent_chain_reaches_assistant(
        child_rows, child_success.get("parentUuid"), assistant_uuid, child_session, None
    ):
        return False
    return True


def _verified_fork_marks(
    parent: str,
    child_session: str,
    state: Mapping[str, Any],
    child_rows: list[dict[str, Any]],
    parent_rows: list[dict[str, Any]],
    inherited: Mapping[str, tuple[str, str, int]],
    registered_commands: set[str],
) -> list[dict[str, Any]]:
    """Return only parent marks whose native row identity survives the fork."""
    marks = state.get("marks")
    if not isinstance(marks, list):
        return []
    parent_index = {
        row.get("uuid"): index for index, row in enumerate(parent_rows)
        if row.get("type") == "assistant" and isinstance(row.get("uuid"), str)
    }
    child_index = {
        row.get("uuid"): index for index, row in enumerate(child_rows)
        if row.get("type") == "assistant" and isinstance(row.get("uuid"), str)
    }
    parent_fingerprint = {
        uuid: _message_fingerprint(parent_rows[index].get("message"))
        for uuid, index in parent_index.items()
    }
    child_fingerprint = {
        uuid: _message_fingerprint(child_rows[index].get("message"))
        for uuid, index in child_index.items()
    }
    # The inherited assistant UUIDs must retain their relative order in both
    # native files. Prefix identity below binds each durable mark to that order.
    common = [uuid for uuid in inherited if uuid in parent_index and uuid in child_index]
    child_order = sorted(common, key=lambda uuid: inherited[uuid][2])
    parent_order = sorted(common, key=lambda uuid: parent_index[uuid])
    if child_order != parent_order:
        return []
    verified: list[dict[str, Any]] = []
    for mark in marks:
        if not isinstance(mark, dict):
            continue
        kind = mark.get("kind")
        if kind not in ("trim", "cue"):
            continue
        if kind == "cue" and mark.get("owned") is not True:
            continue
        guard = mark.get("guard")
        if guard not in GUARDS:
            continue
        receipt = mark.get("actionReceipt") or mark.get("cueReceipt") or mark.get("originReceipt")
        if not isinstance(receipt, str) or not receipt:
            continue
        source = mark.get("sourceSessionId") or mark.get("inheritedFromSessionId")
        if isinstance(source, str) and source and source != parent:
            continue
        row_uuid = mark.get("assistantRowUuid") or mark.get("rowUuid")
        if not isinstance(row_uuid, str) or row_uuid not in inherited:
            continue
        if row_uuid not in parent_index or row_uuid not in child_index:
            continue
        expected_parent, expected_fp, expected_child_index = inherited[row_uuid]
        if expected_parent != parent:
            continue
        parent_fp = parent_fingerprint.get(row_uuid)
        child_fp = child_fingerprint.get(row_uuid)
        if parent_fp is None or parent_fp != child_fp or parent_fp != expected_fp:
            continue
        for key in ("prefixAnchor", "messageHash"):
            value = mark.get(key)
            if value is not None and value != parent_fp:
                break
        else:
            parent_row_index = parent_index[row_uuid]
            claimed_index = mark.get("rowIndex")
            if isinstance(claimed_index, int) and claimed_index != parent_row_index:
                # A remapped or shifted parent row is not inherited.
                continue
            copied = {
                key: mark[key] for key in (
                    "kind", "guard", "ownerGuard", "at", "trimAt", "signature",
                    "rowUuid", "assistantRowUuid", "toolUseID", "rowIndex",
                    "prefixAnchor", "position", "expected", "hookCommand",
                    "cueReceipt", "actionReceipt", "originReceipt",
                    "transportReceipt", "receipt", "stepKey", "attachmentUuid",
                    "hookRowUuid", "cueRowIndex", "contextHash", "messageHash",
                    "promptId", "owned", "eligible", "projectable",
                    "evidenceOnly", "ambiguous", "retired",
                    "committedPromptId", "committedStepKey",
                    "committedAssistantRowUuid",
                ) if key in mark
            }
            if kind == "cue" and not _cue_attachment_verified(
                mark, parent_rows, child_rows, parent, child_session, row_uuid,
                registered_commands
            ):
                continue
            copied["rowIndex"] = expected_child_index
            copied["parentRowIndex"] = parent_row_index
            copied["sourceSessionId"] = parent
            copied["inheritedFromSessionId"] = parent
            copied["forkVerified"] = True
            copied["retired"] = True
            copied["projectable"] = False
            copied["eligible"] = False
            verified.append(copied)
    return verified


def _fork_parent_settings(
    rows: list[dict[str, Any]], session: str, config: Path, project_dir: Path
) -> tuple[str, dict[str, bool], list[dict[str, Any]]] | None:
    """Verify native inherited assistant UUIDs and read only parent settings."""
    inherited: dict[str, tuple[str, str, int]] = {}
    parents: set[str] = set()
    for index, row in enumerate(rows):
        if row.get("type") != "assistant" or row.get("isSidechain") is True:
            continue
        if not _row_in_session(row, session):
            continue
        if row.get("madeBy") not in (None, "model"):
            continue
        row_uuid = _canonical_uuid(row.get("uuid"))
        parent = _canonical_uuid(row.get("requestSessionId"))
        if row_uuid is None or parent is None or parent == session:
            continue
        fingerprint = _message_fingerprint(row.get("message"))
        if fingerprint is None:
            continue
        parents.add(parent)
        inherited[row_uuid] = (parent, fingerprint, index)
    if not inherited or len(parents) != 1:
        return None
    parent = next(iter(parents))
    parent_transcript = project_dir / f"{parent}.jsonl"
    if parent_transcript.is_symlink() or not parent_transcript.is_file():
        return None
    try:
        if parent_transcript.resolve().parent != project_dir.resolve():
            return None
        parent_rows = _read_jsonl(parent_transcript)
    except BridgeError:
        return None
    by_uuid = {
        row.get("uuid"): row for row in parent_rows
        if row.get("type") == "assistant" and isinstance(row.get("uuid"), str)
    }
    for row_uuid, (expected_parent, fingerprint, _) in inherited.items():
        if expected_parent != parent:
            return None
        parent_row = by_uuid.get(row_uuid)
        if parent_row is None or parent_row.get("type") != "assistant":
            return None
        if _message_fingerprint(parent_row.get("message")) != fingerprint:
            return None
    state = _read_parent_state(config, project_dir, parent)
    if state is None:
        return None
    raw_settings = state.get("settings")
    if not isinstance(raw_settings, dict):
        return None
    settings = {guard: raw_settings.get(guard) is not False for guard in ("loop", "stall", "stop")}
    try:
        registered = set(_registered_stop_commands(_plugin_root()))
    except BridgeError:
        registered = set()
    marks = _verified_fork_marks(
        parent, session, state, rows, parent_rows, inherited, registered
    )
    return parent, settings, marks


def _event_type_of(raw: Mapping[str, Any]) -> str:
    value = raw.get("type")
    if not isinstance(value, str) or value == "":
        value = raw.get("hook_event_name")
    return value if isinstance(value, str) else ""


def _trusted_fork_start(raw: Mapping[str, Any], event_type: str) -> bool:
    """Return whether this is the native SessionStart that starts inheritance."""
    if event_type != "SessionStart" or raw.get("source") != "fork":
        return False
    declared = raw.get("type")
    hook = raw.get("hook_event_name")
    # The native event name must itself identify SessionStart and source must
    # be the exact fork value. A source field or body-supplied lineage alone is
    # not authoritative.
    if declared not in (None, "", "SessionStart"):
        return False
    if hook not in (None, "", "SessionStart"):
        return False
    return True


def _fork_turn(state: Mapping[str, Any] | None) -> dict[str, Any] | None:
    turn = state.get("turn") if isinstance(state, dict) else None
    return turn if isinstance(turn, dict) else None


def _fork_verified(state: Mapping[str, Any] | None) -> bool:
    turn = _fork_turn(state)
    return turn is not None and turn.get("forkVerified") is True


def _fork_pending(state: Mapping[str, Any] | None) -> bool:
    turn = _fork_turn(state)
    return bool(
        turn is not None
        and turn.get("forkPending") is True
        and turn.get("forkVerified") is not True
    )


def _mark_fork_pending(state: dict[str, Any]) -> bool:
    """Persist the pending marker without resetting child-local turn fields."""
    turn = _fork_turn(state)
    if turn is None:
        turn = {}
        state["turn"] = turn
    if turn.get("forkVerified") is True:
        return False
    changed = False
    if turn.get("forkPending") is not True:
        turn["forkPending"] = True
        changed = True
    if "forkReconcileAttempted" not in turn:
        turn["forkReconcileAttempted"] = False
        changed = True
    return changed


def _stamp_fork_pending(state: dict[str, Any] | None) -> bool:
    """Keep the public state flag stable in every response."""
    turn = _fork_turn(state)
    if turn is None:
        return False
    pending = _fork_pending(state)
    if turn.get("forkPending") is not pending:
        turn["forkPending"] = pending
        return True
    return False


def _fork_candidate_available(rows: list[dict[str, Any]], session: str) -> bool:
    """Cheap gate: only run the complete validator when an inherited row exists."""
    for row in rows:
        if row.get("type") != "assistant" or row.get("isSidechain") is True:
            continue
        if not _row_in_session(row, session):
            continue
        if row.get("madeBy") not in (None, "model"):
            continue
        parent = _canonical_uuid(row.get("requestSessionId"))
        if parent is not None and parent != session:
            return True
    return False


def _fork_resolution_now(
    session: str, transcript: Path, config: Path
) -> tuple[str, dict[str, bool], list[dict[str, Any]]] | None:
    """Run the complete native validation against the current child rows."""
    try:
        rows = _read_jsonl(transcript)
        if not _fork_candidate_available(rows, session):
            return None
        return _fork_parent_settings(rows, session, config, transcript.parent)
    except BridgeError:
        return None


def _fork_resolution_window(
    session: str, transcript: Path, config: Path
) -> tuple[str, dict[str, bool], list[dict[str, Any]]] | None:
    """Wait briefly only when native child rows exist but lineage is not yet flushed."""
    try:
        rows = _read_jsonl(transcript)
    except BridgeError:
        return None
    if not rows:
        # An absent or empty transcript is not evidence that a flush is under
        # way. The later status/Stop checks remain available without a blind wait.
        return None
    deadline = time.monotonic() + FORK_RECONCILE_SECONDS
    while True:
        if _fork_candidate_available(rows, session):
            try:
                inherited = _fork_parent_settings(rows, session, config, transcript.parent)
            except BridgeError:
                inherited = None
            if inherited is not None:
                return inherited
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        time.sleep(min(FORK_RECONCILE_INTERVAL_SECONDS, remaining))
        try:
            rows = _read_jsonl(transcript)
        except BridgeError:
            return None


def _fork_overrides(state: Mapping[str, Any] | None) -> dict[str, bool]:
    turn = _fork_turn(state)
    raw = turn.get("forkOverrides") if turn is not None else None
    if not isinstance(raw, dict):
        return {}
    return {
        guard: value for guard, value in raw.items()
        if guard in GUARDS and isinstance(value, bool)
    }


def _record_fork_override(
    state: dict[str, Any], raw_event: Mapping[str, Any], event_type: str
) -> bool:
    """Record an explicit child setting made before parent settings arrive."""
    if event_type != "toggle" or not _fork_pending(state):
        return False
    guard = raw_event.get("guard")
    enabled = raw_event.get("enabled")
    if guard not in GUARDS or not isinstance(enabled, bool):
        return False
    turn = _fork_turn(state)
    if turn is None:
        return False
    overrides = _fork_overrides(state)
    if overrides.get(guard) == enabled:
        return False
    overrides[guard] = enabled
    turn["forkOverrides"] = overrides
    return True


def _apply_fork_inheritance(
    state: dict[str, Any] | None,
    session: str,
    parent: str,
    settings: Mapping[str, bool],
    marks: list[dict[str, Any]],
) -> dict[str, Any]:
    """Apply only authenticated settings, historical marks, and the parent ID."""
    overrides = _fork_overrides(state)
    effective: dict[str, bool] = {}
    for guard in ("loop", "stall", "stop"):
        value = settings.get(guard)
        if not isinstance(value, bool):
            raise BridgeError("verified parent settings are incomplete")
        override = overrides.get(guard)
        effective[guard] = override if isinstance(override, bool) else value
    fork_event: dict[str, Any] = {
        "type": "fork",
        "sessionId": session,
        "verified": True,
        "parentSessionId": parent,
        "inheritedSettings": effective,
    }
    if marks:
        fork_event["inheritedMarks"] = marks
    if state is None:
        inherited_state = _run_transition(None, fork_event)["state"]
    else:
        child_turn = dict(_fork_turn(state) or {})
        prepared = dict(state)
        prepared_turn = dict(child_turn)
        # The pure fork transition refuses to apply after a turn starts. The
        # bridge already validated the rows; temporarily hide the child turn
        # boundary so the existing mark merge and deduplication run unchanged.
        prepared_turn["promptId"] = None
        prepared_turn["stepKey"] = None
        prepared["turn"] = prepared_turn
        inherited_state = _run_transition(prepared, fork_event)["state"]
    inherited_turn = dict(_fork_turn(inherited_state) or {})
    if state is None:
        merged = dict(inherited_state)
        merged_turn = inherited_turn
    else:
        merged = dict(state)
        merged["settings"] = inherited_state.get("settings", effective)
        merged["marks"] = inherited_state.get("marks", state.get("marks", []))
        merged_turn = dict(_fork_turn(state) or {})
        merged_turn["parentSessionId"] = parent
        merged_turn["forkVerified"] = True
        merged_turn["forkPending"] = False
    merged_turn["parentSessionId"] = parent
    merged_turn["forkVerified"] = True
    merged_turn["forkPending"] = False
    merged_turn.pop("forkOverrides", None)
    merged_turn.pop("forkReconcileAttempted", None)
    merged["turn"] = merged_turn
    return merged


def _prepare_fork_lineage(
    state: dict[str, Any] | None,
    raw_event: Mapping[str, Any],
    event_type: str,
    session: str,
    transcript: Path,
    config: Path,
) -> tuple[
    dict[str, Any] | None,
    tuple[str, dict[str, bool], list[dict[str, Any]]] | None,
    bool,
    bool,
    bool,
]:
    """Resolve a pending fork before the event that may create an action.

    Returns the possibly-updated state, a resolution deferred until a first
    state exists, whether lineage remains pending, whether state changed, and
    whether this event is the trusted fork SessionStart.
    """
    fork_start = _trusted_fork_start(raw_event, event_type)
    awaiting = _fork_pending(state)
    changed = False
    if fork_start and not _fork_verified(state):
        if state is not None:
            changed = _mark_fork_pending(state) or changed
        awaiting = True
    elif not awaiting:
        return state, None, False, False, fork_start

    relevant = event_type in FORK_RESOLVE_EVENTS or event_type in FORK_ACTION_EVENTS
    if state is None:
        resolution = _fork_resolution_now(session, transcript, config) if relevant else None
        return None, resolution, resolution is None, changed, fork_start

    changed = _record_fork_override(state, raw_event, event_type) or changed
    if not relevant:
        return state, None, _fork_pending(state), changed, fork_start

    turn = _fork_turn(state) or {}
    if event_type == "begin" and turn.get("forkReconcileAttempted") is not True:
        turn["forkReconcileAttempted"] = True
        changed = True
        resolution = _fork_resolution_window(session, transcript, config)
    else:
        resolution = _fork_resolution_now(session, transcript, config)
    if resolution is None:
        return state, None, True, changed, fork_start
    parent, settings, marks = resolution
    merged = _apply_fork_inheritance(state, session, parent, settings, marks)
    return merged, None, False, True, fork_start


def _parent_chain_reaches_assistant(
    rows: list[dict[str, Any]],
    start_uuid: Any,
    assistant_uuid: str,
    session: str,
    prompt_id: str | None,
) -> bool:
    """Follow parentUuid through unique same-session bookkeeping rows.

    The measured stock chain places a prompt_snapshot attachment between the
    hook_success row and the model assistant row. UUID-less bookkeeping rows do
    not participate. A second assistant, genuine user, foreign session,
    compaction boundary, missing/duplicate/cyclic UUID or unrelated branch
    abstains.
    """
    if not isinstance(start_uuid, str) or not start_uuid:
        return False
    by_uuid: dict[str, tuple[int, Mapping[str, Any]]] = {}
    for index, row in enumerate(rows):
        uuid_value = row.get("uuid")
        if not isinstance(uuid_value, str) or not uuid_value:
            continue
        if uuid_value in by_uuid:
            return False
        by_uuid[uuid_value] = (index, row)
    if assistant_uuid not in by_uuid:
        return False
    current = start_uuid
    seen: set[str] = set()
    last_index: int | None = None
    for _ in range(64):
        if current in seen:
            return False
        seen.add(current)
        if current == assistant_uuid:
            return True
        entry = by_uuid.get(current)
        if entry is None:
            return False
        index, row = entry
        if last_index is not None and index >= last_index:
            return False
        last_index = index
        if row.get("sessionId") not in (None, "", session):
            return False
        if row.get("isSidechain") is True:
            return False
        if row.get("type") == "assistant":
            return False
        if row.get("type") == "user":
            return False
        labels = [str(row.get(key) or "") for key in ("type", "subtype", "name", "kind")]
        attachment = row.get("attachment") if isinstance(row.get("attachment"), dict) else {}
        labels.extend(str(attachment.get(key) or "") for key in ("type", "name", "kind"))
        if any("compact_boundary" in label.lower() for label in labels) \
                or row.get("compactBoundary") is True or row.get("isCompactBoundary") is True:
            return False
        if prompt_id is not None and row.get("promptId") not in (None, "", prompt_id):
            return False
        parent = row.get("parentUuid")
        if not isinstance(parent, str) or not parent:
            return False
        current = parent
    return False


def _committed_cue(
    state: Mapping[str, Any] | None,
    assistant: Mapping[str, Any],
    assistant_index: int,
    prompt_id: str | None,
    command: str,
    tool_use: str,
    success_row: Mapping[str, Any],
    context_row: Mapping[str, Any],
    context: str,
    rows: list[dict[str, Any]],
) -> tuple[str, str] | None:
    """Return (guard, actionReceipt) only for one exact prior Stop decision."""
    session = state.get("sessionId") if isinstance(state, dict) else None
    turn = state.get("turn") if isinstance(state, dict) else None
    if not isinstance(turn, dict):
        return None
    last = turn.get("lastCue")
    if not isinstance(last, dict):
        return None
    guard = last.get("guard")
    if guard not in GUARDS:
        return None
    guidance = last.get("steer", last.get("guidance"))
    if not isinstance(guidance, str) or guidance != context:
        return None
    action_receipt = last.get("actionReceipt", last.get("cueReceipt"))
    if not isinstance(action_receipt, str) or not action_receipt:
        return None
    if prompt_id is None or last.get("promptId") != prompt_id:
        return None
    if not isinstance(session, str) or session == "":
        return None
    assistant_uuid = assistant.get("uuid")
    if not isinstance(assistant_uuid, str) or last.get("assistantRowUuid") != assistant_uuid:
        return None
    last_index = last.get("assistantRowIndex")
    if isinstance(last_index, int) and last_index != assistant_index:
        return None
    last_step = last.get("stepKey")
    if isinstance(last_step, str) and isinstance(turn.get("stepKey"), str)             and last_step != turn.get("stepKey"):
        return None
    if turn.get("main") is False:
        return None
    if not _parent_chain_reaches_assistant(
        rows, success_row.get("parentUuid"), assistant_uuid, session, prompt_id
    ):
        return None
    if success_row.get("sessionId") not in (None, "", session):
        return None
    if success_row.get("promptId") not in (None, "", prompt_id):
        return None
    if context_row.get("sessionId") not in (None, "", session):
        return None
    if context_row.get("promptId") not in (None, "", prompt_id):
        return None
    if success_row.get("uuid") is not None and context_row.get("parentUuid") != success_row.get("uuid"):
        return None
    return guard, action_receipt


def _native_cue_marks(
    rows: list[dict[str, Any]],
    assistant: Mapping[str, Any] | None,
    assistant_index: int | None,
    state: Mapping[str, Any] | None,
    prompt_id: str | None,
    registered_commands: list[str],
) -> list[dict[str, Any]]:
    if assistant is None or not isinstance(assistant.get("uuid"), str):
        return []
    if not isinstance(assistant_index, int) or assistant_index < 0:
        return []
    assistant_uuid = assistant["uuid"]
    message = assistant.get("message") if isinstance(assistant.get("message"), dict) else None
    message_hash = _message_fingerprint(message)
    commands = set(registered_commands)
    turn = state.get("turn") if isinstance(state, dict) else None
    active_step = turn.get("stepKey") if isinstance(turn, dict) else None
    candidates: list[dict[str, Any]] = []
    seen_tool_uses: set[str] = set()
    for index in range(assistant_index + 1, len(rows)):
        row = rows[index]
        attachment = row.get("attachment")
        if not isinstance(attachment, dict) or attachment.get("type") != "hook_success":
            continue
        tool_use = attachment.get("toolUseID")
        command = attachment.get("command")
        if not isinstance(tool_use, str) or not isinstance(command, str):
            continue
        if command not in commands:
            # A foreign hook may use the same script name. Only the exact
            # registered command with the unique tag establishes ownership.
            continue
        stdout = attachment.get("stdout")
        try:
            success = json.loads(stdout) if isinstance(stdout, str) else None
        except ValueError:
            success = None
        if not isinstance(success, dict):
            continue
        output = success.get("hookSpecificOutput")
        context = output.get("additionalContext") if isinstance(output, dict) else None
        if not isinstance(context, str) or context.strip() == "":
            continue
        context_rows = [
            candidate for candidate in rows[index + 1:]
            if isinstance(candidate.get("attachment"), dict)
            and candidate["attachment"].get("type") == "hook_additional_context"
            and candidate["attachment"].get("toolUseID") == tool_use
        ]
        ambiguous = len(context_rows) != 1 or tool_use in seen_tool_uses
        seen_tool_uses.add(tool_use)
        if len(context_rows) != 1:
            continue
        context_row = context_rows[0]
        context_attachment = context_row["attachment"]
        values = context_attachment.get("content")
        if isinstance(values, str):
            matched = values == context
        elif isinstance(values, list):
            matched = context in values
        else:
            matched = False
        if not matched:
            continue
        committed = None
        if not ambiguous and active_step is not None:
            committed = _committed_cue(
                state, assistant, assistant_index, prompt_id, command, tool_use,
                row, context_row, context, rows,
            )
        last_cue = turn.get("lastCue") if isinstance(turn, dict) and isinstance(turn.get("lastCue"), dict) else {}
        committed_guard = committed[0] if committed is not None else None
        committed_receipt = committed[1] if committed is not None else None
        mark = {
            "kind": "cue",
            "guard": committed_guard,
            "ownerGuard": committed_guard,
            "assistantRowUuid": assistant_uuid,
            "rowUuid": assistant_uuid,
            "rowIndex": assistant_index,
            "position": assistant_index,
            "prefixAnchor": message_hash,
            "messageHash": message_hash,
            "toolUseID": tool_use,
            "attachmentUuid": context_row.get("uuid"),
            "hookRowUuid": row.get("uuid"),
            "cueRowIndex": index,
            "contextHash": "sha256:" + hashlib.sha256(context.encode("utf-8")).hexdigest(),
            "hookCommand": command,
            "stepKey": turn.get("stepKey") if isinstance(turn, dict) else None,
            "promptId": prompt_id,
            "transportReceipt": f"native:{tool_use}",
            "cueReceipt": committed_receipt,
            "actionReceipt": committed_receipt,
            "originReceipt": committed_receipt,
            "owned": committed is not None,
            "eligible": committed is not None,
            "projectable": committed is not None,
            "evidenceOnly": committed is None,
            "ambiguous": ambiguous,
            "committedPromptId": last_cue.get("promptId") if committed is not None else None,
            "committedStepKey": last_cue.get("stepKey") if committed is not None else None,
            "committedAssistantRowUuid": assistant_uuid if committed is not None else None,
            "provenance": "committed-action+native-hook-pair" if committed is not None else "native-hook-pair-evidence-only",
        }
        candidates.append(mark)
    if not candidates:
        return []
    matches = [mark for mark in candidates if mark.get("owned") is True]
    ambiguous = len(matches) > 1 or any(mark.get("ambiguous") is True for mark in candidates)
    if len(matches) != 1:
        for mark in candidates:
            mark["guard"] = None
            mark["ownerGuard"] = None
            mark["owned"] = False
            mark["eligible"] = False
            mark["projectable"] = False
            mark["evidenceOnly"] = True
            mark["cueReceipt"] = None
            mark["actionReceipt"] = None
            mark["originReceipt"] = None
            mark["committedPromptId"] = None
            mark["committedStepKey"] = None
            mark["committedAssistantRowUuid"] = None
            mark["provenance"] = "native-hook-pair-evidence-only"
    if ambiguous:
        for mark in candidates:
            mark["ambiguous"] = True
    return candidates

def _normalize_event(
    raw: Mapping[str, Any],
    state: Mapping[str, Any] | None,
    session: str,
    transcript: Path,
    config: Path,
    connection: sqlite3.Connection,
) -> dict[str, Any]:
    event = {
        key: value for key, value in raw.items()
        if not (isinstance(key, str) and key.startswith("_bridge"))
    }
    event["sessionId"] = session
    event_type = event.get("type")
    if not isinstance(event_type, str) or event_type == "":
        event_type = event.get("hook_event_name")
    if not isinstance(event_type, str) or event_type == "":
        raise BridgeError("event type is required")
    prompt = event.get("promptId")
    if not isinstance(prompt, str) or prompt == "":
        prompt = event.get("prompt_id")
    if isinstance(prompt, str) and prompt:
        event["promptId"] = prompt
    else:
        event["promptId"] = None

    if event_type not in NATIVE_TYPES:
        if event_type not in PURE_TYPES:
            raise BridgeError(f"unsupported event type: {event_type}")
        if event_type in {"fork", "session_start", "sessionStart"}:
            # Fork lineage is established only by the native SessionStart path.
            # A body-supplied fork event is a neutral no-op and cannot import
            # settings, marks, or clear an existing child decision.
            return {
                "type": "session_start",
                "id": event.get("id") or "fork",
                "sessionId": session,
                "promptId": event["promptId"],
                "reason": "fork lineage requires a native SessionStart",
            }
        if event_type in {"begin", "engineAccess"}:
            supplied = raw.get("sessionId") or raw.get("session_id")
            if not isinstance(supplied, str) or supplied == "":
                event["_bridgeAbstain"] = "engine event sessionId is required"
                return event
        if event_type == "prompt" and event.get("ready") is True:
            ready, reason = _verify_stop_registration()
            event["ready"] = ready
            if not ready:
                event["reason"] = reason
        if event_type == "finish":
            finish = _finish_identity(event, state)
            if finish is not None:
                event["_bridgeFinish"] = finish
        if event_type == "begin":
            # Begin marks are derived from the native transcript below. A
            # caller-supplied mark is not an authenticated lineage record.
            event.pop("marks", None)
            event.pop("mark", None)
        if event_type == "begin" and isinstance(state, dict):
            turn = state.get("turn")
            prompt_id = turn.get("promptId") if isinstance(turn, dict) else None
            if isinstance(prompt_id, str):
                rows = _read_jsonl(transcript)
                assistant = _begin_assistant(
                    connection, state, session, rows, prompt_id
                )
                if assistant is not None:
                    assistant_index = assistant.get("_rowIndex")
                    message = assistant.get("message") if isinstance(assistant.get("message"), dict) else {}
                    marks = [{
                        "kind": "native-row",
                        "rowUuid": assistant.get("uuid"),
                        "rowIndex": assistant_index,
                        "prefixAnchor": _message_fingerprint(message),
                    }]
                    marks.extend(_native_cue_marks(
                        rows,
                        assistant,
                        assistant_index,
                        state,
                        prompt_id,
                        _registered_stop_commands(_plugin_root()),
                    ))
                    event["marks"] = marks
                    event["rowUuid"] = assistant.get("uuid")
                    event["rowIndex"] = assistant_index
        return event

    turn = state.get("turn") if isinstance(state, dict) else None
    active_prompt = turn.get("promptId") if isinstance(turn, dict) else None
    active_step = turn.get("stepKey") if isinstance(turn, dict) else None
    rows = _read_jsonl(transcript) if event_type in {"UserPromptSubmit", "Stop", "StopFailure", "SessionStart"} else []

    if not _agent_is_main(event):
        return {
            "type": "status",
            "id": event.get("id") or f"non-main-{event_type}",
            "sessionId": session,
            "promptId": event["promptId"],
            "reason": "non-main agent events are not guard candidates",
        }

    if event_type == "SessionStart":
        if _fork_pending(state):
            reason = "native fork lineage pending"
        elif _fork_verified(state):
            reason = "native fork lineage already validated"
        else:
            reason = "session start without verified native fork lineage"
        # A fork start has already been handled by the bridge's validated
        # transaction. Keep the pure transition neutral so it cannot clear an
        # existing child decision such as pendingTermination.
        kind = "session_start" if event.get("source") == "fork" else "status"
        return {
            "type": kind,
            "id": event.get("id") or "session-start",
            "sessionId": session,
            "promptId": event["promptId"],
            "reason": reason,
        }

    if event_type == "UserPromptSubmit":
        text, origin, handoff_from, row_uuid = _prompt_details(rows, event["promptId"])
        if origin != "plugin":
            # The stock classic hook can run before the typed native row is
            # flushed. Its prompt field is the genuine user text for this event.
            for key in ("prompt", "text", "user_prompt", "userPrompt"):
                value = event.get(key)
                if isinstance(value, str) and value.strip():
                    text = value
                    break
        event["type"] = "prompt"
        event["text"] = text
        event["origin"] = origin
        event["source"] = "native"
        event["ready"], reason = _verify_stop_registration()
        if not event["ready"]:
            event["reason"] = reason
            event["handlerMissing"] = True
        if origin == "plugin":
            logical = turn.get("logicalPromptId") if isinstance(turn, dict) else None
            fallback = turn.get("promptId") if isinstance(turn, dict) else None
            event["handoffFrom"] = logical or fallback
        if row_uuid is not None:
            event["rowUuid"] = row_uuid
        event["toolsAvailable"] = True
        event["main"] = True
        if isinstance(event.get("promptId"), str):
            event["stepKey"] = f"{event['promptId']}/0"
        return event

    if event_type == "PostToolUse":
        event["type"] = "tool"
        event["name"] = event.get("tool_name") or event.get("toolName")
        event["input"] = event.get("tool_input") or event.get("toolInput")
        event["result"] = event.get("tool_response") or event.get("toolResponse")
        event["id"] = event.get("tool_use_id") or event.get("toolUseId") or event.get("id")
        event["main"] = True
        event.pop("tool_name", None)
        event.pop("tool_response", None)
        event.pop("tool_use_id", None)
        return event

    if event_type == "StopFailure":
        message = event.get("error") or event.get("message") or event.get("reason")
        return {
            "type": "failure",
            "id": event.get("id") or "stop-failure",
            "sessionId": session,
            "promptId": event["promptId"],
            "message": message if isinstance(message, str) else "provider stop failed",
        }

    # Stop
    prompt_id = event["promptId"] if isinstance(event["promptId"], str) else active_prompt
    event["type"] = "stop"
    for key in (
        "rowUuid", "row_uuid", "rowIndex", "text", "stopReason",
        "toolCount", "synthetic", "marks",
    ):
        event.pop(key, None)
    event["hostCap"] = _host_cap(event)
    if event.get("hostConsecutive") is None and isinstance(event.get("stop_hook_active"), bool):
        event["stopHookActive"] = event["stop_hook_active"]
    supplied_step = event.get("stepKey")
    step_conflict = (
        isinstance(active_step, str) and isinstance(supplied_step, str)
        and supplied_step != active_step
    )
    if isinstance(active_step, str):
        event["stepKey"] = active_step
    elif not isinstance(supplied_step, str) or not supplied_step:
        event["stepKey"] = f"{prompt_id}/0" if isinstance(prompt_id, str) else None
    else:
        # An uncommitted Stop cannot create a new provider step.
        event["stepKey"] = f"{prompt_id}/0" if isinstance(prompt_id, str) else None
    event["promptId"] = prompt_id
    if event.get("agent_id") not in (None, "", "main"):
        event["type"] = "status"
        return event
    event["ready"], registration_reason = _verify_stop_registration()
    if not event["ready"]:
        event["handlerMissing"] = True
        event["reason"] = registration_reason
    tasks = _native_tasks(config, session)
    if tasks is not None:
        items, owner = tasks
        event["tasks"] = items
        event["owner"] = owner
        event["authoritative"] = True
        event["verified"] = True

    failure = _stop_failure(event)
    legacy_identity = (
        failure
        or event.get("handlerMissing") is True
        or event.get("ready") is False
    )
    prompt_conflict = (
        isinstance(active_prompt, str) and isinstance(prompt_id, str)
        and prompt_id != active_prompt
    )
    assistant: dict[str, Any] | None = None
    assistant_text: str | None = None
    assistant_uuid: str | None = None
    if step_conflict and not legacy_identity:
        event["_bridgeAbstain"] = "native Stop step does not match the committed step"
    elif prompt_conflict and not legacy_identity:
        event["_bridgeAbstain"] = "native Stop prompt does not match the committed prompt"
    elif not legacy_identity:
        identity = _native_stop_identity(
            event, state, session, rows, connection, prompt_id, event.get("stepKey")
        )
        if identity.get("abstain"):
            event["_bridgeAbstain"] = identity["abstain"]
        else:
            event["_bridgeReceiptId"] = identity["receiptId"]
            event["id"] = identity["receiptId"]
            aliases = identity.get("aliases")
            if isinstance(aliases, list) and aliases:
                event["_bridgeReceiptAliases"] = aliases
            retire_cut_receipt = identity.get("retireCutReceipt")
            if isinstance(retire_cut_receipt, str) and retire_cut_receipt:
                event["_bridgeRetireCutReceipt"] = retire_cut_receipt
            assistant = identity.get("assistant")
            assistant_text = identity.get("text")
            assistant_uuid = identity.get("assistantUuid")

    if assistant is None and legacy_identity:
        # Failure and missing-handler paths retain their legacy native payload
        # identity; they must run even when no finish row is observable.
        assistant = _last_assistant(rows, prompt_id, session)
        if assistant is not None:
            assistant_text = assistant.get("_text")
            assistant_uuid = assistant.get("uuid")

    marks: list[dict[str, Any]] = []
    if assistant is not None:
        assistant_index = assistant.get("_rowIndex")
        event["text"] = assistant.get("_text")
        message = assistant.get("message") if isinstance(assistant.get("message"), dict) else {}
        event["stopReason"] = message.get("stop_reason")
        content = message.get("content")
        event["toolCount"] = sum(
            1 for block in content
            if isinstance(block, dict) and block.get("type") == "tool_use"
        ) if isinstance(content, list) else 0
        event["synthetic"] = False
        event["rowUuid"] = assistant.get("uuid")
        event["rowIndex"] = assistant_index
        marks.append({
            "kind": "native-row",
            "rowUuid": assistant.get("uuid"),
            "rowIndex": assistant_index,
            "prefixAnchor": _message_fingerprint(message),
        })
        registered = _registered_stop_commands(_plugin_root())
        marks.extend(_native_cue_marks(
            rows, assistant, assistant_index, state, prompt_id, registered
        ))
    elif isinstance(assistant_text, str):
        # A finish recorded for this step can reconcile a row that the host has
        # not flushed yet. The text is usable only under that recorded identity;
        # no mark or rowIndex is claimed for a row absent from the transcript.
        event["text"] = assistant_text
        event["synthetic"] = False
        if isinstance(assistant_uuid, str) and assistant_uuid:
            event["rowUuid"] = assistant_uuid
    if marks:
        event["marks"] = marks
    if isinstance(event.get("stop_hook_active"), bool):
        event["stopHookActive"] = event["stop_hook_active"]
    event.pop("tool_name", None)
    event.pop("tool_response", None)
    event.pop("tool_use_id", None)
    return event


def _node_binary() -> str:
    from shutil import which

    node = which("node")
    if node is None:
        raise BridgeError("node executable was not found on PATH")
    return node


def _run_transition(state: Mapping[str, Any] | None, event: Mapping[str, Any]) -> dict[str, Any]:
    payload = json.dumps(
        {"previous": state, "event": event},
        ensure_ascii=False,
        separators=(",", ":"),
    )
    command = [_node_binary(), str(TRANSITION)]
    env = os.environ.copy()
    env.setdefault("CLAUDE_PLUGIN_ROOT", str(ROOT))
    try:
        completed = subprocess.run(
            command,
            input=payload,
            text=True,
            encoding="utf-8",
            capture_output=True,
            timeout=NODE_TIMEOUT_SECONDS,
            shell=False,
            env=env,
            cwd=str(ROOT),
        )
    except subprocess.TimeoutExpired as exc:
        raise BridgeError("transition entry timed out") from exc
    except OSError as exc:
        raise BridgeError(f"could not run transition entry: {exc}") from exc
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip()
        raise BridgeError(f"transition entry failed: {detail[-1000:]}")
    try:
        result = json.loads(completed.stdout)
    except ValueError as exc:
        raise BridgeError(f"transition entry returned invalid JSON: {exc}") from exc
    if not isinstance(result, dict) or not isinstance(result.get("state"), dict) or not isinstance(result.get("action"), dict):
        raise BridgeError("transition entry did not return {state,action}")
    return result


def _source_of(raw: Mapping[str, Any], event: Mapping[str, Any]) -> str:
    for value in (event.get("source"), raw.get("source"), raw.get("hook_event_name"), event.get("type")):
        if isinstance(value, str) and value:
            return value[:80]
    return "bridge"


def _none_action(state: Mapping[str, Any], reason: str) -> dict[str, Any]:
    turn = state.get("turn") if isinstance(state, dict) else {}
    if not isinstance(turn, dict):
        turn = {}
    return {
        "kind": "none",
        "acknowledged": False,
        "reason": reason,
        "budget": {
            "ordinary": turn.get("ordinary", 0),
            "resets": turn.get("resets", 0),
            "continuations": turn.get("continuations", 0),
            "absolute": 110,
            "closeouts": turn.get("closeouts", 0),
            "compactions": turn.get("compactions", 0),
            "loopHits": turn.get("loopHits", 0),
            "stallHits": turn.get("stallHits", 0),
            "hostConsecutive": turn.get("hostConsecutive", 0),
            "hostCap": turn.get("hostCap", DEFAULT_HOST_CAP),
            "kind": None,
        },
    }


def _transition_event(event: Mapping[str, Any]) -> dict[str, Any]:
    return {
        key: value for key, value in event.items()
        if not (isinstance(key, str) and key.startswith("_bridge"))
    }


def _state_for_transition(
    state: Mapping[str, Any] | None, event: Mapping[str, Any]
) -> Mapping[str, Any] | None:
    """Scope an ambiguous-followup neutral flag to its committed native row."""
    if not isinstance(state, dict) or event.get("type") != "stop":
        return state
    row_uuid = event.get("rowUuid")
    if not isinstance(row_uuid, str) or not row_uuid:
        return state
    turn = state.get("turn")
    if not isinstance(turn, dict) or turn.get("neutralFollowup") is not True:
        return state
    last_cue = turn.get("lastCue")
    if not isinstance(last_cue, dict):
        return state
    previous = last_cue.get("assistantRowUuid")
    if not isinstance(previous, str) or not previous or previous == row_uuid:
        return state
    prepared = dict(state)
    prepared_turn = dict(turn)
    prepared_turn["neutralFollowup"] = False
    prepared["turn"] = prepared_turn
    return prepared


def _apply(payload: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise BridgeError("request must be an object")
    transcript = payload.get("transcriptPath")
    raw_event = payload.get("event")
    if not isinstance(raw_event, dict):
        raise BridgeError("request.event must be an object")
    declared = raw_event.get("sessionId") or raw_event.get("session_id")
    session, transcript_path, project_dir = _session_paths(transcript, declared)

    config = _config_root()
    # The stock interactive host can deliver the first UserPromptSubmit before
    # it creates ``projects``. The transcript path and session were validated
    # above; create only these two native directories, then the plugin state
    # subtree. Keep the native project handle open while creating the store so
    # a replaced path cannot redirect writes outside the validated directory.
    project_fd = _prepare_native_project(config, project_dir)
    try:
        anchored_project = Path(f"/proc/self/fd/{project_fd}")
        state_dir = _state_directory(anchored_project, session)
        _private_dir(state_dir)
        db_path = state_dir / "state.sqlite3"
        connection = _connect_with_retry(db_path)
    finally:
        os.close(project_fd)
    try:
        connection.execute("BEGIN IMMEDIATE")
        try:
            _schema(connection)
            state = _get_state(connection, session)
            event_type = _event_type_of(raw_event)
            state, deferred_fork, fork_pending, fork_changed, fork_start = (
                _prepare_fork_lineage(
                    state, raw_event, event_type, session, transcript_path, config
                )
            )
            if fork_pending and event_type in FORK_ACTION_EVENTS:
                # A loop cut or Stop depends on enablement that is not known
                # yet. Do not spend either one before lineage is established.
                if isinstance(state, dict):
                    fork_changed = _stamp_fork_pending(state) or fork_changed
                    if fork_changed:
                        _store_state(
                            connection, session, _source_of(raw_event, raw_event), state
                        )
                action = _none_action(state or {}, "native fork lineage pending")
                result = {"state": state, "action": action}
                connection.commit()
                return result

            event = _normalize_event(
                raw_event, state, session, transcript_path, config, connection
            )
            abstain = event.get("_bridgeAbstain")
            if isinstance(abstain, str) and abstain:
                if isinstance(state, dict):
                    fork_changed = _stamp_fork_pending(state) or fork_changed
                    if fork_changed:
                        _store_state(
                            connection, session, _source_of(raw_event, event), state
                        )
                action = _none_action(state or {}, abstain)
                result = {"state": state, "action": action}
                connection.commit()
                return result
            event_id, prompt_key = _event_identity(event, state)
            if _receipt_seen(connection, session, prompt_key, event_id):
                if isinstance(state, dict):
                    fork_changed = _stamp_fork_pending(state) or fork_changed
                    if fork_changed:
                        _store_state(
                            connection, session, _source_of(raw_event, event), state
                        )
                action = _none_action(state or {}, "duplicate receipt")
                result = {"state": state, "action": action}
                connection.commit()
                return result
            result = _run_transition(_state_for_transition(state, event), _transition_event(event))
            next_state = result["state"]
            if not isinstance(next_state, dict):
                raise BridgeError("transition returned a non-object state")
            if next_state.get("sessionId") not in (None, session):
                raise BridgeError("transition changed the session identity")
            next_state["sessionId"] = session
            if deferred_fork is not None:
                parent, settings, marks = deferred_fork
                next_state = _apply_fork_inheritance(
                    next_state, session, parent, settings, marks
                )
            if fork_start and fork_pending and not _fork_verified(next_state):
                _mark_fork_pending(next_state)
            _stamp_fork_pending(next_state)
            retire_cut_receipt = event.get("_bridgeRetireCutReceipt")
            if isinstance(retire_cut_receipt, str) and retire_cut_receipt:
                _retire_pending_trim(
                    next_state, event.get("stepKey"), retire_cut_receipt
                )
            finish = event.get("_bridgeFinish")
            next_turn = next_state.get("turn") if isinstance(next_state.get("turn"), dict) else {}
            if (isinstance(finish, dict) and event.get("type") == "finish"
                    and next_turn.get("stepKey") == finish.get("stepKey")):
                finish_prompt = finish.get("promptId")
                _record_native_finish(
                    connection,
                    session,
                    finish_prompt if isinstance(finish_prompt, str) else prompt_key,
                    finish["stepKey"],
                    finish.get("rowUuid"),
                    finish.get("textHash"),
                    finish.get("renderedHash"),
                )
            _store_state(connection, session, _source_of(raw_event, event), next_state)
            _record_receipt(connection, session, prompt_key, event_id)
            aliases = event.get("_bridgeReceiptAliases")
            if isinstance(aliases, list):
                for alias in aliases:
                    if isinstance(alias, str) and alias and alias != event_id:
                        _record_receipt(connection, session, prompt_key, alias)
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
    finally:
        connection.close()
    return result


def main() -> int:
    try:
        payload = _load_input()
        result = _apply(payload)
        _emit(result)
        return 0
    except BridgeError as exc:
        _fail(str(exc), 2)
    except (OSError, sqlite3.Error) as exc:
        _fail(f"state access failed: {exc}", 1)
    except Exception as exc:  # keep hook failures visible and fail closed
        _fail(f"unexpected state failure: {type(exc).__name__}: {exc}", 1)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
