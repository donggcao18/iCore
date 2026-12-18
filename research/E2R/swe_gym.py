"""Extract execution evidence for one or two SWE-Gym instances with a prepared Python environment."""

from __future__ import annotations

import argparse
from contextlib import ExitStack
import hashlib
import json
from pathlib import Path
import re
import sys

from research.E2R.path_evidence import read_events, repository_path
from research.E2R.trace_failure import extract_route
from research.E2R.verifier_execution import (
    ERRORS, apply_verified_patch, clean_environment, read_json, run_trial, write_json,
)
from research.E2R.verify_path import TRIALS, regression_verdict
from research.diagnostic_path.verified_execution.paths import target_routes
from research.diagnostic_path.verified_execution.targets import map_targets
from scripts.brt_harness.execution import git, run_logged, snapshot


def load_rows(dataset, instance_ids):
    if dataset.suffix == ".jsonl":
        with dataset.open(encoding="utf-8-sig") as source:
            return [row for line in source if line.strip()
                    if (row := json.loads(line))["instance_id"] in instance_ids]
    import pyarrow.parquet as parquet

    return parquet.read_table(dataset, filters=[("instance_id", "in", instance_ids)]).to_pylist()


def resolve_selector(row, requested):
    entries = row["FAIL_TO_PASS"]
    if isinstance(entries, str):
        entries = json.loads(entries)
    if not isinstance(entries, list) or not all(isinstance(entry, str) for entry in entries):
        raise ValueError("Expected FAIL_TO_PASS to contain a list of strings")
    if requested is not None and requested not in entries:
        raise ValueError("--selector must match a dataset FAIL_TO_PASS entry")
    for entry in [requested] if requested is not None else entries:
        filename, separator, name = entry.partition("::")
        if separator and filename.endswith(".py") and name and repository_path(filename) == filename:
            return entry
    raise ValueError("This pilot requires a FAIL_TO_PASS entry with an exact pytest file and node ID")


def extract_paths(output, selector, trials, regression, targets, unresolved):
    scope_path = output / "trace.json"
    scope = read_json(scope_path) if scope_path.is_file() else None
    result = {"status": "inconclusive", "failure_route": None, "target_routes": None,
              "targets": targets, "unresolved_targets": unresolved, "trace_scope": scope}
    if regression["status"] != "reproduced":
        result["reason"] = "regression_not_verified"
        return result

    failure = trials["traced-base"]["failure"]
    calls_path = output / "calls.jsonl"
    failure_route = extract_route(calls_path, selector, failure)
    cutoff = min((event["event_order"] for event in failure["trace_frames"]), default=None)
    # Earlier fixture calls can affect a test-body failure. Later calls, including
    # teardown, cannot serve as evidence for the recorded failure.
    calls = (call for call in read_events(calls_path)
             if call["selector"] == selector and call["phase"] in {"setup", "call"}
             and (cutoff is None or call["event_order"] < cutoff))
    routes = target_routes(calls, targets)
    complete = any(route["anchor"] != "phase" and all(frame["direct_parent"] for frame in route["frames"][1:])
                   for route in routes["routes"])
    limited = (not scope or scope["truncated"] or scope["hook_replaced"]
               or scope["external_execution_indicators"] or unresolved)
    if cutoff is None:
        status = "partial" if routes["target_hits"] else "inconclusive"
        result["reason"] = "failure_event_unmatched"
    elif complete:
        status = "observed"
    elif routes["target_hits"]:
        status = "partial"
    else:
        status = "inconclusive" if limited or not targets else "unreached"
    result.update(status=status, failure_route=failure_route, target_routes=routes,
                  failure_event_order=cutoff)
    return result


