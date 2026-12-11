# Run iCoRe with the Gemini team gateway

The gateway uses the OpenAI-compatible API, so the existing `openai` dependency
is sufficient. No Google SDK or LiteLLM Python package is needed.

`scripts/config.py` registers these gateway model IDs:

- `gemini-3.1-pro-preview`
- `gemini-3.5-flash-lite`
- `gemini-3.5-flash`
- `gemini-3.6-flash`
- `gemini-3.7-flash`
- `gemini-3.8-flash`
- `gemini-4-argon`
- `gemini-4-carbon`
- `gemini-4-hydrogen`
- `gemini-4-neon`

Use the unprefixed model ID in iCoRe commands. Keyword extraction, initial test
retrieval, reranking, and BRT generation send it as `google-ai-studio/<model>`
to the Cloudflare gateway named `gemini`. The gateway uses its stored Google
credential and logs requests. iCoRe reads the Cloudflare token from `CF_AIG_TOKEN`.

## Set credentials

In the Bash shell on your Linux/Conda benchmark machine, from the checkout root:

```bash
conda activate icore
export PYTHON="$CONDA_PREFIX/bin/python"
export CLOUDFLARE_ACCOUNT_ID='def31e2cf1530789c604bdaa2abbfcf1'
read -r -s -p 'Cloudflare AI Gateway token: ' CF_AIG_TOKEN
printf '\n'
export CF_AIG_TOKEN
export MODEL='gemini-3.5-flash-lite'
export REPO='pytest-dev/pytest'
export REPO_ROOT_DIR='/absolute/path/to/disposable/benchmark/repos'
```

Paste your gateway token at the hidden prompt. `PYTHON` selects the interpreter
the launcher and its subprocesses use.

Replace `REPO_ROOT_DIR` with the directory containing the benchmark clones
(for example, `/home/you/iCoRe/repos`, containing `pytest/`). The full benchmark
workflow uses the existing Linux/Bash/Conda environment.

To set credentials in PowerShell for Python commands launched from that shell:

```powershell
$env:CLOUDFLARE_ACCOUNT_ID = 'def31e2cf1530789c604bdaa2abbfcf1'
$gatewayToken = Read-Host 'Cloudflare AI Gateway token' -AsSecureString
$env:CF_AIG_TOKEN = [System.Net.NetworkCredential]::new('', $gatewayToken).Password
$env:MODEL = 'gemini-3.5-flash-lite'
```

These assignments last for the current shell and its child processes. Set them
in the actual shell that launches the pipeline, including an SSH or WSL shell.
The project does not automatically load `.env` files. Keep the real key out of
tracked files. Credentials are read when Python starts; restart running commands
after changing them.

The two Cloudflare variables select the team gateway even if old LiteLLM
variables are still exported. For an existing LiteLLM deployment, unset both
Cloudflare variables and set `LITELLM_BASE_URL` and `LITELLM_API_KEY` explicitly.

## Test the gateway

From the checkout root in Bash, make a small request through iCoRe's client:

```bash
"$PYTHON" -c 'import os; from scripts.utils.llm_api import query_chat_llm; print(query_chat_llm([{"role": "user", "content": "Reply with OK."}], os.environ["MODEL"], raise_on_error=True))'
```

## Prepare the benchmark environments

If dependencies and benchmark environments are not already prepared:

```bash
python -m pip install -r requirements.txt
bash scripts/launchers/setup_swt_verified.sh
```

The setup launcher prepares both Pylint and pytest using the normalized SWT
Verified CSV. Existing prepared environments can be reused across models.

## Run the complete pipeline

With the variables above exported, run:

```bash
OUTPUT_ROOT=./retrieval_results/cloudflare-gemini \
  bash scripts/launchers/run_retrieval_brt_swt_verified.sh
```

The exported `MODEL` overrides the launcher's DeepSeek default for both runners.
This runs production-code retrieval, initial test retrieval, three test
refinement rounds with generated drafts, final BRT generation, and buggy/fixed
evaluation. The default repository is all 15 Verified `pytest-dev/pytest`
instances, with one final candidate per instance.

Outputs for the selected Gemini model are under:

```text
retrieval_results/cloudflare-gemini/swt-bench-verified/gemini-3.5-flash-lite/
  code/pytest-dev/pytest/
  test/pytest-dev/pytest/
  brt/pytest-dev/pytest/i3_s1/
```

Final evaluation writes `execution_results.json` and `summary.json` in the BRT
directory. Existing caches retain the pipeline's resume behavior. The evaluator
resets and cleans the disposable benchmark clones; preserve local changes there
before starting, and run only one workflow per clone at a time.

To change models or candidate counts:

```bash
OUTPUT_ROOT=./retrieval_results/cloudflare-gemini MODEL=gemini-3.8-flash SAMPLES=10 \
  bash scripts/launchers/run_retrieval_brt_swt_verified.sh
```

Use the same model and output root when resuming retrieval or generation. The
example uses a new output root because the manifest records the gateway URL.
Pass `--diagnostic-paths` to the launcher if you want diagnostic-path context.

The ordinary chat examples use `stream=false`; initial test retrieval and
reranking use `stream=true` and function tools, including a forced `list_root`
call. Gemini requests use the gateway's default routing. `ICORE_LLM_PROVIDER`
applies to the OpenRouter request body.
