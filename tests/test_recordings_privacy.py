"""Production recording routes over generated media; no household NAS or footage."""

import asyncio
import hashlib
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from homeplane.api import create_app

ORIGIN = "http://127.0.0.1:8740"


@pytest.fixture
def session(tmp_path,request):
    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        pytest.skip("Installed ffmpeg/ffprobe required for synthetic codecs")
    root = tmp_path.resolve() / "SIMULATED-recordings"
    folder = root / "XiaomiCamera_00_001122334455"
    folder.mkdir(parents=True)
    source = folder / "00_20260101000000_20260101000002.mp4"
    options = getattr(request, "param", None)
    duration = options["duration"] if isinstance(options, dict) else 2
    audio = ["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=16000"] if isinstance(options, dict) else []
    subprocess.run(
        [
            shutil.which("ffmpeg"),
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=320x180:rate=8",
            *audio,
            "-t",
            str(duration),
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(source),
        ],
        check=True,
    )
    if isinstance(options, int):
        with source.open("r+b") as padded:padded.truncate(request.param)
    before = hashlib.sha256(source.read_bytes()).hexdigest()
    app = create_app(db_path=tmp_path / "SIMULATED.sqlite", settings_path=tmp_path / "settings.json")

    async def source_root():
        return str(root)

    app.state.archive._root = source_root
    with TestClient(app, base_url=ORIGIN, headers={"Origin": ORIGIN}) as client:
        yield client, app, source
    assert hashlib.sha256(source.read_bytes()).hexdigest() == before
    owner = app.state.home_experience.recordings
    assert owner.closed and not owner.leases and not owner.readers and not owner.privacy.files
    assert not owner._directory_index and owner._index_expiry is None
    if owner.privacy.directory is not None:
        assert not owner.privacy.directory.exists()


def listed(client):
    report = client.get("/api/home/recordings").json()
    assert report["connected"] and len(report["files"]) == 1
    return report["files"][0]["id"]


def test_camera_route_uses_only_a_current_unique_archive_mapping(session):
    client, app, source = session
    archive = app.state.archive
    first, second = "cam_1111111111", "cam_2222222222"
    cameras = [
        dict(id=first, name="合成门厅", source_context="a" * 64),
        dict(id=second, name="合成客厅", source_context="b" * 64),
    ]
    archive.simulated = lambda: False
    archive.capture_cameras = lambda: cameras
    root_calls = []
    root = source.parent.parent

    async def source_root():
        root_calls.append(True)
        return str(root)

    archive._root = source_root
    other = root / "XiaomiCamera_01_556677889900"
    other.mkdir()
    other_clip = other / "00_20260102000000_20260102000002.mp4"
    shutil.copyfile(source, other_clip)

    def browse(camera, **filters):
        return client.get("/api/home/recordings", params=dict(camera=camera, **filters)).json()

    assert browse(first)["code"] == "recording_camera_mapping_required"
    assert root_calls == []
    assert client.get("/api/home/recordings", params={"camera": "invalid"}).status_code == 422
    assert client.get("/api/home/recordings", params={"camera": first, "folder": other.name}).status_code == 422
    context = client.get("/api/archive/context").json()
    scan = client.post("/api/archive/scan", json={"expected_context": context["fingerprint"]})
    assert scan.status_code == 200, scan.text
    context = scan.json()
    refs = {name: row["folder_ref"] for row in context["folders"] for name in row["sample_filenames"]}

    def bind(clip, camera, profile=None):
        nonlocal context
        response = client.post("/api/archive/cameras", json=dict(
            expected_context=context["fingerprint"], folder_ref=refs[clip.name], capture_camera_id=camera,
            camera_id=profile, name="合成录像",
        ))
        assert response.status_code == 200, response.text
        context = response.json()
        return next(row["id"] for row in context["cameras"] if row["folder_ref"] == refs[clip.name])

    bind(source, first)
    profile = bind(other_clip, second)
    listing = browse(first)
    assert listing["camera"] == {"id": first, "name": "合成门厅"}
    assert listing["folders"] == [source.parent.name]
    item, = listing["files"]
    assert item["name"] == source.name
    protected = client.post("/api/home/recordings/play", json={"id": item["id"]})
    assert protected.status_code == 200, protected.text
    plan = protected.json()
    assert plan["privacy_protected"] and plan["privacy_preview_generated"]
    assert client.get(plan["url"], headers={"Range": "bytes=0-63"}).status_code == 206
    assert client.post("/api/home/recordings/stop", json={"token": plan["token"]}).json()["status"] == "revoked"
    assert not browse(first, date="20260102")["files"]
    assert browse(second)["files"][0]["name"] == other_clip.name
    bind(other_clip, first, profile)
    before = len(root_calls)
    assert browse(first)["code"] == "recording_camera_mapping_required"
    assert len(root_calls) == before
    bind(other_clip, second, profile)
    cameras[0]["source_context"] = "c" * 64
    assert browse(first)["code"] == "recording_camera_mapping_required"
    assert len(root_calls) == before
    assert len(client.get("/api/home/recordings").json()["files"]) == 2


