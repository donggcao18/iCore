"""Resolve proposed source locations and align them to individual trace routes."""

from __future__ import annotations

import ast
from collections import defaultdict
import json
import os
from pathlib import Path, PurePosixPath

from research.diagnostic_path.verified_execution.paths import invocation_chain


def repository_path(value):
    if not isinstance(value, str):
        raise ValueError(f"Expected a repository-relative source path: {value!r}")
    path = PurePosixPath(value.replace("\\", "/"))
    if path.is_absolute() or ":" in value or ".." in path.parts or not path.parts:
        raise ValueError(f"Expected a repository-relative source path: {value!r}")
    return path.as_posix()


class SourceLocations(ast.NodeVisitor):
    def __init__(self, source):
        self.symbols = [{
            "symbol": "<module>", "name": "<module>", "kind": "module",
            "definition_line": 1, "header_end": 0, "start_line": 1,
            "end_line": max(1, len(source.splitlines())),
        }]
        self.scope = []
        self.assignments = []
        self.visit(ast.parse(source))

    def visit_definition(self, node):
        start = min((dec.lineno for dec in node.decorator_list), default=node.lineno)
        self.scope.append(node.name)
        self.symbols.append({
            "symbol": ".".join(self.scope), "name": node.name,
            "kind": "class" if isinstance(node, ast.ClassDef) else "function",
            "definition_line": node.lineno, "header_end": max(node.lineno, node.body[0].lineno - 1),
            "start_line": start, "end_line": node.end_lineno,
        })
        self.generic_visit(node)
        self.scope.pop()

    visit_FunctionDef = visit_AsyncFunctionDef = visit_ClassDef = visit_definition

    def visit_Assign(self, node):
        if not self.scope:
            self.assignments.extend((item.id, node.lineno) for item in node.targets
                                    if isinstance(item, ast.Name))
        self.generic_visit(node)

    def visit_AnnAssign(self, node):
        if not self.scope and isinstance(node.target, ast.Name):
            self.assignments.append((node.target.id, node.lineno))
        self.generic_visit(node)


def resolve_locations(tree: Path, proposed, candidates):
    sources = {}

    def source(path):
        if path not in sources:
            try:
                (tree / path).resolve().relative_to(tree.resolve())
                sources[path] = SourceLocations((tree / path).read_bytes())
            except (OSError, SyntaxError, ValueError):
                sources[path] = None
        return sources[path]

    def resolve(location, *, candidate):
        path = repository_path(location["path"])
        symbol = location["symbol"].replace("::", ".")
        start = location["start_line"] if candidate else location["line"]
        end = location["end_line"] if candidate else start
        label = symbol.replace(" and ", " ").split() if candidate else [symbol]
        if candidate and " and " not in symbol:
            label = label[:1]
        parsed = source(path)
        matches = []
        if parsed:
            for entry in parsed.symbols:
                if not set(label).intersection((entry["symbol"], entry["name"])):
                    continue
                if start > entry["end_line"] or end < entry["start_line"]:
                    continue
                statement = max(start, entry["header_end"] + 1) if (
                    start > entry["header_end"] or entry["kind"] == "module"
                ) else None
                matches.append({
                    **entry, "file": path,
                    "statement_range": [statement, min(end, entry["end_line"])]
                    if statement is not None else None,
                })
            if candidate:
                for name, line in parsed.assignments:
                    if name in label and start <= line <= end:
                        matches.append({
                            **parsed.symbols[0], "file": path, "assignment": name,
                            "statement_range": [line, line],
                        })
        status = "resolved" if matches else "unresolved"
        if len(matches) > 1:
            status = "multiple_locations" if candidate and " and " in symbol else "ambiguous"
        return {"source": location, "resolution": status, "matches": matches}

    steps = [resolve(location, candidate=False) for location in proposed["steps"]]
    targets = [
        {"id": f"candidate-{index}", **resolve(location, candidate=True)}
        for index, location in enumerate(candidates, 1)
    ]
    return steps, targets


def line_probes(steps, targets):
    requested = defaultdict(set)
    for location in [*steps, *targets]:
        for match in location["matches"]:
            bounds = match["statement_range"]
            if bounds:
                requested[match["file"]].update(range(bounds[0], bounds[1] + 1))
        link = location["source"].get("link_from_previous")
        if link:
            requested[repository_path(link["path"])].add(link["line"])
    return requested


