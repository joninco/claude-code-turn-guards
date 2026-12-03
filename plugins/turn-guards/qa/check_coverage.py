"""Validate release evidence for the Claude Code turn-guard plugin.

The checker reads a machine-generated coverage record and the local plugin
tree.  A record passes only when the frozen reference obligations are all
qualified, every receipt binds to an artifact whose measured fields match the
receipt, and the recorded source digests exactly match the files now present.
It is deliberately independent of the plugin implementation: nothing here
imports product code or decides that a synthetic fixture is qualified.

Exit status is 0 for a valid release record and 1 for an invalid or missing
record.  ``--self-test`` exercises the checker against a temporary synthetic
tree and a set of independently applied negative controls.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import stat
import sys
import tempfile
from pathlib import Path, PurePosixPath
from typing import Any


SCHEMA_VERSION = 1
HOST_VERSION = "2.1.332"
SPEC_SHA256 = "cb111a2a5cd740ad87805a93a69d19bf6e58d3f7d13acd46961343bdcae3fb6b"
STATUSES = frozenset({"implemented", "qualified", "research-only", "unsupported"})
GROUPS = ("streams", "requests", "stalls", "worklist", "lifecycle", "transport")

# The reference acceptance rows and the installed group that exercises each.
REQUIRED_OBLIGATIONS = {
    "loop-cut-prefix": "streams",
    "legitimate-repetition": "streams",
    "stalled-stop-shapes": "stalls",
    "bounded-escalation": "lifecycle",
    "fresh-open-work": "worklist",
    "completion-credit": "worklist",
    "closeout-terminal": "lifecycle",
    "disable-restart-fork": "lifecycle",
    "transport-failure": "transport",
    "transcript-and-wire": "requests",
}

# Required release surface: the plugin manifest and hook registration, the
# Python/Node state bridge, every pure JavaScript runtime module, and the
# deterministic verifier, driver, oracle, replay entries and replay manifest.
# Presence is checked against the local fingerprint, so regenerating the record
# cannot hide a missing component.
REQUIRED_FILES = (
    ".claude-plugin/plugin.json",
    "package.json",
    "hooks/hooks.json",
    "hooks/register.js",
    "hooks/stop.py",
    "hooks/state/bridge.py",
    "hooks/state/transition.mjs",
    "src/loop.js",
    "src/stream.js",
    "src/request.js",
    "src/stall.js",
    "src/recovery.js",
    "src/worklist.js",
    "src/transport.js",
    "qa/verify.py",
    "qa/driver.py",
    "qa/oracle.py",
    "qa/test_oracle.py",
    "qa/check_coverage.py",
    "qa/replay.mjs",
    "qa/replay.test.mjs",
    "qa/fixtures/replay-manifest.json",
    *(f"qa/cases/{group}.py" for group in GROUPS),
)

SOURCE_DIRS = (".claude-plugin", "hooks", "src", "qa")
EXCLUDED_DIRS = frozenset({"__pycache__", ".pytest_cache", ".mypy_cache", ".cache", "node_modules"})
EXCLUDED_SUFFIXES = (".pyc", ".pyo")
SCRIPTED_MARKERS = ("scripted", "loopback", "mock", "fake", "synthetic", "simulated", "fixture")
PROVIDER_PROFILE_KEYS = (
    "provider",
    "provider_profile",
    "provider_protocol",
    "validating_protocol",
    "model",
)
POLICY_PROFILE_KEYS = (
    "policy",
    "policies",
    "restriction",
    "restrictions",
    "task_tools",
    "managed_policy",
    "capabilities",
)


def _error(message: str) -> ValueError:
    return ValueError(message)


def _require_mapping(value: Any, where: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise _error(f"{where} must be an object")
    return value


def _require_text(value: Any, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _error(f"{where} must be a nonempty string")
    return value


def _require_hex64(value: Any, where: str) -> str:
    text = _require_text(value, where)
    if len(text) != 64 or any(ch not in "0123456789abcdef" for ch in text):
        raise _error(f"{where} must be a lowercase SHA-256 hex digest")
    return text


def _require_list(value: Any, where: str, *, nonempty: bool = True) -> list[Any]:
    if not isinstance(value, list) or (nonempty and not value):
        raise _error(f"{where} must be a {'nonempty ' if nonempty else ''}array")
    return value


def _safe_relative(value: Any, where: str) -> str:
    if not isinstance(value, str) or not value or "\x00" in value:
        raise _error(f"{where} must be a nonempty relative path")
    if value.startswith(("/", "\\")) or "\\" in value:
        raise _error(f"{where} must use a POSIX relative path")
    parts = PurePosixPath(value).parts
    if not parts or any(part in {"", ".", ".."} for part in parts):
        raise _error(f"{where} must not escape its base directory")
    return "/".join(parts)


def _is_excluded(relative: str) -> bool:
    parts = PurePosixPath(relative).parts
    if any(part in EXCLUDED_DIRS for part in parts):
        return True
    if relative.startswith(".claude-plugin/types/"):
        return True
    return relative.endswith(EXCLUDED_SUFFIXES)


def _hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _regular_file(path: Path, where: str) -> os.stat_result:
    try:
        info = path.lstat()
    except FileNotFoundError:
        raise _error(f"{where} is missing") from None
    if stat.S_ISLNK(info.st_mode):
        raise _error(f"{where} is a symlink; symlinks are not accepted")
    if not stat.S_ISREG(info.st_mode):
        raise _error(f"{where} is not a regular file")
    return info


def build_files(root: Path) -> dict[str, str]:
    """Return the source fingerprint: POSIX path -> actual SHA-256 digest.

    The schema fingerprints every regular file under ``.claude-plugin``,
    ``hooks``, ``src`` and ``qa`` plus ``package.json``.  Generated host types,
    caches, bytecode and anything outside those locations are excluded.
    Symlinks are rejected rather than followed so a digest cannot escape the
    repository or change meaning between builds.
    """

    root = Path(root).resolve()
    if not root.is_dir():
        raise _error(f"repository root is not a directory: {root}")

    files: dict[str, str] = {}
    for dirname in SOURCE_DIRS:
        start = root / dirname
        if not start.exists() and not start.is_symlink():
            continue
        if start.is_symlink():
            raise _error(f"{dirname} is a symlink; symlinks are not accepted")
        if not start.is_dir():
            raise _error(f"{dirname} is not a directory")
        for current, dirnames, filenames in os.walk(start, followlinks=False):
            current_path = Path(current)
            kept: list[str] = []
            for name in sorted(dirnames):
                path = current_path / name
                if path.is_symlink():
                    raise _error(f"symlink in fingerprint tree: {path.relative_to(root).as_posix()}")
                relative = path.relative_to(root).as_posix()
                if not _is_excluded(relative):
                    kept.append(name)
            dirnames[:] = kept
            for name in sorted(filenames):
                path = current_path / name
                relative = path.relative_to(root).as_posix()
                if path.is_symlink():
                    raise _error(f"symlink in fingerprint tree: {relative}")
                if _is_excluded(relative):
                    continue
                _regular_file(path, relative)
                files[relative] = _hash_file(path)

    package = root / "package.json"
    if package.exists() or package.is_symlink():
        _regular_file(package, "package.json")
        files["package.json"] = _hash_file(package)
    return dict(sorted(files.items()))


def build_hash(files: dict[str, str]) -> str:
    """Hash a fingerprint in sorted path order using the frozen encoding."""

    if not isinstance(files, dict):
        raise _error("files must be an object")
    if any(not isinstance(relative, str) for relative in files):
        raise _error("files keys must be nonempty paths")
    digest = hashlib.sha256()
    for relative in sorted(files):
        if not isinstance(relative, str) or not relative:
            raise _error("files keys must be nonempty paths")
        value = files[relative]
        if not isinstance(value, str):
            raise _error(f"files[{relative!r}] must be a hex string")
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(value.encode("utf-8"))
        digest.update(b"\n")
    return digest.hexdigest()


def _resolve_artifact(root: Path, relative: Any) -> Path:
    relative = _safe_relative(relative, "evidence artifact")
    base = root / "qualification"
    if base.is_symlink():
        raise _error("qualification directory is a symlink; symlinks are not accepted")
    if not base.is_dir():
        raise _error("qualification directory is missing")
    current = base
    for part in PurePosixPath(relative).parts:
        current = current / part
        if current.is_symlink():
            raise _error(f"evidence artifact crosses a symlink: {relative}")
    resolved = current.resolve()
    try:
        resolved.relative_to(base.resolve())
    except ValueError:
        raise _error(f"evidence artifact escapes qualification/: {relative}") from None
    _regular_file(resolved, f"evidence artifact {relative}")
    return resolved


def _load_json_object(path: Path, where: str) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise _error(f"{where} is not readable JSON: {exc}") from None
    return _require_mapping(value, where)


def _has_profile_value(configuration: dict[str, Any], keys: tuple[str, ...]) -> bool:
    for key in keys:
        if key not in configuration:
            continue
        value = configuration[key]
        if isinstance(value, str):
            if value.strip():
                return True
        elif isinstance(value, (dict, list, tuple, set)):
            if value:
                return True
        elif value is not None:
            return True
    return False


def _validate_host(host_value: Any) -> dict[str, Any]:
    host = _require_mapping(host_value, "host")
    version = _require_text(host.get("version"), "host.version")
    if version != HOST_VERSION:
        raise _error(f"host.version is {version!r}, expected compiled host {HOST_VERSION!r}")
    _require_hex64(host.get("binary_sha256"), "host.binary_sha256")
    _require_text(host.get("protocol"), "host.protocol")
    configuration = _require_mapping(host.get("configuration"), "host.configuration")
    if not _has_profile_value(configuration, PROVIDER_PROFILE_KEYS):
        raise _error(
            "host.configuration must identify the provider profile "
            f"using one of {PROVIDER_PROFILE_KEYS}; got keys {sorted(configuration)}"
        )
    scripted = any(
        isinstance(value, str) and _is_scripted(value) for value in configuration.values()
    )
    if scripted and not _has_profile_value(configuration, POLICY_PROFILE_KEYS):
        raise _error(
            "scripted/loopback host.configuration must record policy or restriction "
            f"capabilities using one of {POLICY_PROFILE_KEYS}"
        )
    for key in ("compiled_version", "version"):
        if key in configuration and configuration[key] != version:
            raise _error(f"host.configuration.{key} does not match host.version")
    return host


def _case_names(value: Any, where: str) -> list[str]:
    cases = _require_list(value, where)
    names: list[str] = []
    for index, name in enumerate(cases):
        names.append(_require_text(name, f"{where}[{index}]"))
    if len(set(names)) != len(names):
        raise _error(f"{where} contains duplicate case names")
    return names


def _obligation_set(value: Any, where: str) -> set[str]:
    result: set[str] = set()
    for index, item in enumerate(_require_list(value, where, nonempty=False)):
        name = _require_text(item, f"{where}[{index}]")
        if name in result:
            raise _error(f"{where} repeats obligation {name!r}")
        result.add(name)
    return result


def _evidence_obligations(
    record: dict[str, Any], artifact: dict[str, Any], run_id: str
) -> tuple[set[str], bool]:
    record_value = record.get("obligations")
    artifact_value = artifact.get("obligations")
    record_set = (
        _obligation_set(record_value, f"evidence[{run_id}].obligations")
        if record_value is not None
        else None
    )
    artifact_set = (
        _obligation_set(artifact_value, f"evidence[{run_id}] artifact obligations")
        if artifact_value is not None
        else None
    )
    if record_set is not None and artifact_set is not None and record_set != artifact_set:
        raise _error(
            f"evidence[{run_id}] record and artifact declare different obligation sets"
        )
    declared = record_set is not None or artifact_set is not None
    return (record_set if record_set is not None else artifact_set or set()), declared


def _outcome_flag(artifact: dict[str, Any], key: str) -> Any:
    if key in artifact:
        return artifact[key]
    outcome = artifact.get("outcome")
    if isinstance(outcome, dict):
        return outcome.get(key)
    return None


def _artifact_marks_rejection(record: dict[str, Any], artifact: dict[str, Any]) -> bool:
    # A control receipt qualifies only when its command exited 0 and the
    # artifact records an observed rejection without a contradictory failure.
    if record["exit"] != 0:
        return False
    if _outcome_flag(artifact, "failed") is True:
        return False
    if _outcome_flag(artifact, "passed") is False:
        return False
    if _outcome_flag(artifact, "rejected") is False:
        return False
    return (
        _outcome_flag(artifact, "rejected") is True
        or _outcome_flag(artifact, "controls_passed") is True
        or _outcome_flag(artifact, "control_passed") is True
        or _outcome_flag(artifact, "failure_expected") is True
    )


def _artifact_marks_failure(artifact: dict[str, Any]) -> bool:
    return (
        _outcome_flag(artifact, "passed") is False
        or _outcome_flag(artifact, "failed") is True
        or _outcome_flag(artifact, "rejected") is True
        or _outcome_flag(artifact, "failure_expected") is True
    )


def _validate_evidence(
    report: dict[str, Any], root: Path, build_sha256: str
) -> dict[str, dict[str, Any]]:
    evidence = _require_mapping(report.get("evidence"), "evidence")
    if not evidence:
        raise _error("evidence must contain at least one measured run")
    records: dict[str, dict[str, Any]] = {}
    for run_id, value in evidence.items():
        run_id = _require_text(run_id, "evidence id")
        record = _require_mapping(value, f"evidence[{run_id}]")
        _require_text(record.get("command"), f"evidence[{run_id}].command")
        exit_code = record.get("exit")
        if not isinstance(exit_code, int) or isinstance(exit_code, bool):
            raise _error(f"evidence[{run_id}].exit must be an integer")
        group = _require_text(record.get("group"), f"evidence[{run_id}].group")
        if group not in GROUPS:
            raise _error(f"evidence[{run_id}].group is not a fixed group: {group!r}")
        mode = _require_text(record.get("mode"), f"evidence[{run_id}].mode")
        if mode not in {"installed", "controls", "component"}:
            raise _error(f"evidence[{run_id}].mode is not recognized: {mode!r}")
        if record.get("build_sha256") != build_sha256:
            raise _error(f"evidence[{run_id}] belongs to a different build")
        artifact_relative = _safe_relative(record.get("artifact"), f"evidence[{run_id}].artifact")
        artifact_path = _resolve_artifact(root, artifact_relative)
        artifact_sha256 = _require_hex64(
            record.get("artifact_sha256"), f"evidence[{run_id}].artifact_sha256"
        )
        artifact_bytes = artifact_path.read_bytes()
        if hashlib.sha256(artifact_bytes).hexdigest() != artifact_sha256:
            raise _error(f"evidence[{run_id}] artifact digest does not match its content")
        try:
            artifact = json.loads(artifact_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise _error(f"evidence[{run_id}] artifact is not valid JSON: {exc}") from None
        artifact = _require_mapping(artifact, f"evidence[{run_id}] artifact")
        record_cases = _case_names(record.get("cases"), f"evidence[{run_id}].cases")
        artifact_cases = _case_names(
            artifact.get("cases"), f"evidence[{run_id}] artifact cases"
        )
        if artifact_cases != record_cases:
            raise _error(f"evidence[{run_id}] artifact cases do not match the receipt")
        artifact_exit = artifact.get("exit")
        if not isinstance(artifact_exit, int) or isinstance(artifact_exit, bool):
            raise _error(f"evidence[{run_id}] artifact exit must be an integer")
        for key in ("group", "mode", "exit", "build_sha256"):
            if artifact.get(key) != record.get(key):
                raise _error(f"evidence[{run_id}] artifact {key} does not match the receipt")
        obligation_names, obligations_declared = _evidence_obligations(
            record, artifact, run_id
        )
        records[run_id] = {
            **record,
            "_artifact": artifact,
            "_cases": record_cases,
            "_obligations": obligation_names,
            "_obligations_declared": obligations_declared,
        }
    return records


def _evidence_for_obligation(
    records: dict[str, dict[str, Any]], evidence_id: str, obligation: str
) -> dict[str, Any]:
    record = records.get(evidence_id)
    if record is None:
        raise _error(f"obligation {obligation!r} names missing evidence {evidence_id!r}")
    if not record["_obligations_declared"]:
        raise _error(
            f"evidence[{evidence_id}] must declare obligations; "
            f"expected {obligation!r}"
        )
    if obligation not in record["_obligations"]:
        raise _error(
            f"evidence[{evidence_id}] declares {sorted(record['_obligations'])}, "
            f"not obligation {obligation!r}"
        )
    if not any(obligation in case for case in record["_cases"]):
        raise _error(
            f"evidence[{evidence_id}] case labels do not match obligation {obligation!r}: "
            f"{record['_cases']}"
        )
    return record


def _validate_obligations(
    report: dict[str, Any], records: dict[str, dict[str, Any]]
) -> None:
    obligations = _require_mapping(report.get("obligations"), "obligations")
    expected = set(REQUIRED_OBLIGATIONS)
    present = set(obligations)
    if present != expected:
        missing = sorted(expected - present)
        extra = sorted(present - expected)
        detail = []
        if missing:
            detail.append(f"missing {missing}")
        if extra:
            detail.append(f"unknown {extra}")
        raise _error("obligation set is not frozen: " + "; ".join(detail))

    for obligation, group in REQUIRED_OBLIGATIONS.items():
        row = _require_mapping(obligations[obligation], f"obligations[{obligation}]")
        status = _require_text(row.get("status"), f"obligations[{obligation}].status")
        if status not in STATUSES:
            raise _error(f"obligations[{obligation}].status is not recognized")
        if status != "qualified":
            raise _error(
                f"obligations[{obligation}] is {status!r}, but a release row must be qualified"
            )
        _require_text(row.get("reason"), f"obligations[{obligation}].reason")
        positive_ids = _require_list(row.get("positive"), f"obligations[{obligation}].positive")
        negative_ids = _require_list(row.get("negative"), f"obligations[{obligation}].negative")
        seen_positive: set[str] = set()
        seen_negative: set[str] = set()
        for raw_id in positive_ids:
            evidence_id = _require_text(raw_id, f"obligations[{obligation}].positive id")
            if evidence_id in seen_positive:
                raise _error(f"obligations[{obligation}] repeats positive evidence {evidence_id!r}")
            seen_positive.add(evidence_id)
            record = _evidence_for_obligation(records, evidence_id, obligation)
            if record["group"] != group:
                raise _error(
                    f"obligations[{obligation}] positive evidence group is "
                    f"{record['group']!r}, expected {group!r}"
                )
            if record["mode"] != "installed":
                raise _error(f"obligations[{obligation}] positive evidence is not installed-mode")
            if record["exit"] != 0:
                raise _error(f"obligations[{obligation}] positive evidence exit is {record['exit']}")
            if _artifact_marks_failure(record["_artifact"]):
                raise _error(f"obligations[{obligation}] positive artifact records failure")
        for raw_id in negative_ids:
            evidence_id = _require_text(raw_id, f"obligations[{obligation}].negative id")
            if evidence_id in seen_negative:
                raise _error(f"obligations[{obligation}] repeats negative evidence {evidence_id!r}")
            seen_negative.add(evidence_id)
            record = _evidence_for_obligation(records, evidence_id, obligation)
            if record["group"] != group:
                raise _error(
                    f"obligations[{obligation}] negative evidence group is "
                    f"{record['group']!r}, expected {group!r}"
                )
            if record["mode"] != "controls":
                raise _error(f"obligations[{obligation}] negative evidence is not a control receipt")
            if record["exit"] != 0:
                raise _error(
                    f"obligations[{obligation}] negative control exit is {record['exit']}; "
                    "a passing control run must exit 0 after observing rejection"
                )
            if not _artifact_marks_rejection(record, record["_artifact"]):
                raise _error(
                    f"obligations[{obligation}] negative receipt does not demonstrate "
                    "a measured rejection"
                )
        if seen_positive & seen_negative:
            raise _error(f"obligations[{obligation}] reuses the same receipt for both outcomes")


def _capability_entries(value: Any) -> list[dict[str, Any]]:
    if value is None:
        return []
    entries: list[dict[str, Any]] = []
    if isinstance(value, dict):
        for name, item in value.items():
            item = _require_mapping(item, f"capabilities[{name}]")
            entries.append({"id": name, **item})
        return entries
    if isinstance(value, list):
        for index, item in enumerate(value):
            item = _require_mapping(item, f"capabilities[{index}]")
            entries.append(dict(item))
        return entries
    raise _error("capabilities must be an object or array")


def _capability_evidence(row: dict[str, Any], key: str, where: str) -> list[str]:
    value = row.get(key)
    if value is None and key == "negative":
        value = row.get("rejection") or row.get("rejection_receipt")
    if value is None:
        evidence = row.get("evidence")
        if isinstance(evidence, dict):
            value = evidence.get(key)
        elif key == "positive" and isinstance(evidence, list):
            value = evidence
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    result: list[str] = []
    for index, item in enumerate(_require_list(value, f"{where}.{key}", nonempty=False)):
        result.append(_require_text(item, f"{where}.{key}[{index}]"))
    return result


def _provider_protocols(row: dict[str, Any], host: dict[str, Any]) -> list[str]:
    configuration = host["configuration"]
    values: list[str] = []
    for source, keys in (
        (row, ("protocol", "provider_protocol", "validating_protocol")),
        (host, ("protocol",)),
        (configuration, ("provider_protocol", "validating_protocol", "provider_profile", "provider")),
    ):
        for key in keys:
            value = source.get(key)
            if isinstance(value, str) and value.strip() and value.strip() not in values:
                values.append(value.strip())
    return values


def _is_scripted(value: str) -> bool:
    lowered = value.lower()
    return any(marker in lowered for marker in SCRIPTED_MARKERS)


def _validate_capabilities(
    report: dict[str, Any], records: dict[str, dict[str, Any]], host: dict[str, Any]
) -> None:
    for index, row in enumerate(_capability_entries(report.get("capabilities"))):
        name = _require_text(row.get("id") or row.get("name"), f"capabilities[{index}].id")
        where = f"capabilities[{name}]"
        status = _require_text(row.get("status"), f"{where}.status")
        if status not in STATUSES:
            raise _error(f"{where}.status is not recognized")
        _require_text(row.get("reason"), f"{where}.reason")
        positive = _capability_evidence(row, "positive", where)
        negative = _capability_evidence(row, "negative", where)
        for evidence_id in positive + negative:
            if evidence_id not in records:
                raise _error(f"{where} names missing evidence {evidence_id!r}")
        if status != "qualified":
            continue
        if not positive:
            raise _error(f"{where} is qualified without positive evidence")
        for evidence_id in positive:
            record = records[evidence_id]
            if (
                record["mode"] != "installed"
                or record["exit"] != 0
                or _artifact_marks_failure(record["_artifact"])
            ):
                raise _error(f"{where} positive evidence {evidence_id!r} did not pass installed")
        if name != "signed-provider":
            continue
        capability_protocols = [
            row[key].strip()
            for key in ("protocol", "provider_protocol", "validating_protocol")
            if isinstance(row.get(key), str) and row[key].strip()
        ]
        if any(_is_scripted(protocol) for protocol in capability_protocols):
            raise _error(
                f"{where} is qualified by a scripted/loopback route; "
                "a validating provider protocol is required"
            )
        protocols = _provider_protocols(row, host)
        if not protocols:
            raise _error(f"{where} is qualified without an explicit provider protocol")
        route_protocols = capability_protocols or [host["protocol"]]
        if all(_is_scripted(protocol) for protocol in route_protocols):
            raise _error(
                f"{where} is qualified by a scripted/loopback route; "
                "a validating provider protocol is required"
            )
        validating_flag = (
            row.get("validating") is True
            or host["configuration"].get("validating_provider") is True
            or host["configuration"].get("validates_signatures") is True
        )
        if not validating_flag:
            raise _error(
                f"{where} does not identify an explicitly validated provider; "
                "record validating=true or host configuration validating_provider"
            )
        if not negative:
            raise _error(f"{where} is qualified without a rejection receipt")
        for evidence_id in negative:
            record = records[evidence_id]
            if record["mode"] != "controls" or record["exit"] != 0:
                raise _error(
                    f"{where} rejection receipt {evidence_id!r} must be a passing "
                    "controls-mode run with exit 0"
                )
            if not _artifact_marks_rejection(record, record["_artifact"]):
                raise _error(
                    f"{where} rejection receipt {evidence_id!r} does not demonstrate "
                    "a measured rejection"
                )


def validate(report: dict, root: Path) -> None:
    """Raise ``ValueError`` unless *report* is a valid release record for *root*.

    Conditions are checked against actual local files and artifact bytes, not
    only against the report's own claims.  This is the normal library entry
    point used by the CLI and by reproducible generation tools.
    """

    report = _require_mapping(report, "report")
    root = Path(root).resolve()
    schema = report.get("schema")
    if not isinstance(schema, int) or isinstance(schema, bool) or schema != SCHEMA_VERSION:
        raise _error(f"schema must be {SCHEMA_VERSION}")
    if report.get("spec_sha256") != SPEC_SHA256:
        raise _error("spec_sha256 is not the frozen reference specification")

    actual_files = build_files(root)
    for required in REQUIRED_FILES:
        if required not in actual_files:
            raise _error(f"release file is missing: {required}")

    files = _require_mapping(report.get("files"), "files")
    for relative, digest in files.items():
        _safe_relative(relative, "files key")
        _require_hex64(digest, f"files[{relative!r}]")
    if set(files) != set(actual_files):
        missing = sorted(set(actual_files) - set(files))
        extra = sorted(set(files) - set(actual_files))
        detail = []
        if missing:
            detail.append(f"missing from record {missing[:3]}")
        if extra:
            detail.append(f"not present locally {extra[:3]}")
        raise _error("files does not match the local source tree: " + "; ".join(detail))
    for relative, digest in actual_files.items():
        if files[relative] != digest:
            raise _error(f"source digest is stale for {relative}")

    measured_build = build_hash(actual_files)
    if report.get("build_sha256") != measured_build:
        raise _error("build_sha256 is stale or does not describe the recorded files")
    if build_hash(files) != measured_build:
        raise _error("files and build_sha256 do not describe the same build")

    host = _validate_host(report.get("host"))
    records = _validate_evidence(report, root, measured_build)
    _validate_obligations(report, records)
    _validate_capabilities(report, records, host)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


_SELF_TEST_JSON_FILES = {
    ".claude-plugin/plugin.json": '{"name":"self-test-fixture"}\n',
    "hooks/hooks.json": '{"modules":["./register.js"],"hooks":{}}\n',
    "package.json": '{"name":"self-test-fixture","private":true,"type":"module"}\n',
    "qa/fixtures/replay-manifest.json": '{"version":1,"cases":[]}\n',
}


def _self_test_file_text(relative: str) -> str:
    """Return nonempty, syntax-appropriate content for one fixture entry."""

    if relative in _SELF_TEST_JSON_FILES:
        return _SELF_TEST_JSON_FILES[relative]
    suffix = PurePosixPath(relative).suffix
    if suffix in {".js", ".mjs"}:
        return f"// self-test fixture for {relative}\n"
    if suffix == ".py":
        return f"# self-test fixture for {relative}\n"
    raise _error(f"self-test inventory has no content rule for {relative}")


def _make_synthetic_tree(
    root: Path, *, omit: frozenset[str] = frozenset()
) -> tuple[Path, dict[str, Any]]:
    """Create a complete minimal self-test tree and a matching valid report.

    ``omit`` produces an internally consistent but incomplete report for a
    negative control.  The missing-file check must reject that report even
    though its fingerprint and synthetic receipts describe the incomplete tree.
    """

    for relative in REQUIRED_FILES:
        if relative not in omit:
            _write(root / relative, _self_test_file_text(relative))

    files = build_files(root)
    measured = build_hash(files)
    qualification = root / "qualification"
    evidence: dict[str, dict[str, Any]] = {}
    obligations: dict[str, dict[str, Any]] = {}
    for obligation, group in REQUIRED_OBLIGATIONS.items():
        positive_id = f"{obligation}-installed"
        negative_id = f"{obligation}-control"
        positive_artifact = {
            "group": group,
            "mode": "installed",
            "cases": [f"installed:{obligation}"],
            "exit": 0,
            "build_sha256": measured,
            "obligations": [obligation],
            "passed": True,
        }
        negative_artifact = {
            "group": group,
            "mode": "controls",
            "cases": [f"control:{obligation}"],
            "exit": 0,
            "build_sha256": measured,
            "obligations": [obligation],
            "passed": True,
            "rejected": True,
        }
        for evidence_id, artifact, mode, command in (
            (
                positive_id,
                positive_artifact,
                "installed",
                f"python3 -B qa/verify.py {group}",
            ),
            (
                negative_id,
                negative_artifact,
                "controls",
                f"python3 -B qa/verify.py {group} --control",
            ),
        ):
            relative = f"artifacts/{evidence_id}.json"
            path = qualification / relative
            _write(path, json.dumps(artifact, sort_keys=True) + "\n")
            evidence[evidence_id] = {
                "command": command,
                "exit": artifact["exit"],
                "group": group,
                "mode": mode,
                "build_sha256": measured,
                "artifact": relative,
                "artifact_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                "cases": artifact["cases"],
                "obligations": [obligation],
            }
        obligations[obligation] = {
            "status": "qualified",
            "reason": "synthetic self-test measurement; not a repository qualification",
            "positive": [positive_id],
            "negative": [negative_id],
        }

    return root, {
        "schema": SCHEMA_VERSION,
        "spec_sha256": SPEC_SHA256,
        "host": {
            "version": HOST_VERSION,
            "binary_sha256": "b" * 64,
            "protocol": "anthropic-messages",
            "configuration": {
                "provider_protocol": "anthropic-messages",
                "provider_profile": "self-test-server",
                "policy": "isolated",
            },
        },
        "files": files,
        "build_sha256": measured,
        "evidence": evidence,
        "obligations": obligations,
        "capabilities": {
            "signed-provider": {
                "status": "unsupported",
                "reason": "the self-test does not contact a paid or validating provider",
                "positive": [],
                "negative": [],
            }
        },
    }


def _expect_invalid(
    name: str, report: dict[str, Any], root: Path, *, expected: str | None = None
) -> str:
    try:
        validate(report, root)
    except ValueError as exc:
        detail = str(exc)
        if expected is not None and expected not in detail:
            raise _error(
                f"self-test negative control {name!r} did not name {expected!r}: {detail}"
            ) from exc
        return name
    raise _error(f"self-test negative control was accepted: {name}")


def _self_test() -> int:
    """Exercise a valid synthetic tree and independently applied rejections."""

    controls: list[str] = []
    try:
        with tempfile.TemporaryDirectory(prefix="coverage-selftest-") as directory:
            root, valid = _make_synthetic_tree(Path(directory))
            validate(valid, root)

            def fresh() -> dict[str, Any]:
                return copy.deepcopy(valid)

            bad = fresh()
            del bad["obligations"]["loop-cut-prefix"]
            controls.append(_expect_invalid("missing-reference-obligation", bad, root))

            bad = fresh()
            bad["obligations"]["streams-extra"] = {
                "status": "qualified",
                "reason": "extra",
                "positive": ["loop-cut-prefix-installed"],
                "negative": ["loop-cut-prefix-control"],
            }
            controls.append(_expect_invalid("unfrozen-obligation", bad, root))

            bad = fresh()
            bad["obligations"]["stalled-stop-shapes"]["status"] = "unsupported"
            controls.append(_expect_invalid("required-row-relabelled-unsupported", bad, root))

            bad = fresh()
            bad["evidence"] = {}
            controls.append(_expect_invalid("empty-evidence-map", bad, root))

            bad = fresh()
            bad["obligations"]["loop-cut-prefix"]["positive"] = []
            controls.append(_expect_invalid("empty-positive-evidence", bad, root))

            bad = fresh()
            bad["obligations"]["loop-cut-prefix"]["negative"] = []
            controls.append(_expect_invalid("empty-negative-evidence", bad, root))

            bad = fresh()
            bad["obligations"]["loop-cut-prefix"]["positive"] = ["no-such-run"]
            controls.append(_expect_invalid("missing-evidence-reference", bad, root))

            bad = fresh()
            bad["obligations"]["loop-cut-prefix"]["positive"] = ["stalled-stop-shapes-installed"]
            controls.append(_expect_invalid("wrong-group-evidence", bad, root))

            bad = fresh()
            bad["build_sha256"] = "0" * 64
            controls.append(_expect_invalid("stale-fingerprint", bad, root))

            bad = fresh()
            first = next(iter(bad["files"]))
            bad["files"][first] = "0" * 64
            controls.append(_expect_invalid("stale-source-digest", bad, root))

            bad = fresh()
            bad["evidence"]["loop-cut-prefix-installed"]["artifact"] = "../outside.json"
            controls.append(_expect_invalid("path-traversal", bad, root))

            bad = fresh()
            bad["evidence"]["loop-cut-prefix-installed"]["artifact"] = "artifacts/missing.json"
            controls.append(_expect_invalid("missing-artifact", bad, root))

            bad = fresh()
            bad["evidence"]["loop-cut-prefix-installed"]["artifact_sha256"] = "0" * 64
            controls.append(_expect_invalid("artifact-digest-mismatch", bad, root))

            bad = fresh()
            bad["evidence"]["loop-cut-prefix-installed"]["cases"] = []
            controls.append(_expect_invalid("empty-case-list", bad, root))

            bad = fresh()
            bad["evidence"]["loop-cut-prefix-installed"]["exit"] = 1
            controls.append(_expect_invalid("nonzero-terminal-exit", bad, root))

            bad = fresh()
            bad["host"]["version"] = "2.1.331"
            controls.append(_expect_invalid("wrong-compiled-host-version", bad, root))

            bad = fresh()
            bad["host"]["binary_sha256"] = "not-a-digest"
            controls.append(_expect_invalid("invalid-host-identity", bad, root))

            bad = fresh()
            bad["spec_sha256"] = "0" * 64
            controls.append(_expect_invalid("wrong-spec-identity", bad, root))

            bad = fresh()
            bad["schema"] = 2
            controls.append(_expect_invalid("wrong-schema", bad, root))

            bad = fresh()
            path = root / "qa" / "verify.py"
            original = path.read_bytes()
            path.unlink()
            try:
                controls.append(_expect_invalid("missing-release-verifier", bad, root))
            finally:
                path.write_bytes(original)

            for label, relative in (
                ("missing-plugin-manifest", ".claude-plugin/plugin.json"),
                ("missing-hooks-registration", "hooks/hooks.json"),
                ("missing-hooks-module", "hooks/register.js"),
                ("missing-native-stop-hook", "hooks/stop.py"),
                ("missing-core-guard", "src/loop.js"),
                ("missing-fixed-group-module", "qa/cases/requests.py"),
            ):
                bad = fresh()
                path = root / relative
                original = path.read_bytes()
                path.unlink()
                try:
                    controls.append(_expect_invalid(label, bad, root))
                finally:
                    path.write_bytes(original)

            coherent_missing = (
                ("missing-package-manifest", "package.json"),
                ("missing-state-bridge", "hooks/state/bridge.py"),
                ("missing-state-transition", "hooks/state/transition.mjs"),
                ("missing-stream-runtime", "src/stream.js"),
                ("missing-request-runtime", "src/request.js"),
                ("missing-recovery-runtime", "src/recovery.js"),
                ("missing-transport-runtime", "src/transport.js"),
                ("missing-test-driver", "qa/driver.py"),
                ("missing-oracle", "qa/oracle.py"),
                ("missing-oracle-test", "qa/test_oracle.py"),
                ("missing-coverage-checker", "qa/check_coverage.py"),
                ("missing-replay-cli", "qa/replay.mjs"),
                ("missing-replay-test", "qa/replay.test.mjs"),
                ("missing-replay-manifest", "qa/fixtures/replay-manifest.json"),
            )
            for label, relative in coherent_missing:
                with tempfile.TemporaryDirectory(
                    prefix="coverage-selftest-missing-", dir=directory
                ) as incomplete:
                    incomplete_root, incomplete_report = _make_synthetic_tree(
                        Path(incomplete), omit=frozenset({relative})
                    )
                    controls.append(
                        _expect_invalid(
                            label,
                            incomplete_report,
                            incomplete_root,
                            expected=relative,
                        )
                    )

            bad = fresh()
            path = root / "src" / "loop.js"
            original = path.read_bytes()
            path.write_text("// changed after measurement\n", encoding="utf-8")
            try:
                controls.append(_expect_invalid("changed-source-after-measurement", bad, root))
            finally:
                path.write_bytes(original)

            bad = fresh()
            artifact_path = root / "qualification" / "artifacts" / "loop-cut-prefix-installed.json"
            original = artifact_path.read_bytes()
            artifact = json.loads(original)
            artifact["exit"] = 1
            artifact_path.write_text(json.dumps(artifact, sort_keys=True) + "\n", encoding="utf-8")
            try:
                controls.append(_expect_invalid("fake-receipt", bad, root))
            finally:
                artifact_path.write_bytes(original)

            bad = fresh()
            artifact_path = root / "qualification" / "artifacts" / "loop-cut-prefix-control.json"
            original = artifact_path.read_bytes()
            artifact = json.loads(original)
            artifact["passed"] = False
            artifact_path.write_text(json.dumps(artifact, sort_keys=True) + "\n", encoding="utf-8")
            bad["evidence"]["loop-cut-prefix-control"]["artifact_sha256"] = hashlib.sha256(
                artifact_path.read_bytes()
            ).hexdigest()
            try:
                controls.append(_expect_invalid("control-receipt-reports-failure", bad, root))
            finally:
                artifact_path.write_bytes(original)

            bad = fresh()
            bad["host"]["configuration"] = {"unrelated": "value"}
            controls.append(_expect_invalid("host-profile-without-provider", bad, root))

            bad = fresh()
            bad["evidence"]["loop-cut-prefix-installed"]["obligations"] = [
                "legitimate-repetition"
            ]
            controls.append(_expect_invalid("record-artifact-obligation-disagreement", bad, root))

            bad = fresh()
            relative = "artifacts/loop-cut-prefix-installed.json"
            artifact_path = root / "qualification" / relative
            original = artifact_path.read_bytes()
            artifact = json.loads(original)
            artifact["cases"] = ["an unrelated smoke test"]
            artifact_path.write_text(json.dumps(artifact, sort_keys=True) + "\n", encoding="utf-8")
            bad["evidence"]["loop-cut-prefix-installed"]["cases"] = ["an unrelated smoke test"]
            bad["evidence"]["loop-cut-prefix-installed"]["artifact_sha256"] = hashlib.sha256(
                artifact_path.read_bytes()
            ).hexdigest()
            try:
                controls.append(
                    _expect_invalid("case-labels-do-not-match-obligation", bad, root)
                )
            finally:
                artifact_path.write_bytes(original)

            bad = fresh()
            relative = "artifacts/loop-cut-prefix-installed.json"
            artifact_path = root / "qualification" / relative
            original = artifact_path.read_bytes()
            artifact = json.loads(original)
            artifact.pop("obligations", None)
            artifact_path.write_text(json.dumps(artifact, sort_keys=True) + "\n", encoding="utf-8")
            bad["evidence"]["loop-cut-prefix-installed"].pop("obligations", None)
            bad["evidence"]["loop-cut-prefix-installed"]["artifact_sha256"] = hashlib.sha256(
                artifact_path.read_bytes()
            ).hexdigest()
            try:
                controls.append(_expect_invalid("missing-obligation-binding", bad, root))
            finally:
                artifact_path.write_bytes(original)

            bad = fresh()
            relative = "artifacts/loop-cut-prefix-control.json"
            artifact_path = root / "qualification" / relative
            original = artifact_path.read_bytes()
            artifact = json.loads(original)
            artifact["exit"] = 1
            artifact_path.write_text(json.dumps(artifact, sort_keys=True) + "\n", encoding="utf-8")
            bad["evidence"]["loop-cut-prefix-control"]["exit"] = 1
            bad["evidence"]["loop-cut-prefix-control"]["artifact_sha256"] = hashlib.sha256(
                artifact_path.read_bytes()
            ).hexdigest()
            try:
                controls.append(_expect_invalid("nonzero-negative-control-exit", bad, root))
            finally:
                artifact_path.write_bytes(original)

            bad = fresh()
            relative = "artifacts/loop-cut-prefix-control.json"
            artifact_path = root / "qualification" / relative
            original = artifact_path.read_bytes()
            artifact = json.loads(original)
            artifact["failed"] = True
            artifact_path.write_text(json.dumps(artifact, sort_keys=True) + "\n", encoding="utf-8")
            bad["evidence"]["loop-cut-prefix-control"]["artifact_sha256"] = hashlib.sha256(
                artifact_path.read_bytes()
            ).hexdigest()
            try:
                controls.append(_expect_invalid("contradictory-control-failure", bad, root))
            finally:
                artifact_path.write_bytes(original)

            bad = fresh()
            relative = "artifacts/loop-cut-prefix-control.json"
            artifact_path = root / "qualification" / relative
            original = artifact_path.read_bytes()
            artifact = json.loads(original)
            artifact.pop("rejected", None)
            artifact_path.write_text(json.dumps(artifact, sort_keys=True) + "\n", encoding="utf-8")
            bad["evidence"]["loop-cut-prefix-control"]["artifact_sha256"] = hashlib.sha256(
                artifact_path.read_bytes()
            ).hexdigest()
            try:
                controls.append(_expect_invalid("control-without-measured-rejection", bad, root))
            finally:
                artifact_path.write_bytes(original)

            bad = fresh()
            signed = {
                "status": "qualified",
                "reason": "scripted route cannot qualify signed content",
                "protocol": "scripted-loopback",
                "positive": ["transcript-and-wire-installed"],
                "negative": ["transcript-and-wire-control"],
            }
            bad["capabilities"] = {"signed-provider": signed}
            controls.append(_expect_invalid("signed-provider-scripted-route", bad, root))

            bad = fresh()
            signed = {
                "status": "qualified",
                "reason": "actual route but no rejection",
                "protocol": "anthropic-messages-validating",
                "validating": True,
                "positive": ["transcript-and-wire-installed"],
                "negative": [],
            }
            bad["capabilities"] = {"signed-provider": signed}
            controls.append(_expect_invalid("signed-provider-missing-rejection", bad, root))

            bad = fresh()
            signed = {
                "status": "qualified",
                "reason": "anthropic name without validation evidence",
                "protocol": "anthropic-messages",
                "positive": ["transcript-and-wire-installed"],
                "negative": ["transcript-and-wire-control"],
            }
            bad["capabilities"] = {"signed-provider": signed}
            controls.append(_expect_invalid("signed-provider-missing-validating-flag", bad, root))

    except (OSError, ValueError) as exc:
        print(f"self-test: FAIL: {exc}", file=sys.stderr)
        return 1

    print(
        f"self-test: PASS: 1 valid synthetic tree, {len(controls)} independent negative controls"
    )
    return 0


def _print_error(exc: BaseException) -> None:
    message = str(exc).replace("\n", " ")
    print(f"coverage invalid: {message}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args == ["--self-test"]:
        return _self_test()
    if len(args) != 1 or args[0].startswith("-"):
        print(
            "usage: python3 -B qa/check_coverage.py qualification/coverage.json | --self-test",
            file=sys.stderr,
        )
        return 2

    path = Path(args[0])
    root = Path(__file__).resolve().parent.parent
    try:
        report = _load_json_object(path, "coverage record")
        validate(report, root)
    except (OSError, ValueError) as exc:
        _print_error(exc)
        return 1
    print(f"coverage OK: {len(REQUIRED_OBLIGATIONS)} obligations, {len(GROUPS)} groups")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
