import asyncio
import os
from uuid import uuid4

import pytest
import pytest_asyncio
import redis.asyncio as redis

from apps.gateway.admission import (acquire_lease, breaker_admit, breaker_complete,
                                    consume_rate_limit, release_lease, renew_lease)

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def store():
    if not os.getenv("RUN_LOCAL_INFRA_TESTS"):
        pytest.skip("isolated Redis required")
    client = redis.from_url(os.environ["REDIS_URL"])
    try:
        yield client
    finally:
        await client.aclose()


async def test_atomic_rpm_including_zero(store):
    key = "test:rate:" + uuid4().hex
    try:
        results = await asyncio.gather(*(consume_rate_limit(store, key, 2) for _ in range(10)))
        assert sum(results) == 2
        assert not await consume_rate_limit(store, key + ":zero", 0)
    finally:
        await store.delete(key, key + ":zero")


async def test_leases_expire_renew_and_release_by_owner(store):
    key = "test:lease:" + uuid4().hex
    try:
        owners = await asyncio.gather(*(acquire_lease(store, key, 2, 1000, 5000) for _ in range(6)))
        active = [owner for owner in owners if owner]
        assert len(active) == 2
        assert not await release_lease(store, key, "wrong-owner")
        assert await renew_lease(store, key, active[0], 2000, 5000)
        assert not await renew_lease(store, key, active[1], 6000, 5000)
        assert await acquire_lease(store, key, 2, 6000, 5000)
        assert await release_lease(store, key, active[0])
    finally:
        await store.delete(key)


async def test_breaker_one_probe_recovery_and_stale_owner(store):
    key = "test:breaker:" + uuid4().hex
    try:
        for i in range(3):
            assert (await breaker_admit(store, key, 1000 + i))[0] == "closed"
            assert await breaker_complete(store, key, "closed", None, False, 1000 + i)
        assert (await breaker_admit(store, key, 2000))[0] == "open"
        probes = await asyncio.gather(*(breaker_admit(store, key, 32002) for _ in range(8)))
        assert sum(mode == "probe" for mode, _ in probes) == 1
        owner = next(owner for mode, owner in probes if mode == "probe")
        assert not await breaker_complete(store, key, "probe", "wrong-owner", True, 32003)
        assert await breaker_complete(store, key, "probe", owner, True, 32003)
        assert (await breaker_admit(store, key, 32004))[0] == "closed"
    finally:
        await store.delete(key)


async def test_failed_half_open_probe_reopens_breaker(store):
    key = "test:breaker:" + uuid4().hex
    try:
        for timestamp in range(1000, 1003):
            assert await breaker_complete(store, key, "closed", None, False, timestamp)
        mode, owner = await breaker_admit(store, key, 32002)
        assert mode == "probe"
        assert await breaker_complete(store, key, mode, owner, False, 32003)
        assert (await breaker_admit(store, key, 32004))[0] == "open"
        assert (await breaker_admit(store, key, 62004))[0] == "probe"
    finally:
        await store.delete(key)

async def test_lost_lease_cancels_inflight_work():
    from apps.gateway.execution import AdmissionRejected, run_guarded
    class Lease:
        def __init__(self):
            self.lost = asyncio.Event()
    lease = Lease()
    cancelled = asyncio.Event()
    async def work():
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()
    task = asyncio.create_task(run_guarded(work(), asyncio.get_running_loop().time() + 3, lease))
    await asyncio.sleep(0)
    lease.lost.set()
    with pytest.raises(AdmissionRejected) as caught:
        await task
    assert caught.value.code == "dependency_unavailable"
    assert cancelled.is_set()

async def test_financial_pause_is_atomic_with_global_lease(store):
    from apps.gateway.admission import FinancialAdmissionPaused
    suffix=uuid4().hex
    key="test:pause:lease:"+suffix
    paused="test:pause:marker:"+suffix
    try:
        await store.set(paused,"1")
        with pytest.raises(FinancialAdmissionPaused):
            await acquire_lease(store,key,2,None,5000,pause_key=paused)
        assert await store.zcard(key)==0
        await store.delete(paused)
        assert await acquire_lease(store,key,2,None,5000,pause_key=paused)
    finally:
        await store.delete(key,paused)
