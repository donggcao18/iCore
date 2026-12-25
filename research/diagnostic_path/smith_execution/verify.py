"""Re-check every pilot sample against its raw evidence. Needs no Docker."""

import argparse
from collections import Counter
import csv
import json
from pathlib import Path
import re
import sys

TRIALS = {"base": "failed", "fixed": "passed", "traced-base": "failed"}
FIELDS = ("file", "line", "function", "caller_line", "direct_parent")


def read(path, default=None):
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else default


def is_test(path):
    parts = path.split("/")
    return (any(p in {"test", "tests", "testing"} for p in parts[:-1])
            or parts[-1].startswith("test") or parts[-1].endswith("_test.py")
            or parts[-1] == "conftest.py")


def patch_hunks(patch):
    """Return (file, first line, last line) for each hunk in the buggy file."""
    hunks, name = [], None
    for line in patch.splitlines():
        if line.startswith("+++ "):
            name = line[4:].split("\t")[0].removeprefix("b/")
        match = re.match(r"@@ -\S+ \+(\d+)(?:,(\d+))? @@", line)
        if match:
            start = int(match[1])
            hunks.append((name, start, start + max(int(match[2] or 1), 1) - 1))
    return hunks


def outcome(folder, selector):
    """Recompute one trial's outcome from the raw pytest report."""
    evidence = folder / "evidence"
    worker, report = read(evidence / "worker.json", {}), read(evidence / "report.json", {})
    if worker.get("error"):
        return "error: " + worker["error"].strip()
    if report.get("collected") != [selector]:
        problem = read(evidence / "environment.json", {}).get("error")
        lines = [line.strip() for name in ("stdout.txt", "stderr.txt") if (evidence / name).is_file()
                 for line in (evidence / name).read_text(encoding="utf-8", errors="replace").splitlines()]
        errors = [x for x in lines if re.match(r"E  |ERROR(?!: usage)|\S*Error: |.*: error: ", x)]
        return "test not collected: " + str(problem or (errors or ["see stdout.txt and stderr.txt"])[0])
    phases = {e["phase"]: e["outcome"] for e in report.get("events", []) if e["nodeid"] == selector}
    if phases.get("setup") != "passed" or phases.get("teardown") != "passed":
        return "setup or teardown did not pass"
    if worker.get("returncode") != {"passed": 0, "failed": 1}.get(phases.get("call")):
        return "exit code does not match the test outcome"
    return phases["call"]