def run_case(args, row, output):
    instance = row["instance_id"]
    run = {"instance_id": instance, "repo": row["repo"], "version": row.get("version"),
           "base_commit": row["base_commit"], "dataset": str(args.dataset),
           "python": str(args.python), "selector": None, "outcomes": {}}
    targets, unresolved = [], []
    stage = "input"
    try:
        selector = run["selector"] = resolve_selector(row, args.selector)
        test_file = selector.split("::", 1)[0]
        commit = run["base_commit"]
        if not re.fullmatch(r"[0-9a-fA-F]{40}", commit):
            raise ValueError("Expected a full Git SHA in base_commit")
        repo_name = repository_path(row["repo"]).rsplit("/", 1)[-1]
        checkout = (args.repos / instance if (args.repos / instance).is_dir()
                    else args.repos / repo_name)
        project = args.project or repo_name.lower()
        patches = {name: row[name].encode("utf-8") for name in ("test_patch", "patch")}
        run["sha256"] = {name: hashlib.sha256(patch).hexdigest() for name, patch in patches.items()}
        run["source_checkout"] = str(checkout)

        stage = "checkout"
        git(checkout, "cat-file", "-e", f"{commit}^{{commit}}")
        with ExitStack() as stack:
            trees = {name: stack.enter_context(snapshot(checkout, commit, parent=output))
                     for name in TRIALS}
            directories = {name: output / name for name in TRIALS}
            for name, tree in trees.items():
                directories[name].mkdir()
                stage = f"{name}:test_patch"
                test_paths = apply_verified_patch(tree, patches["test_patch"], directories[name] / "test-patch.log")
                if not (tree / test_file).is_file():
                    raise ValueError(f"Selected test file is absent: {test_file}")
            stage = "fixed:reference_patch"
            fixed_paths = apply_verified_patch(trees["fixed"], patches["patch"],
                                               directories["fixed"] / "reference-patch.log")
            overlap = set(fixed_paths).intersection([test_file, *test_paths])
            if overlap:
                raise ValueError(f"Reference patch changes regression test inputs: {sorted(overlap)}")
            stage = "map_targets"
            targets, unresolved = map_targets(trees["base"], trees["fixed"], row["patch"])
            for name, tree in trees.items():
                if args.prepare_arg:
                    stage = f"{name}:prepare"
                    command = [str(args.python), *args.prepare_arg]
                    code, timed_out = run_logged(command, cwd=tree, env=clean_environment(),
                                                 artifacts=directories[name], timeout=args.timeout,
                                                 log_name="prepare.")
                    run.setdefault("preparation", {})[name] = {
                        "command": command, "returncode": code, "timed_out": timed_out,
                        "stdout": f"{name}/prepare.stdout.txt", "stderr": f"{name}/prepare.stderr.txt",
                    }
                    if code or timed_out:
                        raise RuntimeError(f"Preparation failed; see {directories[name] / 'prepare.stderr.txt'}")
                stage = f"{name}:execution"
                trace = {"lines": {}, "pilot": None, "capture_failure": True} if name == "traced-base" else None
                run["outcomes"][name] = run_trial(
                    args, tree, selector, project, directories[name], args.python,
                    trace_config=trace, pytest_args=args.pytest_arg, autoload_plugins=args.autoload_plugins,
                )
        regression = regression_verdict(run["outcomes"])
    except (*ERRORS, KeyError, TypeError) as exc:
        regression = {"status": "blocked", "stage": stage, "reason": str(exc)}

    run["regression"] = regression
    write_json(output / "run.json", run)
    paths = extract_paths(output, run["selector"], run["outcomes"], regression, targets, unresolved)
    mechanism = ("reachability_only" if paths["target_routes"] and paths["target_routes"]["target_hits"]
                 else "unresolved")
    write_json(output / "paths.json", {"instance_id": instance, "selector": run["selector"],
                                      "regression": regression, "mechanism": mechanism, **paths})
    return {"instance_id": instance, "selector": run["selector"], "regression": regression,
            "path": paths["status"], "mechanism": mechanism}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, required=True, help="SWE-Gym Parquet or JSONL")
    parser.add_argument("--instance-id", action="append", required=True, help="Repeat for a second instance")
    parser.add_argument("--repos", type=Path, default=Path("repos"), help="Directory containing local Git clones")
    parser.add_argument("--python", type=Path, required=True, help="Python executable in the prepared environment")
    parser.add_argument("--output", type=Path, required=True, help="New evidence directory")
    parser.add_argument("--selector", help="Override the first supported FAIL_TO_PASS selector for one instance")
    parser.add_argument("--project", help="Import name if it differs from the repository name")
    parser.add_argument("--plugin", action="append", default=[], help="Enable a specific pytest plugin")
    parser.add_argument("--autoload-plugins", action="store_true")
    parser.add_argument("--prepare-arg", action="append", default=[], metavar="ARG",
                        help="Argument to a Python build command run in each snapshot before pytest")
    parser.add_argument("--pytest-arg", action="append", default=[], help="Extra pytest flag as --pytest-arg=VALUE")
    parser.add_argument("--timeout", type=float, default=120, help="Timeout per pytest invocation in seconds")
    parser.add_argument("--max-calls", type=int, default=100_000)
    args = parser.parse_args(argv)
    ids = args.instance_id
    if len(ids) > 2 or len(set(ids)) != len(ids) or any(not re.fullmatch(r"[\w.-]+-\d+", item) for item in ids):
        parser.error("Select one or two distinct SWE-Gym instance IDs")
    if args.selector and len(ids) != 1:
        parser.error("--selector requires one instance")
    if args.timeout <= 0 or args.max_calls <= 0:
        parser.error("Timeout and call limit must be positive")
    args.dataset, args.repos, args.python, args.output = (
        path.resolve() for path in (args.dataset, args.repos, args.python, args.output)
    )
    if not args.python.is_file() or not args.dataset.is_file():
        parser.error("Provide an existing Python executable and dataset file")
    try:
        rows = load_rows(args.dataset, ids)
        by_id = {row["instance_id"]: row for row in rows}
        if len(rows) != len(ids) or by_id.keys() != set(ids):
            parser.error("The dataset must contain exactly one row per selected instance")
        args.output.mkdir(parents=True)
    except (OSError, ValueError, ImportError, KeyError) as exc:
        parser.error(str(exc))

    results = []
    for instance in ids:
        output = args.output / instance
        output.mkdir()
        result = run_case(args, by_id[instance], output)
        results.append(result)
        print(f"{instance}: regression={result['regression']['status']}, path={result['path']}", flush=True)
    write_json(args.output / "summary.json", results)
    return 0 if all(result["regression"]["status"] == "reproduced" for result in results) else 1


if __name__ == "__main__":
    sys.exit(main())
