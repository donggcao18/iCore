# Environment and execution plan for SWE-smith path extraction

Prepared 18 December 2026. This plan assumes the pinned SWE-smith training snapshot in `dataset-manifest.json`. The current E2R directory also has a SWE-Gym adapter. Confirm the dataset identity in each manifest before execution because their version and patch conventions differ.

## 1. Inventory the dataset before provisioning

Stream the pinned 11 Parquet shards and verify their manifest checksums. Group rows by the resolved repository profile and container image digest. The current manifest has 59,136 rows and 222 distinct `repo` values. Resolve image names and profile availability against the pinned toolkit revision, including legacy `jyangballin` image names. Record missing images, refs, and profile mappings explicitly.

Assign repository and mutation-family splits before selecting training demonstrations. Choose the first technical pilot from single-production-function mutations with a small number of exact pytest selectors. `iniconfig` is a candidate with small diffs already inspected locally. Select ten instances across three profiles for the engineering pilot. These sample sizes are proposed starting points and can change after measuring execution cost.

## 2. Prepare the execution host

Use a Linux CPU worker with Git and a usable container runtime. Check the server's available runtime, image storage, memory limit, and network access before pulling images. Pin the SWE-smith toolkit and host dependencies in a dedicated orchestration environment. Inspect the pinned toolkit's interpreter requirement before creating that environment. Host dependencies include the dataset reader, container client, and the source and result processing libraries required by the reused E2R modules.

Use SWE-smith's published repository environments for the benchmark interpreters and dependencies. The environment cache key is the image digest and repository profile, while each test gets its own source state and process. Confirm that a profile's resolved image corresponds to the row's intended environment. Verify image availability and test execution on one case before queuing its repository batch. The official profile API resolves an instance and checks out its buggy ref. [SWE-smith profile implementation](https://github.com/SWE-bench/SWE-smith/blob/main/swesmith/profiles/base.py)

If the server supplies prepared Conda environments instead, record an explicit per-profile mapping to the interpreter and setup recipe. Establish the same regression contrast there. The existing Verified environments are keyed by repository and release version, whereas SWE-smith's table supplies a mirror repo and image name. Resolve that mapping from the selected profile and measured imports. Store the environment export and setup logs for any rebuilt environment.

## 3. Resolve and verify one instance

1. Start an isolated task container using the selected profile and pin its actual image digest. Resolve the instance ref to a full SHA. Save the interpreter path and version, dependency inventory, import roots, and exact runner command.
2. Keep a buggy tree at that resolved revision. In a separate task copy, reverse SWE-smith's injecting `patch` to recover the working reference. Check reverse applicability and changed file hashes, including agreement with the diff postimage before reversal. Verify source imports on each tree. Record changes to tests or fixtures before choosing a production-target cohort.
3. Collect the concrete `FAIL_TO_PASS` selector on both trees and save the actual collected node ID. Detect missing entries and parameter-ID mismatches before launching the test. Any resolved alternative must be supported by collection and recorded alongside the original selector.
4. Run the buggy and working test in fresh processes. Require a real test-body failure on buggy code and a pass on working code for the initial cohort. Record import errors, missing tests, setup failures, and timeouts as stage outcomes. For a missing buggy entry, report the limitation rather than assuming that a failing metadata entry supplies an executable test body.
5. Repeat the buggy test with tracing. Require the same test and failure signature as the uninstrumented run. Save scope limitations, trace truncation, hook replacement, and subprocess or thread indicators. Replay additional baselines when the initial runs disagree or a case appears flaky.

## 4. Extract paths using the current code

Reuse these components through imports after checking their interface at the chosen code revision:

| Component | Reuse |
| --- | --- |
| `research/E2R/verifier_probe.py` | Structured pytest phases, project import verification, invocation events, and instrumentation scope reporting inside the benchmark interpreter |
| `research/E2R/verifier_execution.py` | Patch hash checks, environment cleanup, failure signatures, trial classification, and result format. Its process launcher needs a container transport adapter. |
| `research/E2R/trace_failure.py` | Route to the observed failure |
| `research/diagnostic_path/verified_execution/paths.py` | Reconstruct invocation routes to candidate functions |
| `research/diagnostic_path/verified_execution/targets.py` | Function identity and changed-source mapping. Adapt patch direction explicitly for SWE-smith. |
| `research/E2R/swe_gym.py` | Reference for dataset loading and trial orchestration. It currently expects `base_commit` and a separate `test_patch`. |

Trace collection runs in the project's existing interpreter. Check that the probe syntax and pytest hooks work in that interpreter before copying it into each profile. Transfer only the required probe files into a container. Keep host dataset and orchestration packages in the host environment. Preserve profile-specific setup and runner flags, and verify plugin compatibility with the selected test.

Map the mutation to existing buggy production symbols and associate each target with its changed spans. For each selector, retain separate invocations and phase context. Build routes from observed parent links. A function-level projection is the first output. To assert a diagnostic mechanism, connect the invocation's changed value, branch, exception, or shared state to the real failure using targeted probes and a paired replay.

## 5. Isolate the implementation and artifacts

Add a standalone package under `research/diagnostic_path/smith_execution/` when implementation starts. Proposed files are `inventory.py`, `runtime.py`, `run.py`, and `summarize.py`. The runtime owns image/ref resolution, per-trial source isolation, timeout and process cleanup, and exporting artifacts. The runner adapts the SWE-smith row to the existing trace and path APIs. Reuse the current E2R modules at a recorded source revision. Existing worktree edits need a recorded hash if used during the pilot.

Use relative paths from the repository root on the server. Keep configuration and pinned manifests under the experiment folder. Store logs and large traces in an ignored configurable output directory. Each run records the instance, selected test, source SHA and hashes, dataset and toolkit revisions, image digest, command, resource settings, outcomes, and trace scope. Write stage completion records only after outputs have been flushed successfully. A resumed stage must have the same inputs and configuration hashes.

## 6. Pilot, measurement, and scale

First finish one instance through environment startup, test collection, buggy failure, working pass, matching traced failure, and at least one observed route. Then run the ten-instance engineering pilot across three profiles. Include all listed selectors for small cases and record selection budgets for larger cases.

Measure image pull/storage cost, startup latency, peak memory, test duration, trace duration and size, and accepted routes per instance. Set concurrency from measured memory and CPU use, then process repository batches to reuse cached images. Share immutable images and dependency caches, with isolated task trees, writable caches, and output directories for each concurrent job. Recreate the task state after a crash before retrying. Reuse a verified working-side test result only when source, selector, environment, and configuration hashes match.

Scale first to approximately 100 instances, inspect the stage yields and blockers, and then queue the selected training cohort. A full-cohort inventory can be completed before every case has execution support. The summary should show total inventoried rows, attempted cases and selectors, environment-ready cases, reproduced contrasts, complete observed routes, and mechanisms supported by probes, each with its own denominator and execution cost.

At export, derive the production segment from the private test-based evidence. Require its entry symbols to exist in the original buggy source and record which issue evidence supports the starting point. Keep all cases and selectors of the same mutation in the same split. The actor bundle contains the permitted issue and buggy source, while the constructor artifacts retain patches, working traces, and private verification evidence.
