"""Execute a selected SWE-smith pilot using cached Docker images."""

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import subprocess

from . import runtime
from research.E2R.verifier_execution import classify_trial, failure_signature
from research.E2R.verify_path import regression_verdict
from research.E2R.trace_failure import extract_route
from research.diagnostic_path.verified_execution.paths import target_routes


TRIALS = ("base", "fixed", "traced-base")


def write(path, value):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def read(path, default=None):
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else default


def trial_result(destination, code, selector):
    evidence = destination / "evidence"
    worker = read(evidence / "worker.json", {})
    report, details, environment = (read(evidence / name, {}) for name in
                                   ("report.json", "details.json", "environment.json"))
    status = classify_trial(report, details, environment, worker.get("returncode", code),
                            worker.get("timed_out", False) or code == 124, selector)
    if worker.get("error"):
        status = "preparation_error" if not worker.get("timed_out") else "timeout"
    if worker.get("source_unchanged_by_test") is False:
        status = "source_modified_by_test"
    failure = next((f for f in details.get("failures", []) if f["phase"] == "call"), None)
    return dict(status=status, worker=worker, environment=environment,
                collected=report.get("collected", []), failure=failure,
                failure_signature=failure_signature(failure, PurePosixPath(worker.get("workdir", "/testbed")),
                                                    PurePosixPath("/smith-output/evidence")))


