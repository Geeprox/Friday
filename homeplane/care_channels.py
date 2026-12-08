"""看护渠道的协议与回执。各渠道只接受本机已经排队的摘要或片段。"""

import json
import logging
import re
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import httpx

from .care_slack import DeliveryReceipt, SlackDelivery


@dataclass(frozen=True)
class Target:
    kind: str
    address: str

    @property
    def queue(self):
        return self.address if self.kind == "slack" else f"{self.kind}:{self.address}"

    @property
    def credential(self):
        return "telegram" if self.kind == "telegram_video" else self.kind


def checked_credential(kind, value):
    if not value:
        return None
    if kind == "wecom":
        if value.startswith("https://"):
            try:
                parsed = urlsplit(value)
                if parsed.netloc != "qyapi.weixin.qq.com" or parsed.path != "/cgi-bin/webhook/send":
                    return None
                value, = parse_qs(parsed.query).get("key", [])
            except ValueError:
                return None
        return value if re.fullmatch(r"[0-9a-fA-F-]{32,36}", value) else None
    patterns = {
        "slack": r"xoxb-[a-zA-Z0-9-]+",
        "telegram": r"[0-9]{5,20}:[A-Za-z0-9_-]{20,120}",
        "notion": r"(?:ntn_|secret_)[A-Za-z0-9_-]{16,160}",
    }
    return value if re.fullmatch(patterns[kind], value) else None


class BotURLFilter(logging.Filter):
    def filter(self, record):
        # Bot API 把凭据放在请求地址里。常规 HTTP 日志只保留主机名。
        if isinstance(record.args, tuple):
            for index, item in enumerate(record.args):
                if isinstance(item, (httpx.URL, str)):
                    raw = str(item)
                    for host in ("api.telegram.org", "qyapi.weixin.qq.com"):
                        if raw.startswith(f"https://{host}/"):
                            args = list(record.args)
                            args[index] = f"https://{host}/…"
                            record.args = tuple(args)
                            break
        return True


_BOT_URL_FILTER = BotURLFilter()


def target_failure(kind, response, payload):
    parameters = payload.get("parameters")
    retry = parameters.get("retry_after") if isinstance(parameters, dict) else None
    if kind == "wecom" and payload.get("errcode") in (45009, 45033):
        return DeliveryReceipt(code="wecom_rate_limited", retry_after=60)
    if response.status_code == 429 or payload.get("error_code") == 429:
        try:
            after = max(1, int(retry or response.headers.get("Retry-After", 5)))
        except (ValueError, TypeError):
            after = 5
        return DeliveryReceipt(code=kind + "_rate_limited", retry_after=after)
    if response.status_code >= 500:
        return DeliveryReceipt(code=kind + "_unavailable", uncertain=True)
    if 400 <= response.status_code < 500 or payload.get("errcode") or payload.get("ok") is False:
        return DeliveryReceipt(code=kind + "_rejected", retry_after=120)
    return DeliveryReceipt(code=kind + "_receipt_unverified", uncertain=True)


def _json(response):
    try:
        data = response.json()
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def _paragraph(content, url=None):
    text = {"content": content}
    if url:
        text["link"] = {"url": url}
    return {"type": "paragraph", "paragraph": {"rich_text": [{"type": "text", "text": text}]}}


