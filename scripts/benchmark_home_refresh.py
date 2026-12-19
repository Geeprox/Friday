"""用隔离的模拟家庭测量完整 HTTP 总览、慢批读并发、人员对账写入。"""

import asyncio
import json
import math
import os
from pathlib import Path
import statistics
import sys
import tempfile
import time
from types import SimpleNamespace

from fastapi import FastAPI
import httpx


async def measure(root):
    os.environ.update(FRIDAY_EMBODIED_DATA=str(root/'embodied'), FRIDAY_HOME=str(root))
    sys.path.append(str(Path(__file__).resolve().parents[1]))
    from homeplane.home_experience import create_router
    from homeplane.people.live import IdentityStore
    from tests.miloco_household_fixture import Household, device

    house = Household(root, [])
    house.rows = [device('light', did=f'lamp{i}') for i in range(160)]
    calls = 0
    started = asyncio.Event()

    async def upstream(request):
        nonlocal calls
        if request.url.path.endswith('/status-batch'):
            calls += 1
            started.set()
            await asyncio.sleep(.15)
        return await house.serve(request)

    house.settings.transport = httpx.MockTransport(upstream)
    router = create_router(house.core, asyncio.Lock(), house.settings, SimpleNamespace(cameras=lambda: []),
                           None, SimpleNamespace())
    app = FastAPI()
    app.include_router(router)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://localhost") as client:
            async def view(passive):
                before = time.perf_counter()
                response = await client.get('/api/home/overview',
                    headers={'X-Friday-Refresh': 'passive'} if passive else {})
                elapsed = time.perf_counter()-before
                data = response.raise_for_status().json()
                assert data['connected'] and len(data['devices']) == len(house.rows)
                return elapsed*1000

            await view(False)
            for viewers in (1, 4):
                elapsed = []
                cpu = time.process_time()
                calls = 0
                for _ in range(8):
                    started.clear()
                    first = asyncio.create_task(view(viewers > 1))
                    await asyncio.wait_for(started.wait(), 5)
                    elapsed.extend(await asyncio.gather(first, *(view(True) for _ in range(viewers-1))))
                print(json.dumps(dict(viewers=viewers, http=len(elapsed), batches=calls,
                      p50_ms=round(statistics.median(elapsed), 1),
                      p95_ms=round(sorted(elapsed)[math.ceil(.95*len(elapsed))-1], 1),
                      cpu_ms_per_round=round((time.process_time()-cpu)*1000/8, 1))), flush=True)
    finally:
        await router.home_owner.close()
        await house.adapter.close()
        house.core.store.close()

    folder = root/'people'
    folder.mkdir(mode=0o700)
    store = IdentityStore(folder/'identity.sqlite')
    try:
        people = [SimpleNamespace(person_id=str(i), name=f'SIMULATED {i}', merged_into=None) for i in range(12)]
        store.sync_people(people)
        before = store.db.total_changes
        for _ in range(720):
            store.sync_people(people)
        print(json.dumps(dict(reconciliations=720, sqlite_row_changes=store.db.total_changes-before)))
    finally:
        store.close()


if __name__ == '__main__':
    if not __debug__:
        raise RuntimeError('合成基准需要开启断言')
    with tempfile.TemporaryDirectory() as temp:
        asyncio.run(measure(Path(temp)))