def verify(case, selector, result, evidence):
    """Return verdict, problems, and the number of functions after the test."""
    raw = {name: outcome(evidence / name, selector) for name in TRIALS}
    paths, trials = result["paths"], result["trials"]
    reproduced = paths["regression"]["status"] == "reproduced"
    if raw != TRIALS:
        reasons = {}
        for name, value in raw.items():
            if value != TRIALS[name]:
                reasons.setdefault(value, []).append(name)
        problems = [f"{', '.join(names)}: {value}" for value, names in reasons.items()]
        return ("BROKEN" if reproduced else "NOT_REPRODUCED"), problems, 0
    if not reproduced:
        return "NOT_REPRODUCED", [paths["regression"].get("reason", "")], 0

    broken, review = [], []

    def need(ok, text, into=broken):
        if not ok and text not in into:
            into.append(text)

    # 1. The planned sample was tested, and the only source difference is the bug.
    need((result["instance_id"], result["selector"]) == (case["instance_id"], selector),
         "result belongs to another sample")
    work = {name: read(evidence / name / "evidence/worker.json", {}) for name in TRIALS}
    hashes = {name: work[name].get("source_hashes") or {} for name in TRIALS}
    for name in TRIALS:
        config = read(evidence / name / "config.json", {})
        need((config.get("patch"), config.get("selector"), config.get("trial"))
             == (case["patch"], selector, name), "trial used another patch or test")
        need(work[name].get("source_unchanged_by_test") is True, "test modified the source")
    need(len({w.get("base_sha") or w.get("buggy_sha") for w in work.values()}) == 1,
         "trials used different commits")
    need(hashes["base"] and hashes["base"] == hashes["traced-base"], "buggy source differs between trials")
    need(all(hashes["fixed"].get(p) != h for p, h in hashes["base"].items()),
         "fixed source equals buggy source")

    # 2. Tracing did not change the failure.
    signature = trials["base"]["failure_signature"]
    need(signature and signature == trials["traced-base"]["failure_signature"], "failure changed under tracing")

    # 3. The target functions overlap the injected patch.
    traced = evidence / "traced-base"
    mapping = read(traced / "evidence/targets.json", {"targets": [], "unresolved": []})
    targets, hunks = mapping["targets"], patch_hunks(case["patch"])
    need(targets and targets == paths["mapping"]["targets"], "targets differ from raw evidence")
    outside = [t for t in targets if not any(
        f == t["file"] and a <= t["end"] and b >= t["line"] for f, a, b in hunks)]
    need(len(outside) < len(targets), "no target is inside the patch")
    # The mapper matches names, so an unmodified function with the same name can be included.
    need(not outside, "unmodified function also marked as a target: "
         + ", ".join(f"{t['function']}:{t['line']}" for t in outside), review)
    need(not mapping["unresolved"], "part of the patch is outside any function", review)

    # 4. Rebuild each route by following parent IDs in the raw call log.
    log, calls = traced / "calls.jsonl", {}
    if log.is_file():
        with log.open(encoding="utf-8") as source:
            calls = {c["id"]: c for c in map(json.loads, source)}
    failures = read(traced / "evidence/details.json", {}).get("failures", [])
    failure = next((f for f in failures if f["phase"] == "call"), {})
    cutoff = min((f["event_order"] for f in failure.get("trace_frames", [])), default=None)
    need(cutoff is not None, "failure is not linked to the trace", review)
    keys = {(t["file"], t["line"]) for t in targets}
    routes = paths["target_routes"]
    for route in routes["routes"]:
        need((route["frames"][-1]["file"], route["frames"][-1]["line"]) in keys,
             "path does not end at a target")
        for number in route["target_invocations"]:
            chain, call = [], calls.get(number)
            while call:
                chain.append(call)
                if call["test_entry"] or call["fixture_entry"]:
                    break
                call = calls.get(call["parent"])
            chain.reverse()
            need([{k: c[k] for k in FIELDS} for c in chain] == route["frames"],
                 "path differs from the raw call log")
            need(all(c["selector"] == selector for c in chain), "path contains another test")
            need(cutoff is None or (chain and chain[-1]["event_order"] < cutoff),
                 "target ran after the failure")
    hits = sum(1 for c in calls.values() if (c["file"], c["line"]) in keys
               and c["phase"] in {"setup", "call"} and (cutoff is None or c["event_order"] < cutoff))
    need(hits == routes["target_hits"] == sum(len(r["target_invocations"]) for r in routes["routes"]),
         "target call count differs from the raw call log")

    # 5. Limits that make a correct path incomplete.
    scope, best = read(traced / "trace.json", {}), routes["shortest_route"]
    need(scope, "trace metadata is missing", review)
    for key in ("truncated", "probes_truncated", "hook_replaced", "external_execution_indicators"):
        need(not scope.get(key), key, review)
    need(best, "no path from the test to the bug", review)
    frames = best["frames"] if best else []
    need(all(f["direct_parent"] for f in frames[1:]), "path has unrecorded frames", review)
    need(not best or best["anchor"] == "test", "path starts in a fixture", review)
    while frames and is_test(frames[0]["file"]):
        frames = frames[1:]
    verdict = "BROKEN" if broken else "REVIEW" if review else "VERIFIED"
    return verdict, broken + review, len(frames)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="Pilot output folder, such as runs/pilot20-run02")
    args = parser.parse_args()
    sys.stdout.reconfigure(errors="replace")
    settings = read(args.output / "settings.json")
    if not settings:
        parser.error(f"No settings.json in {args.output}")
    rows = []
    for case in settings["manifest"]["cases"][:settings.get("limit_instances")]:
        folder = args.output / case["instance_id"]
        for index, selector in enumerate(case["selectors"], 1):
            status, count = "", 0
            try:
                result = read(folder / f"test-{index:03}/result.json")
                if result is None:
                    error = read(folder / "error.json", {}).get("error", "not run yet")
                    verdict, problems = "MISSING", [error.strip()]
                else:
                    status = result["paths"]["status"]
                    evidence = args.output / result["evidence"].replace("\\", "/")
                    verdict, problems, count = verify(case, selector, result, evidence)
            except (KeyError, TypeError, ValueError, AttributeError, OSError) as exc:
                verdict, problems = "BROKEN", [f"unreadable evidence: {exc!r}"]
            rows.append(dict(verdict=verdict, status=status, functions_in_path=count,
                             instance_id=case["instance_id"], selector=selector,
                             problems=" | ".join(problems)))
            print(f"{verdict:15}{count:3}  {case['instance_id']}  {selector}")
            if problems:
                print(" " * 20 + "-> " + " | ".join(problems)[:300])
    report = args.output / "verification.csv"
    with report.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    good = [r for r in rows if r["verdict"] == "VERIFIED"]
    print("\nTESTS:", len(rows), dict(Counter(r["verdict"] for r in rows)))
    print("BUGS WITH A VERIFIED PATH:", len({r["instance_id"] for r in good}),
          "of", len({r["instance_id"] for r in rows}))
    print("VERIFIED TESTS WITH 2+ FUNCTIONS:", sum(r["functions_in_path"] >= 2 for r in good))
    print("SAVED:", report)
    return int(any(r["verdict"] in {"BROKEN", "MISSING"} for r in rows))


if __name__ == "__main__":
    raise SystemExit(main())
