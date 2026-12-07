import asyncio
import importlib.util
import json
import os
import struct
import sys
import threading
import time
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from scripts import ktv_renderer_state as renderer

SPEC = importlib.util.spec_from_file_location(
    "ktv_network_audio", Path(__file__).parents[1] / "scripts/ktv_network_audio.py"
)
ktv = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ktv)


def header(frames=441, *, rate=44100, channels=2):
    size = frames * channels * 2
    return struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        size + 36,
        b"WAVE",
        b"fmt ",
        16,
        1,
        channels,
        rate,
        rate * channels * 2,
        channels * 2,
        16,
        b"data",
        size,
    )


class Config:
    def __init__(self, name="已选择的媒体播放器", identifier="SYNTHETIC-JBL", address="192.168.1.2"):
        self.name, self.address = name, address
        self.service = SimpleNamespace(identifier=identifier)
        self.service.pairing = "optional"
        self.service.credentials = None

    def get_service(self, protocol):
        return self.service if protocol == "RAOP" else None


def test_identity_never_falls_back_to_same_name_or_different_receiver():
    with pytest.raises(ktv.Unavailable) as mismatch:
        ktv.exact_receiver([Config(identifier="another")], "SYNTHETIC-JBL", "RAOP")
    assert mismatch.value.code == "receiver_not_found"
    receiver = Config(name="Different speaker brand")
    assert ktv.exact_receiver([receiver], "SYNTHETIC-JBL", "RAOP") is receiver
    with pytest.raises(ktv.Unavailable) as duplicate:
        ktv.exact_receiver([Config(), Config()], "SYNTHETIC-JBL", "RAOP")
    assert duplicate.value.code == "receiver_identity_ambiguous"


@pytest.mark.parametrize(
    "host", ["8.8.8.8", "127.0.0.1", "169.254.1.1", "224.1.1.1", "0.0.0.0", "example.com", "::1"]
)
def test_network_target_is_private_ipv4_only(host):
    with pytest.raises(ktv.Unavailable) as error:
        ktv.private_host(host)
    assert error.value.code == "private_ipv4_required"


@pytest.mark.asyncio
async def test_silent_discovery_exports_all_identified_receivers_and_private_report(tmp_path, monkeypatch):
    monkeypatch.setattr(ktv, "ROOT", tmp_path)
    calls = []

    async def scan(loop, **kwargs):
        calls.append(kwargs)
        return [
            Config(),
            Config("Another receiver", identifier="SYNTHETIC-SECOND"),
            Config("TV receiver", identifier="SYNTHETIC-THIRD"),
        ]

    report = tmp_path / "discovery.json"
    result = await ktv.discover(report, scan=scan, protocol="RAOP")
    assert result["status"] == "ready" and len(result["devices"]) == 3
    assert result["devices"][0]["identifier"] == "SYNTHETIC-JBL"
    assert calls == [{"timeout": 5}]
    assert report.stat().st_mode & 0o777 == 0o600
    assert result["raw_audio_saved"] is False and result["system_audio_redirected"] is False
    assert result["physical_audio_confirmed"] is False


def test_live_wav_replays_header_and_consumes_exact_pcm_without_disk():
    reader, writer = os.pipe()
    try:
        pcm = struct.pack("<hhhh", 1, -1, 2, -2)
        data = header(frames=2) + pcm
        os.write(writer, data)
        os.close(writer)
        writer = None
        source = ktv.LiveWav(reader, threading.Event(), 1)
        assert source.read(12) + source.read(1024) == data
        assert source.read(1024) == b""
        assert source.bytes_read == 8
        assert source.seekable() is False
        source.close()
    finally:
        os.close(reader)
        if writer is not None:
            os.close(writer)


def test_wrong_format_is_rejected_before_pcm_is_read():
    reader, writer = os.pipe()
    try:
        os.write(writer, header(rate=48000))
        with pytest.raises(ktv.Unavailable) as error:
            ktv.LiveWav(reader, threading.Event(), 1)
        assert error.value.code == "wav_format_unsupported"
    finally:
        os.close(reader)
        os.close(writer)


