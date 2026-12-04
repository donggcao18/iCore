"""Own the local vLLM process for a single iCoRe pipeline run."""

import argparse
from contextlib import closing
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import time

from scripts.run_retrieval import ROOT, artifact_paths, pipeline_dependency_error


LOOPBACK = '127.0.0.1'
LAUNCHER = ROOT / 'scripts/launchers/qwen_vllm.sh'


def stop_process(process):
    try:
        if os.name == 'posix':
            os.killpg(process.pid, signal.SIGTERM)
        elif process.poll() is None:
            process.terminate()
    except ProcessLookupError:
        pass
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        try:
            if os.name == 'posix':
                os.killpg(process.pid, signal.SIGKILL)
            else:
                process.kill()
        except ProcessLookupError:
            pass
        process.wait()


def wait_for_model(server, model, port, key, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if server.poll() is not None:
            raise RuntimeError(f'vLLM exited during startup with code {server.returncode}.')
        with closing(HTTPConnection(LOOPBACK, port, timeout=2)) as connection:
            try:
                connection.request('GET', '/v1/models', headers={'Authorization': f'Bearer {key}'})
                response = connection.getresponse()
                if response.status == 401:
                    raise RuntimeError('vLLM rejected the API key passed to the server process.')
                if response.status == 200:
                    served = {entry['id'] for entry in json.load(response)['data']}
                    if server.poll() is not None or model not in served:
                        raise RuntimeError(f'The local endpoint does not serve {model} for this run.')
                    return
            except (OSError, HTTPException):
                pass
        time.sleep(min(2, max(0, deadline - time.monotonic())))
    raise RuntimeError(f'vLLM did not become ready within {timeout}s. Adjust ICORE_VLLM_STARTUP_TIMEOUT if needed.')


def run_local(size, pipeline_args):
    if dependency_error := pipeline_dependency_error():
        raise RuntimeError(f'{dependency_error} Set ICORE_PYTHON to the Python in that environment.')
    print(f'iCoRe Python: {sys.executable}', flush=True)
    model = f'Qwen/Qwen2.5-Coder-{size}-Instruct'
    port = int(os.getenv('ICORE_VLLM_PORT') or '8123')
    timeout = int(os.getenv('ICORE_VLLM_STARTUP_TIMEOUT') or '1800')
    if not 1 <= port <= 65535 or timeout < 1:
        raise ValueError('ICORE_VLLM_PORT must be 1–65535 and ICORE_VLLM_STARTUP_TIMEOUT must be positive.')
    try:
        with socket.socket() as listener:
            if os.name == 'posix':
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind((LOOPBACK, port))
    except OSError as exc:
        raise RuntimeError(f'Cannot bind {LOOPBACK}:{port}. Set ICORE_VLLM_PORT to an available port.') from exc

    key = os.getenv('VLLM_API_KEY') or secrets.token_urlsafe(32)
    env = dict(os.environ, VLLM_API_KEY=key, ICORE_VLLM_PORT=str(port),
               ICORE_VLLM_BASE_URL=f'http://{LOOPBACK}:{port}/v1')
    bypass = env.get('no_proxy', env.get('NO_PROXY', ''))
    env['no_proxy'] = env['NO_PROXY'] = ','.join(filter(None, (bypass, LOOPBACK)))
    paths = artifact_paths(Path(env.get('OUTPUT_ROOT') or './retrieval_results'), 'swt-verified',
                           model, env.get('REPO') or 'pytest-dev/pytest')
    logs = paths.category('vllm_logs')
    logs.mkdir(parents=True, exist_ok=True)
    process_options = dict(cwd=ROOT, env=env, start_new_session=os.name == 'posix')
    with tempfile.NamedTemporaryFile(dir=logs, prefix='server-', suffix='.log', delete=False) as log:
        print(f'Starting {model} on {LOOPBACK}:{port}. vLLM log: {log.name}', flush=True)
        server = subprocess.Popen(['bash', str(LAUNCHER), 'serve', size], stdout=log,
                                  stderr=subprocess.STDOUT, **process_options)
    try:
        try:
            wait_for_model(server, model, port, key, timeout)
        except (OSError, RuntimeError, ValueError) as exc:
            raise RuntimeError(f'{exc} See {log.name}') from exc
        print(f'{model} is ready. Starting iCoRe.', flush=True)
        pipeline_options = dict(process_options, env=dict(env, ICORE_PYTHON=sys.executable))
        pipeline = subprocess.Popen(['bash', str(LAUNCHER), 'run', size, *pipeline_args], **pipeline_options)
        try:
            status = pipeline.wait()
            return 128 - status if status < 0 else status
        finally:
            if pipeline.poll() is None:
                stop_process(pipeline)
    finally:
        stop_process(server)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('size', choices=('14B', '32B'))
    parser.add_argument('pipeline_args', nargs=argparse.REMAINDER)
    args = parser.parse_args()

    def terminate(signum, _frame):
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, terminate)
    try:
        raise SystemExit(run_local(args.size, args.pipeline_args))
    except KeyboardInterrupt:
        raise SystemExit(130) from None
    except (OSError, RuntimeError, ValueError) as exc:
        raise SystemExit(str(exc)) from None


if __name__ == '__main__':
    main()
