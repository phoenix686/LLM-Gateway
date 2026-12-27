"""Translate native SSE into incremental OpenAI deltas."""
import json
import re
from uuid import uuid4
from .translation import anthropic_usage_details, validate_provider_model, validate_provider_id
from packages.common.timing import timed_http


async def events(response):
    lines = []
    iterator = response.aiter_lines()
    while True:
        try:
            line = await timed_http(anext(iterator))
        except StopAsyncIteration:
            break
        if line.startswith('data:'):
            data = line[5:].lstrip()
            if data == '[DONE]':
                if lines:
                    yield json.loads('\n'.join(lines))
                    lines.clear()
                continue
            lines.append(data)
        elif not line and lines:
            yield json.loads('\n'.join(lines))
            lines.clear()
    if lines:
        raise ValueError('incomplete SSE frame')


async def anthropic_events(response):
    indices = {}
    usage = {}
    finish = None
    async for event in events(response):
        kind = event['type']
        if kind == 'message_start':
            message = event['message']
            usage.update(message['usage'])
            validate_provider_model(message.get('model'))
            yield {'role':'assistant','_provider_model':message['model']}, None, None
        elif kind == 'content_block_start':
            block = event['content_block']
            if block['type'] in ('thinking', 'redacted_thinking'):
                raise ValueError('unsupported signed conversation state')
            if block['type'] == 'tool_use':
                validate_provider_id(block['id'])
                index = len(indices)
                indices[event['index']] = index
                yield {'tool_calls':[{'index':index,'id':block['id'],'type':'function','function':{'name':block['name'],'arguments':json.dumps(block['input']) if block['input'] else ''}}]}, None, None
            elif block['type'] == 'text' and block.get('text'):
                yield {'content':block['text']}, None, None
        elif kind == 'content_block_delta':
            delta = event['delta']
            if delta['type'] in ('thinking_delta', 'signature_delta'):
                raise ValueError('unsupported signed conversation state')
            if delta['type'] == 'text_delta':
                yield {'content':delta['text']}, None, None
            elif delta['type'] == 'input_json_delta':
                yield {'tool_calls':[{'index':indices[event['index']],'function':{'arguments':delta['partial_json']}}]}, None, None
        elif kind == 'message_delta':
            usage.update(event.get('usage',{}))
            finish = {'end_turn':'stop','stop_sequence':'stop','max_tokens':'length','tool_use':'tool_calls'}.get(event['delta']['stop_reason'])
        elif kind == 'message_stop':
            if not finish:
                raise ValueError('missing finish reason')
            prompt = usage['input_tokens'] + usage.get('cache_creation_input_tokens',0) + usage.get('cache_read_input_tokens',0)
            completion = usage['output_tokens']
            normalized = {'prompt_tokens':prompt,'completion_tokens':completion,'total_tokens':prompt+completion}
            if usage.get('cache_read_input_tokens') or usage.get('cache_creation_input_tokens'):
                normalized['prompt_tokens_details'] = anthropic_usage_details(usage)
            yield {}, finish, normalized
            return
        elif kind == 'error':
            raise ValueError('upstream error')
    raise ValueError('incomplete stream')


async def gemini_events(response):
    index = 0
    finish = None
    usage = None
    yield {'role':'assistant'}, None, None
    actual_model = None
    async for event in events(response):
        version = event.get('modelVersion')
        if version:
            validate_provider_model(version)
            if actual_model and actual_model != version:
                raise ValueError('provider model changed during stream')
            if not actual_model:
                actual_model = version
                yield {'_provider_model':version}, None, None
        if 'error' in event:
            raise ValueError('upstream error')
        for candidate in event.get('candidates',[]):
            for part in candidate.get('content',{}).get('parts',[]):
                if part.get('thoughtSignature'):
                    raise ValueError('unsupported signed conversation state')
                if part.get('thought'):
                    continue
                if 'text' in part:
                    yield {'content':part['text']}, None, None
                if 'functionCall' in part:
                    call = part['functionCall']
                    yield {'tool_calls':[{'index':index,'id':call.get('id','call_'+uuid4().hex),'type':'function','function':{'name':call['name'],'arguments':json.dumps(call.get('args',{}))}}]}, None, None
                    index += 1
            if candidate.get('finishReason'):
                finish = {'STOP':'tool_calls' if index else 'stop','MAX_TOKENS':'length'}.get(candidate['finishReason'])
        if 'usageMetadata' in event:
            data = event['usageMetadata']
            usage = {'prompt_tokens':data['promptTokenCount'],'completion_tokens':data['totalTokenCount']-data['promptTokenCount'],'total_tokens':data['totalTokenCount']}
            if data.get('cachedContentTokenCount'):
                usage['prompt_tokens_details'] = {'cached_tokens':data['cachedContentTokenCount']}
    if not finish:
        raise ValueError('incomplete stream')
    yield {}, finish, usage


