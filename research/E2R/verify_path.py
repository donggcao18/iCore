"""Verify one saved E2R path or all Pylint selectors in the normalized CSV."""

from __future__ import annotations

import argparse
import ast
from collections import Counter
from contextlib import ExitStack
import hashlib
from pathlib import Path
import sys

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from research.E2R.path_evidence import evaluate_path, line_probes, read_events, repository_path, resolve_locations
from research.E2R.run_pylint import DEFAULT_CSV, HERE, REPOS, check_selector, load_cases, snapshot
from research.E2R.verifier_execution import (
    ERRORS, REPO_NAMES, apply_verified_patch, find_clone, load_case, provision_environment,
    read_json, run_trial, selectors, write_json,
)

RUNS = HERE / "runs"
PILOT = "pylint-dev__pylint-7277"
TRIALS = ("base", "fixed", "traced-base")
INPUT_ERRORS = (*ERRORS, KeyError, TypeError)
PYTEST_VERSION_MODULE = Path("src/_pytest/_version.py")


def positive_line(value):
    return type(value) is int and value > 0


def validate_proposal(proposal, targets):
    if (not isinstance(proposal, dict) or set(proposal) != {"steps", "status", "summary"}
            or proposal["status"] not in ("connected", "partial", "unresolved")
            or not isinstance(proposal["summary"], str) or not isinstance(proposal["steps"], list)):
        raise ValueError("Invalid path.json header")
    for index, step in enumerate(proposal["steps"]):
        if (not isinstance(step, dict) or set(step) != {"path", "symbol", "line", "link_from_previous"}
                or not isinstance(step["symbol"], str) or not positive_line(step["line"])):
            raise ValueError(f"Invalid path.json step {index + 1}")
        repository_path(step["path"])
        link = step["link_from_previous"]
        if link is None:
            continue
        if (index == 0 or not isinstance(link, dict) or set(link) != {"kind", "explanation", "path", "line"}
                or link["kind"] not in ("source", "runtime")
                or not isinstance(link["explanation"], str) or not positive_line(link["line"])):
            raise ValueError(f"Invalid link in path.json step {index + 1}")
        repository_path(link["path"])
    if not isinstance(targets, list) or not targets:
        raise ValueError("Missing given_root_cause.locations")
    for target in targets:
        if (not isinstance(target["symbol"], str) or not target["symbol"].strip()
                or not positive_line(target["start_line"]) or not positive_line(target["end_line"])
                or target["start_line"] > target["end_line"]):
            raise ValueError("Invalid root-cause location")
        repository_path(target["path"])


def resolve_input(case_dir, row, selector):
    if case_dir is None:
        raise ValueError("No saved E2R input.json and path.json pair for this selector")
    request = read_json(case_dir / "input.json")
    if any(request[field] != row[field] for field in ("instance_id", "repo")):
        raise ValueError("Input instance or repository differs from the CSV")
    if request["base_commit"].lower() != row["base_commit"].lower():
        raise ValueError("Input base_commit differs from the CSV")
    if request["entry_test"] != selector or selector not in selectors(row):
        raise ValueError("Input selector must exactly match a FAIL_TO_PASS entry")
    patches = {name: row[name].encode("utf-8") for name in ("test_patch", "patch")}
    if any(not content.strip() for content in patches.values()):
        raise ValueError("Missing test or reference patch in the CSV")
    hashes = {name: hashlib.sha256(content).hexdigest() for name, content in patches.items()}
    if request["applied_test_patch_sha256"] != hashes["test_patch"]:
        raise ValueError("Input applied_test_patch_sha256 differs from the CSV")
    proposal = read_json(case_dir / "path.json")
    targets = request["given_root_cause"]["locations"]
    validate_proposal(proposal, targets)
    return patches, hashes, proposal, targets


def trace_settings(instance, selector, entry, steps, targets):
    requested = line_probes(steps, targets)
    pilot = None
    if instance == PILOT and selector == "tests/test_self.py::TestRunTC::test_modify_sys_path":
        assertion = max((node.lineno for node in ast.walk(entry) if isinstance(node, ast.Assert)
                         and ast.unparse(node.test) == "sys.path == paths"), default=None)
        candidate = next((match for target in targets for match in target["matches"]
                          if match["file"] == "pylint/__init__.py"
                          and match["symbol"] == "modify_sys_path"), None)
        if assertion and candidate:
            filename = selector.split("::", 1)[0]
            requested[filename].add(assertion)
            pilot = {"target_file": candidate["file"], "target_definition": candidate["start_line"],
                     "assertion_file": filename, "assertion_line": assertion}
    return {"lines": {path: sorted(lines) for path, lines in requested.items()}, "pilot": pilot}


