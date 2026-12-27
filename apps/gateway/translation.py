"""Provider translation helpers for the synthetic-only Day 1 skeleton.

No network calls happen here. These helpers are deliberately isolated so that
provider protocol translation can be tested without credentials.
"""
import json
import re
from typing import Any
from packages.common.privacy import PATTERNS


def validate_provider_model(value):
    if (not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9._:/-]{1,128}', value)
            or any(pattern.search(value) for entity, pattern in PATTERNS if entity in ('SECRET','EMAIL'))):
        raise ValueError('invalid provider model')
    return value


def validate_provider_id(value):
    if (not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9._:=/-]{1,256}', value)
            or any(pattern.search(value) for entity, pattern in PATTERNS if entity in ('SECRET','EMAIL'))):
        raise ValueError('invalid provider identifier')
    return value


def anthropic_usage_details(usage):
    details = {'cached_tokens': usage.get('cache_read_input_tokens', 0),
               'cache_write_tokens': usage.get('cache_creation_input_tokens', 0)}
    breakdown = usage.get('cache_creation')
    if isinstance(breakdown, dict):
        details['cache_write_5m_tokens'] = breakdown.get('ephemeral_5m_input_tokens')
        details['cache_write_1h_tokens'] = breakdown.get('ephemeral_1h_input_tokens')
    return details


def anthropic_request(request: dict[str, Any], model: str) -> dict[str, Any]:
    system = []
    messages = []
    for message in request['messages']:
        role = message['role']
        if role == 'system':
            system.append(message['content'])
            continue
        if role == 'tool':
            block = {'type': 'tool_result', 'tool_use_id': message['tool_call_id'], 'content': message['content']}
            if messages and messages[-1]['role'] == 'user':
                messages[-1]['content'].append(block)
            else:
                messages.append({'role': 'user', 'content': [block]})
            continue
        content = []
        if message.get('content') is not None:
            content.append({'type': 'text', 'text': message['content']})
        for call in message.get('tool_calls', []):
            content.append({'type': 'tool_use', 'id': call['id'], 'name': call['function']['name'],
                            'input': json.loads(call['function']['arguments'])})
        messages.append({'role': role, 'content': content})
    result = {'model': model, 'messages': messages,
              'max_tokens': request.get('max_completion_tokens', request.get('max_tokens', 1024))}
    if model == 'claude-haiku-5-5':
        # This gateway currently supports text and function tools without signed thinking replay.
        result['thinking'] = {'type': 'disabled'}
        if 'temperature' in request or 'top_p' in request:
            raise ValueError('sampling parameters unsupported by configured model')
    if system:
        result['system'] = '\n\n'.join(system)
    for name in ('temperature', 'top_p'):
        if name in request:
            result[name] = request[name]
    if request.get('tools'):
        result['tools'] = [{'name': t['function']['name'], 'description': t['function'].get('description', ''),
                            'input_schema': t['function']['parameters']} for t in request['tools']]
    choice = request.get('tool_choice')
    if choice and choice != 'none':
        if choice == 'auto':
            result['tool_choice'] = {'type': 'auto'}
        elif choice == 'required':
            result['tool_choice'] = {'type': 'any'}
        else:
            result['tool_choice'] = {'type': 'tool', 'name': choice['function']['name']}
    if choice == 'none':
        result.pop('tools', None)
    return result


def anthropic_response(response: dict[str, Any]) -> dict[str, Any]:
    if any(block.get('type') in ('thinking', 'redacted_thinking') for block in response['content']):
        raise ValueError('unsupported signed conversation state')
    validate_provider_model(response.get('model'))
    validate_provider_id(response.get('id'))
    text = ''.join(block['text'] for block in response['content'] if block['type'] == 'text')
    calls = [{'id': validate_provider_id(block['id']), 'type': 'function', 'function': {'name': block['name'],
              'arguments': json.dumps(block['input'], separators=(',', ':'))}}
             for block in response['content'] if block['type'] == 'tool_use']
    message = {'role': 'assistant', 'content': text or None}
    if calls:
        message['tool_calls'] = calls
    reason = {'end_turn': 'stop', 'stop_sequence': 'stop', 'max_tokens': 'length', 'tool_use': 'tool_calls'}.get(response['stop_reason'])
    if reason is None:
        raise ValueError('unsupported provider finish reason')
    usage = response['usage']
    input_tokens = usage['input_tokens'] + usage.get('cache_creation_input_tokens', 0) + usage.get('cache_read_input_tokens', 0)
    normalized_usage = {'prompt_tokens': input_tokens, 'completion_tokens': usage['output_tokens'],
                        'total_tokens': input_tokens + usage['output_tokens']}
    if usage.get('cache_read_input_tokens') or usage.get('cache_creation_input_tokens'):
        normalized_usage['prompt_tokens_details'] = anthropic_usage_details(usage)
    return {'id': response['id'], 'object': 'chat.completion', 'model': response['model'],
            'choices': [{'index': 0, 'message': message, 'finish_reason': reason}],
            'usage': normalized_usage}


