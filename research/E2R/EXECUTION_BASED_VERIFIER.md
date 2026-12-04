# Implement an execution-based diagnostic path verifier

Build a Python CLI that checks a proposed diagnostic path against the execution of its exact entry test. Start with Pylint #7277 using the normalized SWT-bench inputs. The verifier should answer three questions independently.

1. Does the patched entry test reproduce the failure on the base revision and pass with the reference fix applied?
2. Which proposed path steps and links does the failing execution actually traverse, and does it reach the supplied root-cause candidate?
3. What evidence connects a particular invocation of that candidate to the assertion, exception, or output that makes the test fail?

Use [the existing diagnostic-path guide](E2R/DIAGNOSTIC_PATH.md) to construct candidate paths. The verifier consumes those paths and writes separate evidence. Implement deterministic verification first. An LLM can explain the results or select an evidence-backed route once the verifier exports it.

## Inputs and code layout

Read `input.json` and `path.json` from an E2R per-test output directory. Use `instance_id`, `base_commit`, and `entry_test` from the input to resolve a row from the [normalized SWT-bench CSV](../data/swt-bench-verified/oracle_input_pylint_pytest.csv). Check that the row matches the input revision and repository, the exact selector is in `FAIL_TO_PASS`, and the test patch hash matches `applied_test_patch_sha256`. Keep the full pytest node ID, including its parameter suffix. Read the proposed steps and supporting source locations using the [E2R path schema](E2R/path.schema.json). Use `given_root_cause.locations` as the target set and preserve the identity of each candidate. If a candidate points to a statement, retain that location as well as its enclosing symbol.

Keep the CLI and supporting code under `research/E2R/` and write new artifacts under `research/E2R/runs/`. Use local Git clones under `repos/`. Reuse the existing components where their behavior matches the experiment.

| Component | How to use it |
| --- | --- |
| [E2R Pylint runner](E2R/run_pylint.py) | Reuse its full-tree snapshot and Windows checkout handling. Use its selector check as a patch preparation check. |
| [E2R pytest preparer](E2R/prepare_pytest.py) | Reuse its input format and endpoint locations. Its Python-only export supports source inspection. The execution runner needs the historical checkout, including configuration and test data. |
| [Verified execution runner](diagnostic_path/verified_execution/run.py) and [BRT harness](../scripts/brt_harness/execution.py) | Reuse the subprocess launcher, structured pytest reporting, and timeout handling. The Verified CLI reads a different dataset and orchestrates its own cases. Give E2R a thin launcher that consumes the CSV and enforces exact collection. |
| [Trace recorder](diagnostic_path/verified_execution/trace_plugin.py) and [route reconstruction](diagnostic_path/verified_execution/paths.py) | Reuse the pytest phase hooks and invocation IDs. Add candidate path alignment and assertion-level evidence in the E2R verifier. |

Expose one command that takes a case directory, historical Python executable, and fresh output directory. Support separate launcher and test interpreters so packages used by the research code stay outside the test environment. The following is the proposed interface for the implementation.

```powershell
python research/E2R/verify_path.py `
  --case-dir <directory-with-input-and-path-json> `
  --python <historical-python-executable> `
  --output <new-run-directory>
