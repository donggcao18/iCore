# Pylint diagnostic path construction

## SWE-Gym pilot with Conda

Run one exact `FAIL_TO_PASS` test per instance, for up to two instances per command.
The launcher needs Python 3.10+, Git, and PyArrow for Parquet input. The test
interpreter comes from a prepared environment with the repository's test
dependencies. The launcher exports the dataset's exact Git revision for each
trial and checks that the project imports from that export.

The following PowerShell setup uses the published dataset revision and the
`pydantic__pydantic-9135` base commit. Reuse the cached Parquet file and local
Git objects if they are already present.

```powershell
New-Item -ItemType Directory -Force .cache | Out-Null
curl.exe -fL https://huggingface.co/datasets/SWE-Gym/SWE-Gym/resolve/26a6eae79ae9cb6d4307c3cc99c126fbf23cb3f0/data/train-00000-of-00001.parquet -o .cache/swe-gym-26a6eae.parquet
git init --bare repos/pydantic
git -C repos/pydantic fetch --no-tags --depth=1 https://github.com/pydantic/pydantic.git 8128821b864db533b7c5c0c75589777c10d5cda7:refs/heads/swe-gym-9135

conda create -n swe-gym-pilot python=3.10 pip -y
conda activate swe-gym-pilot
python -m pip install pyarrow pytest==8.1.1 pytest-benchmark==4.0.0 pydantic-core==2.17.0 annotated-types==0.6.0 dirty-equals==0.7.1 typing-extensions==4.11.0 eval-type-backport==0.1.3

python -m research.E2R.swe_gym `
  --dataset .cache/swe-gym-26a6eae.parquet `
  --instance-id pydantic__pydantic-9135 `
  --python (Get-Command python).Source `
  --plugin pytest_benchmark.plugin `
  --output research/E2R/runs/swe-gym-pilot
```

Use a new output directory on each run. Read `summary.json` for the regression,
path, and mechanism verdicts. Each instance's `run.json` contains the three
trial outcomes and failure signatures. Its `paths.json` contains the route to
the observed failure and the calls to patch-derived candidates, with invocation
IDs in `calls.jsonl`. The exit code reflects whether the regression replayed.
Candidate paths establish reachability. Mechanism verification needs targeted probes.

Repeat `--instance-id` when both samples can use the same environment and pytest
flags. Use `--selector` with a single instance to choose a specific dataset test.
Use `--project` if the import name differs from the repo name. To build generated
sources in each export, pass the arguments to the prepared interpreter. For Hydra,
with Java on `PATH`, use `--prepare-arg=setup.py --prepare-arg=antlr` and load
`--plugin hydra.extra.pytest_plugin`. Each trial saves its preparation logs.
The pilot expects an exact pytest node ID and imports from the exported checkout.

## Prepare the Pylint cases

The runner reads the six Pylint cases from the [normalized input CSV](../../data/swt-bench-verified/oracle_input_pylint_pytest.csv).
It takes entry selectors from `FAIL_TO_PASS` and uses the supplied root-cause
candidates from the [earlier endpoint input](../diagnostic_path/pylint_known_endpoints_inputs.jsonl).
The [agent guide](DIAGNOSTIC_PATH.md) and the current case's endpoints go into
the prompt. Codex searches the source and returns one path per entry test.

Run from the iCoRe root with Git, Python 3.9+, and a signed-in Codex CLI on
`PATH`. The runner uses `repos/<instance_id>` when present and falls back to
`repos/pylint`. To fetch the per-instance clones if needed, run
`python -m scripts.clone_pylint_verified`.

```sh
# Check all six base trees, patches, and entry functions without calling Codex.
python research/E2R/run_pylint.py --prepare-only

# Construct one diagnostic path.
python research/E2R/run_pylint.py --instance-id pylint-dev__pylint-4970

# Construct paths for all six cases.
python research/E2R/run_pylint.py
```

Use `--endpoints` to supply a different root-cause file in the same JSONL
format. Each record needs `instance_id`, `base_commit`, and
`given_root_cause` with `description`, `provenance`, and `locations`.

The runner exports each exact base tree from the local clone into a temporary
directory under `repos/`, applies `test_patch` with `git apply`, and checks
that each entry function exists. The export has a fresh Git directory for patch
application and contains only the source tree for that revision. Each export
is removed when the case finishes. Historical test dependencies are optional
for tracing and are not installed by the runner. On Windows, Git materializes
tracked symlinks as files containing their targets.

Results go to `research/E2R/runs/<run>/<instance_id>/test-001/`. Each directory
contains `input.json` with the endpoints, base revision, and test patch hash.
A Codex run also saves `path.json`, `codex-events.jsonl`, and
`codex-stderr.log`. A failure is reported in the instance's `error.log`.
The path follows the [output schema](path.schema.json) and records the
evidence for each step. A connected path may be based on source inspection.

## Extract runtime guidance from a failing test

`trace_failure.py` builds a reference directly from the buggy execution. It uses
the base commit, `test_patch`, and exact `FAIL_TO_PASS` selector from the CSV.
It needs no saved path, supplied root-cause location, or production fix.

```powershell
python research/E2R/trace_failure.py `
  --instance-id pylint-dev__pylint-7277 `
  --python <python-3.10-executable> `
  --output research/E2R/runs/trace-first
```

Omit `--instance-id` to run the Pylint batch. With one instance, use
`--selector` to choose one exact node ID, including its parameter suffix.