class CareChannels:
    def __init__(self):
        logging.getLogger("httpx").addFilter(_BOT_URL_FILTER)
        self.slack = SlackDelivery()

    async def send(self, client, target, *, token, key, text, url=None, video=None, reply_to=None,
                   title_property="名称"):
        if target.kind == "slack":
            return await self.slack.send(client, token=token, channel=target.address, key=key, text=text, url=url)
        try:
            if target.kind == "notion":
                return await self._notion(client, target, token, title_property, text, url)
            if target.kind == "wecom":
                return await self._wecom(client, token, text, url)
            return await self._telegram(client, target, token, text, url, video, reply_to)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            return DeliveryReceipt(code="network_unavailable")
        except httpx.RequestError:
            return DeliveryReceipt(code=target.credential + "_response_missing", uncertain=True)

    async def _wecom(self, client, token, text, url):
        # 相机名称也当作内容转义，防止格式字符吞掉回看链接。
        for ch in ("\\", "[", "]", "<", ">", "*", "`"):
            text = text.replace(ch, "\\" + ch)
        link = "\n[打开 Friday 看护](" + url.replace("(", "%28").replace(")", "%29") + ")" if url else ""
        content = text.encode()[:4096 - len(link.encode())].decode(errors="ignore") + link
        response = await client.post("https://qyapi.weixin.qq.com/cgi-bin/webhook/send", params={"key": token},
                                     json={"msgtype": "markdown", "markdown": {"content": content}})
        result = _json(response)
        if response.is_success and type(result.get("errcode")) is int and result["errcode"] == 0:
            return DeliveryReceipt(accepted=True)
        return target_failure("wecom", response, result)

    async def _telegram(self, client, target, token, text, url, video, reply_to):
        payload = {"chat_id": target.address}
        base = f"https://api.telegram.org/bot{token}"
        message = text + ("\n" + url if url else "")
        if video is not None:
            payload.update(caption=message[:1024], supports_streaming="true", disable_notification="true")
            if reply_to and reply_to.isdecimal():
                payload["reply_parameters"] = json.dumps(dict(message_id=int(reply_to), allow_sending_without_reply=True))
            with video.open("rb") as stream:
                response = await client.post(base + "/sendVideo", data=payload,
                                             files={"video": ("friday-care.mp4", stream, "video/mp4")},
                                             timeout=httpx.Timeout(42, connect=5))
        else:
            payload.update(text=message[:4096], link_preview_options={"is_disabled": True})
            response = await client.post(base + "/sendMessage", json=payload)
        data = _json(response)
        message_result = data.get("result")
        if response.is_success and data.get("ok") is True and isinstance(message_result, dict):
            chat = message_result.get("chat") or {}
            address = chat.get("username") if target.address.startswith("@") else chat.get("id")
            destination = target.address.lstrip("@").casefold()
            if str(address).casefold() == destination and type(message_result.get("message_id")) is int:
                return DeliveryReceipt(remote_id=str(message_result["message_id"]))
        return target_failure("telegram", response, data)

    async def _notion(self, client, target, token, title_property, text, url):
        headers = {"Authorization": "Bearer " + token, "Notion-Version": "2026-12-01"}
        title, _, summary = text.partition("\n")
        source = str(UUID(target.address))
        endpoint = f"https://api.notion.com/v1/data_sources/{source}/query"
        found = await client.post(endpoint, headers=headers, json={"filter": {
            "property": title_property, "title": {"equals": title}
        }, "page_size": 2})
        result = _json(found)
        pages = result.get("results")
        if not found.is_success or result.get("object") != "list" or not isinstance(pages, list):
            return target_failure("notion", found, result)
        if not pages and result.get("has_more"):
            return DeliveryReceipt(code="notion_search_incomplete", retry_after=15)
        if pages:
            existing = _notion_id(pages[0])
            return DeliveryReceipt(remote_id=existing) if existing else DeliveryReceipt(code="notion_receipt_unverified")
        content = [_paragraph(line) for line in summary.splitlines() if line]
        if url:
            content.append(_paragraph("打开 Friday 看护日报", url))
        created = await client.post("https://api.notion.com/v1/pages", headers=headers, json={
            "parent": {"type": "data_source_id", "data_source_id": source},
            "properties": {title_property: {"title": [{"type": "text", "text": {"content": title}}]}},
            "children": content,
        })
        result = _json(created)
        page = _notion_id(result)
        if created.is_success and page:
            return DeliveryReceipt(remote_id=page)
        return target_failure("notion", created, result)


def _notion_id(page):
    if not isinstance(page, dict) or page.get("object") != "page":
        return None
    try:
        return str(UUID(page["id"]))
    except (KeyError, ValueError, TypeError, AttributeError):
        return None