def regression_verdict(trials):
    outcomes = {name: trial["status"] for name, trial in trials.items()}
    base, fixed, traced = (outcomes[name] for name in TRIALS)
    runnable = {"failed", "passed"}
    if any(status not in runnable for status in outcomes.values()):
        blockers = {name: status for name, status in outcomes.items() if status not in runnable}
        return {"status": "blocked", "reason": "trial_blocked", "outcomes": blockers}
    if (base, fixed, traced) != ("failed", "passed", "failed"):
        reason = "unstable_base_outcome" if base != traced else "missing_fail_pass_contrast"
        return {"status": "not_reproduced", "reason": reason}
    signature = trials["base"]["failure_signature"]
    if not signature or not trials["traced-base"]["failure_signature"]:
        return {"status": "blocked", "reason": "missing_failure_signature"}
    if trials["traced-base"]["failure_signature"] != signature:
        return {"status": "not_reproduced", "reason": "changed_failure_signature"}
    return {"status": "reproduced", "reason": "matching_call_failure_and_fixed_pass"}


def mechanism_verdict(path, traced, output, matching_failure):
    hits = {hit["invocation_id"] for candidate in path.get("targets", []) for hit in candidate["hits"]}
    entries = {entry for candidate in path.get("targets", []) for entry in candidate["entry_invocations"]}
    failure = traced.get("failure")
    if matching_failure and failure and failure["phase"] == "call":
        probes = read_events(output / "probes.jsonl")
        location = failure.get("location") or {}
        observations = [event for event in probes if event["kind"] == "pilot_assertion_input"
                        and (event["file"], event["line"]) == (location.get("file"), location.get("line"))]
        if observations:
            consumer = observations[-1]
            after = next((event for event in reversed(probes) if event["kind"] == "pilot_path_after"
                          and event["event_order"] < consumer["event_order"]), None)
            if after and after["invocation_id"] in hits:
                before = next((event for event in probes if event["kind"] == "pilot_path_before"
                               and event["invocation_id"] == after["invocation_id"]), None)
                if (before and after["same_list"] and consumer["list_id"] == after["list_id"]
                        and before["path"] == consumer["expected"]
                        and before["path"][:1] == ["/do_not_remove"]
                        and before["path"][1:] == after["path"] == consumer["path"]):
                    return {
                        "status": "supported", "kind": "sys_path_first_entry_removed",
                        "invocation_id": after["invocation_id"],
                        "probe_ids": [before["id"], after["id"], consumer["id"]],
                        "observation": location,
                    }
    return {
        "status": "reachability_only" if hits or entries else "unresolved",
        "invocation_ids": sorted(hits | entries),
        "reason": "no_validated_invocation_to_failure_link",
    }


