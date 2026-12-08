"""Slack Bot 的发送与回执解析。"""

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class DeliveryReceipt:
    remote_id: str | None = None
    code: str | None = None
    retry_after: float | None = None
    uncertain: bool = False
    accepted: bool = False


class SlackDelivery:
    async def send(self, client, *, token, channel, key, text, url=None):
        import httpx

        def escape(value):
            return value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

        body = escape(text)
        if url:
            body += "\n" + "<" + escape(url) + "|打开 Friday 看护>"
        try:
            response = await client.post(
                "https://slack.com/api/chat.postMessage",
                headers={"Authorization": "Bearer " + token},
                json={"channel": channel, "client_msg_id": key, "text": body,
                      "unfurl_links": False, "unfurl_media": False},
            )
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            return DeliveryReceipt(code="network_unavailable")
        except httpx.RequestError:
            return DeliveryReceipt(code="slack_response_missing", uncertain=True)

        if response.status_code == 429:
            try:
                retry = max(1, int(response.headers.get("Retry-After", "5")))
            except ValueError:
                retry = 5
            return DeliveryReceipt(code="slack_rate_limited", retry_after=retry)
        if response.status_code >= 500:
            return DeliveryReceipt(code="slack_unavailable", uncertain=True)
        if response.status_code >= 400:
            return DeliveryReceipt(code="slack_http_rejected", retry_after=120)

        try:
            data = response.json()
            remote_id = data.get("ts")
            if (data.get("ok") is True and data.get("channel") == channel and isinstance(remote_id, str)
                    and re.fullmatch(r"\d{8,}\.\d{6}", remote_id)):
                return DeliveryReceipt(remote_id=remote_id)
            reason = data.get("error")
        except (ValueError, AttributeError):
            reason = None
        if reason in ("invalid_auth", "not_authed", "missing_scope", "token_revoked", "token_expired",
                      "not_in_channel", "channel_not_found", "is_archived", "no_permission"):
            return DeliveryReceipt(code="slack_" + reason, retry_after=120)
        if reason in ("rate_limited", "ratelimited"):
            return DeliveryReceipt(code="slack_rate_limited", retry_after=5)
        return DeliveryReceipt(code="slack_receipt_unverified", uncertain=True)