def test_cancellation_releases_worker_waiting_for_live_input():
    reader, writer = os.pipe()
    stopped = threading.Event()
    try:
        os.write(writer, header())
        source = ktv.LiveWav(reader, stopped, 1)
        result = []
        worker = threading.Thread(target=lambda: result.append(source.read(4096)))
        worker.start()
        time.sleep(0.02)
        stopped.set()
        worker.join(0.5)
        assert not worker.is_alive()
        assert result == [header()]
        source.close()
    finally:
        stopped.set()
        os.close(reader)
        os.close(writer)


def test_report_never_serializes_exception_or_claims_audibility(tmp_path, monkeypatch):
    monkeypatch.setattr(ktv, "ROOT", tmp_path)
    report = tmp_path / "failure.json"
    result = ktv.write_report(report, "unavailable", "secret-token-from-exception")
    assert result["code"] == "stream_unavailable"
    assert "secret-token" not in report.read_text()
    assert not json.loads(report.read_text())["physical_audio_confirmed"]


def test_report_rejects_symlink(tmp_path, monkeypatch):
    monkeypatch.setattr(ktv, "ROOT", tmp_path)
    original = tmp_path / "original.json"
    original.write_text("preserve")
    link = tmp_path / "report.json"
    link.symlink_to(original)
    with pytest.raises(ktv.Unavailable) as error:
        ktv.write_report(link, "unavailable")
    assert error.value.code == "report_unavailable" and original.read_text() == "preserve"


def fake_pyatv(monkeypatch):
    root = ModuleType("pyatv")
    root.connect = AsyncMock()
    root.scan = AsyncMock()
    const = ModuleType("pyatv.const")
    const.Protocol = SimpleNamespace(RAOP="RAOP")
    const.FeatureName = SimpleNamespace(StreamFile="file")
    const.FeatureState = SimpleNamespace(Available="available")
    const.PairingRequirement = SimpleNamespace(Mandatory="mandatory")
    interface = ModuleType("pyatv.interface")
    interface.MediaMetadata = lambda **kwargs: SimpleNamespace(**kwargs)
    for name, value in [("pyatv", root), ("pyatv.const", const), ("pyatv.interface", interface)]:
        monkeypatch.setitem(sys.modules, name, value)
    return root