def test_formal_routes_only_serve_protected_preview_and_stop_revokes_it(session):
    client, app, source = session
    response = client.post("/api/home/recordings/play", json={"id": listed(client)})
    assert response.status_code == 200, response.text
    plan = response.json()
    assert plan["privacy_protected"] and plan["privacy_mode"] == "local_full_frame_mosaic"
    assert not plan["original_modified"] and not plan["original_copied"]
    owner = app.state.home_experience.recordings
    lease = owner.leases[plan["token"]]
    preview = Path(lease.binding["root"]) / lease.binding["path"]
    protected = preview.read_bytes()
    assert protected != source.read_bytes()
    response = client.get(plan["url"], headers={"Range": "bytes=64-1023", "Sec-Fetch-Site": "same-origin"})
    assert response.status_code == 206 and response.content == protected[64:1024]
    assert response.headers["content-range"] == f"bytes 64-1023/{len(protected)}"
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["cross-origin-resource-policy"] == "same-origin"
    assert client.get(plan["url"], headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert client.post("/api/home/recordings/stop", json={"token": plan["token"]}).status_code == 200
    assert not preview.exists() and not owner.leases
    assert client.get(plan["url"]).status_code == 416
    assert client.get("/api/snapshot").status_code == 200


def test_changed_original_or_invalid_request_cannot_fall_back_to_raw(session):
    client, app, source = session
    ref = listed(client)
    assert client.post("/api/home/recordings/play", json={"id": ref, "path": str(source)}).status_code == 422
    plan = client.post("/api/home/recordings/play", json={"id": ref}).json()
    source.touch()
    response = client.get(plan["url"], headers={"Range": "bytes=0-100"})
    assert response.status_code == 416 and b"ftyp" not in response.content
    assert not app.state.home_experience.recordings.readers


def test_shutdown_removes_preview_and_owned_readers(session):
    client, app, source = session
    plan = client.post("/api/home/recordings/play", json={"id": listed(client)}).json()
    owner = app.state.home_experience.recordings
    assert owner.protected_preview(plan["token"])
    assert owner.leases and owner.privacy.files
    # Fixture closes the actual app lifespan; post-close state is checked below
    # by a finalizer registered before this test returns.
    directory = owner.privacy.directory
    assert directory.exists()


@pytest.mark.parametrize('session',[128*1024*1024],indirect=True)
def test_standard_128_mib_camera_file_prepares_bounded_protected_output(session):
    client,app,source=session
    assert source.stat().st_size==128*1024*1024
    response=client.post('/api/home/recordings/play',json={'id':listed(client)})
    assert response.status_code==200,response.text
    plan=response.json();assert plan['privacy_protected'] and not plan['original_modified']
    lease=app.state.home_experience.recordings.leases[plan['token']]
    assert lease.binding['size_bytes']<=64*1024*1024


@pytest.mark.parametrize("session", [{"duration": 45}], indirect=True)
def test_segmented_recording_seek_preserves_timeline_audio_and_protection(session):
    client, app, source = session
    ref = listed(client)
    first = client.post("/api/home/recordings/play", json={"id": ref}).json()
    assert first["source_duration_seconds"] == pytest.approx(45, abs=.1)
    assert first["duration_seconds"] == pytest.approx(30, abs=.15)
    assert first["media_start_seconds"] == 0
    second = client.post("/api/home/recordings/play", json={"id": ref, "offset_seconds": 30}).json()
    assert second["duration_seconds"] == pytest.approx(15, abs=.15)
    assert second["media_start_seconds"] == 30
    for plan in (first, second):
        assert plan["privacy_protected"] and plan["privacy_preview_generated"]
        assert client.get(plan["url"], headers={"Range": "bytes=0-1023"}).status_code == 206
        lease = app.state.home_experience.recordings.leases[plan["token"]]
        import av
        with av.open(str(Path(lease.binding["root"]) / lease.binding["path"])) as media:
            assert len(media.streams.audio) == 1
            frame = next(media.decode(video=0))
            assert 0 <= float(frame.pts * frame.time_base) < .15
    assert client.post("/api/home/recordings/stop", json={"token": first["token"]}).status_code == 200
    sought = client.post("/api/home/recordings/play", json={"id": ref, "offset_seconds": 15.25})
    assert sought.status_code == 200, sought.text
    assert sought.json()["media_start_seconds"] == 15.25
    assert sought.json()["duration_seconds"] == pytest.approx(29.75, abs=.15)
    assert client.post("/api/home/recordings/play", json={"id": ref, "offset_seconds": 45}).status_code == 409


@pytest.mark.parametrize("offset", [True, -1, 600, "30"])
def test_recording_offset_rejects_ambiguous_or_unbounded_input(session, offset):
    client, app, source = session
    response = client.post("/api/home/recordings/play", json={"id": listed(client), "offset_seconds": offset})
    assert response.status_code == 422
    assert not app.state.home_experience.recordings.leases


def test_installed_gui_path_can_prepare_existing_recording(session,monkeypatch):
    client,app,source=session
    monkeypatch.setenv("PATH","/usr/bin:/bin:/usr/sbin:/sbin")
    response=client.post("/api/home/recordings/play",json={"id":listed(client)})
    assert response.status_code==200,response.text
    assert response.json()["privacy_protected"]


def test_listing_merges_folders_and_never_opens_or_follows_media(tmp_path, monkeypatch):
    from homeplane import recording_index as recordings
    from homeplane.archive_worker import signature

    root = tmp_path.resolve()
    sources, files = [], []
    for n in range(4):
        folder = root / f'XiaomiCamera_{n:02d}_AABBCCDDEE{n:02d}'
        folder.mkdir()
        sources.append(folder.name)
        for i in range(30):
            stamp = f'202611{10+i//15:02d}0010{i%15:02d}'
            clip = folder / f'00_{stamp}_{stamp}.mp4'
            clip.write_bytes(b'synthetic')
            files.append((stamp, folder.name, clip))
    (folder / '00_20261109000000_20261109000000.mp4').symlink_to(files[0][2])
    (folder / '00_20261109000001_20261109000002.mov').touch()
    (folder / '00_20261109000003_20261109000004.mp4').mkdir()
    (root / 'XiaomiCamera_09_AABBCCDDEE09').symlink_to(folder, target_is_directory=True)
    original = recordings.open_beneath

    def guarded(fd, component, *, directory=False):
        assert directory and component in sources
        return original(fd, component, directory=True)

    monkeypatch.setattr(recordings, 'open_beneath', guarded)
    result = recordings.listing(str(root))
    assert result['folders'] == sources and not result['partial'] and result['visited'] == 123
    assert [(r['folder'], r['name'], r['revision']) for r in result['files']] == [
        (folder, clip.name, signature(clip.stat())) for _, folder, clip in sorted(files, reverse=True)[:80]]
    assert not recordings.listing(str(root), date='20261109')['files']
    selected = recordings.listing(str(root), selected=sources[1], date='20261110', only_selected=True)
    assert selected['folders'] == sources[1:2] and len(selected['files']) == 15


def test_listing_work_budget_is_shared_by_all_directories(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from types import SimpleNamespace
    from homeplane import recording_index as recordings

    for n in range(4):
        (tmp_path / f'XiaomiCamera_{n:02d}_AABBCCDDEE{n:02d}').mkdir()
    original = recordings.os.scandir
    root_id = tmp_path.stat().st_ino

    @contextmanager
    def scan(fd):
        if recordings.os.fstat(fd).st_ino == root_id:
            with original(fd) as entries:
                yield entries
        else:
            yield (SimpleNamespace(name='other') for _ in range(7000))

    with monkeypatch.context() as patch:
        patch.setattr(recordings.os, 'scandir', scan)
        report = recordings.listing(str(tmp_path.resolve()))
    assert report['visited'] == 20001 and report['partial'] and not report['files']


def test_recording_index_rechecks_each_directory_and_file_and_expires(tmp_path):
    from homeplane import recording_index as recordings

    root = tmp_path.resolve()
    index = {}
    clips = []
    for n in range(2):
        folder = root / f'XiaomiCamera_{n:02d}_AABBCCDDEE{n:02d}'
        folder.mkdir()
        clip = folder / '00_20261202000000_20261202000003.mp4'
        clip.write_bytes(b'original')
        clips.append(clip)
        (folder / 'unrelated').touch()

    def browse(**options):
        return recordings.listing(str(root), directory_index=index, **options)

    report = browse()
    assert len(report['files']) == 2 and report['visited'] == 4
    assert 'unrelated' not in str(index)
    previous = index.copy()
    clips[0].write_bytes(b'')
    assert [v['folder'] for v in browse()['files']] == [clips[1].parent.name]
    assert not browse(date='20261201')['files']
    assert all(index[key] is previous[key] for key in previous)

    second = clips[1].parent
    added = second / '00_20261203000000_20261203000003.mp4'
    added.write_bytes(b'added')
    assert browse()['files'][0]['name'] == added.name
    assert index[second.name] is not previous[second.name]
    assert index[clips[0].parent.name] is previous[clips[0].parent.name]
    index[second.name]['at'] -= recordings.INDEX_TTL
    previous = index.copy()
    browse()
    assert index[second.name] is not previous[second.name]

    # 即使索引异常也不能读取目录外的文件或沿链接查找。
    index[second.name]['names'].append('../' + clips[0].name)
    assert len(browse()['files']) == 2
    second.rename(root / 'old')
    second.symlink_to(root / 'old', target_is_directory=True)
    assert browse()['files'] == [] and second.name not in index


def test_listing_worker_index_stays_private_and_manual_refresh_ignores_it(session):
    client, app, source = session
    owner = app.state.home_experience.recordings
    ref = listed(client)
    first = owner._directory_index[source.parent.name]
    first['names'] = []
    stale = client.get('/api/home/recordings').json()
    assert 'index' not in stale and not stale['files']
    refreshed = client.get('/api/home/recordings?refresh=true').json()
    assert 'index' not in refreshed and len(refreshed['files']) == 1
    assert refreshed['files'][0]['id'] != ref

    # 同名目录切到新的挂载根路径，已授权的旧目录记录不能复用。
    alternate = source.parents[2] / 'SIMULATED-other'
    (alternate / source.parent.name).mkdir(parents=True)
    (alternate / source.parent.name / '00_20261103000000_20261103000002.mp4').write_bytes(b'synthetic')

    async def changed_root():
        return str(alternate)

    app.state.archive._root = changed_root
    moved = client.get('/api/home/recordings').json()
    assert moved['connected'] and [row['recorded_start'] for row in moved['files']] == ['20261103000000']


@pytest.mark.parametrize("case", ["filter", "refresh", "root", "family"])
def test_cancelled_list_does_not_extend_or_leak_previous_index(tmp_path, monkeypatch, case):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock
    from homeplane.recordings import Recordings

    async def run():
        archive = SimpleNamespace(context=lambda: {"fingerprint": "current"},
                                  _root=AsyncMock(return_value="nas"), _check=Mock())
        owner = Recordings(archive, directory=tmp_path)
        owner._index_scope = ("old" if case == "family" else "current", "old" if case == "root" else "nas")
        old = owner._directory_index = {"folder": {}}
        timer = owner._index_expiry = asyncio.get_running_loop().call_later(60, owner._forget_index)
        started = asyncio.Event()

        async def wait_for_cancel(request):
            started.set()
            await asyncio.Future()

        process = SimpleNamespace(returncode=None, communicate=wait_for_cancel, kill=Mock(), wait=AsyncMock())
        monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=process))
        load = asyncio.create_task(owner.browse(date="20261219", refresh=case == "refresh"))
        await asyncio.wait_for(started.wait(), 2)
        load.cancel()
        with pytest.raises(asyncio.CancelledError):
            await load
        process.kill.assert_called_once()
        process.wait.assert_awaited_once()
        if case == "filter":
            assert owner._directory_index is old and owner._index_expiry is timer and not timer.cancelled()
        else:
            assert not owner._directory_index and owner._index_expiry is None and timer.cancelled()
        owner._forget_index()

    asyncio.run(run())


