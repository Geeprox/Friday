"""米家手动场景按已选家庭、稳定场景 ID 及独立授权执行。"""

from __future__ import annotations

from urllib.parse import quote
from uuid import NAMESPACE_URL, UUID, uuid5

from .miloco_scope import selected_home
from .miloco_device_access import ControlScope, MilocoAccess
from .miloco_devices import MilocoDevices, _path_addressable
from .miloco_protocol import MilocoError, index_rows, miloco_digest


class MilocoScenes:
    def __init__(self, service: MilocoDevices):
        self.service = service
        self.access = MilocoAccess(service.settings.path.parent)

    async def _inventory(self, client, origin):
        # 上游家庭目录每个场景仅带 ID 和名称，读取前后须选中同一家庭。
        scope, home_id = await selected_home(self.service, client, origin)
        home = await self.service._request(client, "GET", "home")
        if not isinstance(home, dict):
            raise MilocoError("miloco_invalid_response")
        rows = index_rows(home.get("scenes"), "scene_id")
        if await selected_home(self.service, client, origin) != (scope, home_id):
            raise MilocoError("miloco_scope_changed")
        return self._project(scope, home_id, rows)

    def _project(self, scope, home_id, rows):
        _, generation, paused, grants = self.access.permissions(ControlScope(scope, "scene"))
        scenes = []
        for scene_id, row in rows.items():
            name = row.get("scene_name")
            if not isinstance(name, str):
                raise MilocoError("miloco_invalid_response")
            ref = miloco_digest(["scene", scope, scene_id])
            revision = miloco_digest([ref, name])
            scenes.append(
                {
                    "id": ref,
                    "scene_id": scene_id,
                    "name": name,
                    "revision": miloco_digest([revision, generation]) if generation else revision,
                    "addressable": _path_addressable(scene_id),
                    "authorized": grants.get((scene_id, "trigger")) == revision,
                }
            )
        return {
            "connected": True,
            "source": "miloco",
            "scope": scope,
            "pause_generation": generation,
            "paused": paused,
            "home_id": home_id,
            "scenes": scenes,
            "create_supported": False,
            "create_upstream_status": 501,
        }

    async def listing(self, *, display=False):
        origin = self.service.settings.miloco_origin
        async with self.service._client(expected_origin=origin) as client:
            if display:
                result = await self.service.display_scenes(client, origin)
                if result is not None:
                    rows = index_rows(result.get("scenes"), "scene_id")
                    return self._project(result["scope"], result["home_id"], rows)
            return await self._inventory(client, origin)

    @staticmethod
    def _selected(catalog, scene_id, scope, revision):
        if catalog["paused"]:
            raise MilocoError("miloco_authority_required")
        if catalog["scope"] != scope:
            raise MilocoError("miloco_scope_changed")
        scene = next((row for row in catalog["scenes"] if row["scene_id"] == scene_id), None)
        if scene is None or scene["revision"] != revision:
            raise MilocoError("miloco_scene_changed")
        return scene

    async def grant(self, scene_id, scope, revision, enabled):
        target = ControlScope(scope, "scene")
        if enabled:
            catalog = await self.listing()
            scene = self._selected(catalog, scene_id, scope, revision)
            if not _path_addressable(scene_id):
                raise MilocoError("miloco_device_path_unsupported")
            self.access.grant(target, scene_id, "trigger", miloco_digest([scene["id"], scene["name"]]), True,
                              pause_generation=catalog["pause_generation"])
        else:
            self.access.grant(target, scene_id, "trigger", None, False)
        return {"enabled": enabled, "scene_id": scene_id, "revision": revision}

    async def trigger(self, scene_id, scope, revision, request_id):
        origin = self.service.settings.miloco_origin
        async with self.service._client(expected_origin=origin) as client:
            catalog = await self._inventory(client, origin)
            scene = self._selected(catalog, scene_id, scope, revision)
            return await self._dispatch(client, scene, catalog, request_id)

    async def _dispatch(self, client, scene, catalog, request_id):
        scope = catalog["scope"]
        scene_id = scene["scene_id"]
        revision = scene["revision"]
        if not _path_addressable(scene_id):
            raise MilocoError("miloco_device_path_unsupported")
        path = "scenes/" + quote(scene_id, safe="") + "/trigger"
        previous = self.access.claim(
            str(request_id),
            miloco_digest(["scene", scope, scene_id, revision]),
            ControlScope(scope, "scene"),
            scene_id,
            {"trigger": miloco_digest([scene["id"], scene["name"]])},
            pause_generation=catalog["pause_generation"],
        )
        result = {
            "status": "unknown",
            "acknowledged": False,
            "physically_confirmed": False,
            "scene": scene["id"],
        }
        if previous is not None:
            return {**result, **previous}
        try:
            reply = await self.service._request(client, "POST", path)
            if reply is None:
                result.update(status="accepted", acknowledged=True)
        except MilocoError as exc:
            if str(exc) == "miloco_authorization_required":
                result["status"] = "rejected"
        self.access.finish(str(request_id), result)
        return result

    async def legacy_trigger(self, ref, revision, event_id):
        try:
            request_id = UUID(event_id)
        except ValueError:
            request_id = uuid5(NAMESPACE_URL, "friday:miloco:scene:" + event_id)
        origin = self.service.settings.miloco_origin
        async with self.service._client(expected_origin=origin) as client:
            catalog = await self._inventory(client, origin)
            row = next((row for row in catalog["scenes"] if row["id"] == ref), None)
            if row is None or row["revision"] != revision:
                raise MilocoError("miloco_scene_changed")
            return await self._dispatch(client, row, catalog, request_id)
