import pytest
import httpx
from apps.gateway.main import create_app


@pytest.mark.asyncio
async def test_health_is_independent_of_dependencies():
    app = create_app()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        response = await client.get('/healthz')
    assert response.status_code == 200
    assert response.json() == {'status': 'ok'}

@pytest.mark.asyncio
async def test_lifespan_closes_resources_when_local_infrastructure_configured(monkeypatch):
    import os
    if not os.getenv('RUN_LOCAL_INFRA_TESTS'):
        pytest.skip('requires local PostgreSQL and Redis')
    app = create_app()
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            response = await client.get('/readyz')
        assert response.status_code == 503
        assert await app.state.redis.ping()
        upstream = app.state.http
    assert upstream.is_closed
    assert app.state.engine.pool.checkedout() == 0

@pytest.mark.asyncio
async def test_partial_start_disposes_engine(monkeypatch):
    import apps.gateway.main as main
    monkeypatch.setenv("DATABASE_URL","postgresql+asyncpg://placeholder")
    monkeypatch.setenv("REDIS_URL","redis://placeholder")
    disposed=[]
    class FakeEngine:
        async def dispose(self):
            disposed.append(True)
    def fail_redis(*args,**kwargs):
        raise RuntimeError("synthetic startup failure")
    monkeypatch.setattr(main,"create_async_engine",lambda *args,**kwargs:FakeEngine())
    monkeypatch.setattr(main.redis,"from_url",fail_redis)
    app=main.create_app()
    with pytest.raises(RuntimeError,match="synthetic startup failure"):
        async with app.router.lifespan_context(app):
            pytest.fail("startup unexpectedly succeeded")
    assert disposed==[True]


@pytest.mark.asyncio
async def test_synthetic_demo_requires_explicit_bounded_budgets(monkeypatch):
    import os
    if not os.getenv('RUN_LOCAL_INFRA_TESTS'):
        pytest.skip('requires local PostgreSQL and Redis')
    monkeypatch.setenv('SYNTHETIC_DEMO_ENABLED', 'true')
    monkeypatch.setenv('GLOBAL_BUDGET_INR', '51')
    monkeypatch.setenv('TEST_DEFAULT_BUDGET_INR', '10')
    app = create_app()
    with pytest.raises(RuntimeError, match='budget or issuance limits invalid'):
        async with app.router.lifespan_context(app):
            pytest.fail('unsafe budget unexpectedly accepted')
