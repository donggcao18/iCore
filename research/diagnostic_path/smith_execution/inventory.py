"""Select a reproducible Python pilot from the pinned SWE-smith snapshot."""

import argparse
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
import re


DEFAULT_DATA = Path("research/diagnostic_path/swe-smith")
# A deliberately selected small-Python cohort, not a random sample of SWE-smith.
COHORT = [
    ("pytest-dev__iniconfig", "iniconfig"), ("msiemens__tinydb", "tinydb"),
    ("andialbrecht__sqlparse", "sqlparse"), ("google__textfsm", "textfsm"),
    ("dbader__schedule", "schedule"), ("r1chardj0n3s__parse", "parse"),
    ("hukkin__tomli", "tomli"), ("mewwts__addict", "addict"),
    ("alecthomas__voluptuous", "voluptuous"), ("keleshev__schema", "schema"),
    ("life4__textdistance", "textdistance"), ("termcolor__termcolor", "termcolor"),
    ("gweis__isodate", "isodate"), ("pallets__click", "click"),
    ("pallets__jinja", "jinja2"), ("lepture__mistune", "mistune"),
    ("chardet__chardet", "chardet"), ("jd__tenacity", "tenacity"),
    ("rustedpy__result", "result"), ("Suor__funcy", "funcy"),
]


def file_hash(path):
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def eligible(row):
    patch = row["patch"]
    files = re.findall(r"(?m)^diff --git a/(\S+) b/(\S+)$", patch)
    if len(files) != 1 or files[0][0] != files[0][1]:
        return "multiple_files_or_rename"
    path = Path(files[0][0])
    if (path.suffix != ".py" or any(p in {"tests", "test", "testing"} for p in path.parts)
            or path.name.startswith("test") or path.stem.endswith("_test")):
        return "nonproduction_python"
    if len(patch) > 5000 or ".combine_" in row["instance_id"]:
        return "large_or_combined_patch"
    selectors = row["FAIL_TO_PASS"]
    if not isinstance(selectors, list) or not 1 <= len(selectors) <= 5:
        return "selector_count"
    if any(not isinstance(s, str) or "::" not in s or not s.split("::", 1)[0].endswith(".py")
           for s in selectors):
        return "unsupported_selector"
    return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=DEFAULT_DATA)
    parser.add_argument("--repos", type=int, choices=range(1, 21), default=20)
    parser.add_argument("--instances-per-repo", type=int, default=3)
    parser.add_argument("--selectors-per-instance", type=int, default=2)
    parser.add_argument("--seed", default="smith-pilot-v1")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if min(args.instances_per_repo, args.selectors_per_instance) < 1:
        parser.error("Sample limits must be positive")
    import pyarrow.parquet as pq

    manifest = json.loads((args.data / "dataset-manifest.json").read_text())
    wanted = dict(COHORT[:args.repos])
    candidates, counts, rejected = defaultdict(list), Counter(), Counter()
    for shard in manifest["shards"]:
        path = args.data / shard["path"]
        if file_hash(path) != shard["sha256"]:
            raise ValueError(f"Shard checksum mismatch: {path}")
        for batch in pq.ParquetFile(path).iter_batches(batch_size=256):
            for row in batch.to_pylist():
                key = row["repo"].split("/")[-1].rsplit(".", 1)[0]
                if key not in wanted:
                    continue
                counts[key] += 1
                reason = eligible(row)
                if reason:
                    rejected[reason] += 1
                    continue
                rank = hashlib.sha256((args.seed + row["instance_id"]).encode()).hexdigest()
                candidates[key].append((rank, row))
                # Retain a bounded reservoir with deterministic priority.
                candidates[key] = sorted(candidates[key], key=lambda item: item[0])[:args.instances_per_repo]
    selected, coverage = [], []
    for key, project in COHORT[:args.repos]:
        cases = candidates[key]
        coverage.append(dict(repository=key, project=project, available_rows=counts[key], selected=len(cases)))
        for _, row in cases:
            row = dict(row)
            row.pop("PASS_TO_PASS", None)
            row.pop("problem_statement", None)
            selectors = sorted(set(row["FAIL_TO_PASS"]), key=lambda s: hashlib.sha256(
                (args.seed + row["instance_id"] + s).encode()).hexdigest())
            row.update(project=project, selectors=selectors[:args.selectors_per_instance])
            selected.append(row)
    output = dict(schema_version=1, dataset=manifest["dataset"], revision=manifest["revision"],
                  selection="curated small Python repositories; single-file mutations; 1-5 pytest selectors",
                  seed=args.seed, coverage=coverage, rejected=dict(rejected), cases=selected)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8") as handle:
        json.dump(output, handle, indent=2)
    print(f"Selected {len(selected)} instances, {sum(len(r['selectors']) for r in selected)} selectors")
    for entry in coverage:
        print(f"{entry['repository']}: {entry['selected']} / {entry['available_rows']} rows")


if __name__ == "__main__":
    main()
