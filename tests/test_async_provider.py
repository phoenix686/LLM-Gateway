import httpx
import pytest

from apps.gateway.providers import AnthropicProvider


@pytest.mark.asyncio
async def test_anthropic_http_with_async_mock_transport():
    def handler(request):
        assert request.url.path == '/v1/messages'
        return httpx.Response(200, json={
            'id': 'msg_test', 'model': 'test',
            'content': [{'type': 'text', 'text': 'ok'}],
            'stop_reason': 'end_turn',
            'usage': {'input_tokens': 2, 'output_tokens': 1},
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await AnthropicProvider(client, 'synthetic-key', 'test').complete(
            {'messages': [{'role': 'user', 'content': 'hello'}]}
        )
    assert result['choices'][0]['message']['content'] == 'ok'
