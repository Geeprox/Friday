"""在真实的满管道上验证控制让行、媒体顺序和发布回执。"""

import asyncio
import json
import os

import pytest

from homeplane.embodied.capture_output import CaptureOutput


@pytest.mark.asyncio
async def test_full_pipe_does_not_block_the_loop_and_sends_fresh_queued_media():
    read, write = os.pipe()
    reader = asyncio.StreamReader(limit=1024 * 1024)
    transport, _ = await asyncio.get_running_loop().connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader), os.fdopen(read, "rb", buffering=0))
    sent = []
    output = CaptureOutput(write, on_sent=sent.append)
    publisher = asyncio.create_task(output.run())
    try:
        image = "image" * 65536
        output.offer({"type": "frame", "id": 1, "jpeg": image})
        await asyncio.sleep(0)
        assert not sent

        for sample in range(1, 11):
            output.offer({"type": "audio", "sequence": sample})
        for sample in range(1, 7):
            output.offer({"type": "video", "sequence": sample})
        output.offer({"type": "capture_progress", "id": 1})
        output.offer({"type": "frame", "id": 2})
        output.offer({"type": "frame", "id": 3})
        output.offer({"type": "capture_progress", "id": 2})
        output.offer({"type": "motor_result", "request_id": 71})
        output.finish()

        async def receive():
            return [json.loads(await reader.readline()) for _ in range(15)]

        rows = await asyncio.wait_for(receive(), 2)
        await asyncio.wait_for(publisher, 2)
        assert rows[0] == {"type": "frame", "id": 1, "jpeg": image}
        assert rows[1:3] == [{"type": "motor_result", "request_id": 71},
                             {"type": "capture_progress", "id": 2}]
        assert [row["sequence"] for row in rows[3:10]] == list(range(4, 11))
        assert rows[10] == {"type": "frame", "id": 3}
        assert [row["sequence"] for row in rows[11:]] == list(range(3, 7))
        assert sent == [row["type"] for row in rows]
        status = output.status()
        assert status["pressured_packets"] >= 1
        assert (status["dropped_audio"], status["dropped_video"], status["replaced_frames"]) == (3, 2, 1)
    finally:
        publisher.cancel()
        await asyncio.gather(publisher, return_exceptions=True)
        os.close(write)
        transport.close()


@pytest.mark.asyncio
async def test_terminal_event_discards_queued_media():
    read, write = os.pipe()
    observable = []
    try:
        output = CaptureOutput(write, on_sent=observable.append)
        output.offer({"type": "frame", "id": 1})
        output.offer({"type": "audio", "id": 2})
        output.offer({"type": "error", "reason": "source_closed"})
        output.offer({"type": "frame", "id": 3})
        output.finish()
        await output.run()
        assert json.loads(os.read(read, 1024)) == {"type": "error", "reason": "source_closed"}
        assert observable == ["error"]
    finally:
        os.close(write)
        os.close(read)


@pytest.mark.asyncio
async def test_binary_frame_and_legacy_messages_share_one_ordered_pipe():
    import base64
    from homeplane.embodied.capture_output import packet_parts, read_packet
    from homeplane.embodied.media_packet import media_bytes, media_text
    jpeg = b'\xff\xd8\n{"type":"error"}\n' + bytes(range(256))*300 + b'\xff\xd9'
    raw = dict(type='frame', jpeg=jpeg, face_jpeg=jpeg*2, preview=jpeg[:128], capture_session='a'*32)
    audio = dict(type='audio', seq=1)
    reader = asyncio.StreamReader(limit=6_000_000)
    job = asyncio.create_task(read_packet(reader))
    for part in (*packet_parts(raw), *packet_parts(audio)):
        for pos in range(0, len(part), 4093):
            reader.feed_data(part[pos:pos+4093])
            await asyncio.sleep(0)
    reader.feed_eof()
    packet = await job
    assert packet == raw
    for key in ('jpeg', 'face_jpeg', 'preview'):
        image = media_bytes(packet, key)
        assert base64.b64decode(media_text(packet, key), validate=True) == raw[key]
        assert media_bytes(packet, key) is image
    assert await read_packet(reader) == audio
    assert await read_packet(reader) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("sizes", [[0, 0, 0], [1, False, 0], [1, -1, 0], [1], [2, 1, 6000000], None])
async def test_binary_frame_rejects_invalid_lengths_before_reading(sizes):
    from homeplane.embodied.capture_output import read_packet
    reader = asyncio.StreamReader()
    reader.feed_data(json.dumps(dict(type="frame", image_bytes=sizes)).encode()+b'\n')
    with pytest.raises(ValueError):
        await asyncio.wait_for(read_packet(reader), 1)


@pytest.mark.asyncio
async def test_truncated_frame_cannot_be_published():
    from homeplane.embodied.capture_output import read_packet
    reader = asyncio.StreamReader()
    reader.feed_data(b'{"type":"frame","image_bytes":[12,0,0]}\n123')
    reader.feed_eof()
    with pytest.raises(asyncio.IncompleteReadError):
        await read_packet(reader)
