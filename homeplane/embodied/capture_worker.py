"""Bounded living-room video capture through the official local Miloco SDK."""

import asyncio
import collections
from functools import partial
import json
import logging
import os
import re
from pathlib import Path
import signal
import sys
import time
from types import SimpleNamespace

import cv2
import miot.camera as camera_sdk
from miot.camera import MIoTCamera
from miot.types import MIoTCameraCodec, MIoTCameraInfo, MIoTCameraStatus

from homeplane.embodied.local_motor import LocalMotor, check_motor_deadline
from homeplane.embodied.frame_sampling import LatestFrameEncoder, encode_frame
from homeplane.embodied.capture_health import CaptureHealth
from homeplane.embodied.capture_output import CaptureOutput
from homeplane.embodied.capture_decoder import install_decoder
from homeplane.embodied.camera_provenance import bind_capture_packet, camera_source_context
from homeplane.embodied.camera_audio import PCMFramer, voice_window_deadlines
from homeplane.embodied.paths import PRIVATE
from homeplane.embodied.paths import camera as registered_camera

OUTPUT = os.dup(1)
NULL = os.open(os.devnull, os.O_WRONLY)
os.dup2(NULL, 1)
os.dup2(NULL, 2)
logging.disable(logging.CRITICAL)
os.umask(0o077)
owner = None


class ObservedCamera(MIoTCamera):
    """Classify native transport diagnostics; discard the original log text."""

    _last_diagnostic = 0.0

    def _on_miot_camera_log(self, level, msg):
        now = time.monotonic()
        if now - self._last_diagnostic < 1:
            return
        text = msg.decode("utf-8", errors="replace").lower()
        categories = [
            x
            for x in ("timeout", "failed", "error", "tls", "http", "auth", "lan", "p2p", "relay", "connect")
            if x in text
        ]
        if not categories:
            return
        self._last_diagnostic = now
        permitted = {-1, -2, -3, -4, -20, -100, -101, -102, -103, -104, -110, 0, 200, 401, 403}
        codes = [
            int(n)
            for n in re.findall(r"(?:err(?:or)?|ret|result|code)\s*[:=]\s*(-?\d{1,6})(?!\d)", text)
            if int(n) in permitted
        ]
        self.diagnostics.append(
            {"type": "diagnostic", "stage": "native_transport", "categories": categories, "codes": codes[:4]}
        )


