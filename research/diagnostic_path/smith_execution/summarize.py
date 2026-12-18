"""Summarize planned selectors, including cases blocked before test execution."""

import argparse
from collections import Counter, defaultdict
import csv
from pathlib import Path

from .run import read


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    settings = read(args.output / "settings.json")
    rows, counts = [], defaultdict(Counter)
    for case in settings["manifest"]["cases"][:settings.get("limit_instances")]:
        case_dir = args.output / case["instance_id"]
        error = read(case_dir / "error.json", {})
        for index, selector in enumerate(case["selectors"], 1):
            result = read(case_dir / f"test-{index:03}/result.json")
            status = result["paths"]["status"] if result else "infrastructure_error" if error else "pending"
            trials = result["trials"] if result else {}
            row = dict(repo=case["repo"], instance_id=case["instance_id"], selector=selector,
                       status=status, regression=result["paths"]["regression"]["status"] if result else "",
                       target_hits=result["paths"]["target_routes"]["target_hits"] if result else 0,
                       **{name: trials.get(name, {}).get("status", "") for name in ("base", "fixed", "traced-base")},
                       error=error.get("error", "") if not result else "")
            rows.append(row)
            counts[case["repo"]][status] += 1
    if not rows:
        raise ValueError("No selected cases in settings")
    with (args.output / "selector-summary.csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    for repo, counter in counts.items():
        print(repo, dict(counter))
    print("Total", dict(Counter(row["status"] for row in rows)))
    print("Saved", args.output / "selector-summary.csv")


if __name__ == "__main__":
    main()
