"""只读取已选择的局域网接收器自身报告的播放状态、静音和音量。"""

import asyncio
import re
import socket
from urllib.parse import urljoin, urlsplit
from xml.etree import ElementTree as ET

import httpx

SSDP = ("239.255.255.250", 1900)
RENDERER = "urn:schemas-upnp-org:device:MediaRenderer:"
SERVICE = "urn:schemas-upnp-org:service:"
SOAP = "http://schemas.xmlsoap.org/soap/envelope/"


class ReceiverStateError(ValueError):
    pass


def endpoint(host, base, value):
    url = urljoin(base, value or "")
    parsed = urlsplit(url)
    if (
        not value
        or parsed.hostname != host
        or parsed.scheme not in {"http", "https"}
        or parsed.username
        or parsed.password
        or parsed.fragment
        or "\\" in url
    ):
        raise ReceiverStateError("receiver_state_unavailable")
    return url


async def descriptor_location(host):
    message = (
        'M-SEARCH * HTTP/1.1\r\nHOST: {}:1900\r\nMAN: "ssdp:discover"\r\n'
        "MX: 1\r\nST: " + RENDERER + "1\r\n\r\n"
    )
    loop = asyncio.get_running_loop()
    locations = set()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setblocking(False)
        for address in ((host, 1900), SSDP):
            await loop.sock_sendto(sock, message.format(address[0]).encode("ascii"), address)
        try:
            async with asyncio.timeout(1.5):
                while True:
                    data, peer = await loop.sock_recvfrom(sock, 8192)
                    if peer[0] != host:
                        continue
                    lines = data.decode("latin1").split("\r\n")
                    headers = {
                        k.lower(): v.strip()
                        for k, sep, v in (line.partition(":") for line in lines[1:])
                        if sep
                    }
                    if re.fullmatch(r"HTTP/1\.[01] 200(?: .*)?", lines[0]) and "location" in headers:
                        locations.add(endpoint(host, "", headers["location"]))
        except TimeoutError:
            pass
    if len(locations) != 1:
        raise ReceiverStateError("receiver_state_unavailable")
    return locations.pop()


async def xml(client, method, url, **options):
    async with client.stream(method, url, **options) as response:
        response.raise_for_status()
        content = bytearray()
        async for chunk in response.aiter_bytes():
            content.extend(chunk)
            if len(content) > 512 * 1024:
                raise ReceiverStateError("receiver_state_unavailable")
    if b"<!DOCTYPE" in content.upper():
        raise ReceiverStateError("receiver_state_unavailable")
    return ET.fromstring(content)


def services(host, location, root):
    renderers = [
        d for d in root.findall(".//{*}device") if (d.findtext("{*}deviceType") or "").startswith(RENDERER)
    ]
    if len(renderers) != 1:
        raise ReceiverStateError("receiver_state_unavailable")
    base = endpoint(host, location, root.findtext("{*}URLBase") or location)
    found = {}
    for row in renderers[0].findall("./{*}serviceList/{*}service"):
        kind = row.findtext("{*}serviceType") or ""
        match = re.fullmatch(SERVICE + r"(AVTransport|RenderingControl):[1-9][0-9]*", kind)
        if not match:
            continue
        name = match[1]
        if name in found:
            raise ReceiverStateError("receiver_state_unavailable")
        found[name] = (
            kind,
            endpoint(host, base, row.findtext("{*}controlURL")),
            endpoint(host, base, row.findtext("{*}SCPDURL")),
        )
    return found["AVTransport"], found["RenderingControl"]


async def read_volume(host, *, discover=descriptor_location, transport=None):
    """在该接收器自己的音量刻度上归一化；没有范围或状态时保留未知。"""
    try:
        location = endpoint(host, "", await discover(host))
        async with httpx.AsyncClient(
            transport=transport, timeout=3, follow_redirects=False, trust_env=False
        ) as client:
            av, render = services(host, location, await xml(client, "GET", location))

            async def read(service, action, field):
                kind, control, _ = service
                channel = "<Channel>Master</Channel>" if service == render else ""
                body = (
                    f'<s:Envelope xmlns:s="{SOAP}" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
                    f'<s:Body><u:{action} xmlns:u="{kind}"><InstanceID>0</InstanceID>{channel}'
                    f"</u:{action}></s:Body></s:Envelope>"
                )
                result = await xml(
                    client,
                    "POST",
                    control,
                    headers={"SOAPACTION": f'"{kind}#{action}"', "Content-Type": "text/xml; charset=utf-8"},
                    content=body,
                )
                return result.findtext(f"./{{{SOAP}}}Body/{{{kind}}}{action}Response/{{*}}{field}")

            state, muted, level, description = await asyncio.gather(
                read(av, "GetTransportInfo", "CurrentTransportState"),
                read(render, "GetMute", "CurrentMute"),
                read(render, "GetVolume", "CurrentVolume"),
                xml(client, "GET", render[2]),
            )
        if state not in {"STOPPED", "PAUSED_PLAYBACK", "NO_MEDIA_PRESENT"}:
            raise ReceiverStateError(
                "receiver_busy"
                if state in {"PLAYING", "RECORDING", "TRANSITIONING", "PAUSED_RECORDING"}
                else "receiver_state_unavailable"
            )
        if muted in {"1", "true", "yes"}:
            raise ReceiverStateError("receiver_muted")
        if muted not in {"0", "false", "no"}:
            raise ReceiverStateError("receiver_state_unavailable")
        variables = [
            v for v in description.findall(".//{*}stateVariable") if v.findtext("{*}name") == "Volume"
        ]
        if len(variables) != 1:
            raise ReceiverStateError("receiver_volume_unavailable")
        scale = variables[0].find("{*}allowedValueRange")
        if scale is None:
            raise ReceiverStateError("receiver_volume_unavailable")
        low, high, current = int(scale.findtext("{*}minimum")), int(scale.findtext("{*}maximum")), int(level)
        if not low <= current <= high or low == high:
            raise ReceiverStateError("receiver_volume_unavailable")
        return (current - low) / (high - low)
    except ReceiverStateError:
        raise
    except (OSError, KeyError, TypeError, ValueError, ET.ParseError, httpx.HTTPError, TimeoutError):
        raise ReceiverStateError("receiver_state_unavailable") from None