def extract(destination, trials):
    regression = regression_verdict(trials)
    traced = destination / "traced-base"
    mapping = read(traced / "evidence/targets.json", {"targets": [], "unresolved": []})
    scope = read(traced / "trace.json", {})
    calls_path = traced / "calls.jsonl"
    failure = trials["traced-base"].get("failure")
    cutoff = min((f["event_order"] for f in (failure or {}).get("trace_frames", [])), default=None)
    calls = []
    if calls_path.is_file():
        with calls_path.open(encoding="utf-8") as source:
            for line in source:
                call = json.loads(line)
                if call["phase"] in {"setup", "call"} and (cutoff is None or call["event_order"] < cutoff):
                    calls.append(call)
    paths = target_routes(calls, mapping["targets"])
    complete = any(r["anchor"] != "phase" and all(f["direct_parent"] for f in r["frames"][1:])
                   for r in paths["routes"])
    limited = (not scope or scope.get("truncated") or scope.get("probes_truncated")
               or scope.get("hook_replaced") or scope.get("external_execution_indicators")
               or mapping["unresolved"] or cutoff is None)
    status = "blocked" if regression["status"] != "reproduced" else (
        "observed" if complete and not limited else "partial" if paths["target_hits"] else "unreached"
        if not limited else "inconclusive")
    return dict(status=status, evidence="observed reachability; mechanism requires targeted probes",
                regression=regression, mapping=mapping, scope=scope, target_routes=paths,
                failure_route=extract_route(calls_path, trials["traced-base"]["collected"][0], failure)
                if failure and calls_path.is_file() and trials["traced-base"]["collected"] else None)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--overrides", type=Path, help="JSON keyed by exact repo field")
    parser.add_argument("--pull", choices=("missing", "always", "never"), default="missing")
    parser.add_argument("--timeout", type=int, default=120)
    parser.add_argument("--max-calls", type=int, default=100000)
    parser.add_argument("--cpus", default="2")
    parser.add_argument("--memory", default="4g")
    parser.add_argument("--network", choices=("none", "bridge"), default="none")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--limit-instances", type=int, help="Smoke-test the first N manifest rows")
    args = parser.parse_args()
    if args.timeout < 1 or args.max_calls < 1 or (args.limit_instances is not None and args.limit_instances < 1):
        parser.error("Limits must be positive")
    manifest = read(args.manifest)
    if manifest.get("schema_version") != 1 or manifest.get("dataset") != "SWE-bench/SWE-smith":
        parser.error("Expected a SWE-smith pilot manifest from inventory.py")
    args.output = args.output.resolve()
    args.output.mkdir(parents=True, exist_ok=True)
    override_map = read(args.overrides, {}) if args.overrides else {}
    try:
        info = json.loads(runtime.docker("info", "--format", "{{json .}}"))
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        parser.exit(2, f"Cannot access the Docker daemon: {exc}\n")
    if info.get("OSType") != "linux":
        parser.error("The Docker daemon must run Linux containers")
    implementation = {str(p.relative_to(runtime.ROOT)): hashlib.sha256(p.read_bytes()).hexdigest()
                      for p in [*runtime.FILES, *Path(__file__).parent.glob("*.py"),
                                runtime.ROOT / "research/diagnostic_path/verified_execution/paths.py",
                                runtime.ROOT / "research/E2R/verifier_execution.py",
                                runtime.ROOT / "research/E2R/verify_path.py",
                                runtime.ROOT / "research/E2R/trace_failure.py"]}
    settings = dict(manifest=manifest, overrides=override_map, implementation=implementation,
                    timeout=args.timeout, max_calls=args.max_calls, cpus=args.cpus,
                    memory=args.memory, network=args.network, limit_instances=args.limit_instances)
    lock = args.output / "settings.json"
    if lock.exists():
        if not args.resume or read(lock) != settings:
            parser.error("Output exists with different settings, or --resume was omitted")
    else:
        write(lock, settings)
    images, summary = {}, []
    for row in manifest["cases"][:args.limit_instances]:
        instance = row["instance_id"]
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", instance) or instance.startswith("-"):
            raise ValueError("Unsafe instance ID")
        override = override_map.get(row["repo"], {})
        case_dir = args.output / instance
        case_dir.mkdir(exist_ok=True)
        try:
            image = override.get("image", row["image_name"])
            if image not in images:
                images[image] = runtime.image_info(image, case_dir, args.pull)
            image_data = images[image]
            write(case_dir / "image.json", image_data)
            for index, selector in enumerate(row["selectors"], 1):
                destination = case_dir / f"test-{index:03}"
                result_path = destination / "result.json"
                if args.resume and result_path.is_file():
                    result = read(result_path)
                    if result["image_id"] != image_data["Id"]:
                        raise ValueError("Image changed since previous attempt; choose a new output")
                else:
                    # A failed or interrupted selector is retried in a new attempt directory.
                    destination.mkdir(exist_ok=True)
                    attempt = 1
                    while (destination / f"attempt-{attempt:03}").exists():
                        attempt += 1
                    evidence = destination / f"attempt-{attempt:03}"
                    evidence.mkdir()
                    trials = {}
                    for trial in TRIALS:
                        config = dict(instance_id=instance, patch=row["patch"], selector=selector,
                                      project=override.get("project", row["project"]), trial=trial,
                                      workdir=override.get("workdir", "/testbed"),
                                      output="/smith-output/evidence", max_calls=args.max_calls,
                                      timeout=args.timeout, pytest_args=override.get("pytest_args", []),
                                      autoload_plugins=override.get("autoload_plugins", True))
                        code = runtime.run_trial(image_data["Id"], config, evidence / trial, args, override)
                        trials[trial] = trial_result(evidence / trial, code, selector)
                    result = dict(instance_id=instance, repo=row["repo"], selector=selector,
                                  image_id=image_data["Id"], evidence=str(evidence.relative_to(args.output)),
                                  trials=trials, paths=extract(evidence, trials))
                    write(result_path, result)
                summary.append(dict(instance_id=instance, selector=selector,
                                    status=result["paths"]["status"],
                                    regression=result["paths"]["regression"]["status"],
                                    target_hits=result["paths"]["target_routes"]["target_hits"]))
                print(instance, selector, summary[-1], flush=True)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            write(case_dir / "error.json", {"error": str(exc)})
            summary.append(dict(instance_id=instance, status="infrastructure_error", error=str(exc)))
            print(instance, str(exc), flush=True)
        selected = manifest["cases"][:args.limit_instances]
        write(args.output / "summary.json", dict(results=summary, counts=dict(Counter(r["status"] for r in summary)),
                                                planned_instances=len(selected),
                                                planned_selectors=sum(len(r["selectors"]) for r in selected),
                                                selectors_with_results=sum("selector" in r for r in summary)))
    return int(any(r["status"] in {"blocked", "infrastructure_error"} for r in summary))


if __name__ == "__main__":
    raise SystemExit(main())
