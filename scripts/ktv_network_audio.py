#!/usr/bin/env python3
"""将有限的立体声 WAV 通过独立 RAOP 连接发送至明确选择的接收器。"""
from __future__ import annotations

import argparse
import asyncio
import io
import ipaddress
import json
import logging
import os
import select
import signal
import struct
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MAX_SECONDS = 30
FRAME_BYTES = 4
SAMPLE_RATE = 44100
MAX_BUFFER = 65536
CODES = frozenset({"none", "invalid_arguments", "private_ipv4_required", "dependency_unavailable",
                   "receiver_not_found", "receiver_identity_ambiguous", "receiver_pairing_required",
                   "receiver_volume_unavailable", "receiver_busy", "receiver_muted", "connection_unavailable",
                   "stream_unavailable", "wav_header_invalid", "wav_format_unsupported", "wav_input_timeout",
                   "wav_input_truncated", "cancelled", "deadline_exceeded", "report_unavailable"})
CODES = CODES | {"receiver_state_unavailable"}
JOURNAL = None
PHASE = "startup"
PHASES = {"startup", "discover", "receiver_state", "connect", "volume", "wav_header", "send", "close"}


class Unavailable(Exception):
    def __init__(self, code: str):
        self.code = code if code in CODES else "stream_unavailable"


def private_host(value: str) -> str:
    try:
        host = ipaddress.IPv4Address(value)
    except (ValueError, TypeError) as exc:
        raise Unavailable("private_ipv4_required") from exc
    if not host.is_private or any((host.is_loopback, host.is_link_local, host.is_multicast,
                                   host.is_unspecified, host.is_reserved)):
        raise Unavailable("private_ipv4_required")
    return str(host)


def write_report(path: Path, status: str, code: str = "none", **extra) -> dict:
    if code not in CODES:
        code = "stream_unavailable"
    value = {"schema_version": 1, "status": status, "code": code,
             "transport": "raop", "independent_connection": True,
             "system_audio_redirected": False, "raw_audio_saved": False,
             "physical_audio_confirmed": False, "end_to_end_latency_measured": False, **extra}
    if JOURNAL is not None:
        start = status in {"discovering", "connecting", "streaming"}
        mapped = ("flow_cancelled" if code == "cancelled" else "deadline_exceeded" if code.endswith("timeout")
                  or code == "deadline_exceeded" else "runtime_busy" if code == "receiver_busy"
                  else "unsupported" if code in {"wav_header_invalid", "wav_format_unsupported", "invalid_arguments"}
                  else "transport_error" if code != "none" else "none")
        result = ("cancelled" if code == "cancelled" else "timeout" if mapped == "deadline_exceeded"
                  else "unavailable" if status == "unavailable" else "ok")
        JOURNAL.record("service.start" if start else "service.stop", "start" if start else "result",
                       result=result, code=mapped)
        value["diagnostic_logging_available"] = JOURNAL.disk_available is True
    try:
        parent = path.parent.resolve(strict=True)
        if not parent.is_relative_to(ROOT) or path.is_symlink():
            raise OSError()
        fd, name = tempfile.mkstemp(prefix=".ktv-network-", dir=parent)
        try:
            with os.fdopen(fd, "w") as handle:
                os.fchmod(handle.fileno(), 0o600)
                json.dump(value, handle, ensure_ascii=False, separators=(",", ":"))
            os.replace(name, path)
        finally:
            Path(name).unlink(missing_ok=True)
    except OSError as exc:
        raise Unavailable("report_unavailable") from exc
    return value


def raop_identifier(config, protocol) -> str | None:
    service = config.get_service(protocol)
    return service.identifier if service and service.identifier else None


def exact_receiver(configs, identifier: str, protocol):
    selected = [config for config in configs
                if raop_identifier(config, protocol) == identifier]
    if len(selected) != 1:
        raise Unavailable("receiver_identity_ambiguous" if selected else "receiver_not_found")
    private_host(str(selected[0].address))
    return selected[0]


async def discover(report: Path, *, scan=None, protocol=None) -> dict:
    if scan is None:
        try:
            from pyatv import scan
            from pyatv.const import Protocol
        except ImportError as exc:
            raise Unavailable("dependency_unavailable") from exc
        protocol = Protocol.RAOP
    write_report(report, "discovering")
    configs = await asyncio.wait_for(scan(asyncio.get_running_loop(), timeout=5), 8)
    devices = []
    for config in configs:
        identifier = raop_identifier(config, protocol)
        if identifier:
            devices.append({"name": config.name, "identifier": identifier,
                            "host": private_host(str(config.address)), "transport": "raop"})
    return write_report(report, "ready", devices=devices)