Each selector produces a `reference.json`. `route.frames` follows the recorded
parent invocations to the deepest frame matched to the actual pytest exception.
`route.earlier_calls` lists up to eight recent child invocations per route frame
before it entered the failing branch or raised the exception. These calls are
source locations for a model to investigate. The trace establishes their order
and call sites. A failure mechanism needs evidence of the relevant dependency
or state change. `partial` indicates a gap, a missing test or fixture anchor, or
that only an outer failure frame was captured. `unanchored` indicates that pytest
reported a failure without a matching recorded frame.

For localization, provide `reference.json` and the buggy source, and ask the
model to cite the invocation IDs behind its candidate and identify what state
or value would confirm the explanation. `calls.jsonl`, `trace.json`, and
`traced-base/details.json` retain the raw witnesses for auditing. `run.json`
retains execution metadata. A blind test generation task requires a reproducer
available under its own input rules.

## Recover routes to known endpoints on the fixed revision

```powershell
python research/E2R/trace_failure.py --fixed `
  --python <python-3.10-executable> `
  --output research/E2R/runs/fixed-root-routes-pylint
```

This runs every Pylint `FAIL_TO_PASS` selector with the reference fix and the
test patch applied. Use `--instance-id` to select cases and `--endpoints` to
override the bundled known-endpoint JSONL. The extractor resolves each supplied
location on the base revision and maps it to the fixed definition with the same
file and qualified symbol. Statement-level descriptions map to their enclosing
function. The CLI follows the parent invocation IDs from every matched call
back to the test or fixture and displays the chain in entry-to-endpoint order.

Open `paths.md` for the readable batch report. It groups repeated calls with
identical routes. Each test's `reference.json` retains every matched invocation,
the fixed source locations, and route IDs that refer to `calls.jsonl`.
`partial` can indicate unrecorded frames or a missing entry anchor.
`outside_entry_scope` identifies module-level assignments outside the
function-invocation endpoint matching. Candidates can also be unreached or unresolved.
These paths establish reachability on the passing revision and use the supplied
endpoints as inputs. State probes are needed to check the failure mechanism.

## Verify saved paths by execution

Run the verifier with a launcher using Python 3.9 or newer. Pass a historical
interpreter for the test subprocesses. Python 3.10 is used for the Pylint
batch. The verifier discovers the newest saved input and path pair for each
Pylint `FAIL_TO_PASS` selector under `runs/`. Repeat `--cases-dir` to
control the search roots or `--instance-id` to select a subset.

```powershell
python research/E2R/verify_path.py --all-pylint --python <python-3.10-executable> --output research/E2R/runs/pylint-verification
```

Use `--case-dir <saved-test-directory>` in place of `--all-pylint` for a
single selector. Each run uses fresh Git exports and checks exact pytest node
ID collection, including any parameter suffix. By default the verifier
creates a disposable environment and installs dependencies from the historical
checkout. Use `--use-existing-env` with a prepared interpreter or supply
`--env-for INSTANCE=PYTHON` to override one instance in a batch. Repeat
`--pip-arg` to pass installer options and `--plugin` to load specific pytest
plugins. Pass a fresh output directory for each run.

Each selector produces `run.json` and `verification.json` with separate
regression, path, and mechanism verdicts. Trial reports and logs are under
`base/`, `fixed/`, and `traced-base/`. Call IDs in `calls.jsonl` preserve
invocations and call sites. `probes.jsonl` records selected statement
executions and the #7277 probe for the `sys.path` assertion. Proposed link text
is retained as a hypothesis. A verified call edge establishes the recorded
call and its location. Claims about what values or registrations flow across
the edge require separate evidence. Batch `summary.json` includes the total
selector count and stage counts, including cases that never ran.

## Prepare pytest cases

Use the local clone at `repos/pytest` and the same normalized CSV. The
preparer exports the tracked Python source at each base revision, applies its
test patch, and resolves every `FAIL_TO_PASS` selector. It selects base-side
root-cause candidates using the reference production patch. The diagnostic
source stays at the buggy revision with the test patch applied.

```sh
python research/E2R/prepare_pytest.py
```

Use `--instance-id pytest-dev__pytest-7324` for a single instance. The runner
prints the directory containing `inputs.jsonl`, per-test `input.json` files,
and source excerpts. Follow the same [agent guide](DIAGNOSTIC_PATH.md) to save
`path.json` beside each input. This source preparation does not require the
historical pytest runtime or the non-Python files from the partial clone.

## Export paths for iCoRe test generation

The generation export uses Pylint's `runs/pylint-verification-final/` records and
pytest's `runs/agent-pytest/` input and path pairs. It checks the source records
against the normalized Verified CSV, including the exact selector, revision,
and test patch hash. It projects each route to production locations, preserving
gaps, link evidence, and Pylint's verified prefix. Identical production routes
from multiple selectors are collapsed. The export contains no selector text,
gold test source, free-form witness descriptions, or production patch text.

The local `runs/` tree is needed only to regenerate the bundled generation
input. Run from the repository root with the original research artifacts present.

```sh
python -m research.E2R.export_generation_paths
```

The result is [diagnostic_generation_paths.jsonl](../../data/swt-bench-verified/diagnostic_generation_paths.jsonl).
Use it with [iCoRe's diagnostic generation option](../../scripts/launchers/README.md#generate-with-diagnostic-paths).
