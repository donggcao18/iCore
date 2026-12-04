#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.."

usage() {
    printf 'Usage: %s {all|serve|check|run} {14B|32B} [options]\n' "${0##*/}"
    printf 'Use all to start a private vLLM engine and run iCoRe in one command.\n'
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
    14B|14b) size='14B' ;;
    32B|32b) size='32B' ;;
    *) usage >&2; exit 2 ;;
esac
shift 2

model="Qwen/Qwen2.5-Coder-${size}-Instruct"
port="${ICORE_VLLM_PORT:-8123}"
case "$action" in
    all)
        exec "${PYTHON:-python}" -m scripts.run_qwen_vllm "$size" "$@"
        ;;
    serve)
        # Use the GPUs allocated to this process by CUDA_VISIBLE_DEVICES or the scheduler.
        exec "${ICORE_VLLM_BIN:-vllm}" serve "${ICORE_VLLM_MODEL_PATH:-$model}" \
            --served-model-name "$model" --host 127.0.0.1 --port "$port" \
            --dtype float16 --tensor-parallel-size "${ICORE_VLLM_TP:-4}" \
            --distributed-executor-backend mp --attention-backend TRITON_ATTN \
            --max-model-len "${ICORE_VLLM_MAX_MODEL_LEN:-32768}" \
            --gpu-memory-utilization "${ICORE_VLLM_GPU_MEMORY_UTILIZATION:-0.85}" \
            --generation-config vllm --enable-auto-tool-choice --tool-call-parser hermes "$@"
        ;;
    check|run)
        export ICORE_VLLM_BASE_URL="${ICORE_VLLM_BASE_URL:-http://127.0.0.1:$port/v1}"
        if [[ "$action" == check ]]; then
            exec "${PYTHON:-python}" -m scripts.check_qwen_vllm "$model" "$@"
        fi
        export MODEL="$model"
        exec bash scripts/launchers/run_retrieval_brt_swt_verified.sh "$@"
        ;;
    *) usage >&2; exit 2 ;;
esac