class LiveWav(io.BufferedIOBase):
    """Pipe reader with finite bytes, cancellation and bounded reads.

    miniaudio reads on worker threads. select's small timeout lets a cancelled
    protocol operation release those threads instead of leaving them on stdin.
    """
    name = "FridayLivePCM"

    def __init__(self, fd: int, stopped: threading.Event, seconds: int):
        self.fd = fd
        self.stopped = stopped
        self.deadline = time.monotonic() + 40
        self.bytes_read = 0
        self.data_bytes = 0
        self.header = self._read_exact(44, first=True)
        if len(self.header) != 44:
            raise Unavailable("wav_header_invalid")
        riff, riff_size, wave, fmt, fmt_size, encoding, channels, rate, byte_rate, alignment, bits, data, size = \
            struct.unpack("<4sI4s4sIHHIIHH4sI", self.header)
        if (riff, wave, fmt, data) != (b"RIFF", b"WAVE", b"fmt ", b"data") or fmt_size != 16:
            raise Unavailable("wav_header_invalid")
        if (encoding, channels, rate, byte_rate, alignment, bits) != (1, 2, 44100, 176400, 4, 16):
            raise Unavailable("wav_format_unsupported")
        maximum = seconds * SAMPLE_RATE * FRAME_BYTES
        if not 0 < size <= maximum or size % FRAME_BYTES or riff_size != size + 36:
            raise Unavailable("wav_header_invalid")
        self.data_bytes = size
        self._pending = self.header

    def _read_exact(self, count: int, *, first=False) -> bytes:
        output = bytearray()
        idle_deadline = time.monotonic() + (8 if first else 5)
        while len(output) < count and not self.stopped.is_set():
            if time.monotonic() >= min(self.deadline, idle_deadline):
                raise Unavailable("wav_input_timeout")
            if not select.select([self.fd], [], [], 0.1)[0]:
                continue
            block = os.read(self.fd, count - len(output))
            if not block:
                break
            output.extend(block)
            idle_deadline = time.monotonic() + 5
        return bytes(output)

    def read(self, size=-1):
        if size == 0 or self.stopped.is_set():
            return b""
        count = min(MAX_BUFFER, size if size >= 0 else MAX_BUFFER)
        prefix = self._pending[:count]
        self._pending = self._pending[len(prefix):]
        remaining = min(count - len(prefix), self.data_bytes - self.bytes_read)
        data = self._read_exact(remaining) if remaining > 0 else b""
        self.bytes_read += len(data)
        return prefix + data

    def seekable(self):
        return False

    def readable(self):
        return True

    def close(self):
        self.stopped.set()
        super().close()


async def apple_volume(config, connect):
    from pyatv.const import FeatureName, FeatureState, Protocol

    from homeplane.embodied.airplay import Unavailable as AirPlayError
    from homeplane.embodied.airplay import _availability

    device = await asyncio.wait_for(connect(config, asyncio.get_running_loop()), 6)
    try:
        if await _availability(device) == "busy":
            raise Unavailable("receiver_busy")
        if (getattr(device.audio, "main_protocol", None) != Protocol.MRP
                or device.features.get_feature(FeatureName.Volume).state != FeatureState.Available):
            raise Unavailable("receiver_volume_unavailable")
        value = device.audio.volume
        # MRP 在收到设备首条音量报告前返回 0.0；不能用这一初值覆盖接收器音量。
        if type(value) not in {int, float} or not 0 < value <= 100:
            raise Unavailable("receiver_volume_unavailable")
        return value / 100
    except AirPlayError:
        raise Unavailable("receiver_state_unavailable") from None
    finally:
        tasks = device.close()
        if tasks:
            await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 2)


