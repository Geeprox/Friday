"""旧来源、旧授权与旧执行记录必须在任何网络 I/O 前终止。"""
import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from homeplane.api import create_app
from homeplane.action_contracts import LightExecutionTrace
from tests.test_homeplane_actions import close, plan, rig


def test_injected_unsupported_source_is_rejected_before_any_io(tmp_path):
    class RetiredSource:
        snapshot = AsyncMock(side_effect=AssertionError("retired reader invoked"))
        subscribe = AsyncMock(side_effect=AssertionError("retired stream invoked"))

    old = RetiredSource()
    with pytest.raises(ValueError, match="unsupported_household_source"):
        create_app(old, db_path=tmp_path / "journal.sqlite", settings_path=tmp_path / "settings.json")
    old.snapshot.assert_not_called()
    old.subscribe.assert_not_called()


@pytest.mark.asyncio
async def test_old_grant_and_historical_outcome_cannot_use_current_home(tmp_path, monkeypatch):
    core, _, _, calls, _, old_grant, home = await rig(tmp_path)
    try:
        historical = {"enabled": True, "ha_instance": "old-home", "scope": "all_registered_devices",
                      "ha_url": "http://retired.invalid", "operations": ["light.set"]}
        old_grant.write_text(json.dumps(historical))
        old_grant.chmod(0o600)
        await home.grants(False)
        result = await plan(core)
        assert result.status == "rejected" and not calls and not core.actions.policy_report()["enabled"]
        data = result.model_dump()
        data.pop("route")
        data.update(status="unknown_outcome", code="interrupted_send_requires_readback", real_write_attempted=True)
        receipt = LightExecutionTrace.model_validate(data)
        core.store.save_light_action(receipt, expected_status=result.status)
        monkeypatch.setattr(core, "snapshot", AsyncMock(side_effect=AssertionError("history touched the home")))
        assert (await core.actions.reconcile(receipt.action_id)) == receipt
        assert (await core.actions.execute(receipt.action_id)) == receipt
        assert core.store.light_action(receipt.action_id).route == "ha-scoped-light"
        assert json.loads(old_grant.read_text()) == historical and not calls
    finally:
        await close(core)
