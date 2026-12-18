"""Prepare fresh Git exports and execute the historical pytest trials."""

from __future__ import annotations

import csv
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess

from .path_evidence import repository_path
from .run_pylint import HERE, snapshot
from scripts.brt_harness import execution

TRACE_PLUGIN_DIR = HERE.parent / "diagnostic_path" / "verified_execution"
PLUGINS = [str(TRACE_PLUGIN_DIR), str(Path(execution.__file__).parent)]
ERRORS = (OSError, RuntimeError, ValueError, subprocess.SubprocessError)
REPO_NAMES = {"pylint-dev/pylint": "pylint", "pytest-dev/pytest": "pytest"}
PYLINT_PY_PATH_CASES = {
    # These selected test modules import py._path, which newer pytest
    # releases stopped providing as a transitive dependency.
    "pylint-dev__pylint-6903", "pylint-dev__pylint-7080", "pylint-dev__pylint-7277",
}


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def load_case(csv_path, instance_id):
    with csv_path.open(encoding="utf-8-sig", newline="") as stream:
        matches = [row for row in csv.DictReader(stream) if row["instance_id"] == instance_id]
    if len(matches) != 1 or matches[0]["repo"] not in REPO_NAMES:
        raise ValueError(f"Expected exactly one Pylint or pytest dataset row for {instance_id}")
    row = matches[0]
    project = REPO_NAMES[row["repo"]]
    if (not re.fullmatch(rf"{project}-dev__{project}-[0-9]+", instance_id)
            or not re.fullmatch(r"[0-9a-fA-F]{40}", row["base_commit"])):
        raise ValueError(f"Invalid instance ID or base commit for {instance_id}")
    return row


def selectors(row):
    entries = json.loads(row["FAIL_TO_PASS"])
    if (not isinstance(entries, list) or not entries
            or any(not isinstance(entry, str) or "::" not in entry for entry in entries)
            or len(set(entries)) != len(entries)):
        raise ValueError(f"Invalid FAIL_TO_PASS entries for {row['instance_id']}")
    for selector in entries:
        repository_path(selector.split("::", 1)[0])
    return entries


def find_clone(repos, row):
    errors = []
    for source in (repos / row["instance_id"], repos / REPO_NAMES[row["repo"]]):
        if not (source / ".git").exists():
            continue
        try:
            objects = execution.git(source, "rev-list", "--objects", "--missing=print",
                                    "--no-walk", row["base_commit"])
            missing = [line[1:].decode("ascii") for line in objects.splitlines() if line.startswith(b"?")]
            if missing:
                errors.append(f"{source}: {len(missing)} Git objects unavailable locally "
                              f"(first: {', '.join(missing[:5])})")
                continue
            return source
        except ERRORS as exc:
            errors.append(f"{source}: {exc}")
    raise ValueError("; ".join(errors) or f"No local checkout under {repos}")


def fingerprint(tree, path):
    file = tree / path
    if file.is_symlink():
        return ("symlink", os.readlink(file))
    if file.is_file():
        file.resolve().relative_to(tree.resolve())
        return (file.stat().st_mode, hashlib.sha256(file.read_bytes()).hexdigest())
    return None


def apply_verified_patch(tree, patch, log_path):
    if not (tree / ".git").exists():
        execution.git(tree, "init", "--quiet")
    args = ("-c", "core.autocrlf=false", "apply", "--recount")
    entries = iter(execution.git(tree, *args, "--numstat", "-z", "-", input=patch).split(b"\0"))
    paths = set()
    for entry in entries:
        if entry:
            name = entry.split(b"\t", 2)[2]
            names = (name,) if name else (next(entries), next(entries))
            paths.update(repository_path(value.decode("utf-8")) for value in names)
    if not paths:
        raise ValueError("Patch declares no changed paths")
    before = {path: fingerprint(tree, path) for path in sorted(paths)}
    result = subprocess.run(
        ["git", *args, "--whitespace=nowarn", "--verbose", "-"],
        cwd=tree, input=patch, capture_output=True, timeout=120,
    )
    log_path.write_bytes(result.stdout + result.stderr)
    message = result.stderr.decode("utf-8", errors="replace")
    if result.returncode or any(line.startswith("Skipped patch ") for line in message.splitlines()):
        raise RuntimeError(message.strip())
    changed = [path for path, value in before.items() if value != fingerprint(tree, path)]
    if changed != sorted(paths):
        raise ValueError(f"Patch expected changes to {sorted(paths)}, but changed {changed}")
    return changed


