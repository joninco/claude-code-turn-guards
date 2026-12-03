"""Command dispatcher and Node helpers for the independent guard test cases.

``qa/cases/<group>.py`` files expose three functions. ``controls()`` names the
rejection checks exercised for the group, ``installed(plugin)`` names passing
installed-CLI tests, and ``component(name, plugin)`` names passing direct tests.
Each function raises when a required observation fails. This module only
collects and validates those results; it never imports the product under test.

The six groups and their allowed component names are fixed below. Running the
CLI emits one JSON record per requested group and writes failures to stderr.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import sys
import types
from collections.abc import Iterable, Mapping, Set
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from typing import Any

__all__ = ["call_js", "node_case", "main"]


_GROUPS = ("streams", "requests", "stalls", "worklist", "lifecycle", "transport")
_COMPONENTS = {
    "streams": ("loop", "stream"),
    "requests": ("request",),
    "stalls": ("stall",),
    "worklist": ("worklist",),
    "lifecycle": ("recovery",),
    "transport": ("transport",),
}

_USAGE = (
    "usage: qa/verify.py --inventory\n"
    "       qa/verify.py controls\n"
    "       qa/verify.py all\n"
    "       qa/verify.py <group> [--control | --component NAME]\n"
)

_CALL_JS_ENV = "_QA_VERIFY_CALL_JS_CONFIG"

# Static bootstrap. The module path, export name, and JSON argument array arrive
# through the environment; the only executed user-owned code is the imported
# module itself.
_CALL_JS_BOOTSTRAP = r"""
import { pathToFileURL } from "node:url";
const config = JSON.parse(process.env._QA_VERIFY_CALL_JS_CONFIG);
try {
  const module = await import(pathToFileURL(config.module).href);
  const fn = module[config.export];
  if (typeof fn !== "function") {
    throw new Error(`export ${JSON.stringify(config.export)} is not a function`);
  }
  const value = await fn(...config.arguments);
  const text = JSON.stringify(value);
  if (text === undefined) {
    throw new Error("exported function returned a value that JSON cannot encode");
  }
  process.stdout.write(text);
} catch (error) {
  process.stderr.write(String(error && error.stack ? error.stack : error));
  process.exitCode = 1;
}
"""


class _UsageError(ValueError):
    pass


class _HelpRequested(Exception):
    pass


def _repository_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _cases_directory() -> Path:
    return Path(__file__).resolve().parent / "cases"


def _resolved_root(root: str | os.PathLike[str] | None) -> Path:
    path = _repository_root() if root is None else Path(root)
    path = path.expanduser().resolve()
    if not path.is_dir():
        raise RuntimeError(f"selected repository root is not a directory: {path}")
    return path


def _run_node(
    script_args: list[str],
    *,
    stdin_text: str,
    root: Path,
    env: dict[str, str] | None = None,
) -> str:
    node = shutil.which("node")
    if node is None:
        raise RuntimeError("node executable was not found on PATH")
    command = [node, "--input-type=module", *script_args]
    run_env = os.environ.copy() if env is None else env
    try:
        completed = subprocess.run(
            command,
            cwd=str(root),
            input=stdin_text,
            text=True,
            encoding="utf-8",
            capture_output=True,
            env=run_env,
            check=False,
            shell=False,
        )
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"could not run node: {exc}") from exc
    if completed.returncode != 0:
        detail = (completed.stderr.strip() or completed.stdout.strip())
        if len(detail) > 2000:
            detail = detail[-2000:]
        message = f"node exited with status {completed.returncode}"
        raise RuntimeError(f"{message}: {detail}" if detail else message)
    return completed.stdout


def _decode_json_output(text: str, description: str) -> Any:
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        snippet = text.strip()
        if len(snippet) > 500:
            snippet = snippet[:500] + "..."
        detail = f" (stdout={snippet!r})" if snippet else " (stdout was empty)"
        raise RuntimeError(
            f"{description} did not write exactly one JSON value: {exc.msg}{detail}"
        ) from exc


def call_js(
    module_path: str | os.PathLike[str],
    export_name: str,
    arguments: list[Any] | tuple[Any, ...],
    *,
    root: str | os.PathLike[str] | None = None,
) -> Any:
    """Call an exported function in a JavaScript ES module and decode its JSON result.

    ``module_path`` is resolved relative to ``root`` (the plugin repository by
    default). ``arguments`` is encoded as a JSON array and spread into the
    exported function. Node receives a fixed bootstrap; the module is imported
    by absolute file URL, without a shell or string evaluation.
    """

    if not isinstance(export_name, str) or not export_name.strip():
        raise ValueError("export_name must be a nonempty string")
    if not isinstance(arguments, (list, tuple)):
        raise TypeError("arguments must be a JSON array (list or tuple)")

    selected_root = _resolved_root(root)
    path = Path(module_path)
    if not path.is_absolute():
        path = selected_root / path
    path = path.resolve()
    if not path.is_file():
        raise RuntimeError(f"JavaScript module not found: {path}")

    config = {
        "module": str(path),
        "export": export_name,
        "arguments": list(arguments),
    }
    try:
        encoded = json.dumps(config, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"call_js arguments must be JSON-serializable: {exc}") from exc

    env = os.environ.copy()
    env[_CALL_JS_ENV] = encoded
    stdout = _run_node(
        ["-e", _CALL_JS_BOOTSTRAP],
        stdin_text="",
        root=selected_root,
        env=env,
    )
    return _decode_json_output(stdout, f"call_js export {export_name!r}")


def node_case(
    source: str,
    payload: Any = None,
    *,
    root: str | os.PathLike[str] | None = None,
) -> Any:
    """Run a trusted static ES module snippet with a JSON payload on stdin.

    The snippet receives ``payload`` as one JSON value on standard input and
    must write one JSON value to standard output. No shell is used. Relative
    imports, if any, resolve from ``root`` (the plugin repository by default).
    """

    if not isinstance(source, str):
        raise TypeError("node_case source must be a string")
    selected_root = _resolved_root(root)
    try:
        payload_text = json.dumps(payload, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"node_case payload must be JSON-serializable: {exc}") from exc

    stdout = _run_node(
        ["-e", source],
        stdin_text=payload_text,
        root=selected_root,
    )
    return _decode_json_output(stdout, "node_case")


def _parse_args(argv: list[str]) -> dict[str, Any]:
    inventory = False
    control = False
    component: str | None = None
    group: str | None = None
    index = 0
    while index < len(argv):
        token = argv[index]
        if token in ("-h", "--help"):
            raise _HelpRequested
        if token == "--inventory":
            inventory = True
        elif token == "--control":
            control = True
        elif token == "--component":
            if component is not None:
                raise _UsageError("--component may be given only once")
            if index + 1 >= len(argv) or argv[index + 1].startswith("-"):
                raise _UsageError("--component requires a component name")
            index += 1
            component = argv[index]
        elif token.startswith("--component="):
            if component is not None:
                raise _UsageError("--component may be given only once")
            component = token.split("=", 1)[1]
        elif token.startswith("-") and token != "-":
            raise _UsageError(f"unrecognized argument: {token}")
        else:
            if group is not None:
                raise _UsageError(f"unexpected argument: {token}")
            group = token
        index += 1

    if inventory:
        if group is not None or control or component is not None:
            raise _UsageError("--inventory cannot be combined with a group or mode")
        return {"inventory": True, "group": None, "control": False, "component": None}

    if group is None:
        raise _UsageError("a group, 'all', or 'controls' is required")

    if group in ("controls", "all"):
        if component is not None:
            raise _UsageError(f"{group} does not accept --component")
        if group == "all" and control:
            raise _UsageError(
                "all does not accept --control; it always runs installed tests"
            )
    else:
        if group not in _COMPONENTS:
            raise _UsageError(f"unknown group: {group}")
        if control and component is not None:
            raise _UsageError("--control and --component cannot be combined")
        if component is not None and component not in _COMPONENTS[group]:
            allowed = ", ".join(_COMPONENTS[group])
            raise _UsageError(
                f"component {component!r} is not valid for group {group!r} "
                f"(allowed: {allowed})"
            )

    return {
        "inventory": False,
        "group": group,
        "control": control,
        "component": component,
    }


def _inventory_text() -> str:
    return "".join(
        f"{group}: {' '.join(_COMPONENTS[group])}\n" for group in _GROUPS
    )


def _selected_runs(options: dict[str, Any]) -> list[tuple[str, str, str | None]]:
    group = options["group"]
    if group == "controls":
        return [(name, "controls", None) for name in _GROUPS]
    if group == "all":
        return [(name, "installed", None) for name in _GROUPS]
    if options["control"]:
        mode = "controls"
    elif options["component"] is not None:
        mode = "component"
    else:
        mode = "installed"
    return [(group, mode, options["component"])]


def _prepend_package_path(module: types.ModuleType, directory: Path) -> None:
    value = str(directory)
    current = getattr(module, "__path__", None)
    if current is None:
        module.__path__ = [value]
    elif value not in current:
        if isinstance(current, list):
            current.insert(0, value)
        else:
            module.__path__ = [value, *current]


def _ensure_repository_importable() -> None:
    root = _repository_root()
    root_text = str(root)
    if not sys.path or sys.path[0] != root_text:
        try:
            sys.path.remove(root_text)
        except ValueError:
            pass
        sys.path.insert(0, root_text)

    qa_dir = root / "qa"
    cases_dir = qa_dir / "cases"
    qa_package = sys.modules.get("qa")
    if qa_package is None:
        qa_package = types.ModuleType("qa")
        qa_package.__package__ = "qa"
        sys.modules["qa"] = qa_package
    _prepend_package_path(qa_package, qa_dir)

    cases_package = sys.modules.get("qa.cases")
    if cases_package is None:
        cases_package = types.ModuleType("qa.cases")
        cases_package.__package__ = "qa.cases"
        sys.modules["qa.cases"] = cases_package
    _prepend_package_path(cases_package, cases_dir)


def _load_case_module(group: str):
    module_path = _cases_directory() / f"{group}.py"
    if not module_path.is_file():
        raise RuntimeError(f"{group}: missing module qa/cases/{group}.py")
    _ensure_repository_importable()
    name = f"qa.cases.{group}"
    spec = spec_from_file_location(name, module_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"{group}: could not load qa/cases/{group}.py")
    module = module_from_spec(spec)
    sys.modules[name] = module
    previous_bytecode_setting = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        try:
            spec.loader.exec_module(module)
        finally:
            sys.dont_write_bytecode = previous_bytecode_setting
    except BaseException as exc:
        sys.modules.pop(name, None)
        if isinstance(exc, KeyboardInterrupt):
            raise
        detail = str(exc)
        kind = type(exc).__name__
        raise RuntimeError(
            f"{group}: could not import qa/cases/{group}.py: {kind}"
            + (f": {detail}" if detail else "")
        ) from exc
    return module


def _call_name(mode: str) -> str:
    return "controls" if mode == "controls" else mode


def _validate_labels(
    result: Any, group: str, mode: str, component: str | None
) -> list[str]:
    function = _call_name(mode)
    where = f"{group}.{function}()"
    if component is not None:
        where = f"{group}.component({component!r})"
    if isinstance(result, (str, bytes)) or isinstance(result, (Mapping, Set)):
        raise RuntimeError(f"{where} must return a sequence of case names")
    if not isinstance(result, Iterable):
        raise RuntimeError(
            f"{where} must return a sequence of case names, not {type(result).__name__}"
        )
    try:
        labels = list(result)
    except Exception as exc:
        raise RuntimeError(f"{where} result could not be read: {exc}") from exc
    if not labels:
        raise RuntimeError(f"{where} returned no case names")
    seen: set[str] = set()
    for label in labels:
        if not isinstance(label, str):
            raise RuntimeError(f"{where} returned a non-string case name: {label!r}")
        if not label.strip():
            raise RuntimeError(f"{where} returned a blank case name")
        if label in seen:
            raise RuntimeError(f"{where} returned duplicate case name {label!r}")
        seen.add(label)
    return labels


def _call_case_function(
    module: Any,
    group: str,
    mode: str,
    component: str | None,
    plugin: Path,
) -> list[str]:
    function_name = "controls" if mode == "controls" else mode
    function = getattr(module, function_name, None)
    if not callable(function):
        raise RuntimeError(
            f"{group}: qa/cases/{group}.py has no callable {function_name}()"
        )
    try:
        if mode == "controls":
            result = function()
        elif mode == "installed":
            result = function(plugin)
        else:
            result = function(component, plugin)
    except BaseException as exc:
        if isinstance(exc, KeyboardInterrupt):
            raise
        detail = str(exc)
        raise RuntimeError(
            f"{group}: {function_name}() raised {type(exc).__name__}"
            + (f": {detail}" if detail else "")
        ) from exc
    return _validate_labels(result, group, mode, component)


def _run_group(
    group: str,
    mode: str,
    component: str | None,
    plugin: Path,
) -> dict[str, Any]:
    record: dict[str, Any] = {"group": group, "mode": mode}
    if component is not None:
        record["component"] = component
    try:
        with contextlib.redirect_stdout(sys.stderr):
            module = _load_case_module(group)
            labels = _call_case_function(module, group, mode, component, plugin)
    except BaseException as exc:
        if isinstance(exc, KeyboardInterrupt):
            raise
        error = str(exc) or type(exc).__name__
        record.update(cases=[], count=0, passed=False, error=error)
        return record
    record.update(cases=labels, count=len(labels), passed=True)
    return record


def main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    try:
        options = _parse_args(arguments)
    except _HelpRequested:
        sys.stdout.write(_USAGE)
        return 0
    except _UsageError as exc:
        sys.stderr.write(_USAGE)
        print(f"qa/verify.py: error: {exc}", file=sys.stderr)
        return 2

    if options["inventory"]:
        sys.stdout.write(_inventory_text())
        return 0

    plugin = _repository_root()
    failed = 0
    for group, mode, component in _selected_runs(options):
        record = _run_group(group, mode, component, plugin)
        print(json.dumps(record))
        if not record["passed"]:
            failed += 1
            target = f"{group} {mode}"
            if component is not None:
                target += f" {component}"
            print(
                f"qa/verify.py: {target}: {record['count']} cases; {record['error']}",
                file=sys.stderr,
            )
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
