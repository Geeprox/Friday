"""Worker -> Friday command port; device authority remains in the Console."""

import httpx
from datetime import UTC, datetime
from urllib.parse import urlsplit

from .paths import PRIVATE, camera, configuration


async def question(text, *, camera_id, request_id, captured_mono, voice_revision, attending, input_revision=0):
    """A one-shot admitted read; configured loopback owner only, no retry."""
    from .camera_provenance import camera_source_context
    from .voice_question_contracts import VoiceAnswer, VoiceQuestion
    config = configuration()
    origin = config['main_origin'].rstrip('/')
    address = urlsplit(origin)
    port = address.port if address.port is not None else 80
    if (address.scheme != 'http' or address.hostname != '127.0.0.1' or not 1 <= port <= 65535
            or address.path or address.query or address.fragment or address.username or address.password):
        raise ValueError('question_owner_origin_invalid')
    matches = [c for c in config['cameras'] if c.get('id') == camera_id]
    if len(matches) != 1:
        raise ValueError('question_camera_unavailable')
    selected = matches[0]
    key = (PRIVATE/'control-key').read_text().strip()
    if not 32 <= len(key) <= 512:
        raise ValueError('question_worker_unavailable')
    request = VoiceQuestion(text=text,camera=camera_id,request_id=request_id,captured_mono=captured_mono,
        voice_revision=voice_revision, attending=attending, camera_source_context=camera_source_context(selected),
        input_revision=input_revision)
    async with httpx.AsyncClient(trust_env=False,timeout=32,follow_redirects=False) as client:
        response = await client.post(origin+'/api/embodied/question',
            headers={'Origin':origin,'X-Friday-Worker':key},json=request.model_dump(mode='json'))
        if response.status_code != 200 or len(response.content)>70000:
            raise ValueError('question_read_unavailable')
        answer = VoiceAnswer.model_validate(response.json())
    current = configuration()
    if (current['main_origin'].rstrip('/') != origin
            or [c for c in current['cameras'] if c.get('id')==camera_id] != [selected]
            or (PRIVATE/'control-key').read_text().strip() != key
            or answer.request_id != request_id or answer.camera != camera_id
            or answer.camera_source_context != request.camera_source_context
            or answer.voice_revision != voice_revision or answer.valid_until <= datetime.now(UTC)
            or answer.report.input_kind != 'qualified_ambient'):
        raise ValueError('question_context_changed')
    return answer


async def task(text, *, camera_id, request_id, captured_mono, voice_revision, attending, input_revision=0):
    """Bounded non-executing proposal over the current worker port; no retry."""
    from .camera_provenance import camera_source_context
    from .voice_question_contracts import VoiceQuestion
    from .voice_tasks import VoiceTaskAnswer
    config=configuration()
    origin=config['main_origin'].rstrip('/')
    address=urlsplit(origin)
    port=address.port if address.port is not None else 80
    if (address.scheme!='http' or address.hostname!='127.0.0.1' or not 1<=port<=65535
            or address.path or address.query or address.fragment or address.username or address.password):
        raise ValueError('task_owner_origin_invalid')
    matches=[c for c in config['cameras'] if c.get('id')==camera_id]
    if len(matches)!=1:raise ValueError('task_camera_unavailable')
    selected=matches[0]
    key=(PRIVATE/'control-key').read_text().strip()
    if not 32<=len(key)<=512:raise ValueError('task_worker_unavailable')
    request=VoiceQuestion(text=text,camera=camera_id,request_id=request_id,captured_mono=captured_mono,
        voice_revision=voice_revision, attending=attending, camera_source_context=camera_source_context(selected),
        input_revision=input_revision)
    async with httpx.AsyncClient(trust_env=False,timeout=32,follow_redirects=False) as client:
        response=await client.post(origin+'/api/embodied/task',headers={'Origin':origin,'X-Friday-Worker':key},
                                   json=request.model_dump(mode='json'))
        if response.status_code!=200 or len(response.content)>8192:raise ValueError('task_prepare_unavailable')
        answer=VoiceTaskAnswer.model_validate(response.json())
    current=configuration()
    if (current['main_origin'].rstrip('/')!=origin
            or [c for c in current['cameras'] if c.get('id')==camera_id]!=[selected]
            or (PRIVATE/'control-key').read_text().strip()!=key or answer.request_id!=request_id
            or answer.camera!=camera_id or answer.camera_source_context!=request.camera_source_context
            or answer.voice_revision!=voice_revision or answer.valid_until<=datetime.now(UTC)):
        raise ValueError('task_context_changed')
    return answer


