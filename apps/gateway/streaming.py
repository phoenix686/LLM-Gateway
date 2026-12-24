"""Translate native SSE into incremental OpenAI deltas."""
import json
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
            lines.append(line[5:].lstrip())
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
