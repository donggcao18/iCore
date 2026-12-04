"""Generate final BRT candidates from retrieval, then evaluate buggy/fixed code."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess

from scripts.generator.diagnostic_paths import DEFAULT_PATHS, INSTRUCTIONS, diagnostics_for_row, load_diagnostic_paths
from scripts.run_retrieval import (
    ROOT, DEFAULT_OUTPUT, BENCHMARKS, BASE_URL, artifact_paths, benchmark_argument,
    check_json, model_argument, positive_int, preflight, prepare_selection,
    repo_argument, run_module, select_rows,
)
from scripts.utils.patch_utils import prepare_reference_patch


def fingerprint(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def check_code_context(code_path, rows):
    """Validate code records; explicit retrieval misses use no code context."""
    values = json.loads(Path(code_path).read_text(encoding='utf-8'))
    if not isinstance(values, dict):
        raise RuntimeError(f'Missing or invalid code in {code_path}: expected an instance-ID mapping')
    with_code, no_code = [], []
    for row in rows:
        bug_id = row['instance_id']
        if bug_id not in values:
            raise RuntimeError(f'Missing code in {code_path}: {bug_id}')
        value = values[bug_id]
        if value is None or (isinstance(value, dict) and all(node is None for node in value.values())):
            no_code.append(bug_id)
        else:
            with_code.append(row)
    check_json(code_path, with_code, 'code')
    if no_code:
        print(f'Generating BRTs without production-code context for {len(no_code)}/{len(rows)} instances: '
              f'{", ".join(no_code)}. Using the issue and retrieved tests.', flush=True)
    return no_code


def summarize(result_file, rows, samples, no_code=(), excluded=(), *, summary_name='summary.json'):
    results = json.loads(result_file.read_text(encoding='utf-8'))
    successes = reproduced = 0
    for row in rows:
        bug_id = row['instance_id']
        instance_successes = 0
        for sample in range(1, samples + 1):
            name = f'{bug_id}_n{sample}.txt'
            if name not in results.get(bug_id, {}):
                raise RuntimeError(f'Missing evaluation result for {name} in {result_file}')
            result = results[bug_id][name]
            success = isinstance(result, dict) and result.get('success') is True
            instance_successes += success
            print(f'{name}: ' + ('FAIL-TO-PASS' if success else 'NOT REPRODUCED / ERROR'))
        successes += instance_successes
        reproduced += instance_successes > 0
    summary = {
        'instances': len(rows), 'samples_per_instance': samples,
        'candidates': len(rows) * samples, 'fail_to_pass_candidates': successes,
        'reproduced_instances': reproduced,
        'instance_reproduction_rate': reproduced / len(rows) if rows else None,
        'total_selected_instances': len(rows) + len(excluded),
        'no_code_instance_ids': list(no_code),
        'excluded_instance_ids': list(excluded),
    }
    result_file.with_name(summary_name).write_text(json.dumps(summary, indent=2) + '\n', encoding='utf-8')
    print(f'{successes}/{summary["candidates"]} fail-to-pass candidates; '
          f'{reproduced}/{len(rows)} instances reproduced. Results: {result_file}')
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--benchmark', '--dataset', type=benchmark_argument, default='swt-verified')
    parser.add_argument('--model', type=model_argument, required=True)
    parser.add_argument('--repo', type=repo_argument, action='append', required=True)
    parser.add_argument('--exclude-instance', action='append', default=[],
                        help='Omit one instance from generation/evaluation; repeat for several IDs.')
    parser.add_argument('--dataset-csv', type=Path)
    parser.add_argument('--output-root', type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument('--iterations', type=positive_int, default=3,
                        help='Completed retrieval refinements; use related_tests_(iterations+1).json.')
    parser.add_argument('--samples', type=positive_int, default=1)
    parser.add_argument('--diagnostic-paths', '--diagnostic-path', type=Path, nargs='?', const=DEFAULT_PATHS,
                        help='Use revision-matched E2R guidance. With no path, use the bundled Verified routes.')
    parser.add_argument('--temperature', type=float, default=0.7)
    parser.add_argument('--stage', choices=('all', 'generate', 'evaluate'), default='all')
    parser.add_argument('--reevaluate', action='store_true',
                        help='Evaluate existing candidates in separate result and summary files.')
    parser.add_argument('--provider')
    parser.add_argument('--max-tokens', type=positive_int)
    parser.add_argument('--timeout', type=positive_int, default=180, help='LLM request timeout in seconds.')
    parser.add_argument('--test-timeout', type=positive_int, default=60, help='Timeout for each buggy/fixed test run.')
    parser.add_argument('--preflight-only', action='store_true')
    args = parser.parse_args(argv)
    if args.reevaluate and args.stage != 'evaluate':
        parser.error('--reevaluate requires --stage evaluate')
    if not 0 <= args.temperature <= 2:
        parser.error('--temperature must be between 0 and 2')
    benchmark = BENCHMARKS[args.benchmark]
    dataset_csv = args.dataset_csv or ROOT / 'data' / benchmark.folder / 'test.csv'
    selections = {repo: select_rows(dataset_csv, repo, args.benchmark) for repo in dict.fromkeys(args.repo)}
    excluded_ids = set(args.exclude_instance)
    unknown = excluded_ids - {row['instance_id'] for rows in selections.values() for row in rows}
    if unknown:
        parser.error('Excluded IDs are not in the selected repositories: ' + ', '.join(sorted(unknown)))
    template = ROOT / 'data/prompt_templates/prompt_with_code_and_tests.json'
    instructions = template.with_name('prompt_with_code_and_test.txt')
    diagnostic_path = args.diagnostic_paths.resolve() if args.diagnostic_paths else None
    diagnostics = load_diagnostic_paths(diagnostic_path) if diagnostic_path else {}
    plans = []
    # Check every selected repository before spending credits on any generation.
    for repo, source_rows in selections.items():
        rows = [row for row in source_rows if row['instance_id'] not in excluded_ids]
        excluded = [row['instance_id'] for row in source_rows if row['instance_id'] in excluded_ids]
        if excluded:
            print(f'Excluding from BRT generation/evaluation: {", ".join(excluded)}', flush=True)
        paths = artifact_paths(args.output_root, args.benchmark, args.model, repo)
        tests = paths.tests / f'related_tests_{args.iterations + 1}.json'
        no_code = check_code_context(paths.code, rows)
        if rows:
            check_json(tests, rows, 'tests')
        for row in rows:
            prepare_reference_patch(row.get('patch'), row['instance_id'])
        root = paths.category('brt') / f'i{args.iterations}_s{args.samples}'
        manifest = {
            'evaluation_version': 2, 'benchmark': benchmark.folder, 'repo': repo,
            'model': args.model, 'base_url': BASE_URL.get(args.model),
            'provider': args.provider, 'max_tokens': args.max_tokens,
            'samples': args.samples, 'iterations': args.iterations, 'temperature': args.temperature,
            'rows_sha256': hashlib.sha256(json.dumps(source_rows, sort_keys=True).encode()).hexdigest(),
            'code_sha256': fingerprint(paths.code), 'tests_sha256': fingerprint(tests),
            'template_sha256': fingerprint(template), 'instructions_sha256': fingerprint(instructions),
            'no_code_instance_ids': no_code,
            'excluded_instance_ids': excluded,
        }
        if diagnostic_path:
            matched = sum(diagnostics_for_row(diagnostics, row) is not None for row in rows)
            print(f'{repo}: diagnostic guidance for {matched}/{len(rows)} instances', flush=True)
            root = root.with_name(root.name + '_diagnostic')
            manifest.update(diagnostic_paths_sha256=fingerprint(diagnostic_path),
                            diagnostic_instructions_sha256=fingerprint(INSTRUCTIONS))
        manifest_path = root / 'run_config.json'
        if manifest_path.exists():
            previous = json.loads(manifest_path.read_text(encoding='utf-8'))
            # Restore previously excluded IDs without discarding completed
            # candidates/results for unchanged instances and model settings.
            previous.pop('skipped_no_code_instance_ids', None)
            # Explicit selection changes may reuse completed samples. These
            # metadata fields describe current selection, not prompt content.
            for key in ('no_code_instance_ids', 'excluded_instance_ids'):
                previous[key] = manifest[key]
            if previous != manifest:
                raise RuntimeError(f'BRT configuration/context changed for {repo}; use a separate --output-root.')
        plans.append((paths, rows, tests, root, manifest, no_code, excluded))
        print(f'{repo}: {len(rows)} instances, {args.samples} candidate(s) each; context: {tests}', flush=True)
    active_rows = [row for _, rows, _, _, _, _, _ in plans for row in rows]
    if active_rows:
        preflight(active_rows, args.model)
    if args.preflight_only:
        print('BRT preflight passed; no generation or evaluation was run.')
        return
    evaluation_suffix = '_reevaluated' if args.reevaluate else ''
    summary_name = f'summary{evaluation_suffix}.json'
    for paths, rows, tests, root, manifest, no_code, excluded in plans:
        root.mkdir(parents=True, exist_ok=True)
        (root / 'run_config.json').write_text(json.dumps(manifest, indent=2) + '\n', encoding='utf-8')
        results = root / f'execution_results{evaluation_suffix}.json'
        if not rows:
            if not results.exists():
                results.write_text('{}\n', encoding='utf-8')
            summarize(results, rows, args.samples, no_code, excluded, summary_name=summary_name)
            continue
        selected_csv, env = prepare_selection(root / 'selections', rows)
        for name, value in (('ICORE_LLM_PROVIDER', args.provider), ('ICORE_LLM_MAX_TOKENS', args.max_tokens),
                            ('ICORE_LLM_TIMEOUT', args.timeout), ('ICORE_TEST_TIMEOUT', args.test_timeout)):
            env.pop(name, None)
            if value is not None:
                env[name] = str(value)
        generated = root / 'generated_tests'
        if args.stage in ('all', 'generate'):
            diagnostic_args = ('--diagnostic-paths', diagnostic_path) if diagnostic_path else ()
            run_module('scripts.generator.llm_query',
                       '--dataset_csv', selected_csv, '--model', args.model,
                       '--exp_name', 'brt', '--query_time', args.samples, '--temperature', args.temperature,
                       '--context_code_path', paths.code, '--context_test_path', tests,
                       '--template_file', template, '--out_dir', generated,
                       '--save_prompt', '--prompt_dir', root / 'prompts', *diagnostic_args, env=env)
        for row in rows:
            for sample in range(1, args.samples + 1):
                candidate = generated / f'{row["instance_id"]}_n{sample}.txt'
                if not candidate.is_file() or not candidate.stat().st_size:
                    raise RuntimeError(f'Missing or empty candidate: {candidate}')
        if args.stage in ('all', 'evaluate'):
            run_module('scripts.libro.postprocess_swe',
                       '--dataset_csv', selected_csv, '--gen_test_dir', generated,
                       '--model', args.model, '--exp_name', 'brt', '--samples', args.samples,
                       '--injection_path', tests, '--result_file', results, env=env)
            summarize(results, rows, args.samples, no_code, excluded, summary_name=summary_name)
        print(f'{paths.repo}: BRT {args.stage} complete. Outputs: {root}', flush=True)


def cli():
    try:
        main()
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        raise SystemExit(str(exc)) from exc


if __name__ == '__main__':
    cli()
