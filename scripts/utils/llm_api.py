import time
import logging
import json
import os
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

from openai import OpenAI, APIError, Omit, RateLimitError

from scripts.config import API_KEY, BASE_URL, GEMINI_MODELS, USE_CLOUDFLARE_GEMINI, VLLM_MODELS
from scripts.utils.request_watchdog import request_watchdog


class CompletionResponseError(RuntimeError):
    """An API response arrived without a usable assistant answer."""

    def __init__(self, message, status_code=None):
        super().__init__(message)
        self.status_code = status_code


def validate_completion(response, model):
    """Report response metadata without dumping prompts, headers, or reasoning."""
    error = getattr(response, 'error', None)
    if isinstance(response, dict):
        error = response.get('error')
    details = {
        'model': model,
        'response_id': getattr(response, 'id', None),
        'request_id': getattr(response, '_request_id', None),
    }
    if error:
        code = error.get('code') if isinstance(error, dict) else None
        message = error.get('message') if isinstance(error, dict) else str(error)
        # Providers may return an error envelope even with an HTTP success status.
        details.update(provider_error_code=code, provider_error_message=str(message)[:1000])
        try:
            status = int(code)
        except (TypeError, ValueError):
            status = None
        raise CompletionResponseError('Provider returned an error: ' + json.dumps(details), status)
    choices = getattr(response, 'choices', None)
    if not isinstance(choices, (list, tuple)) or not choices:
        details['choices_type'] = type(choices).__name__
        raise CompletionResponseError('Missing or empty choices: ' + json.dumps(details))
    choice = choices[0]
    message = getattr(choice, 'message', None)
    content = getattr(message, 'content', None)
    if not isinstance(content, str) or not content.strip():
        details.update(
            finish_reason=getattr(choice, 'finish_reason', None),
            message_present=message is not None,
            content_type=type(content).__name__,
            has_reasoning=bool(getattr(message, 'reasoning', None) or getattr(message, 'reasoning_details', None)),
            has_refusal=bool(getattr(message, 'refusal', None)),
            has_tool_calls=bool(getattr(message, 'tool_calls', None)),
        )
        raise CompletionResponseError('Missing assistant text: ' + json.dumps(details))
    return content


def create_chat_completion(client, **kwargs):
    """Retry transient API errors; buffer streams so failed chunks never escape."""
    provider = os.getenv('ICORE_LLM_PROVIDER')
    # The routing envelope is an OpenRouter extension.
    model = kwargs.get('model')
    if model in GEMINI_MODELS and USE_CLOUDFLARE_GEMINI:
        if not API_KEY[model]:
            raise ValueError('Export CLOUDFLARE_ACCOUNT_ID and CF_AIG_TOKEN to use the Gemini gateway.')
        kwargs['model'] = f'google-ai-studio/{model}'
        # Send the token only in the gateway header. Cloudflare supplies the Google key.
        kwargs['extra_headers'] = {
            **(kwargs.get('extra_headers') or {}),
            'Authorization': Omit(),
            'cf-aig-authorization': f'Bearer {API_KEY[model]}',
            'cf-aig-no-wholesale': 'true',
        }
    elif provider and model not in GEMINI_MODELS and model not in VLLM_MODELS:
        body = dict(kwargs.get('extra_body') or {})
        body.setdefault('provider', {
            'only': [provider], 'allow_fallbacks': False,
            'require_parameters': True,
        })
        kwargs['extra_body'] = body
    if os.getenv('ICORE_LLM_MAX_TOKENS'):
        kwargs.setdefault('max_tokens', int(os.environ['ICORE_LLM_MAX_TOKENS']))
    if os.getenv('ICORE_LLM_TIMEOUT'):
        kwargs['timeout'] = float(os.environ['ICORE_LLM_TIMEOUT'])
    kwargs.setdefault('timeout', 300)
    client = client.with_options(max_retries=0)
    for attempt in range(5):
        try:
            with request_watchdog(kwargs.get('model'), float(kwargs['timeout'])):
                response = client.chat.completions.create(**kwargs)
                if not kwargs.get('stream'):
                    validate_completion(response, kwargs.get('model'))
                    usage = getattr(response, 'usage', None)
                    details = getattr(usage, 'completion_tokens_details', None)
                    print(f'LLM response: id={getattr(response, "id", None)}; '
                          f'finish={getattr(response.choices[0], "finish_reason", None)}; '
                          f'completion_tokens={getattr(usage, "completion_tokens", None)}; '
                          f'reasoning_tokens={getattr(details, "reasoning_tokens", None)}', flush=True)
                    return response
                # Callers execute tools only after receiving this complete response.
                # A failed attempt's partial text/tool arguments are discarded.
                try:
                    return list(response)
                finally:
                    response.close()
        except (APIError, CompletionResponseError) as e:
            status = getattr(e, 'status_code', None)
            message = str(e).lower()
            retryable = (
                isinstance(e, RateLimitError)
                or status == 429
                or (status is not None and 500 <= status < 600)
                or (status is None and any(text in message for text in (
                    'temporarily overloaded', 'temporarily unavailable',
                    'temporarily rate-limited',
                )))
            )
            if not retryable:
                raise
            if attempt == 4:
                print('Temporary API failure persists after 5 attempts.', flush=True)
                raise
            delay = min(30 * (2 ** attempt), 120)
            error_response = getattr(e, 'response', None)
            retry_after = error_response.headers.get('retry-after') if error_response is not None else None
            if retry_after:
                try:
                    server_delay = float(retry_after)
                except ValueError:
                    try:
                        server_delay = (parsedate_to_datetime(retry_after) - datetime.now(timezone.utc)).total_seconds()
                    except (TypeError, ValueError, OverflowError):
                        server_delay = 0
                delay = max(delay, server_delay)
            if delay > 300:
                print(f'Provider requires waiting {delay:.0f}s; stopping. Retry later.', flush=True)
                raise
            print(f'Temporary API failure; waiting {delay:.0f}s before retry {attempt + 1}/4.', flush=True)
            time.sleep(delay)