def verify(args, row, selector, case_dir, output):
    output.mkdir(parents=True)
    result = {
        "instance_id": row["instance_id"], "selector": selector, "repo": row["repo"],
        "base_commit": row["base_commit"], "dataset": str(args.csv),
        "case_dir": str(case_dir) if case_dir is not None else None,
        "limits": {"test_timeout": args.timeout, "install_timeout": args.install_timeout,
                   "max_calls": args.max_calls},
        "outcomes": {name: {"status": "not_run", "attempted": False} for name in TRIALS},
    }
    trials = result["outcomes"]
    trace = None
    path = {"status": "inconclusive", "limitations": ["no_failing_trace"]}
    stage = "input"
    try:
        patches, result["sha256"], proposal, candidates = resolve_input(case_dir, row, selector)
        path["targets"] = [{"id": f"candidate-{index}", "source": candidate,
                            "resolution": "not_attempted", "status": "inconclusive",
                            "hits": [], "entry_invocations": []}
                           for index, candidate in enumerate(candidates, 1)]
        stage = "checkout"
        source = find_clone(args.repos, row)
        result["source_clone"] = str(source)
        project = REPO_NAMES[row["repo"]]
        python = args.env_for.get(row["instance_id"], args.python)
        preprepared = args.use_existing_env or row["instance_id"] in args.env_for
        result["interpreter"] = {"requested": str(python), "preprepared": preprepared}
        version_module = None
        with ExitStack() as stack:
            for name in TRIALS:
                stage = "checkout"
                destination = output / name
                destination.mkdir()
                trial = trials[name]
                try:
                    # Keep the base export alive while a declared editable install
                    # exists. The test bootstrap checks origins in every export.
                    with ExitStack() as trial_stack:
                        tree = trial_stack.enter_context(snapshot(source, row["base_commit"], local_only=True))
                        stage = "test_patch"
                        trial["test_patch_paths"] = apply_verified_patch(
                            tree, patches["test_patch"], destination / "test-patch.log")
                        entry = check_selector(tree, selector)
                        if name == "base":
                            base_entry = ast.dump(entry)
                            steps, targets = resolve_locations(tree, proposal, candidates)
                            path["resolved_steps"] = steps
                            path["targets"] = [{**target, "status": "inconclusive",
                                                "hits": [], "entry_invocations": []}
                                               for target in targets]
                            trace_config = trace_settings(row["instance_id"], selector, entry, steps, targets)
                            stage = "dependencies"
                            if not preprepared:
                                generated_version = project == "pytest" and not (tree / PYTEST_VERSION_MODULE).exists()
                                python = provision_environment(args, tree, output, row, python)
                                if generated_version and (tree / PYTEST_VERSION_MODULE).is_file():
                                    version_module = (tree / PYTEST_VERSION_MODULE).read_bytes()
                                    artifact = output / "dependencies" / "pytest-version.py"
                                    artifact.write_bytes(version_module)
                                    result["generated_build_metadata"] = {
                                        "path": PYTEST_VERSION_MODULE.as_posix(),
                                        "artifact": artifact.relative_to(output).as_posix(),
                                        "sha256": hashlib.sha256(version_module).hexdigest(),
                                    }
                            stack.enter_context(trial_stack.pop_all())
                        if name == "fixed":
                            stage = "reference_patch"
                            trial["reference_patch_paths"] = apply_verified_patch(
                                tree, patches["patch"], destination / "reference-patch.log")
                            if ast.dump(check_selector(tree, selector)) != base_entry:
                                raise ValueError("Reference patch changed the selected test function")
                        if name != "base" and version_module is not None:
                            stage = "build_metadata"
                            with (tree / PYTEST_VERSION_MODULE).open("xb") as handle:
                                handle.write(version_module)
                        stage = "execution"
                        trial.update(run_trial(args, tree, selector, project, destination, python,
                                               trace_config=trace_config if name == "traced-base" else None))
                except INPUT_ERRORS as exc:
                    trial.update(status=f"{stage}_error", error=str(exc))
                    if name == "base" and stage != "execution":
                        break
            stage = "trace_analysis"
            scope_file = output / "trace.json"
            if scope_file.is_file() or (output / "calls.jsonl").is_file():
                trace = read_json(scope_file) if scope_file.is_file() else None
                path = evaluate_path(output / "calls.jsonl", output / "probes.jsonl", selector,
                                     steps, targets, trace, trials["traced-base"]["status"])
    except INPUT_ERRORS as exc:
        result["blocker"] = {"stage": stage, "error": str(exc)}
    result["trace_scope"] = trace

    regression = regression_verdict(trials)
    if "blocker" in result and result["blocker"]["stage"] != "trace_analysis":
        regression = {"status": "blocked", **result["blocker"]}
    if "blocker" in result and result["blocker"]["stage"] == "trace_analysis":
        path["limitations"].append(result["blocker"])
    for name, trial in trials.items():
        if "error" in trial:
            path["limitations"].append({"trial": name, "status": trial["status"],
                                        "error": trial["error"]})
    traced = trials["traced-base"]
    if traced["status"] not in {"failed", "setup_failed", "teardown_failed"}:
        limitation = f"traced_base_{traced['status']}"
        if limitation not in path["limitations"]:
            path["limitations"].append(limitation)
    failure = traced.get("failure")
    path["failure_location"] = failure["location"] if failure else None
    path["failure_frame"] = failure["leaf"] if failure else None
    if failure:
        path["latest_anchor"] = path.get("failure_phase_anchors", {}).get(failure["phase"])
    signature = trials["base"].get("failure_signature")
    mechanism = mechanism_verdict(path, traced, output, bool(signature and
                                  signature == traced.get("failure_signature")))
    verification = {
        "instance_id": row["instance_id"], "selector": selector,
        "regression": regression, "path": path, "mechanism": mechanism,
        "evidence": {
            "run": "run.json",
            **{name: name if (output / name).exists() else None
               for name in ("calls.jsonl", "probes.jsonl", "trace.json")},
            "traced_test": traced.get("artifacts", {}).get("report.json"),
            "failure_details": traced.get("artifacts", {}).get("details.json"),
        },
    }
    write_json(output / "run.json", result)
    write_json(output / "verification.json", verification)
    return result, verification


def discover_cases(roots, wanted):
    found = {}
    for root in roots:
        for path in sorted(root.rglob("input.json"), reverse=True):
            if not (path.parent / "path.json").is_file():
                continue
            try:
                request = read_json(path)
                key = (request["instance_id"], request["entry_test"])
                if key in wanted:
                    found.setdefault(key, path.parent)
            except INPUT_ERRORS:
                continue
    return found