```

## 1. Reproduce the exact test

1. Resolve the exact Git commit from the local clone and export it into disposable directories. Verify that Git has the required objects, including test data, configuration, and package metadata. Report unavailable objects as a checkout blocker. Keep the source clone and previous `path.json` intact.
2. Apply the same `test_patch` with `git apply` to each export and verify that it changed the expected paths. Apply the dataset `patch` only to the fixed export. Check that the fixed export still contains the same selected test. Save the dataset identity, SHA-256 hashes for both patches, and any application errors.
3. Use a compatible interpreter and install the dependencies declared by the historical checkout into an isolated environment. Record the Python version, OS, dependency versions, working directory, command, harness flags, and selected plugins. Confirm that the project imports from the export. For pytest itself, confirm the origins of both `pytest` and `_pytest`. Check these origins in the process that actually runs the test.
4. Run the exact selector in fresh subprocesses and use fresh exports for the three trials below. Save stdout, stderr, the process exit status, collected node IDs, and setup, call, and teardown reports for each trial. Require exactly one collected node ID equal to the selector. If the selector collects several parameter cases, report the node IDs so each can be run separately.

| Trial | Source | Evidence to record |
| --- | --- | --- |
| `base` | Base revision plus `test_patch` | Call-phase failure and the assertion or exception that caused it |
| `fixed` | Base revision plus `test_patch` and `patch` | Call-phase pass for the same node ID |
| `traced-base` | Fresh base revision plus `test_patch` | Call-phase failure with the same failure signature as `base`, plus the trace |

Compare a stable failure signature based on the failing phase, exception type, and failing frame or assertion location. Include relevant assertion details when they distinguish failures, and normalize volatile paths and addresses. If results disagree on a rerun, record that instability. Keep patch errors, dependency errors, collection errors, skips or xfails, timeouts, setup failures, teardown failures, unexpected passes, and changed failures distinct from a reproduced call-phase regression. A setup failure can still have useful fixture evidence under that test node ID. Report it as setup evidence.

## 2. Record and compare the executed path

Use the pytest setup, call, and teardown hooks to delimit recording. Start with the existing `sys.setprofile` recorder. Give each invocation its own ID and record its parent ID, repository-relative file, symbol or code name, definition line, caller line, phase, and selector. Preserve repeated calls. Mark test and fixture anchors, record any jump across an unrecorded frame, and report process and thread scope, truncation, and collection coverage. Python call events cover function entry. Add targeted line events when the candidate or proposed link refers to a specific statement or branch.

Resolve each proposed step and target against the patched base snapshot. Use normalized repository paths and AST spans for symbol resolution, accounting for decorator lines and class-qualified methods. Treat definition and caller lines as separate fields. Preserve ambiguity when two symbols match. For each observed target invocation, follow its parent IDs back to the test or fixture anchor. Preserve separate routes and call sites, even when they visit the same functions. Expose any unobserved frames in the resulting route. A fixture invocation during setup should produce a fixture-anchored route associated with the selector.

Compare the proposed path with each concrete invocation chain in order. Export the verified prefix, the first unsupported link, and the best matching observed routes with trace event IDs. A direct call requires the recorded caller frame. A path step can match across recorded intermediate calls if the output names those calls. Do not merge edges from separate executions or repeated invocations into a single route. Keep call, callback registration or dispatch, branch, and data dependencies explicit. If a path link describes data flow or callback registration, require targeted evidence for that relationship. Save source-derived edges separately as hypotheses to investigate.

If the test fails before it reaches the candidate, save the latest observed anchor and the actual failure frame. Report the target as unreached only within the recorded scope. Use an inconclusive status when the trace was truncated or the relevant execution could have occurred in another thread, subprocess, or native frame. A reduced reproducer or a static graph can help investigate the missing segment. Give each its own provenance so the exact entry-test run retains its original outcome.

## 3. Connect the reached invocation to the failure

Treat a reproduced fail/pass contrast and a reached symbol as independent evidence. A candidate can execute several times, and the reference patch can change several locations. To strengthen a specific path, connect an invocation to the failed observation using the smallest targeted instrumentation that can distinguish the competing explanations.

1. Select the downstream observation from the real test report, such as an output comparison, missing item, invalid state, or exception. Identify the invocation and call site relevant to that observation.
2. Probe a relevant branch, argument, return, exception, or state change inside that invocation. Capture the value or state at the downstream consumer when needed to show how it reaches the assertion. Associate these observations with invocation IDs and record the exact probe locations.
3. If needed, trace the fixed run with equivalent probes and show where behavior diverges. Align call sites and symbols across versions because the patch may shift line numbers. Verify that instrumentation preserves the baseline failure signature and fixed pass before relying on it.
4. Save the link from invocation to observation with its evidence references. If the trace only proves that the target was entered, report function-level reachability. Leave stronger mechanism claims unresolved until their evidence is available.

An optional LLM pass can summarize the strongest route, explain where a proposed path diverges, or rank routes that already carry evidence. Give it the exact test report, reconstructed route IDs, relevant source spans, and probe observations. Require it to cite those IDs and leave run and reachability statuses to deterministic code.

## 4. Write a result per selector

| Artifact | Contents |
| --- | --- |
| `run.json` | Input identity, patch hashes, environment, test outcomes, failure signatures, and trace scope |
| `base/`, `fixed/`, `traced-base/` | Per-trial stdout, stderr, and structured pytest reports |
| `calls.jsonl` | Invocation-level events from the failing trace |
| `verification.json` | Target hits per candidate, observed routes, path alignment, verified prefix, first unsupported link, and failure-evidence references |
| `probes.jsonl` | Targeted line or value evidence, when probes are used |

In `verification.json`, store three independent verdicts. Use stable machine-readable values such as `reproduced`, `not_reproduced`, and `blocked` for the regression. For path evidence, distinguish `observed`, `partial`, `unreached`, and `inconclusive`. For the failure mechanism, distinguish `supported`, `reachability_only`, and `unresolved`. Every result should name the selector and point to the raw evidence or its blocker. Batch summaries should show how many selectors reached each stage, including selectors that never ran, so reachability rates have an explicit denominator.

## Pilot and acceptance checks

Run **Pylint #7277** first with `tests/test_self.py::TestRunTC::test_modify_sys_path`. The [existing pilot results](E2R/runs/20261123T155150-pylint-7277-entry/run.json) and [recorded routes](E2R/runs/20261123T155150-pylint-7277-entry/observed-paths.json) are local reference artifacts. Python 3.10 with Astroid 2.12.2 and pytest 7.1.3 ran this case successfully. The base raised an assertion at `tests/test_self.py:778` after `/do_not_remove` disappeared. The fixed run passed. The traced base reproduced the failure and recorded four direct calls to `pylint/__init__.py::modify_sys_path`, with the last call at test line 777. The pilot trace establishes function-level reachability. A targeted probe can verify the `sys.path` mutation in the final invocation.

The first implementation should reproduce those results, match the proposed test-to-function link against a concrete invocation, and preserve all four call sites. Check that changing the candidate to an unrelated symbol produces no matching target invocation. Check one early failure or truncated trace to ensure the verdict includes its cause. Then run one parameterized pytest case after completing its historical checkout, and verify that only the chosen parameter is collected. Once these checks pass, run the remaining E2R cases and report the three verdicts separately.
