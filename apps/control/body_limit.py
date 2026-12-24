"""Bound control-plane write bodies before JSON decoding."""
from fastapi.responses import JSONResponse


class BodyLimit:
    def __init__(self, app, limit=262144):
        self.app = app
        self.limit = limit

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http' or scope['method'] not in {'POST', 'PUT', 'PATCH'}:
            return await self.app(scope, receive, send)
        body = bytearray()
        while True:
            event = await receive()
            if event['type'] == 'http.disconnect':
                return
            body.extend(event.get('body', b''))
            if len(body) > self.limit:
                response = JSONResponse(status_code=413, content={'detail': 'Request body too large'})
                return await response(scope, receive, send)
            if not event.get('more_body'):
                break
        pending = bytes(body)

        async def replay():
            nonlocal pending
            if pending is not None:
                result, pending = pending, None
                return {'type': 'http.request', 'body': result, 'more_body': False}
            return await receive()

        return await self.app(scope, replay, send)
