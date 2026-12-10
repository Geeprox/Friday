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
