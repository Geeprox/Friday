"""故障建议只能唤醒现有监督器，完成判据来自原有恢复动作。"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from homeplane.care_recovery import suggest_retry
from homeplane.infrastructure import HouseholdInfrastructure, ServicePolicy
from tests.test_household_infrastructure import service
from tests.test_infrastructure_recovery import eventually


async def first_failures(owner):
    await owner.configure(ServicePolicy(enabled=True))
    await owner.start()
    await eventually(lambda: owner.failures == 1)
    for expected in (2, 3):
        owner.retry_at = 0
        owner.wakeup.set()
        await eventually(lambda: owner.failures >= expected or owner.failure is None)


@pytest.mark.asyncio
async def test_advisor_wakes_original_scope_and_safety_policy(tmp_path):
    worker = service()
    worker.process = None
    attempts = []
    observations = []
    restored = asyncio.Event()

    async def run(**options):
        attempts.append(options)
        if len(attempts) <= 3:
            raise OSError("fixture receive unavailable")
        worker.process = SimpleNamespace(returncode=None)
        restored.set()

    async def advise(snapshot, _request):
        observations.append(snapshot)
        return "retry_now"

    worker.ensure_background = run
    owner = HouseholdInfrastructure(worker, tmp_path / "policy.json", admitted=lambda: True,
                                    advisor=advise, interval=60)
    try:
        await first_failures(owner)
        policy = owner.path.read_bytes()
        task = owner.task
        await asyncio.wait_for(restored.wait(), 2)
        await eventually(lambda: owner.failure is None)
        assert owner.task is task and owner.path.read_bytes() == policy
        assert len(attempts) == 4 and all(entry == dict(interaction=True, open_privacy=False) for entry in attempts)
        assert observations == [dict(fault="service_unavailable", failed_attempts=3,
                                     owned_worker_running=False, camera_restore_pending=False,
                                     retry_after_seconds=8)]
    finally:
        await owner.close()


@pytest.mark.asyncio
async def test_delayed_model_cannot_reopen_capture_after_user_pause(tmp_path):
    worker = service()
    worker.process = None
    worker.ensure_background.side_effect = OSError("fixture")
    called = asyncio.Event()
    returned = asyncio.Event()

    async def delayed(_snapshot, _request):
        called.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            returned.set()
            return "retry_now"

    owner = HouseholdInfrastructure(worker, tmp_path / "policy.json", admitted=lambda: True,
                                    advisor=delayed, interval=60)
    try:
        await first_failures(owner)
        await asyncio.wait_for(called.wait(), 2)
        await owner.configure(owner.policy.model_copy(update={"enabled": False}))
        await asyncio.wait_for(returned.wait(), 2)
        await eventually(lambda: owner.advising is None)
        assert not worker.capture_enabled
        assert worker.ensure_background.await_count == 3
        assert not owner.report()["recovery"]["automatic"]
    finally:
        await owner.close()


@pytest.mark.asyncio
async def test_port_owned_by_other_process_stays_under_existing_retry_policy(tmp_path):
    worker = service()
    worker.ensure_background.side_effect = ValueError("embodied_port_owned")
    advisor = AsyncMock(return_value="retry_now")
    owner = HouseholdInfrastructure(worker, tmp_path / "policy.json", admitted=lambda: True,
                                    advisor=advisor, interval=60)
    try:
        await first_failures(owner)
        advisor.assert_not_awaited()
        assert owner.report()["recovery"]["retry_after_seconds"] > 0
    finally:
        await owner.close()


@pytest.mark.asyncio
async def test_model_contract_accepts_exact_single_action():
    outputs = iter([dict(action="retry_now", cmd="irrelevant"), dict(action="retry_now")])
    api = AsyncMock(side_effect=lambda *_args, **_options: dict(text=json.dumps(next(outputs))))
    intelligence = SimpleNamespace(client=SimpleNamespace(complete=api))
    settings = lambda: SimpleNamespace(recovery_advisor=True)
    diagnostic = {"fault": "service_unavailable", "failed_attempts": 3}
    assert await suggest_retry(settings, intelligence, diagnostic, "one") is None
    assert await suggest_retry(settings, intelligence, diagnostic, "two") == "retry_now"
    assert api.await_args.kwargs["scenario"] == "care_recovery"
    assert not await suggest_retry(lambda: None, intelligence, diagnostic, "three")
    assert api.await_count == 2