def test_second_window_does_not_revoke_unchanged_recording_and_changed_files_rotate(session):
    client, app, source = session
    owner = app.state.home_experience.recordings
    original = listed(client)
    held = owner.files[original]
    assert listed(client) == original and owner.files[original] is held
    import os
    info = source.stat()
    os.utime(source, ns=(info.st_atime_ns, info.st_mtime_ns + 2_000_000_000))
    assert listed(client) != original and original not in owner.files


@pytest.mark.asyncio
async def test_simultaneous_browse_shares_scan_until_last_reader_exits(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock
    from homeplane.recordings import Recordings

    archive = SimpleNamespace(context=lambda: {"fingerprint": "current"},
                              _root=AsyncMock(return_value="nas"), _check=Mock())
    owner = Recordings(archive, directory=tmp_path)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def receive(_):
        entered.set()
        await release.wait()
        proc.returncode = 0
        return b'{"index":{},"files":[],"folders":[]}', None

    proc = SimpleNamespace(returncode=None, communicate=receive, kill=Mock(), wait=AsyncMock())
    launch = AsyncMock(return_value=proc)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    tasks = [asyncio.create_task(owner.browse()) for _ in range(8)]
    try:
        await asyncio.wait_for(entered.wait(), 2)
        tasks[0].cancel()
        with pytest.raises(asyncio.CancelledError):
            await tasks[0]
        proc.kill.assert_not_called()
        release.set()
        reports = await asyncio.gather(*tasks[1:])
        assert all(r["connected"] and r["read_only"] for r in reports)
        assert launch.await_count == 1
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        await owner.close()


@pytest.mark.asyncio
async def test_recheck_uses_only_last_visible_files_and_rechecks_source_each_time(tmp_path):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock
    from homeplane.recording_index import RECHECK_TTL
    from homeplane.recordings import Recordings

    root = tmp_path.resolve() / "SIMULATED"
    folder = root / "XiaomiCamera_00_AABBCCDDEEFF"
    folder.mkdir(parents=True)
    for index in range(100):
        stamp = f"20260101{index:06}"
        (folder / f"00_{stamp}_{stamp}.mp4").write_bytes(b"simulated")
    state = dict(fingerprint="first")
    archive = SimpleNamespace(context=lambda: state, _root=AsyncMock(return_value=str(root)), _check=Mock())
    owner = Recordings(archive, directory=tmp_path/"private")

    async def revisit(**params):
        owner._forget_index()
        assert not owner._directory_index
        result = await owner.browse(**params)
        assert not {"index", "rechecked", "recent", "seal"}.intersection(result)
        return result

    try:
        first = await revisit()
        assert first["visited"] == 100
        original = owner._recent
        assert (await revisit())["files"] == first["files"]
        assert owner._recent is original and not owner._directory_index
        assert (await revisit())["visited"] == 80

        # 改写现有文件不会改变父目录时间，须检查文件自身签名。
        (folder / first["files"][0]["name"]).write_bytes(b"new")
        changed = await revisit()
        assert changed["visited"] == 100 and changed["files"][0]["id"] != first["files"][0]["id"]
        assert changed["files"][1]["id"] == first["files"][1]["id"]
        latest = "00_20260102000000_20260102000001.mp4"
        (folder / latest).write_bytes(b"new")
        assert (await revisit())["files"][0]["name"] == latest
        assert (await revisit())["visited"] == 80
        assert (await revisit(refresh=True))["visited"] == 101
        source, at, seal = owner._recent
        owner._recent = source, at-RECHECK_TTL, seal
        assert (await revisit())["visited"] == 101
        state["fingerprint"] = "other"
        assert (await revisit())["visited"] == 101
        assert (await revisit(date="20260102"))["visited"] == 101
        assert not owner._recent and len(owner.files) == 1
    finally:
        await owner.close()
    assert not owner._recent and not owner.files and not owner._directory_index


def test_slow_folder_releases_checked_clips_before_global_order(tmp_path, monkeypatch):
    import os
    import threading
    from homeplane import recording_index

    root = tmp_path.resolve()
    folders = [root / f"XiaomiCamera_0{i}_AABBCCDDEE0{i}" for i in range(2)]
    for i, folder in enumerate(folders):
        folder.mkdir()
        for n in range(85):
            stamp = f"2026111{i}{n:06}"
            (folder / f"00_{stamp}_{stamp}.mp4").write_bytes(b"synthetic")
    (folders[0]/"00_20261110111111_20261110111112.mp4").symlink_to(next(folders[1].iterdir()))
    (folders[0]/"00_20261110222222_20261110222223.mp4").touch()
    slow = folders[1].stat().st_ino
    release = threading.Event()
    real = os.scandir
    calls, first = [], []

    def scan(fd):
        if isinstance(fd, int):
            inode = os.fstat(fd).st_ino
            calls.append(inode)
            if inode == slow:
                assert release.wait(4)
        return real(fd)

    def publish(page):
        first.append(page)
        release.set()

    monkeypatch.setattr(os, "scandir", scan)
    result = recording_index.listing(str(root), preview=publish)
    assert len(calls) == len(set(calls)) == 3
    assert len(first) == 1 and first[0]["provisional"]
    assert 0 < len(first[0]["files"]) <= 12
    assert all(row["folder"] == folders[0].name and row["size"] == 9 for row in first[0]["files"])
    assert len(result["files"]) == 80 and not result["partial"]
    assert all(row["folder"] == folders[1].name for row in result["files"])


def test_stream_keeps_protected_refs_private_and_rechecks_files(session, monkeypatch):
    import json
    import sys
    from homeplane import recordings

    client, app, source = session
    owner = app.state.home_experience.recordings
    route = "/api/home/recordings"
    previous = listed(client)
    # 隔离进程在两次核验间模拟目录迟到，可替换原文件，首批引用不能绕过再次核对。
    worker = """
import json,sys,time,os
from homeplane.recording_index import listing
q=json.load(sys.stdin)
a=listing(q['root'])
if q.get('preview'):
    print(json.dumps(dict(a, provisional=True)),flush=True)
    time.sleep(.15)
    if sys.argv[1] == 'True':
        row=a['files'][0]
        p=os.path.join(q['root'],row['folder'],row['name'])
        os.utime(p,ns=(1_000_000_000,2_000_000_000))
print(json.dumps(dict(listing(q['root']), index={})))
"""
    headers = {"Accept": "application/x-ndjson"}
    for refresh in (False, True):
        monkeypatch.setattr(recordings, "module_command",
                            lambda _, flag=str(refresh): [sys.executable, "-B", "-c", worker, flag])
        response = client.get(route, headers=headers, params={"refresh": refresh})
        assert response.headers["cache-control"] == "no-store"
        early, final = [json.loads(line) for line in response.iter_lines()]
        assert early["provisional"] and "provisional" not in final
        assert all("index" not in page and str(source.parent.parent) not in json.dumps(page)
                   for page in (early, final))
        ref = early["files"][0]["id"]
        current = final["files"][0]["id"]
        if refresh:
            assert previous != ref and ref != current and owner._lookup(ref) is None
        else:
            assert previous == ref == current
        assert not owner._subscribers and not owner._early and owner._lookup(current)
    filtered = client.get(route, headers=headers, params={"folder": source.parent.name})
    assert filtered.headers["content-type"].startswith("application/json")
    assert filtered.json()["files"][0]["id"] == current


@pytest.mark.asyncio
async def test_cancel_last_stream_while_reading_final_page(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock
    from homeplane.recordings import Recordings

    archive = SimpleNamespace(context=lambda: {"fingerprint": "current"},
                              _root=AsyncMock(return_value="nas"), _check=Mock())
    owner = Recordings(archive, directory=tmp_path)
    pipe = asyncio.StreamReader()
    pipe.feed_data(b'{"provisional":true,"files":[{"name":"first","folder":"test"}]}\n')
    proc = SimpleNamespace(stdin=SimpleNamespace(write=Mock(), drain=AsyncMock(), close=Mock()),
                           stdout=pipe, returncode=None, kill=Mock(), wait=AsyncMock())
    launch = AsyncMock(return_value=proc)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    previews = [asyncio.get_running_loop().create_future() for _ in range(2)]
    tasks = [asyncio.create_task(owner.browse(preview=f)) for f in previews]
    try:
        first, second = await asyncio.wait_for(asyncio.gather(*previews), 2)
        assert first == second and len(owner._early) == 1
        tasks[0].cancel()
        await asyncio.gather(tasks[0], return_exceptions=True)
        proc.kill.assert_not_called()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await owner.close()
    assert launch.await_count == 1 and not owner._subscribers and not owner._early
    proc.kill.assert_called_once()
    proc.wait.assert_awaited_once()


@pytest.mark.asyncio
async def test_stalled_worker_does_not_hold_lock_or_spawn_more_scans(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock
    from homeplane.recordings import Recordings

    archive = SimpleNamespace(context=lambda: {"fingerprint": "current"},
                              _root=AsyncMock(return_value="nas"), _check=Mock())
    owner = Recordings(archive, directory=tmp_path)
    reaped = asyncio.Event()
    stalled = SimpleNamespace(communicate=AsyncMock(side_effect=TimeoutError), returncode=None,
                              kill=Mock(), wait=reaped.wait)
    normal = SimpleNamespace(communicate=AsyncMock(return_value=(b'{"files":[],"folders":[],"index":{}}', None)),
                             returncode=0)
    launch = AsyncMock(side_effect=[stalled, normal])
    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    try:
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(3) as deadline:
                await owner.browse()
        assert not deadline.expired() and not owner.lock.locked()
        with pytest.raises(ValueError, match="recordings_unavailable"):
            await owner.browse()
        assert launch.await_count == 1
        reaped.set()
        await owner._reaping
        assert (await owner.browse())["connected"] and launch.await_count == 2
    finally:
        reaped.set()
        await owner.close()