@pytest.mark.asyncio
@pytest.mark.parametrize("cancelled", [False, True])
async def test_stream_seeds_existing_volume_and_closes_own_device_on_all_exits(
    tmp_path, monkeypatch, cancelled
):
    fake_pyatv(monkeypatch)
    monkeypatch.setattr(ktv, "ROOT", tmp_path)
    reader, writer = os.pipe()
    os.write(writer, header(frames=2) + struct.pack("<hhhh", 1, -1, 2, -2))
    os.close(writer)
    stopped = threading.Event()
    closed = []

    async def cleanup():
        closed.append(True)

    async def send(source, **kwargs):
        assert kwargs["metadata"].title == "Friday KTV 试听"
        if cancelled:
            raise asyncio.CancelledError()
        while await asyncio.to_thread(source.read, 4096):
            pass

    volume = AsyncMock()
    device = SimpleNamespace(
        features=SimpleNamespace(get_feature=lambda _: SimpleNamespace(state="available")),
        audio=SimpleNamespace(set_volume=volume),
        stream=SimpleNamespace(stream_file=send),
        close=lambda: [cleanup()],
    )
    args = SimpleNamespace(
        host="192.168.1.2",
        identifier="SYNTHETIC-JBL",
        seconds=1,
        report=tmp_path / "stream.json",
        transport="raop",
    )
    with os.fdopen(reader, "rb") as pipe:
        monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=pipe))
        if cancelled:
            with pytest.raises(asyncio.CancelledError):
                await ktv.stream(
                    args,
                    stopped,
                    scan=AsyncMock(return_value=[Config()]),
                    connect=AsyncMock(return_value=device),
                    state=AsyncMock(return_value=0.35),
                )
        else:
            result = await ktv.stream(
                args,
                stopped,
                scan=AsyncMock(return_value=[Config()]),
                connect=AsyncMock(return_value=device),
                state=AsyncMock(return_value=0.35),
            )
            assert result["status"] == "completed" and result["bytes_consumed"] == 8
    volume.assert_awaited_once_with(35.0)
    assert stopped.is_set() and closed == [True]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state,mute,current,maximum,error",
    [
        ("STOPPED", "0", 36, 72, None),
        ("PAUSED_PLAYBACK", "0", 0, 72, None),
        ("PLAYING", "0", 36, 72, "receiver_busy"),
        ("NO_MEDIA_PRESENT", "1", 36, 72, "receiver_muted"),
        ("UNKNOWN", "0", 36, 72, "receiver_state_unavailable"),
        ("STOPPED", "UNKNOWN", 36, 72, "receiver_state_unavailable"),
        ("STOPPED", "0", 75, 72, "receiver_volume_unavailable"),
    ],
)
async def test_read_native_renderer_state_on_same_selected_host(state, mute, current, maximum, error):
    host = "192.0.2.32"
    location = f"http://{host}:8000/renderer/descriptor.xml"
    calls = []

    def reply(req):
        assert req.url.host == host
        calls.append((req.method, req.url.path))
        if req.url.path.endswith("descriptor.xml"):
            rows = "".join(
                f"<service><serviceType>{renderer.SERVICE}{s}:1</serviceType>"
                f"<controlURL>{s}/control</controlURL><SCPDURL>{s}/schema</SCPDURL></service>"
                for s in ("AVTransport", "RenderingControl")
            )
            xml = f"<root><device><deviceType>{renderer.RENDERER}1</deviceType><serviceList>{rows}</serviceList></device></root>"
        elif req.url.path.endswith("schema"):
            xml = f"<scpd><serviceStateTable><stateVariable><name>Volume</name><allowedValueRange><minimum>0</minimum><maximum>{maximum}</maximum></allowedValueRange></stateVariable></serviceStateTable></scpd>"
        else:
            kind, action = req.headers["soapaction"].strip('"').split("#")
            assert action in {"GetVolume", "GetMute", "GetTransportInfo"}
            key, value = {
                "GetVolume": ("CurrentVolume", current),
                "GetMute": ("CurrentMute", mute),
                "GetTransportInfo": ("CurrentTransportState", state),
            }[action]
            xml = f'<s:Envelope xmlns:s="{renderer.SOAP}"><s:Body><u:{action}Response xmlns:u="{kind}"><{key}>{value}</{key}></u:{action}Response></s:Body></s:Envelope>'
        return httpx.Response(200, text=xml)

    opts = {"discover": AsyncMock(return_value=location), "transport": httpx.MockTransport(reply)}
    if error:
        with pytest.raises(renderer.ReceiverStateError, match=error):
            await renderer.read_volume(host, **opts)
    else:
        assert await renderer.read_volume(host, **opts) == current / maximum
    assert len(calls) == 5


@pytest.mark.asyncio
async def test_renderer_descriptor_cannot_redirect_or_return_another_device():
    host = "192.0.2.1"

    async def wrong(_):
        return "http://192.0.2.2/desc"

    def never(_):
        pytest.fail("must not contact another host")

    with pytest.raises(renderer.ReceiverStateError):
        await renderer.read_volume(host, discover=wrong, transport=httpx.MockTransport(never))
    for url in ["http://u@192.0.2.1/control", "https://outside.invalid/x", "//192.0.2.9/path"]:
        with pytest.raises(renderer.ReceiverStateError):
            renderer.endpoint(host, "http://192.0.2.1:60/device.xml", url)


@pytest.mark.asyncio
@pytest.mark.parametrize("value,protocol,expected", [(17, "MRP", 0.17), (0, "MRP", None), (33, "RAOP", None)])
async def test_apple_only_receiver_never_seeds_raop_or_unobserved_default_volume(
    monkeypatch, value, protocol, expected
):
    from homeplane.embodied import airplay

    fake_pyatv(monkeypatch)
    const = sys.modules["pyatv.const"]
    const.Protocol.MRP = "MRP"
    const.FeatureName.Volume = "volume"
    monkeypatch.setattr(airplay, "_availability", AsyncMock(return_value="ready"))
    device = SimpleNamespace(
        audio=SimpleNamespace(main_protocol=protocol, volume=value),
        features=SimpleNamespace(get_feature=lambda _: SimpleNamespace(state="available")),
        close=lambda: [],
    )
    connect = AsyncMock(return_value=device)
    if expected is None:
        with pytest.raises(ktv.Unavailable) as caught:
            await ktv.apple_volume(Config(), connect)
        assert caught.value.code == "receiver_volume_unavailable"
    else:
        assert await ktv.apple_volume(Config(), connect) == expected