def clean_environment():
    env = os.environ.copy()
    for name in ("PYTHONHOME", "PYTHONPATH", "PYTEST_ADDOPTS", "PYTEST_PLUGINS",
                 "PYTEST_DEBUG_TEMPROOT", "PYTHONUSERBASE"):
        env.pop(name, None)
    env.update(PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1")
    return env


def provision_environment(args, tree, output, row, python):
    """Install declared dependencies in a disposable environment for this selector."""
    project = REPO_NAMES[row["repo"]]
    destination = output / "dependencies"
    destination.mkdir()
    venv = tree.parent / "venv"
    env = clean_environment()
    history = []

    def run(name, command):
        record = {"stage": name, "command": command, "cwd": str(tree)}
        if name == "pip" and project == "pytest":
            record["environment"] = {"SETUPTOOLS_SCM_PRETEND_VERSION": row["version"]}
        history.append(record)
        try:
            code, timed_out = execution.run_logged(
                command, cwd=tree, env=env, artifacts=destination,
                timeout=args.install_timeout, log_name=name + ".",
            )
            record.update(returncode=code, timed_out=timed_out)
            if code or timed_out:
                raise RuntimeError(f"{name} {'timed out' if timed_out else 'failed'}; see {destination}")
        finally:
            write_json(destination / "install.json", history)

    run("venv", [str(python), "-m", "venv", str(venv)])
    installed_python = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if project == "pylint":
        requirements = tree / "requirements_test_min.txt"
        if not requirements.is_file():
            raise ValueError("Historical checkout is missing requirements_test_min.txt")
        installation = ["-r", str(requirements)]
        if row["instance_id"] in PYLINT_PY_PATH_CASES:
            installation.append("py==1.11.0")
    else:
        # setup.py derives its package version from Git history, which is absent
        # from the disposable tree. Use the normalized dataset's release series.
        env["SETUPTOOLS_SCM_PRETEND_VERSION"] = row["version"]
        installation = [".[testing]"]
    run("pip", [str(installed_python), "-m", "pip", "install", *args.pip_arg, *installation])
    return installed_python


def classify_trial(report, details, environment, code, timed_out, selector):
    collected = report.get("collected", [])
    events = report.get("events", [])
    phases = {event["phase"]: event for event in events if event["nodeid"] == selector}
    if timed_out:
        return "timeout"
    if environment.get("error"):
        return "dependency_error"
    if not report or not details:
        return "runner_error"
    if collected != [selector] or any(e["phase"] == "collect" and e["outcome"] == "failed"
                                     for e in events):
        return "collection_error"
    if code not in (0, 1):
        return "runner_error"
    for phase in ("setup", "teardown"):
        if phases.get(phase, {}).get("outcome") == "failed":
            return f"{phase}_failed"
    if any(event.get("xfail") for event in events):
        return "xpassed" if any(e.get("xfail") and e["outcome"] == "passed" for e in events) else "xfailed"
    if any(event.get("diagnostic", "").startswith("[XPASS(strict)]") for event in events):
        return "xpassed"
    if any(event["outcome"] == "skipped" for event in events):
        return "skipped"
    if len(events) != 3 or set(phases) != {"setup", "call", "teardown"}:
        return "runner_error"
    outcome = phases["call"]["outcome"]
    if (outcome, code) in {("passed", 0), ("failed", 1)}:
        return outcome
    return "runner_error"


def failure_signature(failure, tree, destination):
    if not failure:
        return None
    message = failure["message"]
    for path, label in ((tree, "<checkout>"), (destination, "<trial>"),
                        (destination.parent, "<run>")):
        pattern = "|".join(re.escape(value) for value in {str(path), path.as_posix()})
        message = re.sub(pattern, label, message, flags=re.IGNORECASE if os.name == "nt" else 0)
    message = re.sub(r"(?<= at )0x[0-9a-fA-F]+(?=>)", "<address>", message)
    message = re.sub(r"pytest-of-[^\\/\s]+([\\/])pytest-\d+", r"pytest-temp\1run", message)
    location = failure["location"]
    leaf = failure["leaf"]
    return {
        "phase": failure["phase"], "exception": failure["exception"],
        "location": {**location, "file": location["file"] if location["in_checkout"]
                     else Path(location["file"]).name} if location else None,
        "leaf": {**leaf, "file": leaf["file"] if leaf["in_checkout"]
                 else Path(leaf["file"]).name} if leaf else None,
        "assertion_details": message,
    }


def run_trial(args, tree, selector, project, destination, python, *, trace_config=None,
              pytest_args=(), autoload_plugins=False):
    env = clean_environment()
    report_file = destination / "report.json"
    if autoload_plugins:
        env.pop("PYTEST_DISABLE_PLUGIN_AUTOLOAD", None)
    else:
        env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    env["ICORE_BRT_REPORT"] = str(report_file)
    env["PYTHONPATH"] = os.pathsep.join(str(tree / name) for name in ("src", "lib", "."))
    flags = ["--tb=short", "--basetemp", str(destination / "pytest-temp")]
    for plugin in args.plugin:
        flags.extend(["-p", plugin])
    config = {
        "selector": selector, "destination": str(destination), "project": project,
        "pytest_args": [*flags, *pytest_args, "--", selector], "plugin_paths": PLUGINS,
        "max_calls": args.max_calls, "traced": trace_config is not None,
        **(trace_config or {}),
    }
    config_path = destination / "invocation.json"
    write_json(config_path, config)
    command = [str(python), str(HERE / "verifier_probe.py"), str(config_path)]
    code, timed_out = execution.run_logged(command, cwd=tree, env=env,
                                           artifacts=destination, timeout=args.timeout)

    def artifact(name):
        path = destination / name
        try:
            return read_json(path) if path.exists() else {}
        except (OSError, ValueError):
            return {}

    report, details, environment = (artifact(name) for name in
                                    ("report.json", "details.json", "environment.json"))
    status = classify_trial(report, details, environment, code, timed_out, selector)
    failure = next((item for item in details.get("failures", [])
                    if item["phase"] == {"setup_failed": "setup", "teardown_failed": "teardown"}
                    .get(status, "call")), None)
    return {
        "status": status, "returncode": code, "collected": report.get("collected", []),
        "attempted": True, "cwd": str(tree), "command": command, "pytest_args": config["pytest_args"],
        "environment": environment, "failure": failure,
        "pytest_plugins": details.get("plugins", []), "pytest_config": details.get("config"),
        "failure_signature": failure_signature(failure, tree, destination),
        "artifacts": {name: f"{destination.name}/{name}" for name in
                      ("stdout.txt", "stderr.txt", "report.json", "details.json", "environment.json")
                      if (destination / name).is_file()},
    }
