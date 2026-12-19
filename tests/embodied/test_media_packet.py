"""测试单包复用、二进制边界及出错时停止读取，不启动真实设备。"""

import base64
import io
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from homeplane.embodied import media_packet, room_worker, scene_worker
from homeplane.embodied.camera_audio import AudioIngress
from homeplane.embodied.capture_output import decode_packet
from homeplane.embodied.media_packet import media_bytes, read_picture, write_picture
from tests.embodied.test_camera_audio import CAMERA, audio, video
from tests.embodied.test_scene_source_lifecycle import CONTEXT, RESULT


def test_single_decode_is_bound_to_exact_packet_field(monkeypatch):
    value = base64.b64encode(b'synthetic').decode()
    wire = json.dumps(dict(type='frame', jpeg=value, preview=value)).encode()
    decode = Mock(wraps=base64.b64decode)
    monkeypatch.setattr(media_packet.base64, 'b64decode', decode)
    first, other = decode_packet(wire), decode_packet(wire)
    assert media_bytes(first, 'jpeg') is media_bytes(first, 'jpeg')
    assert decode.call_count == 1
    assert media_bytes(first, 'preview') == media_bytes(other, 'jpeg')
    assert decode.call_count == 3
    assert json.loads(json.dumps(first)) == json.loads(wire)
    first['jpeg'] = '!'
    with pytest.raises(ValueError):
        media_bytes(first, 'jpeg')
    assert media_bytes(other, 'jpeg') == b'synthetic'


def test_admitted_pcm_is_decoded_once_and_not_exposed_in_diagnostics(monkeypatch):
    gate = AudioIngress(CAMERA, 'a'*32)
    video(gate, 0)
    decode = Mock(wraps=base64.b64decode)
    monkeypatch.setattr(media_packet.base64, 'b64decode', decode)
    item = gate.accept(audio(), wall=1000, mono=0)
    assert media_bytes(item.packet, 'pcm') is media_bytes(item.packet, 'pcm')
    assert decode.call_count == 1
    assert 'pcm' not in json.dumps(item.diagnostics)


@pytest.mark.parametrize('size', [-1, 0, 8, True, 3.0, '3', None])
def test_bad_binary_length_never_consumes_next_header(size):
    reader = io.BytesIO(b'abc')
    with pytest.raises(ValueError, match='invalid_picture_length'):
        read_picture(reader, size, 4)
    assert reader.tell() == 0


@pytest.mark.asyncio
async def test_oversize_is_rejected_before_partial_writes():
    writer = SimpleNamespace(write=Mock(), drain=AsyncMock())
    with pytest.raises(ValueError, match='picture_request_too_large'):
        await write_picture(writer, b'{}\n', b'abc', 5)
    writer.write.assert_not_called()
    await write_picture(writer, b'{}\n', b'abc', 6)
    assert [call.args[0] for call in writer.write.call_args_list] == [b'{}\n', b'abc']
    writer.drain.assert_awaited_once()


@pytest.mark.parametrize('short', [False, True])
def test_scene_uses_exact_payload_boundaries_for_embedded_newlines(short):
    picture = b'\x00\n{}\n\xff\xd9'
    raw = io.BytesIO()
    writer = io.BytesIO()
    detector = SimpleNamespace(detect=Mock(return_value=RESULT))
    for index in range(3):
        header = dict(v=2, nonce='a'*32, sequence=index+1, action='frame' if index else 'init',
                      context=CONTEXT if index else None, value=dict(jpeg_bytes=len(picture)) if index else {})
        raw.write(json.dumps(header).encode()+b'\n')
        if index:
            raw.write(picture[:-1] if index == 2 and short else picture)
    raw.seek(0)
    scene_worker.serve(raw, writer, 'unused', detector_factory=lambda _: detector)
    assert len(writer.getvalue().splitlines()) == (2 if short else 3)
    assert [call.args[0] for call in detector.detect.call_args_list] == [picture] * (1 if short else 2)


@pytest.mark.parametrize('version, size', [(1, 3), (2, 4), (2, 0), (2, True), (2, 2_000_001)])
def test_room_never_opens_a_truncated_or_mismatched_packet(version, size):
    header = dict(v=version, nonce='a'*32, sequence=1, action='open', frame='b'*32, value=dict(jpeg_bytes=size))
    factory = Mock()
    writer = io.BytesIO()
    room_worker.serve(io.BytesIO(json.dumps(header).encode()+b'\nabc'), writer, None, factory=factory)
    factory.assert_not_called()
    assert not writer.getvalue()


def test_unreadable_scene_or_corrupt_detection_never_reports_an_empty_room():
    import cv2
    import numpy as np
    from homeplane.embodied.scene_detector import SceneDetector

    detector = SceneDetector.__new__(SceneDetector)
    detector.input = 'frame'
    prediction = np.zeros((1, 84, 2), dtype=np.float32)
    detector.session = SimpleNamespace(run=Mock(return_value=[prediction]))
    with pytest.raises(ValueError, match='scene_frame_unavailable'):
        detector.detect(b'invalid')
    detector.session.run.assert_not_called()
    ok, jpeg = cv2.imencode('.jpg', np.zeros((32, 32, 3), dtype=np.uint8))
    assert ok and detector.detect(jpeg.tobytes())['objects'] == []
    prediction[0, 4, 0] = np.nan
    with pytest.raises(ValueError, match='scene_frame_unavailable'):
        detector.detect(jpeg.tobytes())
    prediction[0, 4, 0] = .95
    prediction[0, 0, 0] = np.inf
    with pytest.raises(ValueError, match='scene_frame_unavailable'):
        detector.detect(jpeg.tobytes())
