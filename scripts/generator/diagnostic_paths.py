"""Read revision-pinned production routes for diagnostic-guided BRT generation."""

import json
from pathlib import Path
import re


ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PATHS = ROOT / 'data/swt-bench-verified/diagnostic_generation_paths.jsonl'
INSTRUCTIONS = ROOT / 'data/prompt_templates/prompt_diagnostic_path.txt'
PRODUCTION_PREFIXES = {'pylint-dev/pylint': ('pylint/',),
                       'pytest-dev/pytest': ('src/_pytest/', 'src/pytest/')}


def production_path(repo, path):
    return (isinstance(path, str) and path.startswith(PRODUCTION_PREFIXES.get(repo, ()))
            and path.endswith('.py') and not path.startswith('pylint/testutils/') and '\\' not in path
            and all(part not in ('', '.', '..') for part in path.split('/')))


def load_diagnostic_paths(path):
    records = {}
    with Path(path).open(encoding='utf-8') as handle:
        for number, raw in enumerate(handle, 1):
            if not raw.strip():
                continue
            try:
                record = json.loads(raw)
                instance = record['instance_id']
                if (set(record) != {'instance_id', 'repo', 'base_commit', 'routes'}
                        or not re.fullmatch(r'[\w-]+', instance) or instance in records
                        or record['repo'] not in PRODUCTION_PREFIXES
                        or not re.fullmatch(r'[0-9a-f]{40}', record['base_commit'])
                        or not isinstance(record['routes'], list) or not record['routes']):
                    raise ValueError('invalid or duplicate instance record')
                for route in record['routes']:
                    if (set(route) != {'proposal_status', 'path_evidence', 'mechanism_evidence', 'steps'}
                            or route['proposal_status'] not in (None, 'connected', 'partial', 'unresolved')
                            or route['path_evidence'] not in ('agent_proposal', 'observed', 'partial',
                                                               'unreached', 'inconclusive')
                            or route['mechanism_evidence'] not in ('supported', 'reachability_only', 'unresolved')
                            or not isinstance(route['steps'], list) or not route['steps']):
                        raise ValueError('invalid route')
                    for index, step in enumerate(route['steps']):
                        link = step['incoming']
                        if (set(step) != {'path', 'symbol', 'line', 'incoming', 'in_verified_prefix'}
                                or not production_path(record['repo'], step['path'])
                                or not re.fullmatch(r'[\w.<>]+', step['symbol'])
                                or type(step['line']) is not int or step['line'] < 1
                                or type(step['in_verified_prefix']) not in (bool, type(None))):
                            raise ValueError('invalid production step')
                        if link is not None and (index == 0 or set(link) != {'kind', 'path', 'line'}
                                or link['kind'] not in ('source', 'focused_probe')
                                or not production_path(record['repo'], link['path'])
                                or type(link['line']) is not int or link['line'] < 1):
                            raise ValueError('invalid production link')
                records[instance] = record
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError(f'{path}:{number}: {exc}') from exc
    if not records:
        raise ValueError(f'{path}: no diagnostic path records')
    return records


def diagnostics_for_row(records, row):
    record = records.get(row['instance_id'])
    if record is None:
        return None
    if record['repo'] != row.get('repo') or record['base_commit'] != str(row.get('base_commit')).lower():
        raise ValueError(f'{row["instance_id"]}: diagnostic path repository or base commit does not match the dataset')
    return record['routes']
