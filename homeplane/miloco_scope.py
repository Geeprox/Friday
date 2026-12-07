"""读取当前服务、米家账号与唯一启用家庭的组合身份。"""

import asyncio

from .miloco_protocol import MilocoError, index_rows, miloco_digest


async def selected_home(service, client, origin):
    homes, user = await asyncio.gather(
        service._request(client, "GET", "scope/homes"),
        service._request(client, "GET", "user_info"),
    )
    if not isinstance(user, dict) or not isinstance(user.get("uid"), str) or not user["uid"]:
        raise MilocoError("miloco_authorization_required")
    home_id = active_home(homes)
    if service.settings.miloco_origin != origin:
        raise MilocoError("miloco_scope_changed")
    return miloco_digest([origin, user["uid"], home_id]), home_id


def active_home(homes, *, allow_empty=False):
    rows = index_rows(homes, "home_id").values()
    if any(type(row.get("in_use")) is not bool for row in rows):
        raise MilocoError("miloco_invalid_response")
    selected = [row["home_id"] for row in rows if row["in_use"]]
    if not selected and allow_empty:
        return None
    if len(selected) != 1:
        raise MilocoError("miloco_scope_changed")
    return selected[0]
