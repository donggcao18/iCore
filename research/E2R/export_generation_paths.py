"""Project the saved E2R witnesses to production-only BRT prompt context."""

import argparse
import csv
import hashlib
import json
from pathlib import Path

from research.E2R.verify_path import DEFAULT_CSV, RUNS, resolve_input
from research.E2R.verifier_execution import read_json, selectors
from scripts.generator.diagnostic_paths import DEFAULT_PATHS, production_path


def production_route(repo, steps, status, path_evidence, mechanism_evidence, verified_steps=None):
    projected = []
    previous_in_production = False
    for number, step in enumerate(steps, 1):
        in_production = production_path(repo, step['path'])
        if in_production:
            link = step['link_from_previous']
            incoming = None
            if previous_in_production and link and production_path(repo, link['path']):
                kind = 'focused_probe' if link['kind'] == 'runtime' else 'source'
                incoming = dict(kind=kind, path=link['path'], line=link['line'])
            projected.append(dict(path=step['path'], symbol=step['symbol'], line=step['line'], incoming=incoming,
                                  in_verified_prefix=None if verified_steps is None else number in verified_steps))
        previous_in_production = in_production
    return dict(proposal_status=status, path_evidence=path_evidence,
                mechanism_evidence=mechanism_evidence, steps=projected)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--csv', type=Path, default=DEFAULT_CSV)
    parser.add_argument('--pylint-verification', type=Path, default=RUNS / 'pylint-verification-final')
    parser.add_argument('--pytest-cases', type=Path, default=RUNS / 'agent-pytest')
    parser.add_argument('--output', type=Path, default=DEFAULT_PATHS)
    args = parser.parse_args(argv)
    csv.field_size_limit(16 * 1024 * 1024)
    with args.csv.open(encoding='utf-8-sig', newline='') as handle:
        rows = sorted(csv.DictReader(handle), key=lambda row: row['instance_id'])
    records = []
    for row in rows:
        repo, instance = row['repo'], row['instance_id']
        if repo not in ('pylint-dev/pylint', 'pytest-dev/pytest'):
            continue
        routes = []
        for number, selector in enumerate(selectors(row), 1):
            if repo == 'pylint-dev/pylint':
                folder = args.pylint_verification / instance / f'test-{number:03}'
                run, result = (read_json(folder / name) for name in ('run.json', 'verification.json'))
                if (any(run[key] != row[key] for key in ('repo', 'instance_id', 'base_commit'))
                        or run['selector'] != selector or result['selector'] != selector
                        or result['instance_id'] != instance or run['sha256']['test_patch']
                        != hashlib.sha256(row['test_patch'].encode('utf-8')).hexdigest()):
                    raise ValueError(f'Stale Pylint verification for {instance} test {number}')
                steps = [step['source'] for step in result['path']['resolved_steps']]
                verified_steps = {step['step'] for step in result['path']['verified_prefix']}
                route = production_route(repo, steps, None,
                                         result['path']['status'], result['mechanism']['status'], verified_steps)
            else:
                folder = args.pytest_cases / instance / f'test-{number:03}'
                _, _, proposal, _ = resolve_input(folder, row, selector)
                route = production_route(repo, proposal['steps'], proposal['status'], 'agent_proposal', 'unresolved')
            if route['steps'] and route not in routes:
                routes.append(route)
        if routes:
            records.append(dict(repo=repo, instance_id=instance, base_commit=row['base_commit'], routes=routes))
    args.output.write_text(''.join(json.dumps(record) + '\n' for record in records), encoding='utf-8', newline='\n')
    print(f'Exported {len(records)} instance records to {args.output}')


if __name__ == '__main__':
    main()
