# SWE-smith path extraction on a bounded repository cohort

For local setup on Windows, follow [Download the SWE-smith Docker images](DOCKER_IMAGES.md) before running the pilot.

Run commands from the iCoRe root on the Linux server. The host launcher uses Python 3.10+, PyArrow, Git, and the Docker CLI. Docker must run Linux containers. Each trial uses the Python and installed test dependencies inside its image. The initial worker supports Python 3.9+ and exact pytest node IDs.

The default cohort contains 20 deliberately selected small Python repositories. It samples three instances per repository and at most two selectors per instance, with a fixed seed. On the pinned snapshot this yields **60 instances and 95 selectors**, or at most 285 trial containers. Runs are sequential with a default limit of two CPUs and 4 GB per trial. Image availability and test compatibility still need verification on the execution server.

## 1. Check the host and data

```bash
conda activate icore
python -m pip install pyarrow
docker info --format '{{.OSType}}'
```

The Docker command should print `linux`. The launcher uses Docker directly and requires permission to access the daemon. Keep the existing `dataset-manifest.json` and all 11 Parquet shards under `research/diagnostic_path/swe-smith/`. The inventory command verifies every shard's SHA-256.

If the shards have yet to be copied to the server, download the pinned snapshot with the Hugging Face client. This downloads only the dataset shards.

```bash
python -m pip install huggingface_hub
python - <<'PY'
from huggingface_hub import snapshot_download
snapshot_download(
    repo_id="SWE-bench/SWE-smith",
    repo_type="dataset",
    revision="ea6d7173829c7ec8fa16c22055699ff2e9188091",
    allow_patterns="data/train-*.parquet",
    local_dir="research/diagnostic_path/swe-smith",
)
PY
```

## 2. Create the bounded manifest

```bash
python -m research.diagnostic_path.smith_execution.inventory \
  --repos 20 \
  --instances-per-repo 3 \
  --selectors-per-instance 2 \
  --output research/diagnostic_path/smith_execution/runs/pilot20.json
```

Use `--repos 15` and another manifest filename for the first 15 cohort repositories. The manifest file is created exclusively, so use another filename if it already exists. It contains the selected private mutation diffs and selectors. Retain it for replay and split assignment. The experiment is a feasibility sample, and its yield describes this selected cohort.

The 20 repositories, in order, are iniconfig, tinydb, sqlparse, textfsm, schedule, parse, tomli, addict, voluptuous, schema, textdistance, termcolor, isodate, click, jinja, mistune, chardet, tenacity, result, and funcy. Selection permits a single changed production Python file, an injecting patch of at most 5,000 characters, and one to five metadata selectors. Runtime mapping can still expose multiple candidate functions or unsupported changes.

## 3. Smoke-test the first selected instance

```bash
python -m research.diagnostic_path.smith_execution.run \
  --manifest research/diagnostic_path/smith_execution/runs/pilot20.json \
  --output research/diagnostic_path/smith_execution/runs/smoke01 \
  --limit-instances 1 \
  --timeout 120
```

The first instance is from iniconfig. The runner pulls the manifest's image if absent, inspects its actual image ID, and starts fresh containers using that immutable ID. The worker checks out the working commit on the image's `main` branch and applies SWE-smith's injecting patch to build the buggy version. It avoids the instance branches: images may lack them, and their final commit deletes the `FAIL_TO_PASS` test files. The worker then reverses the patch to materialize the working version and checks that the affected files changed. In buggy trials it reapplies the mutation and verifies the buggy file bytes were recovered.

Each selector has three fresh trials, `base`, `fixed`, and `traced-base`. The first two establish the buggy failure and working pass. The third must reproduce the original failure signature with instrumentation. The test process checks that project imports originate in the intended checkout. Scope information records missing native frames, subprocess and thread indicators, replaced hooks, and truncation.

If an image, interpreter, or runner setting needs adjustment, supply an overrides JSON keyed by the exact `repo` value in the manifest. Supported fields are `image`, `python`, `project`, `workdir`, `pytest_args`, and `autoload_plugins`. For example, an iniconfig override can set the interpreter explicitly:

