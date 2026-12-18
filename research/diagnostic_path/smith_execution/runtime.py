"""Docker CLI transport with one disposable container per trial."""

from contextlib import contextmanager
import json
from pathlib import Path
import subprocess
import uuid


ROOT = Path(__file__).resolve().parents[3]
FILES = [Path(__file__).with_name("worker.py"),
         ROOT / "research/E2R/verifier_probe.py",
         ROOT / "research/diagnostic_path/verified_execution/trace_plugin.py",
         ROOT / "research/diagnostic_path/verified_execution/targets.py",
         ROOT / "scripts/brt_harness/icore_brt_probe.py"]


def docker(*args, timeout=60):
    result = subprocess.run(["docker", *map(str, args)], capture_output=True, timeout=timeout)
    if result.returncode:
        raise RuntimeError(result.stderr.decode("utf-8", errors="replace"))
    return result.stdout.decode("utf-8", errors="replace")


def image_info(image, output, policy):
    present = subprocess.run(["docker", "image", "inspect", image], capture_output=True,
                             timeout=60).returncode == 0
    if policy == "always" or not present and policy == "missing":
        with (output / "pull.log").open("wb") as log:
            result = subprocess.run(["docker", "pull", image], stdout=log, stderr=log, timeout=1800)
        if result.returncode:
            raise RuntimeError(f"Image pull failed; see {output / 'pull.log'}")
    return json.loads(docker("image", "inspect", image))[0]


@contextmanager
def container(image_id, args):
    name = "smith-path-" + uuid.uuid4().hex
    try:
        docker("create", "--name", name, "--network", args.network, "--cpus", args.cpus,
               "--memory", args.memory, "--pids-limit", "512", "--entrypoint", "/bin/sh",
               image_id, "-c", "exec tail -f /dev/null")
        docker("start", name)
        yield name
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=60)


def run_trial(image_id, config, destination, args, override):
    destination.mkdir()
    config_path = destination / "config.json"
    config_path.write_text(json.dumps(config, indent=2), encoding="utf-8")
    with container(image_id, args) as name:
        docker("exec", name, "mkdir", "-p", "/smith-code", "/smith-output")
        for source in FILES:
            docker("cp", source, name + ":/smith-code/" + source.name)
        docker("cp", config_path, name + ":/smith-code/config.json")
        python = override.get("python")
        if not python:
            # Prefer the environment used in SWE-smith images over system Python.
            python = docker("exec", name, "/bin/sh", "-c",
                            'for p in /opt/miniconda3/envs/testbed/bin/python '
                            '/opt/conda/envs/testbed/bin/python '
                            '/opt/miniconda3/bin/python /opt/conda/bin/python python python3; do '
                            'if "$p" -c "import pytest; import sys; assert sys.version_info >= (3,9)" '
                            '>/dev/null 2>&1; then "$p" -c "import sys; print(sys.executable)"; '
                            'exit 0; fi; done; exit 1').strip()
        try:
            with (destination / "transport.stdout.txt").open("wb") as out, (
                destination / "transport.stderr.txt"
            ).open("wb") as err:
                process = subprocess.run(["docker", "exec", name, python, "/smith-code/worker.py",
                                          "/smith-code/config.json"], stdout=out, stderr=err,
                                         timeout=args.timeout + 240)
                code = process.returncode
        except subprocess.TimeoutExpired:
            docker("kill", name)
            code = 124
        docker("cp", name + ":/smith-output/.", destination)
    return code