async def stream(args, stopped: threading.Event, *, scan=None, connect=None, state=None):
    global PHASE
    try:
        from pyatv import connect as pyatv_connect
        from pyatv import scan as pyatv_scan
        from pyatv.const import FeatureName, FeatureState, PairingRequirement, Protocol
        from pyatv.interface import MediaMetadata
    except ImportError as exc:
        raise Unavailable("dependency_unavailable") from exc
    scan = scan or pyatv_scan
    connect = connect or pyatv_connect
    host = private_host(args.host)
    PHASE = "discover"
    write_report(args.report, "connecting", max_seconds=args.seconds)
    configs = await asyncio.wait_for(scan(asyncio.get_running_loop(), hosts=[host], timeout=3), 5)
    config = exact_receiver(configs, args.identifier, Protocol.RAOP)
    if private_host(str(config.address)) != host:
        raise Unavailable("receiver_not_found")
    service = config.get_service(Protocol.RAOP)
    if service.pairing == PairingRequirement.Mandatory and not service.credentials:
        raise Unavailable("receiver_pairing_required")
    PHASE = "connect"
    device = await asyncio.wait_for(connect(config, asyncio.get_running_loop(), protocol=Protocol.RAOP), 6)
    source = None
    try:
        version = getattr(args, "raop_version", "auto")
        if version != "auto":
            from pyatv.settings import AirPlayVersion
            device.settings.protocols.raop.protocol_version = AirPlayVersion.V1 if version == "1" else AirPlayVersion.V2
        if device.features.get_feature(FeatureName.StreamFile).state != FeatureState.Available:
            raise Unavailable("stream_unavailable")
        PHASE = "wav_header"
        source = await asyncio.to_thread(LiveWav, sys.stdin.buffer.fileno(), stopped, args.seconds)
        PHASE = "receiver_state"
        from scripts.ktv_renderer_state import ReceiverStateError, read_volume
        state_source = "direct_upnp"
        try:
            volume = await (state or read_volume)(host)
        except ReceiverStateError as error:
            if str(error) in {"receiver_busy", "receiver_muted"}:
                raise Unavailable(str(error)) from None
            if not any(config.get_service(protocol) for protocol in (Protocol.MRP, Protocol.AirPlay)):
                raise Unavailable(str(error)) from None
            state_source = "direct_mrp"
            volume = await apple_volume(config, connect)
        if stopped.is_set():
            return write_report(args.report,"completed","cancelled",bytes_consumed=source.bytes_read)
        # pyatv 的 RAOP 连接缺少 initialVolume 时默认使用 33%；传入同一接收器的实测值。
        PHASE = "volume"
        await asyncio.wait_for(device.audio.set_volume(volume * 100), 3)
        PHASE = "send"
        write_report(args.report, "streaming", max_seconds=args.seconds,
                     receiver_volume=volume, receiver_volume_seeded_from_existing_state=True, receiver_state_source=state_source,
                     protocol_stream_started=True, protocol_version=version)
        await device.stream.stream_file(source, metadata=MediaMetadata(title="Friday KTV 试听"))
        if stopped.is_set():
            return write_report(args.report, "completed", "cancelled", bytes_consumed=source.bytes_read)
        if source.bytes_read < source.data_bytes:
            raise Unavailable("wav_input_truncated")
        return write_report(args.report, "completed", bytes_consumed=source.bytes_read,
                            receiver_volume=volume, receiver_state_source=state_source, backend_completed=True)
    finally:
        stopped.set()
        if source:
            source.close()
        tasks = device.close()
        if tasks:
            try:
                await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 2)
            except asyncio.TimeoutError:
                pass


async def execute(args) -> int:
    global PHASE
    PHASE = "startup"
    stopped = threading.Event()
    loop = asyncio.get_running_loop()
    current = asyncio.current_task()
    def cancel():
        stopped.set()
        current.cancel()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, cancel)
    try:
        if args.discover:
            await discover(args.report)
        else:
            await asyncio.wait_for(stream(args, stopped), 40)
        return 0
    except asyncio.CancelledError:
        write_report(args.report, "completed", "cancelled")
        return 0
    except asyncio.TimeoutError:
        write_report(args.report, "unavailable", "deadline_exceeded")
        return 1
    except Unavailable as exc:
        write_report(args.report, "unavailable", exc.code)
        return 1
    except Exception as exc:
        error_type = type(exc).__name__
        allowed_types = {"KeyError", "ProtocolError", "AuthenticationError", "ConnectionFailedError", "TypeError",
                         "AttributeError", "OSError", "InvalidStateError", "NoServiceError", "NotSupportedError",
                         "ValueError", "RuntimeError", "ConnectionRefusedError", "ConnectionResetError",
                         "HttpError", "PlaybackError", "InvalidResponseError", "OperationTimeoutError",
                         "DecodeError", "NoCredentialsError", "InvalidCredentialsError", "BackOffError"}
        http_status = getattr(exc, "status_code", None)
        write_report(args.report, "unavailable", "connection_unavailable",
                     failure_phase=PHASE if PHASE in PHASES else "startup",
                     error_type=error_type if error_type in allowed_types else "unknown",
                     http_status=http_status if type(http_status) is int and 100 <= http_status <= 599 else None)
        return 1
    finally:
        stopped.set()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.remove_signal_handler(sig)


def main() -> int:
    global JOURNAL
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--discover", action="store_true")
    mode.add_argument("--stream", action="store_true")
    parser.add_argument("--identifier")
    parser.add_argument("--host")
    parser.add_argument("--seconds", type=int, default=30)
    parser.add_argument("--raop-version", choices=["auto", "1", "2"], default="auto")
    parser.add_argument("--transport", choices=["raop"], default="raop")
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    # Third-party logging can contain private endpoints. Only fixed reports are retained.
    logging.disable(logging.CRITICAL)
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    try:
        from homeplane.runtime_log import RuntimeLog
        JOURNAL = RuntimeLog(ROOT / ".artifacts/ktv-audio/network/journal")
    except ImportError:
        pass
    try:
        if not 1 <= args.seconds <= MAX_SECONDS or (args.stream and (not args.identifier or not args.host)):
            write_report(args.report, "unavailable", "invalid_arguments")
            return 1
        return asyncio.run(execute(args))
    except Unavailable:
        print(json.dumps({"status": "unavailable", "code": "report_unavailable"}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