def gemini_request(request: dict[str, Any]) -> dict[str, Any]:
    system, contents, call_names = [], [], {}
    for message in request['messages']:
        role = message['role']
        if role == 'system':
            system.append(message['content'])
            continue
        if role == 'tool':
            call_id = message['tool_call_id']
            if call_id not in call_names:
                raise ValueError('unknown tool call id')
            parts = [{'functionResponse': {'name': call_names[call_id], 'response': {'result': message['content']}}}]
        else:
            parts = []
            if message.get('content') is not None:
                parts.append({'text': message['content']})
            for call in message.get('tool_calls', []):
                call_names[call['id']] = call['function']['name']
                parts.append({'functionCall': {'name': call['function']['name'], 'args': json.loads(call['function']['arguments'])}})
        contents.append({'role': 'model' if role == 'assistant' else 'user', 'parts': parts})
    result = {'contents': contents}
    if system:
        result['systemInstruction'] = {'parts': [{'text': '\n\n'.join(system)}]}
    config = {}
    for src, dst in [('temperature', 'temperature'), ('top_p', 'topP'), ('max_tokens', 'maxOutputTokens'), ('max_completion_tokens', 'maxOutputTokens')]:
        if src in request:
            config[dst] = request[src]
    if config:
        result['generationConfig'] = config
    if request.get('tools') and request.get('tool_choice') != 'none':
        result['tools'] = [{'functionDeclarations': [{'name': t['function']['name'], 'description': t['function'].get('description', ''),
                           'parameters': t['function']['parameters']} for t in request['tools']]}]
    choice = request.get('tool_choice')
    if choice and choice != 'none':
        if isinstance(choice, dict):
            result['toolConfig'] = {'functionCallingConfig': {'mode': 'ANY', 'allowedFunctionNames': [choice['function']['name']]}}
        else:
            result['toolConfig'] = {'functionCallingConfig': {'mode': 'ANY' if choice == 'required' else 'AUTO'}}
    return result


def gemini_response(response: dict[str, Any], model: str) -> dict[str, Any]:
    import uuid
    candidate = response['candidates'][0]
    parts = candidate['content']['parts']
    if any(part.get('thoughtSignature') for part in parts):
        raise ValueError('unsupported signed conversation state')
    text = ''.join(part.get('text', '') for part in parts if not part.get('thought'))
    calls = [{'id': 'call_' + uuid.uuid4().hex, 'type': 'function',
              'function': {'name': part['functionCall']['name'],
                           'arguments': json.dumps(part['functionCall'].get('args', {}), separators=(',', ':'))}}
             for part in parts if 'functionCall' in part]
    finish = candidate.get('finishReason')
    if finish not in ('STOP', 'MAX_TOKENS'):
        raise ValueError('unsupported provider finish reason')
    message = {'role': 'assistant', 'content': text or None}
    if calls:
        message['tool_calls'] = calls
    usage = response['usageMetadata']
    validate_provider_model(response.get('modelVersion'))
    normalized_usage = {'prompt_tokens': usage['promptTokenCount'],
                        'completion_tokens': usage['totalTokenCount'] - usage['promptTokenCount'],
                        'total_tokens': usage['totalTokenCount']}
    if usage.get('cachedContentTokenCount'):
        normalized_usage['prompt_tokens_details'] = {'cached_tokens': usage['cachedContentTokenCount']}
    completion_id = response.get('responseId') or 'chatcmpl-' + uuid.uuid4().hex
    validate_provider_id(completion_id)
    return {'id': completion_id, 'object': 'chat.completion',
            'model': response['modelVersion'],
            'choices': [{'index': 0, 'message': message, 'finish_reason': 'tool_calls' if calls else ('length' if finish == 'MAX_TOKENS' else 'stop')}],
            'usage': normalized_usage}
