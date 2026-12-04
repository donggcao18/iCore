"""Extract runtime routes from an exact regression test."""

from __future__ import annotations

import argparse
import ast
from collections import defaultdict
import hashlib
from pathlib import Path
import sys

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from research.diagnostic_path.verified_execution.paths import invocation_chain
from research.E2R.fixed_routes import extract_fixed_routes, fixed_case_markdown
from research.E2R.path_evidence import call_reference, read_events, resolve_locations
from research.E2R.run_pylint import (
    DEFAULT_CSV, ENDPOINTS, REPOS, check_selector, load_cases, load_root_causes, snapshot,
)
from research.E2R.verifier_execution import (
    ERRORS, REPO_NAMES, apply_verified_patch, find_clone, load_case, provision_environment,
    read_json, run_trial, selectors, write_json,
)

RECENT_CALLS_PER_FRAME = 8
INPUT_ERRORS = (*ERRORS, KeyError)


def extract_route(calls_path, selector, failure):
    """Build a route to the witnessed exception and retain earlier calls as context."""
    evidence = {"status": "unanchored", "anchor": None, "frames": [], "earlier_calls": []}
    calls = {call["id"]: call for call in read_events(calls_path)
             if call["selector"] == selector and call["phase"] == failure["phase"]}
    traceback_events = [event for event in failure.get("trace_frames", [])
                        if event["invocation_id"] in calls]
    if not traceback_events:
        return evidence
    origin_event = traceback_events[-1]
    origin = origin_event["invocation_id"]
    witnessed = {event["invocation_id"]: event for event in traceback_events}
    chain = invocation_chain(calls, calls[origin])
    entry = chain[0]
    anchor = "test" if entry["test_entry"] else "fixture" if entry["fixture_entry"] else "phase"
    children = defaultdict(list)
    for call in calls.values():
        children[call["parent"]].append(call)

    # The next frame on the route marks descent into the failing branch. At the
    # last frame, use the exception event so later cleanup calls cannot appear here.
    cutoffs = [call["event_order"] for call in chain[1:]] + [origin_event["event_order"]]
    for call, cutoff in zip(chain, cutoffs):
        before = [child for child in children[call["id"]] if child["event_order"] < cutoff]
        if before:
            evidence["earlier_calls"].append({
                "parent_invocation_id": call["id"], "before_event_order": cutoff,
                "omitted_count": max(0, len(before) - RECENT_CALLS_PER_FRAME),
                "calls": [call_reference(child) for child in before[-RECENT_CALLS_PER_FRAME:]],
            })
    location = failure["location"] or {}
    reaches_failure = (calls[origin]["file"], origin_event["line"]) == (
        location.get("file"), location.get("line"),
    )
    evidence.update(
        status="observed" if (anchor != "phase" and reaches_failure
                              and all(call["direct_parent"] for call in chain[1:])) else "partial",
        anchor=anchor,
        frames=[{**call_reference(call), "exception_event": witnessed.get(call["id"])}
                for call in chain],
    )
    # Frames outside the anchor are runner ancestry, rather than a gap in this route.
    evidence["frames"][0].update(caller_invocation_id=None, caller_line=None, unrecorded_frames=0)
    return evidence