def query_chat_llm(prompt, model, temperature=0.7, *, max_tokens=None, raise_on_error=False):
    if model not in API_KEY:
        raise ValueError(f'Unknown model {model}. Add its API key and base URL entries in scripts/config.py.')
    api_key = API_KEY.get(model, None)
    base_url = BASE_URL.get(model, None)
    if not api_key:
        if model in GEMINI_MODELS and USE_CLOUDFLARE_GEMINI:
            raise ValueError('Export CLOUDFLARE_ACCOUNT_ID and CF_AIG_TOKEN to use the Gemini gateway.')
        raise ValueError(f'API key for model {model} is not set. Export the corresponding LITELLM_API_KEY, OPENAI_API_KEY, QWEN_API_KEY, GLM_API_KEY, or DEEPSEEK_API_KEY environment variable before running.')
    if model == 'gpt-4o' or model == 'gpt-4o-2024-08-06':
        client = OpenAI(api_key=api_key, base_url=base_url)
        model_name = 'gpt-4o-2024-08-06'
    elif model == 'qwen-32b':
        client = OpenAI(api_key=api_key, base_url=base_url)
        model_name = 'Qwen/Qwen3-32B'
        prompt[-1]['content'] = prompt[-1]['content'] + "/no_think"
    elif model == 'deepseek-v3-0324' or model == 'deepseek' or model == 'deepseek-chat':
        client = OpenAI(api_key=api_key, base_url=base_url, timeout=300)
        model_name = 'deepseek-ai/DeepSeek-V3'
    else:
        client = OpenAI(api_key=api_key, base_url=base_url, timeout=300)
        model_name = model
    try:
        limits = {} if max_tokens is None else {'max_tokens': max_tokens}
        response = create_chat_completion(
            client,
            model=model_name,
            messages=prompt,
            temperature=temperature,
            n=1,
            stream=False,
            top_p=0.8,
            **limits,
        )
        return validate_completion(response, model_name)
    except Exception as e:
        if raise_on_error:
            raise
        logging.exception('Chat completion failed for model %s (%s): %s', model_name, type(e).__name__, e)
        return None
    finally:
        client.close()

def query_llm(prompt, model, temperature=0.7):
    return query_chat_llm(prompt, model, temperature=temperature)
