"""Control-plane resources close when startup fails partway through."""
import pytest

from apps.control import main

pytestmark = pytest.mark.asyncio


async def test_partial_start_closes_created_resources(monkeypatch):
    closed = []
    class Engine:
        async def dispose(self):
            closed.append('database')
    class Redis:
        async def aclose(self):
            closed.append('redis')
    class Cpu:
        async def run(self, function, *, timeout):
            raise RuntimeError('synthetic scanner startup failure')
        async def aclose(self):
            closed.append('cpu')
    monkeypatch.setenv('DATABASE_URL', 'synthetic')
    monkeypatch.setenv('REDIS_URL', 'synthetic')
    monkeypatch.setattr(main, 'create_async_engine', lambda *args, **kwargs: Engine())
    monkeypatch.setattr(main.redis, 'from_url', lambda *args, **kwargs: Redis())
    monkeypatch.setattr(main, 'BoundedCpuPool', lambda *args, **kwargs: Cpu())
    app = main.create_app()
    with pytest.raises(RuntimeError):
        async with app.router.lifespan_context(app):
            pass
    assert closed == ['cpu', 'redis', 'database']
