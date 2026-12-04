"""Check text generation and streamed tool calls on a Qwen vLLM endpoint."""

import argparse

from openai import APIError, OpenAI

from scripts.config import API_KEY, BASE_URL, VLLM_MODELS
from scripts.test_retrieval.initial_retrieval import request_tool_message
from scripts.utils.llm_api import CompletionResponseError, create_chat_completion


LIST_ROOT = {
    'type': 'function',
    'function': {
        'name': 'list_root',
        'description': 'List files at the root of the example repository.',
        'parameters': {'type': 'object', 'properties': {}, 'additionalProperties': False},
    },
}


def check_endpoint(client, model):
    if model not in {entry.id for entry in client.models.list().data}:
        raise ValueError(f'The endpoint does not serve {model}. Start the matching Qwen size.')

    messages = [{'role': 'user', 'content': 'Call list_root now to inspect the example repository.'}]
    options = dict(model=model, messages=messages, tools=[LIST_ROOT], stream=True,
                   temperature=0, max_tokens=128, timeout=60)
    named = {'type': 'function', 'function': {'name': 'list_root'}}
    for choice in (named, 'auto'):
        calls, assistant = request_tool_message(client, tool_choice=choice, **options)
        if len(calls) != 1 or calls[0]['function']['name'] != 'list_root':
            raise ValueError(f'Expected a streamed list_root call with tool_choice={choice!r}.')

    # Match final selection's tool-message history and the generator's text response.
    history = [*messages, assistant,
               {'role': 'tool', 'tool_call_id': calls[0]['id'], 'content': '["example.py"]'},
               {'role': 'user', 'content': 'Reply with the filename returned by the tool.'}]
    create_chat_completion(client, model=model, messages=history, stream=False,
                           temperature=0, max_tokens=64, timeout=60)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('model', choices=VLLM_MODELS)
    model = parser.parse_args().model
    try:
        with OpenAI(api_key=API_KEY[model], base_url=BASE_URL[model], timeout=15, max_retries=0) as client:
            check_endpoint(client, model)
    except (APIError, CompletionResponseError, ValueError) as exc:
        raise SystemExit(f'Qwen smoke check failed at {BASE_URL[model]}: {exc}') from exc
    print(f'{model}: named and automatic streamed tools and text generation passed.')


if __name__ == '__main__':
    main()
