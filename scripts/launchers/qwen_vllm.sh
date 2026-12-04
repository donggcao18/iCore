#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.."

usage() {
    printf 'Usage: %s {all|serve|check|run} {14B|32B} [options]\n' "${0##*/}"
    printf 'Use all to start a private vLLM engine and run iCoRe in one command.\n'
    printf 'Set ICORE_PYTHON and ICORE_VLLM_BIN to select their executables separately.\n'
    printf 'Example: bash %s all 14B --diagnostic-paths\n' "${BASH_SOURCE[0]}"
}

resolve_icore_python() {
    local candidate="${ICORE_PYTHON:-${PYTHON:-}}"
    local conda_executable="${CONDA_EXE:-conda}"
    if [[ -z "$candidate" && "${CONDA_DEFAULT_ENV:-}" == icore && -n "${CONDA_PREFIX:-}" && -x "$CONDA_PREFIX/bin/python" ]]; then
        candidate="$CONDA_PREFIX/bin/python"
    fi
    if [[ -z "$candidate" ]]; then
        candidate="$("$conda_executable" run -n icore python -c 'import sys; print(sys.executable)' 2>/dev/null)" || candidate=
        if [[ ! -x "$candidate" ]]; then
            candidate=python
        fi
    fi
    if type -P -- "$candidate"; then
        return
    fi
    printf 'iCoRe Python is not executable: %s. Set ICORE_PYTHON to the Python in your iCoRe environment.\n' "$candidate" >&2
    return 127
}

resolve_vllm() {
    local candidate
    if [[ -n "${ICORE_VLLM_BIN:-}" ]]; then
        if type -P -- "$ICORE_VLLM_BIN"; then
            return
        fi
        printf 'ICORE_VLLM_BIN is not executable: %s\n' "$ICORE_VLLM_BIN" >&2
        return 127
    fi
    if type -P vllm; then
        return
    fi
    for candidate in "$PWD"/research/{distillation,self-distillation}/{.venv,venv}/bin/vllm; do
        if [[ -f "$candidate" && -x "$candidate" ]]; then
            printf '%s\n' "$candidate"
            return
        fi
    done
    printf 'vLLM executable not found. Set ICORE_VLLM_BIN to bin/vllm in your existing distillation venv.\n' >&2
    return 127
}

if [[ "${1:-}" == --help || "${1:-}" == -h ]]; then
    usage
    exit 0
fi
if [[ "$#" -lt 2 ]]; then
    usage >&2
    exit 2
fi
action="$1"
case "$2" in
    14|14B|14b) size='14B' ;;
    32|32B|32b) size='32B' ;;
    *)
        printf 'Unsupported Qwen size %s. Choose 14B or 32B.\n' "$2" >&2
        usage >&2
        exit 2
        ;;
esac
shift 2

if [[ "$action" == all || "$action" == serve ]]; then
    ICORE_VLLM_BIN="$(resolve_vllm)"
    export ICORE_VLLM_BIN
fi

model="Qwen/Qwen2.5-Coder-${size}-Instruct"
port="${ICORE_VLLM_PORT:-8123}"
case "$action" in
    all)
        icore_python="$(resolve_icore_python)"
        exec "$icore_python" -m scripts.run_qwen_vllm "$size" "$@"
        ;;
    serve)
        # Use the GPUs allocated to this process by CUDA_VISIBLE_DEVICES or the scheduler.
        attention_backend="${ICORE_VLLM_ATTENTION_BACKEND:-TRITON_ATTN}"
        attention_args=()
        if [[ "$attention_backend" != auto ]]; then
            attention_args=(--attention-backend "$attention_backend")
        fi
        exec "$ICORE_VLLM_BIN" serve "${ICORE_VLLM_MODEL_PATH:-$model}" \
            --served-model-name "$model" --host 127.0.0.1 --port "$port" \
            --dtype float16 --tensor-parallel-size "${ICORE_VLLM_TP:-4}" \
            --distributed-executor-backend mp "${attention_args[@]}" \
            --max-model-len "${ICORE_VLLM_MAX_MODEL_LEN:-32768}" \
            --gpu-memory-utilization "${ICORE_VLLM_GPU_MEMORY_UTILIZATION:-0.85}" \
            --generation-config vllm --enable-auto-tool-choice --tool-call-parser hermes "$@"
        ;;
    check|run)
        icore_python="$(resolve_icore_python)"
        export ICORE_VLLM_BASE_URL="${ICORE_VLLM_BASE_URL:-http://127.0.0.1:$port/v1}"
        if [[ "$action" == check ]]; then
            exec "$icore_python" -m scripts.check_qwen_vllm "$model" "$@"
        fi
        export MODEL="$model" PYTHON="$icore_python"
        exec bash scripts/launchers/run_retrieval_brt_swt_verified.sh "$@"
        ;;
    *) usage >&2; exit 2 ;;
esac