def trace_case(args, row, selector, output, *, fixed=False, cause=None):
    output.mkdir(parents=True)
    instance = row["instance_id"]
    run = {
        "instance_id": instance, "repo": row["repo"], "base_commit": row["base_commit"],
        "selector": selector, "dataset": str(args.csv), "trace_scope": None,
    }
    reference = {
        "instance_id": instance, "base_commit": row["base_commit"], "selector": selector,
        "source": "fixed_execution" if fixed else "buggy_execution",
        "status": "blocked", "failure": None,
        "trace_scope": None,
    }
    if fixed:
        reference.update(test_outcome="not_run", targets=[], routes=[])
    else:
        reference["route"] = None
    stage = "input"
    try:
        if fixed:
            if not cause or not cause["locations"] or cause["base_commit"].lower() != row["base_commit"].lower():
                raise ValueError("Missing known endpoints for the selected base commit")
            reference["endpoint_provenance"] = cause["provenance"]
        stage = "checkout"
        source = find_clone(args.repos, row)
        run["source_clone"] = str(source)
        project = REPO_NAMES[row["repo"]]
        with snapshot(source, row["base_commit"], local_only=True) as tree:
            if fixed:
                stage = "base_endpoints"
                _, base_targets = resolve_locations(tree, {"steps": []}, cause["locations"])
            stage = "test_patch"
            patch = row["test_patch"].encode("utf-8")
            run["test_patch_sha256"] = hashlib.sha256(patch).hexdigest()
            destination = output / ("traced-fixed" if fixed else "traced-base")
            destination.mkdir()
            run["test_patch_paths"] = apply_verified_patch(tree, patch, destination / "test-patch.log")
            entry = check_selector(tree, selector)
            if fixed:
                stage = "reference_patch"
                patch = row["patch"].encode("utf-8")
                run["reference_patch_sha256"] = hashlib.sha256(patch).hexdigest()
                run["reference_patch_paths"] = apply_verified_patch(tree, patch, destination / "reference-patch.log")
                if ast.dump(check_selector(tree, selector)) != ast.dump(entry):
                    raise ValueError("Reference patch changed the selected test function")
            stage = "dependencies"
            python = args.python
            if not args.use_existing_env:
                python = provision_environment(args, tree, output, row, python)
            stage = "execution"
            trial = run_trial(args, tree, selector, project, destination, python,
                              trace_config={"lines": {}, "pilot": None, "capture_failure": not fixed})
            run["trial"] = trial
            stage = "trace_analysis"
            scope_file = output / "trace.json"
            if scope_file.is_file():
                reference["trace_scope"] = run["trace_scope"] = read_json(scope_file)
            if fixed:
                reference["test_outcome"] = trial["status"]
                if trial["status"] == "passed":
                    reference.update(extract_fixed_routes(tree, output / "calls.jsonl", selector,
                                                          base_targets, reference["trace_scope"]))
                else:
                    reference["reason"] = trial["status"]
        failure = trial["failure"]
        if fixed:
            reference["failure"] = trial["failure_signature"]
        elif failure and trial["status"] in {"failed", "setup_failed", "teardown_failed"}:
            reference["failure"] = trial["failure_signature"]
            reference["route"] = extract_route(output / "calls.jsonl", selector, failure)
            reference["status"] = reference["route"]["status"]
        else:
            reference["status"] = "no_failure" if trial["status"] == "passed" else "blocked"
            reference["reason"] = trial["status"]
    except (*INPUT_ERRORS, SyntaxError) as exc:
        run["blocker"] = reference["blocker"] = {"stage": stage, "error": str(exc)}
    details = "traced-fixed/details.json" if fixed else "traced-base/details.json"
    reference["evidence"] = {name: name for name in ("calls.jsonl", "trace.json", details) if (output / name).is_file()}
    write_json(output / "run.json", run)
    write_json(output / "reference.json", reference)
    return reference


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--instance-id", action="append", default=[], help="Default: all Pylint cases")
    parser.add_argument("--selector", help="Limit one selected instance to this exact node ID")
    parser.add_argument("--fixed", action="store_true", help="Trace from mapped endpoints in the fixed revision")
    parser.add_argument("--endpoints", type=Path, help="Known-endpoint JSONL for --fixed")
    parser.add_argument("--csv", type=Path, default=DEFAULT_CSV)
    parser.add_argument("--repos", type=Path, default=REPOS)
    parser.add_argument("--output", type=Path, required=True, help="Fresh evidence directory")
    parser.add_argument("--python", type=Path, required=True, help="Historical interpreter")
    parser.add_argument("--use-existing-env", action="store_true")
    parser.add_argument("--pip-arg", action="append", default=[])
    parser.add_argument("--plugin", action="append", default=[])
    parser.add_argument("--timeout", type=float, default=90)
    parser.add_argument("--install-timeout", type=float, default=300)
    parser.add_argument("--max-calls", type=int, default=100000)
    args = parser.parse_args()
    args.python, args.output, args.csv, args.repos = (
        path.resolve() for path in (args.python, args.output, args.csv, args.repos)
    )
    if not args.python.is_file() or min(args.timeout, args.install_timeout, args.max_calls) <= 0:
        parser.error("Provide an existing historical interpreter and positive limits")
    instances = list(dict.fromkeys(args.instance_id))
    if args.selector and len(instances) != 1:
        parser.error("--selector requires exactly one --instance-id")
    if args.endpoints and not args.fixed:
        parser.error("--endpoints requires --fixed")
    try:
        rows = [load_case(args.csv, instance) for instance in instances] if instances else load_cases(args.csv, [])
        roster = [(row, index, selector) for row in rows for index, selector in enumerate(selectors(row), 1)
                  if not args.selector or args.selector == selector]
        if not roster:
            raise ValueError(f"Selector is absent from FAIL_TO_PASS: {args.selector}")
        roots = load_root_causes(args.endpoints or ENDPOINTS) if args.fixed else {}
        args.output.mkdir(parents=True)
        results = []
        report = ["# Fixed-revision Pylint call routes",
                  "Paths are shown from the test or fixture to the supplied endpoint."]
        for row, index, selector in roster:
            output = args.output / row["instance_id"] / f"test-{index:03}"
            reference = trace_case(args, row, selector, output, fixed=args.fixed, cause=roots.get(row["instance_id"]))
            result = {
                "instance_id": row["instance_id"], "selector": selector, "status": reference["status"],
                "reference": (output / "reference.json").relative_to(args.output).as_posix(),
            }
            if args.fixed:
                result.update(test_outcome=reference["test_outcome"], route_count=len(reference["routes"]))
                report.append(fixed_case_markdown(reference))
            results.append(result)
            print(f"{row['instance_id']} {selector}: {reference['status']}", flush=True)
        write_json(args.output / "summary.json", {"results": results})
        if args.fixed:
            (args.output / "paths.md").write_text("\n\n".join(report) + "\n", encoding="utf-8")
            return 0 if all(result["test_outcome"] == "passed" and result["status"] != "blocked"
                            for result in results) else 1
        return 0 if all(result["status"] in {"observed", "partial"} for result in results) else 1
    except INPUT_ERRORS as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