def read_events(path):
    if not path.exists():
        return []
    events = []
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            # A killed process may leave an unfinished final record.
            if line.endswith("\n"):
                events.append(json.loads(line))
    return events


def call_reference(call):
    return {
        "invocation_id": call["id"], "event_order": call["event_order"],
        "file": call["file"], "function": call["function"],
        "definition_line": call["line"], "caller_invocation_id": call["parent"],
        "caller_line": call["caller_line"], "unrecorded_frames": call["unrecorded_frames"],
    }


def normalize_trace_path(path):
    return path.casefold() if os.name == "nt" else path


def symbol_hit(call, match):
    # Before Python 3.11 a code object exposes only the unqualified name.
    symbol = call["function"].replace(".<locals>.", ".")
    return (
        normalize_trace_path(call["file"]) == normalize_trace_path(match["file"])
        and match["start_line"] <= call["line"] <= match["definition_line"]
        and symbol in (match["name"], match["symbol"])
    )


def matching_probes(call, match, probes):
    bounds = match["statement_range"]
    if bounds is None:
        return []
    return [event["id"] for event in probes[call["id"]]
            if bounds[0] <= event["line"] <= bounds[1]]


def align(chain, anchor, related, steps):
    """Align a contiguous prefix to one chain, retaining all frame IDs."""
    frontier = {-1: []}
    for index, step in enumerate(steps):
        link = step["source"]["link_from_previous"]
        options = [position for position in range(len(chain))
                   if index in related[chain[position]["id"]]]
        extensions = {}
        reason = "step_not_observed"
        for previous, prefix in frontier.items():
            for position in options:
                if position <= previous or position in extensions:
                    continue
                if index == 0:
                    if position != 0 or anchor == "phase":
                        reason = "entry_anchor_not_observed"
                        continue
                    edge = None
                else:
                    segment = chain[previous + 1:position + 1]
                    parent = chain[previous]
                    if not link:
                        reason = "missing_proposed_link"
                        break
                    if (normalize_trace_path(parent["file"]) != normalize_trace_path(repository_path(link["path"]))
                            or segment[0]["caller_line"] != link["line"]):
                        reason = "proposed_call_site_not_observed"
                        continue
                    if any(not frame["direct_parent"] for frame in segment):
                        reason = "unrecorded_frames_between_steps"
                        continue
                    edge = {
                        "kind": "direct_call" if len(segment) == 1 else "recorded_intermediate_calls",
                        "caller_id": parent["id"], "caller_file": parent["file"],
                        "caller_line": segment[0]["caller_line"],
                        "intermediate_calls": [{key: frame[key] for key in ("id", "file", "function")}
                                               for frame in segment[:-1]],
                    }
                extensions[position] = [*prefix, {
                    "step": index + 1, "route_index": position,
                    "invocation_id": chain[position]["id"], "call_evidence": edge,
                    "probe_ids": related[chain[position]["id"]][index],
                }]
        if not extensions:
            return {
                "verified_prefix": next(iter(frontier.values())),
                "first_unsupported_link": {"from_step": index or None, "to_step": index + 1,
                                           "reason": reason, "source_hypothesis": link},
            }
        frontier = extensions
    return {"verified_prefix": frontier.get(len(chain) - 1, next(iter(frontier.values()))),
            "first_unsupported_link": None}


