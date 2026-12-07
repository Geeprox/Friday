import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from friday import providers
from friday.config import Settings
from homeplane.arl import ARLError
from scripts import check_planner


@pytest.mark.parametrize("allowed", [True, False])
async def test_planner_diagnostic_uses_authorized_model_with_synthetic_devices(tmp_path, monkeypatch, allowed):
    requests = []

    async def complete(scenario, prompt, *, request_id, deadline):
        assert scenario == "home_planning"
        context = json.loads(prompt.split("\nContext: ")[1])
        requests.append(UUID(request_id))
        assert context["model_request_id"] == request_id
        assert {item["id"] for item in context["devices"]} == {
            "light.living", "light.bedroom", "light.camera_indicator", "climate.living",
        }
        if context["request"].startswith("关闭"):
            steps = [{"entity_id": "light.living", "service": "turn_off"}]
        else:
            condition = {"entity_id": "climate.living", "attribute": "current_temperature",
                         "operation": "gt", "value": 28}
            steps = [
                {"entity_id": "climate.living", "service": "set_hvac_mode", "parameters": {"hvac_mode": "cool"},
                 "conditions": [condition]},
                {"entity_id": "climate.living", "service": "set_temperature", "parameters": {"temperature": 26},
                 "conditions": [condition]},
                {"entity_id": "light.living", "service": "turn_on", "parameters": {"brightness_pct": 30},
                 "conditions": [condition]},
            ]
        return {"text": json.dumps({"summary": "合成规划", "steps": steps})}

    runtime = SimpleNamespace(complete_scenario=complete, close=AsyncMock())
    monkeypatch.setattr(providers, "runtime_for", lambda settings: runtime)
    monkeypatch.setattr(check_planner, "load_settings", lambda: Settings(arl_model_tasks_enabled=allowed))
    monkeypatch.chdir(tmp_path)
    output = tmp_path / "data/planner-verification.json"
    if allowed:
        await check_planner.main()
        assert len(set(requests)) == 2
        assert [len(row["plan"]["steps"]) for row in json.loads(output.read_text())] == [1, 3]
    else:
        with pytest.raises(ARLError, match="application_model_opt_in_required"):
            await check_planner.main()
        assert not requests and not output.exists()
    runtime.close.assert_awaited_once()
