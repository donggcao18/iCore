"""Map known buggy endpoints to fixed symbols and recover their executed routes."""

from __future__ import annotations

from collections import defaultdict
from functools import lru_cache

from research.diagnostic_path.verified_execution.paths import invocation_chain
from research.E2R.path_evidence import (
    SourceLocations, call_reference, normalize_trace_path, read_events, repository_path, symbol_hit,
)


def extract_fixed_routes(tree, calls_path, selector, base_targets, scope):
    @lru_cache(maxsize=None)
    def source(file):
        try:
            path = (tree / repository_path(file)).resolve()
            path.relative_to(tree.resolve())
            return SourceLocations(path.read_bytes())
        except (OSError, SyntaxError, ValueError):
            return None

    @lru_cache(maxsize=None)
    def qualified_symbol(file, function, line):
        parsed = source(file)
        names = function.replace(".<locals>.", ".")
        matches = [entry["symbol"] for entry in parsed.symbols
                   if entry["start_line"] <= line <= entry["definition_line"]
                   and names in (entry["name"], entry["symbol"])] if parsed else []
        return matches[0] if len(matches) == 1 else function

    calls = {call["id"]: call for call in read_events(calls_path) if call["selector"] == selector}
    by_file = defaultdict(list)
    for call in calls.values():
        by_file[normalize_trace_path(call["file"])].append(call)
    limited = (not scope or scope["truncated"] or scope["hook_replaced"]
               or scope["external_execution_indicators"] or "call" not in scope["phases"])
    routes = {}

    def route_for(hit):
        if hit["id"] not in routes:
            chain = invocation_chain(calls, hit)
            first = chain[0]
            anchor = "test" if first["test_entry"] else "fixture" if first["fixture_entry"] else "phase"
            frames = [
                {**call_reference(call), "symbol": qualified_symbol(call["file"], call["function"], call["line"])}
                for call in chain
            ]
            frames[0].update(caller_invocation_id=None, caller_line=None, unrecorded_frames=0)
            routes[hit["id"]] = {
                "id": hit["id"], "anchor": anchor, "phase": hit["phase"], "frames": frames,
                "status": ("observed" if anchor != "phase" and all(call["direct_parent"] for call in chain[1:])
                           else "partial"),
            }
        return routes[hit["id"]]

    targets = []
    for candidate in base_targets:
        target = {**candidate, "endpoints": []}
        targets.append(target)
        if candidate["resolution"] not in {"resolved", "multiple_locations"}:
            target["status"] = "unresolved_base"
            continue
        for base in candidate["matches"]:
            file = base["file"]
            parsed = source(file)
            endpoint = {"base": base, "fixed": None, "route_ids": []}
            target["endpoints"].append(endpoint)
            if "assignment" in base:
                lines = [line for name, line in parsed.assignments if name == base["assignment"]] if parsed else []
                if len(lines) == 1:
                    endpoint["fixed"] = {"file": file, "symbol": base["assignment"], "definition_line": lines[0]}
                    endpoint["status"] = "outside_entry_scope"
                else:
                    endpoint["status"] = "ambiguous_fixed" if lines else "unresolved_fixed"
                continue
            matches = [entry for entry in parsed.symbols
                       if entry["symbol"] == base["symbol"] and entry["kind"] == base["kind"]] if parsed else []
            if len(matches) != 1:
                endpoint["status"] = "ambiguous_fixed" if matches else "unresolved_fixed"
                continue
            fixed = {**matches[0], "file": file}
            endpoint["fixed"] = fixed
            hits = [route_for(call) for call in by_file[normalize_trace_path(file)] if symbol_hit(call, fixed)]
            endpoint["route_ids"] = [route["id"] for route in hits]
            if hits:
                endpoint["status"] = "observed" if any(route["status"] == "observed" for route in hits) else "partial"
            else:
                endpoint["status"] = "inconclusive" if limited else "unreached"
        statuses = {endpoint["status"] for endpoint in target["endpoints"]}
        target["status"] = next(iter(statuses)) if len(statuses) == 1 else "partial"

    statuses = {target["status"] for target in targets}
    status = next(iter(statuses)) if len(statuses) == 1 else "partial"
    return {"status": status, "targets": targets, "routes": sorted(routes.values(), key=lambda route: route["id"])}


def fixed_case_markdown(reference):
    lines = [f'## {reference["instance_id"]}', "", f'Entry test is `{reference["selector"]}`.',
             "", f'Fixed test outcome is `{reference["test_outcome"]}`.']
    if reference.get("blocker"):
        lines += ["", f'Blocked during {reference["blocker"]["stage"]}. {reference["blocker"]["error"]}']
    scope = reference.get("trace_scope")
    if scope:
        limits = [name for name in ("truncated", "hook_replaced") if scope[name]]
        limits.extend(scope["external_execution_indicators"])
        if limits:
            lines += ["", f'Additional trace limits include {", ".join(limits)}.']
    routes = {route["id"]: route for route in reference.get("routes", [])}
    for target in reference.get("targets", []):
        lines += ["", f'### {target["source"]["symbol"]}', "", f'Candidate status is `{target["status"]}`.']
        for endpoint in target["endpoints"]:
            definition = endpoint["fixed"] or endpoint["base"]
            symbol = definition.get("assignment", definition["symbol"])
            lines += ["", (f'`{definition["file"]}:{definition["definition_line"]}` `{symbol}` '
                           f'has status `{endpoint["status"]}`.')]
            distinct = {}
            for identifier in endpoint["route_ids"]:
                route = routes[identifier]
                frames = route["frames"]
                key = (route["anchor"], route["phase"], tuple(
                    (f["file"], f["definition_line"], f["symbol"], f["caller_line"], f["unrecorded_frames"])
                    for f in frames
                ))
                distinct.setdefault(key, []).append(identifier)
            for (anchor, phase, frames), identifiers in distinct.items():
                lines += ["", f'{len(identifiers)} invocation(s) from the {anchor} anchor during {phase}.',
                          "", "```text"]
                for file, definition_line, name, caller_line, gap in frames:
                    prefix = "" if caller_line is None else f"  line {caller_line} -> "
                    suffix = f" [{gap} unrecorded frame(s)]" if gap else ""
                    lines.append(f"{prefix}{file}:{definition_line} {name}{suffix}")
                lines.append("```")
    return "\n".join(lines)