def evaluate_path(calls_path, probes_path, selector, steps, targets, scope, trace_outcome):
    calls = {call["id"]: call for call in read_events(calls_path) if call["selector"] == selector}
    probes = defaultdict(list)
    for probe in read_events(probes_path):
        if probe["kind"] == "line" and probe["selector"] == selector:
            probes[probe["invocation_id"]].append(probe)
    related = defaultdict(dict)
    step_matches = defaultdict(list)
    target_matches = defaultdict(list)
    for index, step in enumerate(steps):
        if step["resolution"] == "resolved":
            match = step["matches"][0]
            step_matches[normalize_trace_path(match["file"])].append((index, match))
    for target in targets:
        target["entry_invocations"] = []
        target["hits"] = []
        if target["resolution"] in {"resolved", "multiple_locations"}:
            for match in target["matches"]:
                target_matches[normalize_trace_path(match["file"])].append((target, match))
    hits = set()
    for call in calls.values():
        file = normalize_trace_path(call["file"])
        for index, match in step_matches[file]:
            if symbol_hit(call, match):
                evidence = matching_probes(call, match, probes)
                if evidence or match["statement_range"] is None:
                    related[call["id"]][index] = evidence
        for target, match in target_matches[file]:
            if symbol_hit(call, match):
                if not target["entry_invocations"] or target["entry_invocations"][-1] != call["id"]:
                    target["entry_invocations"].append(call["id"])
                evidence = matching_probes(call, match, probes)
                if evidence or match["statement_range"] is None:
                    hits.add(call["id"])
                    target["hits"].append({
                        "invocation_id": call["id"], "symbol": match["symbol"],
                        "level": "statement" if evidence else "symbol", "probe_ids": evidence,
                        "route_id": f"route-{call['id']}",
                    })
    routes = []
    best = []
    for call_id in sorted(hits | related.keys()):
        chain = invocation_chain(calls, calls[call_id])
        entry = chain[0]
        anchor = "test" if entry["test_entry"] else "fixture" if entry["fixture_entry"] else "phase"
        route = {
            "id": f"route-{call_id}", "phase": chain[-1]["phase"], "anchor": anchor,
            "invocation_ids": [frame["id"] for frame in chain],
            "gaps": [{"invocation_id": frame["id"], "frames": frame["unrecorded_frames"]}
                     for frame in chain[1:] if frame["unrecorded_frames"]],
            **align(chain, anchor, related, steps),
        }
        if call_id in hits:
            routes.append(route)
        best.append((len(route["verified_prefix"]), call_id in hits, call_id, route))
    best.sort(key=lambda entry: (entry[0], entry[1], -entry[2]), reverse=True)
    best_routes = [entry[3] for entry in best[:10]]
    prefix = best_routes[0]["verified_prefix"] if best_routes else []
    unsupported = (best_routes[0]["first_unsupported_link"] if best_routes else
                   {"from_step": None, "to_step": 1, "reason": "entry_anchor_not_observed"} if steps else None)
    limitations = []
    if trace_outcome not in {"failed", "setup_failed", "teardown_failed"}:
        limitations.append(f"traced_base_{trace_outcome}")
    if not scope:
        limitations.append("missing_trace_metadata")
    else:
        limitations.extend(name for name in ("truncated", "probes_truncated", "hook_replaced") if scope[name])
        limitations.extend(scope["external_execution_indicators"])
        if "call" not in scope["phases"]:
            limitations.append("no_call_phase")
    if any(target["resolution"] in {"unresolved", "ambiguous"} for target in targets):
        limitations.append("unresolved_candidate_locations")

    failing_trace = trace_outcome in {"failed", "setup_failed", "teardown_failed"}
    if not failing_trace:
        status = "inconclusive"
    elif steps and any(len(route["verified_prefix"]) == len(steps)
                       and route["verified_prefix"][-1]["invocation_id"] == route["invocation_ids"][-1]
                       for route in routes):
        status = "observed"
    elif hits:
        status = "partial"
    else:
        status = "inconclusive" if limitations else "unreached"
    if status != "observed" and steps and not unsupported:
        unsupported = {"from_step": len(steps), "to_step": None,
                       "reason": "no_verified_link_to_a_candidate"}
    for target in targets:
        if target["hits"] and failing_trace:
            target["status"] = "observed"
        elif target["entry_invocations"] and failing_trace:
            target["status"] = "symbol_only"
        else:
            target["status"] = "inconclusive" if limitations else "unreached"
    anchors = [call for call in calls.values() if call["test_entry"] or call["fixture_entry"]]
    return {
        "status": status, "limitations": limitations, "resolved_steps": steps, "targets": targets,
        "routes": routes, "best_matching_routes": best_routes, "verified_prefix": prefix,
        "first_unsupported_link": unsupported,
        "latest_anchor": anchors[-1] if anchors else None,
        "source_hypotheses": [step["source"]["link_from_previous"] for step in steps
                              if step["source"]["link_from_previous"]],
        "failure_phase_anchors": {phase: next((call for call in reversed(anchors)
                                               if call["phase"] == phase), None)
                                  for phase in ("setup", "call", "teardown")},
    }
