"""
Configuration for LLM test generator w/ different datasets.
"""
import os

REPO_ROOT_DIR = os.getenv('REPO_ROOT_DIR') or '/research/cbim/vast/qt60/any-ssr/utils/iCore/repos'
ROOT_DIR = '.'
ENV_NAME_TEMPLATE = 'setup_{name1}_{name2}__{version}'

# OpenAI-compatible Gemini gateways.
GEMINI_MODELS = (
    'gemini-3.1-pro-preview',
    'gemini-3.5-flash-lite',
    'gemini-3.5-flash',
    'gemini-3.6-flash',
    'gemini-3.7-flash',
    'gemini-3.8-flash',
    'gemini-4-argon',
    'gemini-4-carbon',
    'gemini-4-hydrogen',
    'gemini-4-neon',
)
CLOUDFLARE_ACCOUNT_ID = os.getenv('CLOUDFLARE_ACCOUNT_ID')
CF_AIG_TOKEN = os.getenv('CF_AIG_TOKEN')
LITELLM_BASE_URL = os.getenv('LITELLM_BASE_URL')
# Require an explicit URL to use the old LiteLLM route. Cloudflare settings win.
USE_CLOUDFLARE_GEMINI = not LITELLM_BASE_URL or bool(CLOUDFLARE_ACCOUNT_ID or CF_AIG_TOKEN)
if not USE_CLOUDFLARE_GEMINI:
    GEMINI_BASE_URL = LITELLM_BASE_URL
    GEMINI_API_KEY = os.getenv('LITELLM_API_KEY')
elif CLOUDFLARE_ACCOUNT_ID:
    GEMINI_BASE_URL = f'https://gateway.ai.cloudflare.com/v1/{CLOUDFLARE_ACCOUNT_ID}/gemini/compat'
    GEMINI_API_KEY = CF_AIG_TOKEN
else:
    GEMINI_BASE_URL = GEMINI_API_KEY = None

VLLM_MODELS = ('Qwen/Qwen2.5-Coder-14B-Instruct', 'Qwen/Qwen2.5-Coder-32B-Instruct')
VLLM_BASE_URL = os.getenv('ICORE_VLLM_BASE_URL') or 'http://127.0.0.1:8123/v1'

API_KEY = {
    **dict.fromkeys(GEMINI_MODELS, GEMINI_API_KEY),
    **{model: os.getenv('VLLM_API_KEY') or 'EMPTY' for model in VLLM_MODELS},
    'deepseek/deepseek-r1-0528': os.getenv('QWEN_API_KEY'),
    'openai/gpt-6-luna': os.getenv('QWEN_API_KEY'),
    'z-ai/glm-5.3-flash': os.getenv('QWEN_API_KEY'),
    'deepseek/deepseek-v4-flash-0731': os.getenv('QWEN_API_KEY'),
    'mistralai/mistral-small-3.2-24b-instruct': os.getenv('QWEN_API_KEY'),
    'qwen/qwen3-coder-30b-a3b-instruct': os.getenv('QWEN_API_KEY'),
    'gpt-4o': os.getenv('OPENAI_API_KEY'),
    'gpt-4o-2024-08-06': os.getenv('OPENAI_API_KEY'),
    'qwen-32b': os.getenv('QWEN_API_KEY'),
    'qwen/qwen3.8-27b:free': os.getenv('QWEN_API_KEY'),
    'nvidia/nemotron-3-super-120b-a12b:free': os.getenv('QWEN_API_KEY'),
    'z-ai/glm-5.2:free': os.getenv('QWEN_API_KEY'),
    'deepseek-v3-0324': os.getenv('QWEN_API_KEY'),
}

BASE_URL = {
    **dict.fromkeys(GEMINI_MODELS, GEMINI_BASE_URL),
    **{model: VLLM_BASE_URL for model in VLLM_MODELS},
    'deepseek/deepseek-r1-0528': os.getenv('QWEN_BASE_URL') or 'https://openrouter.ai/api/v1',
    'openai/gpt-6-luna': os.getenv('QWEN_BASE_URL') or 'https://openrouter.ai/api/v1',
    'z-ai/glm-5.3-flash': os.getenv('QWEN_BASE_URL') or 'https://openrouter.ai/api/v1',
    'deepseek/deepseek-v4-flash-0731': os.getenv('QWEN_BASE_URL') or 'https://openrouter.ai/api/v1',
    'mistralai/mistral-small-3.2-24b-instruct': os.getenv('QWEN_BASE_URL') or 'https://openrouter.ai/api/v1',
    'qwen/qwen3-coder-30b-a3b-instruct': os.getenv('QWEN_BASE_URL') or 'https://openrouter.ai/api/v1',
    'gpt-4o': os.getenv('OPENAI_BASE_URL') or None,
    'gpt-4o-2024-08-06': os.getenv('OPENAI_BASE_URL') or None,
    'qwen-32b': os.getenv('QWEN_BASE_URL') or None,
    'qwen/qwen3.8-27b:free': os.getenv('QWEN_BASE_URL') or None,
    'nvidia/nemotron-3-super-120b-a12b:free': os.getenv('QWEN_BASE_URL') or None,
    'z-ai/glm-5.2:free': os.getenv('QWEN_BASE_URL') or None,
    'deepseek-v3-0324': os.getenv('QWEN_BASE_URL') or None,
}