async def groq_events(response):
    """Normalize OpenAI-compatible Groq SSE frames; require its usage trailer."""
    completion_id = None
    actual_model = None
    finish = None
    usage = None
    yield {'role': 'assistant'}, None, None
    async for event in events(response):
        if not isinstance(event, dict):
            raise ValueError('invalid provider event')
        event_id = event.get('id')
        if event_id is not None:
            validate_provider_id(event_id)
            if completion_id and completion_id != event_id:
                raise ValueError('provider completion id changed')
            completion_id = event_id
        model = event.get('model')
        if model is not None:
            validate_provider_model(model)
            if actual_model and actual_model != model:
                raise ValueError('provider model changed during stream')
            if not actual_model:
                actual_model = model
                yield {'_provider_model': model}, None, None
        choices = event.get('choices', [])
        if not isinstance(choices, list):
            raise ValueError('invalid provider event')
        for choice in choices:
            if choice.get('index', 0) != 0:
                raise ValueError('unsupported choice index')
            delta = choice.get('delta') or {}
            normalized = {}
            if delta.get('role') == 'assistant':
                normalized['role'] = 'assistant'
            if delta.get('content') is not None:
                if not isinstance(delta['content'], str):
                    raise ValueError('invalid content fragment')
                normalized['content'] = delta['content']
            tool_calls = delta.get('tool_calls') or []
            for call in tool_calls:
                index = call.get('index')
                if type(index) is not int or index < 0 or index > 31:
                    raise ValueError('invalid tool index')
                part = {'index': index, 'type': 'function'}
                call_id = call.get('id')
                if call_id is not None:
                    part['id'] = validate_provider_id(call_id)
                function = call.get('function') or {}
                function_part = {}
                if function.get('name') is not None:
                    name = function['name']
                    if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', name):
                        raise ValueError('invalid tool name')
                    function_part['name'] = name
                if function.get('arguments') is not None:
                    if not isinstance(function['arguments'], str):
                        raise ValueError('invalid tool arguments')
                    function_part['arguments'] = function['arguments']
                if function_part:
                    part['function'] = function_part
                normalized.setdefault('tool_calls', []).append(part)
            if normalized:
                yield normalized, None, None
            reason = choice.get('finish_reason')
            if reason is not None:
                finish = {'stop': 'stop', 'length': 'length', 'tool_calls': 'tool_calls',
                          'function_call': 'tool_calls', 'content_filter': 'content_filter'}.get(reason)
                if finish is None:
                    raise ValueError('unsupported finish reason')
        raw_usage = event.get('usage')
        if raw_usage is not None:
            prompt = raw_usage.get('prompt_tokens')
            completion = raw_usage.get('completion_tokens')
            total = raw_usage.get('total_tokens')
            if any(type(value) is not int or value < 0 for value in (prompt, completion, total)) or total != prompt + completion:
                raise ValueError('invalid provider usage')
            usage = {'prompt_tokens': prompt, 'completion_tokens': completion, 'total_tokens': total}
            details = raw_usage.get('prompt_tokens_details')
            if isinstance(details, dict) and type(details.get('cached_tokens')) is int and details['cached_tokens'] >= 0:
                usage['prompt_tokens_details'] = {'cached_tokens': details['cached_tokens']}
    if not completion_id or not actual_model or not finish or usage is None:
        raise ValueError('incomplete provider stream')
    yield {}, finish, usage