async def main(output, health):
    global owner
    emit = output.offer
    reader = asyncio.StreamReader()
    pipe, _ = await asyncio.get_running_loop().connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer
    )
    request = json.loads(await reader.readline())
    if request.get("source") != "miloco":
        raise ValueError("source_not_allowed")
    capture_session = request.get('capture_session', os.urandom(16).hex())
    if not isinstance(capture_session, str) or not re.fullmatch(r'[a-f0-9]{32}', capture_session):
        raise ValueError('invalid_capture_session')
    quality = int(os.environ.get("FRIDAY_CAMERA_QUALITY", "3"))
    if quality not in (2, 3):
        raise ValueError("quality_not_allowed")
    selected = registered_camera(request.get("camera"))
    device = selected["device"]
    from .miot_session import CaptureGrant, MiSession
    grant = CaptureGrant(MiSession(PRIVATE), selected)
    info = MIoTCameraInfo(**device, channel_count=1, camera_status=MIoTCameraStatus.DISCONNECTED)
    owner = ObservedCamera(cloud_server=selected.get("region", "cn"), access_token=await grant.load())
    owner.diagnostics = collections.deque(maxlen=8)
    parent_pid = int(os.environ['FRIDAY_CAPTURE_OWNER_PID'])
    started = health.started
    attention_until = 0.0
    audio_until = 0.0
    care_audio_until = 0.0
    video_until = 0.0
    audio_framer = PCMFramer(selected, capture_session)

    def raw_packet(packet):
        if packet.channel == 0:
            video = packet.codec_id in {MIoTCameraCodec.VIDEO_H264, MIoTCameraCodec.VIDEO_H265}
            if video:
                health.note('sdk_video', packet_bytes=len(packet.data))
            else:
                health.note('sdk_audio')
        if recording:
            recording.offer(packet)

    cv2.setNumThreads(1)

    def encoded(packet):
        packet['capture_session'] = capture_session
        packet['raw_fps'] = health.raw_fps()
        decoders = getattr(owner_camera[0], '_decoders', []) if owner_camera else []
        if decoders and hasattr(decoders[0], 'friday_status'):
            packet.update(decoders[0].friday_status())
        emit(bind_capture_packet(packet, selected))

    sampler = LatestFrameEncoder(encoded, quality=quality, encode=partial(encode_frame, binary=True),
        face_enabled=lambda: time.monotonic()<attention_until or request.get('identity') is True)
    sampler_task = asyncio.create_task(sampler.run())

    async def decoded(did, frame, timestamp, channel, recv_unix_ms, decoded_unix_ms):
        if channel == 0:
            if health.note('decoded_video'):
                emit({"type": "diagnostic", "stage": "first_decoded_frame"})
            sampler.offer(frame, recv_unix_ms/1000, decoded_unix_ms)

    async def decoded_audio(did, pcm, timestamp, channel, recv_unix_ms, decoded_unix_ms):
        if channel == 0 and health.note('decoded_audio'):
            emit({"type": "diagnostic", "stage": "first_decoded_audio"})
        if channel != 0 or time.monotonic() >= max(audio_until, care_audio_until):
            audio_framer.reset()
            return
        for packet in audio_framer.push(pcm.astype('<i2', copy=False).tobytes(),
                received=recv_unix_ms/1000, decoded=decoded_unix_ms/1000,
                wall=time.time(), mono=time.monotonic()):
            emit(packet)

    owner_camera = []
    recording = None
    stopping = asyncio.Event()
    try:
        database = os.environ.get("FRIDAY_CARE_RECORDING_DB")
        context = camera_source_context(selected)
        if database and Path(database).is_absolute() and context is not None:
            from homeplane.embodied.care_buffer import CaptureBuffer
            recording = CaptureBuffer(Path(database), selected["id"], context, capture_session)
            asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stopping.set)
        # 录像在解码前接收 SDK 包，预览仍沿用现有的抽样及云台会话。
        install_decoder(camera_sdk, on_packet=emit, relay_enabled=lambda:time.monotonic()<video_until,
                        on_raw_packet=raw_packet)
        await owner.init_async(frame_interval=3600000, enable_hw_accel=sys.platform == "darwin")
        emit({"type": "diagnostic", "stage": "native_initialized"})
        camera = await owner.create_camera_async(
            camera_info=info, frame_interval=3600000, enable_hw_accel=sys.platform == "darwin"
        )
        owner_camera.append(camera)
        emit({"type": "diagnostic", "stage": "camera_created"})

        async def status_changed(did, status):
            if status == MIoTCameraStatus.DISCONNECTED:
                health.note("sdk_disconnected")
                if recording:
                    recording.discontinuity()
            emit(
                {"type": "diagnostic", "stage": "native_status_" + str(getattr(status, "name", status))[:40]}
            )

        await camera.register_status_changed_async(status_changed)
        await camera.register_decode_video_frame_async(decoded, channel=0)
        await camera.register_decode_audio_frame_async(decoded_audio, channel=0)
        await camera.start_async(
            qualities=[SimpleNamespace(value=quality)],
            enable_audio=request.get("audio") is True or bool(recording and recording.enabled),
            enable_reconnect=True,
            enable_record=False,
        )
        emit({"type": "diagnostic", "stage": "camera_start_returned"})
        motor = None
        if request.get('motor') is True:
            try:
                motor = LocalMotor(camera)
            except RuntimeError:
                # 云台能力缺失不能终止视频与语音；具体动作继续在控制边界拒绝。
                emit({'type': 'diagnostic', 'stage': 'local_motor_unavailable'})

        async def controls():
            nonlocal audio_until, care_audio_until, attention_until, video_until
            while raw := await reader.readline():
                command = {}
                try:
                    command = json.loads(raw)
                    if command.get('action')=='video_window':
                        video_until=time.monotonic()+1.5 if command.get('enabled') is True else 0.0
                        continue
                    if command.get("action") in {"voice_window", "care_audio_window"}:
                        now = time.monotonic()
                        previously_open = max(audio_until, care_audio_until) > now
                        if command["action"] == "voice_window":
                            audio_until, attention_until = voice_window_deadlines(command, now)
                        else:
                            care_audio_until, _ = voice_window_deadlines(command, now)
                        if not previously_open or max(audio_until, care_audio_until) <= now:
                            audio_framer.reset()
                        continue
                    if command.get("action") != "motor_step":
                        continue
                    if request.get("motor") is not True:
                        raise ValueError("motor_not_owned")
                    if motor is None:
                        raise ValueError('local_motor_unavailable')
                    check_motor_deadline(command.get('expires_mono'))
                    result = await asyncio.to_thread(motor.step, command.get("direction"),
                                                     expires_mono=command['expires_mono'])
                    emit(dict(result, type="motor_result", request_id=command.get("request_id")))
                except Exception as e:
                    emit(
                        {
                            "type": "motor_result",
                            "request_id": command.get("request_id") if isinstance(command, dict) else None,
                            "error_class": type(e).__name__,
                            "error_code": 'motor_request_expired' if str(e)=='motor_request_expired' else 'local_motor_rejected',
                        }
                    )

        control_task = asyncio.create_task(controls())
        grant_task = asyncio.create_task(grant.follow(owner))
        next_progress = started
        while not stopping.is_set() and os.getppid() == parent_pid:
            await asyncio.sleep(0.25)
            now = time.monotonic()
            if grant_task.done():
                await grant_task
                break
            if sampler_task.done():
                await sampler_task
            if control_task.done():
                await control_task
                break
            while owner.diagnostics:
                emit(owner.diagnostics.popleft())
            failure = health.failure()
            if failure or now >= next_progress:
                emit(dict(health.snapshot(), failure=failure, output=output.status()))
                next_progress = now + .5
            if failure:
                emit({"type": "error", "reason": failure})
                break
    except Exception as error:
        emit({"type": "error", "reason": "source_unavailable", "error_class": type(error).__name__})
    finally:
        tasks = [sampler_task]
        if "control_task" in locals():
            tasks.append(control_task)
        if "grant_task" in locals():
            tasks.append(grant_task)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        pipe.close()
        if recording:
            await asyncio.to_thread(recording.close)
        try:
            await asyncio.wait_for(owner.deinit_async(), 4)
        except BaseException:
            pass


