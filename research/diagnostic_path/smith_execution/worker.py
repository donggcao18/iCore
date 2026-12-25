"""Standard-library worker executed inside a fresh SWE-smith container."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from targets import map_targets


def write(path, data):
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def git(root, *args, patch=None):
    result = subprocess.run(["git", "-c", "safe.directory=" + str(root), "-C", str(root), *args],
                            input=patch, capture_output=True, timeout=60)
    if result.returncode:
        raise RuntimeError(result.stderr.decode("utf-8", errors="replace"))
    return result.stdout


def restore_working(root, patch, output):
    paths = []
    numstat = git(root, "apply", "--numstat", "-z", "-", patch=patch)
    for entry in numstat.split(b"\0"):
        if not entry:
            continue
        path = entry.split(b"\t", 2)[-1].decode("utf-8")
        if not path or Path(path).is_absolute() or ".." in Path(path).parts:
            raise ValueError("Unsupported patch path")
        paths.append(path)
    if not paths:
        raise ValueError("Empty patch")
    before = {p: (root / p).read_bytes() if (root / p).is_file() else None for p in paths}
    git(root, "apply", "--reverse", "--check", "-", patch=patch)
    git(root, "apply", "--reverse", "--verbose", "-", patch=patch)
    after = {p: (root / p).read_bytes() if (root / p).is_file() else None for p in paths}
    if any(before[p] == after[p] for p in paths):
        raise ValueError("Reverse patch did not change every declared path")
    with tempfile.TemporaryDirectory() as directory:
        buggy, working = Path(directory) / "buggy", Path(directory) / "working"
        for tree, files in ((buggy, before), (working, after)):
            tree.mkdir()
            for path, data in files.items():
                if data is not None:
                    dest = tree / path
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(data)
        targets, unresolved = map_targets(buggy, working, patch.decode("utf-8"))
    write(output / "targets.json", {"targets": targets, "unresolved": unresolved})
    if not targets:
        raise ValueError("No existing buggy production function mapped")
    return before


def main():
    config = json.loads(Path(sys.argv[1]).read_text())
    output = Path(config["output"])
    output.mkdir(parents=True, exist_ok=True)
    info = {"stage": "checkout", "python": sys.executable, "python_version": sys.version}
    try:
        if sys.version_info < (3, 9):
            raise RuntimeError("The current worker requires Python 3.9+")
        root = Path(config["workdir"]).resolve()
        info["workdir"] = str(root)
        # Images may lack the instance branches, whose tips also delete the
        # FAIL_TO_PASS files. Inject the bug into the mirror's working commit.
        sha = None
        for ref in ("refs/remotes/origin/main", "refs/heads/main", "HEAD"):
            try:
                sha = git(root, "rev-parse", "--verify", ref + "^{commit}").decode().strip()
                break
            except RuntimeError:
                continue
        if sha is None:
            raise ValueError("No base commit in the image checkout")
        git(root, "checkout", "--detach", sha)
        info["base_sha"] = git(root, "rev-parse", "HEAD").decode().strip()
        info["stage"] = "inject_patch"
        patch = config["patch"].encode("utf-8")
        git(root, "apply", "--check", "-", patch=patch)
        git(root, "apply", "-", patch=patch)
        info["stage"] = "reverse_patch"
        before = restore_working(root, patch, output)
        if config["trial"] != "fixed":
            git(root, "apply", "--check", "-", patch=patch)
            git(root, "apply", "-", patch=patch)
            if any(((root / p).read_bytes() if (root / p).is_file() else None) != data
                   for p, data in before.items()):
                raise ValueError("Buggy postimage failed round-trip check")
        info["source_hashes"] = {
            p: hashlib.sha256((root / p).read_bytes()).hexdigest() if (root / p).is_file() else None
            for p in before
        }
        info["stage"] = "test"
        env = os.environ.copy()
        for name in ("PYTHONHOME", "PYTHONPATH", "PYTEST_ADDOPTS", "PYTEST_PLUGINS"):
            env.pop(name, None)
        env.update(PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1",
                   ICORE_BRT_REPORT=str(output / "report.json"))
        if not config.get("autoload_plugins", True):
            env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
        trial = {
            "selector": config["selector"], "destination": str(output), "project": config["project"],
            "pytest_args": ["--tb=short", "--basetemp", str(output / "pytest-temp"),
                            *config.get("pytest_args", []), "--", config["selector"]],
            "plugin_paths": [str(Path(__file__).resolve().parent)], "max_calls": config["max_calls"],
            "traced": config["trial"] == "traced-base", "lines": {}, "pilot": None,
            "capture_failure": True,
        }
        write(output / "invocation.json", trial)
        command = [sys.executable, str(Path(__file__).with_name("verifier_probe.py")),
                   str(output / "invocation.json")]
        with (output / "stdout.txt").open("wb") as stdout, (output / "stderr.txt").open("wb") as stderr:
            result = subprocess.run(command, cwd=root, env=env, stdout=stdout, stderr=stderr,
                                    timeout=config["timeout"])
        info.update(stage="complete", returncode=result.returncode)
        info["source_unchanged_by_test"] = all(
            (hashlib.sha256((root / p).read_bytes()).hexdigest() if (root / p).is_file() else None) == digest
            for p, digest in info["source_hashes"].items()
        )
    except subprocess.TimeoutExpired:
        info.update(error="test or setup timed out", timed_out=True)
    except Exception as exc:
        info["error"] = str(exc)
    write(output / "worker.json", info)
    return int(bool(info.get("error")))


if __name__ == "__main__":
    raise SystemExit(main())