```json
{
  "swesmith/pytest-dev__iniconfig.16793ead": {
    "python": "/opt/miniconda3/envs/testbed/bin/python",
    "project": "iniconfig",
    "pytest_args": [],
    "autoload_plugins": true
  }
}
```

Pass `--overrides path/to/overrides.json` to the run command. Defaults preserve image plugin autoloading. A profile using a different initialization procedure needs that setup verified before its results can be used. A missing image is reported as an infrastructure error. A patch that does not apply to `main` is reported as `preparation_error`. An override image must contain the matching repository commit and dependencies.

## 4. Run the 20-repository pilot

After the smoke test, start a new output directory for the full selected manifest:

```bash
python -m research.diagnostic_path.smith_execution.run \
  --manifest research/diagnostic_path/smith_execution/runs/pilot20.json \
  --output research/diagnostic_path/smith_execution/runs/pilot20-run01 \
  --timeout 120 \
  --cpus 2 \
  --memory 4g
```

This attempts the selected 60 instances. It continues to the next instance after infrastructure errors. Images remain cached, and trial containers are removed on success, failure, or a handled interruption. An uncatchable host termination may leave containers named `smith-path-*`; inspect those containers before removing them.

Use `--resume` with the same manifest, code, overrides, and resource settings to skip completed selector results and retry interrupted selectors. Keep any `--limit-instances` setting identical. Completed results that report blocked tests are retained. For a corrected environment or implementation, use a new output directory. The settings file records source hashes and detects changed inputs. The initial runtime disables external networking during trials. Use `--network bridge` in a new run if the profile's verified tests require external connectivity, and record that setting in the comparison.

## 5. Summarize and inspect

```bash
python -m research.diagnostic_path.smith_execution.summarize \
  research/diagnostic_path/smith_execution/runs/pilot20-run01
```

The command prints counts per repository and writes `selector-summary.csv`, including selectors that were blocked before execution or remain pending. The runtime also updates `summary.json` after each instance. Under each instance, `image.json` identifies the execution image, and an `error.json` records infrastructure errors. Image download failures also have a `pull.log`.

Each `test-NNN/result.json` records the selected test, environment, regression verdict, candidate mapping, trace scope, target routes, and failure route. The `evidence` field points to its `attempt-NNN` directory. Inside each trial, `evidence/stdout.txt`, `evidence/stderr.txt`, `evidence/report.json`, and `evidence/environment.json` explain collection and runtime outcomes. A worker preparation failure is in `evidence/worker.json`. Docker launch output is in `transport.stderr.txt`. The traced trial also has `calls.jsonl`, `probes.jsonl`, and `trace.json` at its trial root.

An `observed` path has a reproduced regression and an anchored route with direct observed calls and no recorded completeness limitation. A `partial` path has target hits with gaps or scope limitations. `unreached` has a reproduced regression but no target hits within the supported scope. `blocked` and `inconclusive` name cases needing more execution support. These outputs establish reachability to patch-mapped functions. State and value probes are the next step for verifying a failure mechanism and choosing an issue-grounded production entry for student supervision.

### Verify every sample

```bash
python research/diagnostic_path/smith_execution/verify.py \
  research/diagnostic_path/smith_execution/runs/pilot20-run01
```

This re-checks each planned selector from the raw evidence, without Docker. It recomputes the fail/pass/fail outcomes, compares source hashes, checks that targets overlap the injected patch, and rebuilds every route from `calls.jsonl`. It writes `verification.csv` with one verdict per selector:

- `VERIFIED`: the bug is reproduced and the path is complete.
- `REVIEW`: the bug is reproduced, but the path or its target mapping has a recorded limitation.
- `NOT_REPRODUCED`: the test did not give the required outcomes, so there is no path to verify.
- `BROKEN`: the result contradicts its raw evidence.
- `MISSING`: there is no result.

`verify.py` uses only the standard library and can be copied anywhere. The runner hashes every Python file in this folder, so adding or changing one makes `--resume` reject an existing run.

## Local validation

```bash
python -m unittest research.diagnostic_path.smith_execution.test_pipeline -v
```

This integration check creates a small local repository, injects a bug, runs the container worker code in three fresh clones, and checks failure/pass replay and the expected invocation route. It exercises the worker without requiring Docker. Actual image pulls and container trials require the Linux server.