async def run_capture():
    health = CaptureHealth()
    stages = {"frame": "published_video", "audio": "published_audio"}

    def sent(kind):
        if kind in stages:
            health.note(stages[kind])

    output = CaptureOutput(OUTPUT, on_sent=sent)
    publisher = asyncio.create_task(output.run(), name="friday-camera-output")
    capture = asyncio.create_task(main(output, health), name="friday-camera-capture")
    try:
        await asyncio.wait({capture, publisher}, return_when=asyncio.FIRST_COMPLETED)
        if publisher.done():
            await publisher
            return
        try:
            await capture
        except Exception as error:
            output.offer(
                {"type": "error", "reason": "capture_initialization_failed", "error_class": type(error).__name__}
            )
        output.finish()
        await asyncio.wait_for(publisher, 1)
    except (BrokenPipeError, TimeoutError):
        # 父进程关流或停止读取时，回收本路采集和输出任务。
        pass
    finally:
        for task in (capture, publisher):
            if not task.done():
                task.cancel()
        await asyncio.gather(capture, publisher, return_exceptions=True)


if __name__ == "__main__":
    from homeplane.embodied.camera_guardian import exit_with_owner
    exit_with_owner(int(os.environ.get('FRIDAY_CAPTURE_OWNER_PID', '0')))
    asyncio.run(run_capture())
    os._exit(0)
