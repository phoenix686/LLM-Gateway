"""Translate native SSE into incremental OpenAI deltas."""
import json
from uuid import uuid4


async def events(response):
    lines = []
    async for line in response.aiter_lines():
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
            yield {'role':'assistant'}, None, None
        elif kind == 'content_block_start':
            block = event['content_block']
            if block['type'] == 'tool_use':
                index = len(indices)
                indices[event['index']] = index
                yield {'tool_calls':[{'index':index,'id':block['id'],'type':'function','function':{'name':block['name'],'arguments':json.dumps(block['input']) if block['input'] else ''}}]}, None, None
            elif block['type'] == 'text' and block.get('text'):
                yield {'content':block['text']}, None, None
        elif kind == 'content_block_delta':
            delta = event['delta']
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
            yield {}, finish, {'prompt_tokens':prompt,'completion_tokens':completion,'total_tokens':prompt+completion}
            return
        elif kind == 'error':
            raise ValueError('upstream error')
    raise ValueError('incomplete stream')


async def gemini_events(response):
    index = 0
    finish = None
    usage = None
    yield {'role':'assistant'}, None, None
    async for event in events(response):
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
    if not finish:
        raise ValueError('incomplete stream')
    yield {}, finish, usage