def run_batch(args):
    rows = load_cases(args.csv, args.instance_id)
    rows.sort(key=lambda row: row["instance_id"] != PILOT)
    roster = [(row, index, selector) for row in rows
              for index, selector in enumerate(selectors(row), 1)]
    wanted = {(row["instance_id"], selector) for row, _, selector in roster}
    saved = discover_cases(args.cases_dir or [RUNS], wanted)
    args.output.mkdir(parents=True)
    results = []
    stages = Counter()
    for row, index, selector in roster:
        instance = row["instance_id"]
        case = saved.get((instance, selector))
        output = args.output / instance / f"test-{index:03}"
        run, evidence = verify(args, row, selector, case, output)
        verdicts = {name: evidence[name]["status"] for name in ("regression", "path", "mechanism")}
        outcomes = run["outcomes"]
        attempted = any(trial["attempted"] for trial in outcomes.values())
        stages["with_saved_paths"] += case is not None
        stages["started_execution"] += attempted
        stages["never_ran"] += not attempted
        for name, trial in outcomes.items():
            stages[f"{name.replace('-', '_')}_exactly_collected"] += trial.get("collected") == [selector]
        stages["produced_trace"] += bool(run["trace_scope"] and run["trace_scope"]["phases"])
        stages["reached_candidate"] += any(target["status"] == "observed"
                                           for target in evidence["path"].get("targets", []))
        results.append({
            "instance_id": instance, "selector": selector, **verdicts,
            "outcomes": {name: trial["status"] for name, trial in outcomes.items()},
            "evidence": (output / "verification.json").relative_to(args.output).as_posix(),
        })
        print(f"{instance} {selector}: " + ", ".join(verdicts.values()), flush=True)
    verdict_counts = {verdict: dict(Counter(row[verdict] for row in results))
                      for verdict in ("regression", "path", "mechanism")}
    write_json(args.output / "summary.json", {
        "dataset": str(args.csv), "instances": len(rows), "selectors": len(roster),
        "stages": dict(stages), "verdicts": verdict_counts, "results": results,
    })
    return 0 if all(row["regression"] == "reproduced" for row in results) else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--case-dir", type=Path, help="Directory with input.json and path.json")
    mode.add_argument("--all-pylint", action="store_true", help="Verify the Pylint CSV roster")
    parser.add_argument("--cases-dir", action="append", default=[], type=Path,
                        help="Find saved case directories here, in order. Defaults to E2R/runs.")
    parser.add_argument("--instance-id", action="append", default=[], help="Limit a Pylint batch")
    parser.add_argument("--csv", type=Path, default=DEFAULT_CSV)
    parser.add_argument("--repos", type=Path, default=REPOS)
    parser.add_argument("--output", type=Path, required=True, help="Fresh evidence directory")
    parser.add_argument("--python", type=Path, required=True, help="Historical interpreter")
    parser.add_argument("--use-existing-env", action="store_true",
                        help="Use the supplied interpreter's prepared environment as-is")
    parser.add_argument("--env-for", action="append", default=[], metavar="INSTANCE=PYTHON",
                        help="Override one instance with a prepared historical interpreter")
    parser.add_argument("--pip-arg", action="append", default=[], help="Argument for environment provisioning")
    parser.add_argument("--plugin", action="append", default=[], help="Explicitly enable a pytest plugin")
    parser.add_argument("--timeout", type=float, default=90)
    parser.add_argument("--install-timeout", type=float, default=300)
    parser.add_argument("--max-calls", type=int, default=100000)
    args = parser.parse_args()
    args.python, args.output, args.csv, args.repos = (
        path.resolve() for path in (args.python, args.output, args.csv, args.repos)
    )
    if not args.python.is_file() or min(args.timeout, args.install_timeout, args.max_calls) <= 0:
        parser.error("Provide an existing historical interpreter and positive limits")
    overrides = {}
    for value in args.env_for:
        instance, separator, python = value.partition("=")
        if not instance or not separator or not Path(python).is_file():
            parser.error("--env-for requires INSTANCE=PYTHON with an existing interpreter")
        overrides[instance] = Path(python).resolve()
    args.env_for = overrides
    args.cases_dir = [path.resolve() for path in args.cases_dir]
    if args.case_dir and (args.instance_id or args.cases_dir):
        parser.error("--instance-id and --cases-dir require --all-pylint")
    try:
        if args.all_pylint:
            return run_batch(args)
        case = args.case_dir.resolve()
        request = read_json(case / "input.json")
        row = load_case(args.csv, request["instance_id"])
        _, evidence = verify(args, row, request["entry_test"], case, args.output)
        print(f"{request['entry_test']}: " + ", ".join(evidence[key]["status"] for key in
                                                      ("regression", "path", "mechanism")), flush=True)
        return 0 if evidence["regression"]["status"] == "reproduced" else 1
    except INPUT_ERRORS as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