async def discard_task(reference):
    if not isinstance(reference,str) or len(reference)!=64 or any(c not in '0123456789abcdef' for c in reference):
        return
    config=configuration()
    origin=config['main_origin'].rstrip('/')
    address=urlsplit(origin)
    if (address.scheme!='http' or address.hostname!='127.0.0.1' or address.path or address.query
            or address.fragment or address.username or address.password):raise ValueError('task_owner_origin_invalid')
    key=(PRIVATE/'control-key').read_text().strip()
    if not 32<=len(key)<=512:raise ValueError('task_worker_unavailable')
    async with httpx.AsyncClient(trust_env=False,timeout=3,follow_redirects=False) as client:
        await client.post(origin+'/api/embodied/task/'+reference+'/discard',
                          headers={'Origin':origin,'X-Friday-Worker':key},json={})


async def cover_status(camera_id):
    """只读取 Friday 当前为该摄像头所在房间提供的窗帘状态。"""
    from urllib.parse import quote

    config = configuration()
    origin = config["main_origin"].rstrip("/")
    address = urlsplit(origin)
    if (address.scheme != "http" or address.hostname != "127.0.0.1"
            or address.path or address.query or address.fragment or address.username or address.password):
        raise ValueError("cover_owner_origin_invalid")
    selected = camera(camera_id)
    path = "/api/embodied/cameras/" + quote(selected["id"], safe="") + "/cover-status"
    async with httpx.AsyncClient(trust_env=False, timeout=8, follow_redirects=False) as client:
        reply = await client.get(origin + path)
        reply.raise_for_status()
        if len(reply.content) > 1024:
            raise ValueError("cover_status_invalid")
        value = reply.json()
    if configuration()["main_origin"].rstrip("/") != origin or camera(camera_id) != selected:
        raise ValueError("cover_context_changed")
    if not isinstance(value, dict) or value.get("status") not in {"ready", "moving", "unavailable", "fault", "unconfirmed"}:
        raise ValueError("cover_status_invalid")
    position = value.get("position")
    if position is not None and (type(position) not in (int, float) or not 0 <= position <= 100):
        raise ValueError("cover_status_invalid")
    return {"status": value["status"], "position": position}


async def command(device, action, event_id, target=None, camera_id=None, gesture=None, *,
                  input_revision=None, observed_mono=None, voice_revision=None, capture_source=None):
    from .camera_interaction import input_windows
    from .camera_provenance import camera_source_context

    selected = camera(camera_id)
    config = configuration()
    payload = dict(device=device, action=action, event_id=event_id, room=selected["room"],
                   target=target, gesture=gesture)
    observed = gesture["observed_mono"] if gesture else observed_mono
    context = camera_source_context(selected)
    if (input_revision is None or observed is None or not context
            or capture_source is not None and context != capture_source):
        return dict(status="rejected", code="stale_interaction", write_attempted=False)
    token = input_windows.claim(selected["id"], observed, context, selected["room"])
    if not token:
        return dict(status="rejected", code="stale_interaction", write_attempted=False)
    payload["camera_input"] = dict(camera=selected["id"], revision=input_revision, source_context=context,
                                   window=token, observed_mono=observed, voice_revision=voice_revision)
    async with httpx.AsyncClient(trust_env=False, timeout=35, follow_redirects=False) as client:
        response = await client.post(
            config["main_origin"] + "/api/embodied/command",
            headers={
                "Origin": config["main_origin"],
                "X-Friday-Worker": (PRIVATE / "control-key").read_text().strip(),
            },
            json=payload,
        )
        if response.status_code != 200:
            return dict(status="unavailable", acknowledged=False, reached_target=False)
        return response.json()
