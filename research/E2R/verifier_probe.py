"""Run inside the historical interpreter and write exact-selector evidence."""

from collections import deque
import json
import os
from pathlib import Path
import platform
import re
import sys
import sysconfig


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def relative(path, root):
    if str(path).startswith("<"):
        return None
    try:
        return Path(path).resolve().relative_to(root).as_posix()
    except (OSError, ValueError):
        return None


def main():
    config = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    destination = Path(config["destination"])
    root = Path.cwd().resolve()
    # Relative paths used by historical pytest configurations must be resolved
    # against the checkout, even if the test later changes its working directory.
    sys.path[:0] = [str(root / "src"), str(root / "lib"), str(root)]
    sys.path.extend(config["plugin_paths"])

    environment = {
        "executable": sys.executable, "python_version": sys.version, "os": platform.platform(),
        "cwd": str(root), "prefix": sys.prefix, "origins": {},
        "flags": {"disable_plugin_autoload": bool(os.environ.get("PYTEST_DISABLE_PLUGIN_AUTOLOAD")),
                  "user_site": not sys.flags.no_user_site},
    }
    try:
        from importlib.metadata import distributions
        import importlib

        environment["dependencies"] = dict(sorted(
            (dist.metadata["Name"], dist.version) for dist in distributions()
            if dist.metadata["Name"]
        ))
        for name in dict.fromkeys((config["project"], "pytest", "_pytest")):
            module = importlib.import_module(name)
            environment["origins"][name] = str(Path(module.__file__).resolve())
            if name == "pytest":
                environment["pytest_version"] = module.__version__
        origins = environment["origins"]
        if not relative(origins[config["project"]], root):
            raise RuntimeError("Project import did not come from the checkout")
        if config["project"] == "pytest":
            if not relative(origins["_pytest"], root):
                raise RuntimeError("_pytest import did not come from the checkout")
        else:
            paths = sysconfig.get_paths()
            package_roots = {Path(paths[name]).resolve() for name in ("purelib", "platlib")}
            pytest_root = Path(origins["pytest"]).parent.parent
            if (pytest_root not in package_roots
                    or Path(origins["_pytest"]).parent.parent != pytest_root):
                raise RuntimeError("pytest and _pytest must come from the selected environment")
    except Exception as exc:
        environment["error"] = "{}: {}".format(type(exc).__name__, exc)
        raise
    finally:
        write_json(destination / "environment.json", environment)

    import pytest
    import icore_brt_probe
    from trace_plugin import Recorder

    recorder = None

    class Evidence:
        def __init__(self):
            self.failures = []

        @pytest.hookimpl(tryfirst=True)
        def pytest_runtestloop(self, session):
            # Collection hooks have finished changing session.items at this point.
            actual = [item.nodeid for item in session.items]
            if actual != [config["selector"]]:
                raise pytest.UsageError("Expected exactly one matching node ID. Collected: "
                                        + repr(actual))

        @pytest.hookimpl(hookwrapper=True)
        def pytest_runtest_makereport(self, item, call):
            outcome = yield
            report = outcome.get_result()
            if not report.failed or call.excinfo is None:
                return
            excinfo = call.excinfo
            frames = [
                {
                    "file": relative(entry.path, root) or str(entry.path),
                    "in_checkout": relative(entry.path, root) is not None,
                    "line": entry.lineno + 1,
                    "function": entry.name,
                }
                for entry in excinfo.traceback
            ]
            location = next((frame for frame in reversed(frames) if frame["in_checkout"]),
                            frames[-1] if frames else None)
            failure = {
                "selector": item.nodeid, "phase": call.when,
                "exception": excinfo.type.__module__ + "." + excinfo.type.__qualname__,
                "location": location, "leaf": frames[-1] if frames else None,
                "message": str(excinfo.value),
            }
            if recorder and recorder.capture_failure:
                failure["trace_frames"] = recorder.failure_frames(excinfo.value)
            self.failures.append(failure)

        def pytest_sessionfinish(self, session):
            manager = session.config.pluginmanager
            versions = {dist.project_name: dist.version for _, dist in manager.list_plugin_distinfo()}
            write_json(destination / "details.json", {
                "failures": self.failures,
                "config": str(session.config.inifile) if session.config.inifile else None,
                "rootdir": str(session.config.rootdir),
                "plugins": sorted(name for name, plugin in manager.list_name_plugin()
                                  if plugin is not None and not name.isdecimal()),
                "plugin_distributions": versions,
            })

    class LineRecorder(Recorder):
        def __init__(self):
            self.calls_path = destination.parent / "calls.jsonl"
            super().__init__(str(root), str(self.calls_path), config["max_calls"])
            self.sequence = 0
            self.phases = []
            self.scope_limits = set()
            self.recording = False
            self.line_count = 0
            self.lines_truncated = False
            self.target_lines = {
                os.path.normcase(str(root / path)): set(lines)
                for path, lines in config["lines"].items()
            }
            self.pilot = config["pilot"]
            self.capture_failure = config.get("capture_failure", False)
            self.exceptions = deque(maxlen=256)
            self.path_invocations = {}
            self.native_calls = set()
            self.hook_replaced = False
            sys.addaudithook(self.audit)

        def audit(self, event, args):
            if self.recording and event in {
                "subprocess.Popen", "_winapi.CreateProcess", "os.fork", "os.forkpty",
                "os.posix_spawn", "os.exec", "os.system", "os.spawn",
            }:
                self.scope_limits.add(event)

        def emit(self, kind, frame, **values):
            if self.line_count >= config["max_calls"]:
                self.lines_truncated = True
                return
            self.sequence += 1
            self.line_count += 1
            record = dict(
                id=self.line_count, event_order=self.sequence, kind=kind,
                invocation_id=self.active.get(id(frame)), line=frame.f_lineno,
                file=relative(frame.f_code.co_filename, root), phase=self.phase,
                selector=self.selector, **values,
            )
            self.probes.write(json.dumps(record) + "\n")

        def record_call(self, frame, record):
            if id(frame.f_back) in self.native_calls:
                record["direct_parent"] = False
                record["unrecorded_frames"] += 1
                record["native_caller"] = True
            self.sequence += 1
            record["event_order"] = self.sequence
            super().record_call(frame, record)
            if (self.pilot and record["file"] == self.pilot["target_file"]
                    and record["line"] == self.pilot["target_definition"]):
                self.path_invocations[id(frame)] = id(sys.path)
                self.emit("pilot_path_before", frame, path=list(sys.path), list_id=id(sys.path))

        def profile(self, frame, event, arg):
            if event == "return" and id(frame) in self.path_invocations:
                original_id = self.path_invocations.pop(id(frame))
                self.emit("pilot_path_after", frame, path=list(sys.path), list_id=id(sys.path),
                          same_list=original_id == id(sys.path))
            elif event == "c_call":
                self.native_calls.add(id(frame))
                if (getattr(arg, "__module__", None) == "_thread"
                        and getattr(arg, "__name__", "").startswith("start")):
                    self.scope_limits.add("another_thread_started")
            elif event in {"c_return", "c_exception"}:
                self.native_calls.discard(id(frame))
            super().profile(frame, event, arg)

        def line_trace(self, frame, event, arg):
            name = frame.f_code.co_filename
            filename = self.line_files.get(name)
            if filename is None:
                filename = os.path.normcase(os.path.realpath(name))
                self.line_files[name] = filename
            if event == "call":
                frame.f_trace_lines = filename in self.target_lines
                if not frame.f_trace_lines and not (self.capture_failure and not name.startswith("<")
                                                     and filename.startswith(self.root)):
                    return None
            invocation_id = self.active.get(id(frame))
            if invocation_id is None:
                return self.line_trace
            if event == "exception" and self.capture_failure:
                self.sequence += 1
                # Match the live frame and exception objects in pytest's report.
                self.exceptions.append((frame, arg[1], frame.f_lineno, invocation_id, self.sequence))
            elif event == "line" and frame.f_lineno in self.target_lines.get(filename, ()):
                self.emit("line", frame)
                if (self.pilot and filename == self.pilot_file
                        and frame.f_lineno == self.pilot["assertion_line"]):
                    expected = frame.f_locals.get("paths")
                    if isinstance(expected, list):
                        self.emit("pilot_assertion_input", frame, path=list(sys.path),
                                  expected=list(expected), list_id=id(sys.path))
            return self.line_trace

        def failure_frames(self, exception):
            events = {(id(frame), line): (invocation_id, order)
                      for frame, value, line, invocation_id, order in self.exceptions
                      if value is exception}
            traceback = exception.__traceback__
            result = []
            while traceback is not None:
                frame = traceback.tb_frame
                line = traceback.tb_lineno
                match = events.get((id(frame), line))
                if match:
                    result.append({"invocation_id": match[0], "event_order": match[1], "line": line})
                traceback = traceback.tb_next
            return result

        def trace(self, item, phase):
            import threading

            self.phases.append(phase)
            self.thread_id = threading.get_ident()
            self.line_files = {}
            self.exceptions.clear()
            if self.pilot:
                self.pilot_file = os.path.normcase(str(root / self.pilot["assertion_file"]))
            if threading.active_count() > 1:
                self.scope_limits.add("other_threads_present")
            previous_trace = sys.gettrace()
            previous_profile = sys.getprofile()
            if previous_trace or previous_profile:
                self.scope_limits.add("existing_instrumentation")
            with (destination.parent / "probes.jsonl").open("a", encoding="utf-8") as self.probes:
                phase_hook = super().trace(item, phase)
                next(phase_hook)
                self.recording = True
                use_trace = self.target_lines or self.capture_failure
                if use_trace:
                    sys.settrace(self.line_trace)
                try:
                    yield
                finally:
                    self.recording = False
                    if (sys.getprofile() != self.profile
                            or use_trace and sys.gettrace() != self.line_trace):
                        self.hook_replaced = True
                    sys.settrace(previous_trace)
                    phase_hook.close()
                    self.path_invocations.clear()
                    self.native_calls.clear()
                    if threading.active_count() > 1:
                        self.scope_limits.add("other_threads_present")

        def pytest_sessionfinish(self, session):
            write_json(destination.parent / "trace.json", {
                "calls": self.count, "call_limit": self.limit, "truncated": self.truncated,
                "probes": self.line_count, "probes_truncated": self.lines_truncated,
                "scope": "repository Python frames on the pytest thread in the pytest process",
                "process_id": os.getpid(), "thread_id": getattr(self, "thread_id", None),
                "native_frames_recorded": False, "collection_traced": False,
                "phases": self.phases, "hook_replaced": self.hook_replaced,
                "external_execution_indicators": sorted(self.scope_limits),
            })

    plugins = [icore_brt_probe, Evidence()]
    if config["traced"]:
        recorder = LineRecorder()
        plugins.append(recorder)
    return pytest.main(config["pytest_args"], plugins=plugins)


if __name__ == "__main__":
    raise SystemExit(main())
