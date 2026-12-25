"""Regression checks for injecting-patch direction and traced test replay."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from . import runtime
from .run import extract, trial_result


class PipelineTest(unittest.TestCase):
    def test_three_trial_worker(self):
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            repo, code = root / "source", root / "code"
            repo.mkdir()
            code.mkdir()
            for path in runtime.FILES:
                shutil.copyfile(path, code / path.name)

            def git(*args):
                return subprocess.check_output(["git", "-c", "user.name=Fixture", "-c",
                                                "user.email=fixture@example.invalid", "-C", str(repo), *args])

            git("init", "-q")
            package = repo / "pilotpackage"
            package.mkdir()
            source = package / "__init__.py"
            source.write_text("def target():\n    return 2\n\ndef wrapper():\n    return target()\n")
            (repo / "test_behavior.py").write_text(
                "from pilotpackage import wrapper\n\ndef test_result():\n    assert wrapper() == 2\n"
            )
            git("add", ".")
            git("commit", "-qm", "working")
            source.write_text(source.read_text().replace("return 2", "return 1"))
            patch = git("diff").decode()
            # The real base branch is working; the bug exists only as a patch.
            git("checkout", "--", ".")
            git("branch", "-M", "main")
            evidence = root / "attempt"
            evidence.mkdir()
            trials = {}
            for trial in ("base", "fixed", "traced-base"):
                tree = root / (trial + "-source")
                subprocess.run(["git", "clone", "--quiet", str(repo), str(tree)], check=True)
                destination = evidence / trial
                destination.mkdir()
                config = dict(output=str(destination / "evidence"), workdir=str(tree),
                              instance_id="fixture", patch=patch, trial=trial,
                              selector="test_behavior.py::test_result", project="pilotpackage",
                              timeout=30, max_calls=10000, autoload_plugins=False)
                invocation = root / "invocation.json"
                invocation.write_text(json.dumps(config))
                env = os.environ.copy()
                env["PYTHONDONTWRITEBYTECODE"] = "1"
                process = subprocess.run([sys.executable, str(code / "worker.py"), str(invocation)],
                                         env=env, capture_output=True, timeout=60)
                self.assertEqual(process.returncode, 0, (destination / "evidence/worker.json").read_text()
                                 if (destination / "evidence/worker.json").exists() else process.stderr.decode())
                trials[trial] = trial_result(destination, process.returncode, config["selector"])
                if trials[trial]["failure_signature"]:
                    # In Docker all trials use the same /testbed path. Normalize the
                    # temporary clone paths in this local regression test too.
                    signature = json.dumps(trials[trial]["failure_signature"])
                    trials[trial]["failure_signature"] = json.loads(signature.replace(str(tree), "<checkout>"))
            self.assertEqual([trials[t]["status"] for t in ("base", "fixed", "traced-base")],
                             ["failed", "passed", "failed"])
            result = extract(evidence, trials)
            self.assertEqual(result["regression"]["status"], "reproduced", result)
            route = result["target_routes"]["shortest_route"]
            self.assertEqual([frame["function"] for frame in route["frames"]],
                             ["test_result", "wrapper", "target"])
            self.assertEqual(result["target_routes"]["target_hits"], 1)
            self.assertTrue(all(trials[t]["worker"]["source_unchanged_by_test"] for t in trials))


if __name__ == "__main__":
    unittest.main()
