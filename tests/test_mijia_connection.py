"""Saved-grant recovery and explicit reauthorization, with all cloud IO mocked."""
import json
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest

from homeplane.embodied.miot_session import MiSession
from homeplane.embodied.camera_state import atomic


def rig(tmp_path,*,expired=False):
    calls=[];fault={'refresh':None,'uid':'same-account'}
    tokens=SimpleNamespace(access_token='new-private-access',refresh_token='new-private-refresh',expires_ts=8000)
    class OAuth:
        def __init__(self,**kwargs):self.state='nonce:'+kwargs['uuid'];calls.append(('oauth',kwargs))
        async def refresh_access_token_async(self,token):
            calls.append(('renew',token))
            if fault['refresh']:raise fault['refresh']
            return tokens
        def gen_auth_url(self,**kwargs):return 'https://account.xiaomi.com/oauth2/authorize?'+urlencode({'state':self.state})
        async def get_access_token_async(self,code):calls.append(('exchange',code));return tokens
        async def deinit_async(self):pass
    class HTTP:
        def __init__(self,**kwargs):calls.append(('http',kwargs))
        async def get_user_info_async(self):return SimpleNamespace(uid=fault['uid'])
        async def get_homes_async(self):return {'saved-home':{}}
        async def deinit_async(self):pass
    saved=dict(access_token='old-private-access',refresh_token='old-private-refresh',expires_ts=0 if expired else 5000,
        oauth_redirect_uri='https://mico.api.mijia.tech/login_redirect',cloud_server='cn',oauth_uuid='saved-device',user_info={'uid':'same-account'})
    atomic(tmp_path/'miot-session.json',saved)
    return MiSession(tmp_path,oauth_factory=OAuth,http_factory=HTTP,clock=lambda:1000),calls,fault,saved


@pytest.mark.asyncio
async def test_saved_grant_renews_once_without_camera_or_account_expansion(tmp_path):
    owner,calls,_,saved=rig(tmp_path,expired=True)
    first=await owner.current();assert first['user_info']==saved['user_info'] and first['oauth_uuid']==saved['oauth_uuid']
    assert (await owner.current())==first
    assert len([c for c in calls if c[0]=='renew'])==1
    assert (tmp_path/'miot-session.json').stat().st_mode&0o077==0
    assert not any(c[0]=='http' for c in calls)


@pytest.mark.asyncio
async def test_permanent_rejection_is_distinct_from_network_and_does_not_retry(tmp_path):
    owner,calls,fault,saved=rig(tmp_path,expired=True)
    class Rejected(Exception):code=-10021
    fault['refresh']=Rejected('private upstream response')
    for _ in range(2):
        with pytest.raises(ValueError,match='mijia_authorization_required'):await owner.current()
    assert len([c for c in calls if c[0]=='renew'])==1
    assert json.loads((tmp_path/'miot-session.json').read_text())==saved
    assert 'private upstream response' not in (tmp_path/'miot-renewal-failure.json').read_text()


@pytest.mark.asyncio
async def test_authorization_is_nonce_bound_one_time_and_preserves_same_account(tmp_path):
    owner,calls,_,saved=rig(tmp_path)
    started=await owner.begin();assert started['authorization_url'].startswith('https://account.xiaomi.com/')
    pending=json.loads((tmp_path/'miot-authorization-pending.json').read_text())
    returned=saved['oauth_redirect_uri']+'?'+urlencode({'state':pending['state'],'code':'private-once-code'})
    result=await owner.finish(returned);assert result=={'state':'ready','authorization':'valid'}
    updated=json.loads((tmp_path/'miot-session.json').read_text());assert updated['user_info']==saved['user_info']
    assert updated['oauth_uuid']!=saved['oauth_uuid']
    assert all('private-once-code' not in path.read_text() for path in tmp_path.glob('*.json'))
    with pytest.raises((ValueError,OSError)):await owner.finish(returned)
    assert len([c for c in calls if c[0]=='exchange'])==1


@pytest.mark.asyncio
async def test_foreign_redirect_nonce_or_account_cannot_replace_session(tmp_path):
    owner,calls,fault,saved=rig(tmp_path);await owner.begin()
    pending=json.loads((tmp_path/'miot-authorization-pending.json').read_text())
    with pytest.raises(ValueError):await owner.finish('https://example.invalid/?code=secret&state=wrong')
    with pytest.raises(ValueError):await owner.finish(saved['oauth_redirect_uri']+'?code=secret&state=wrong')
    assert not any(c[0]=='exchange' for c in calls)
    fault['uid']='different-account'
    with pytest.raises(ValueError,match='mijia_account_changed'):
        await owner.finish(saved['oauth_redirect_uri']+'?'+urlencode({'state':pending['state'],'code':'one-code'}))
    assert json.loads((tmp_path/'miot-session.json').read_text())==saved


def test_shared_miloco_rotation_never_refreshes_or_copies_grants(tmp_path,monkeypatch):
    import sqlite3
    import asyncio
    monkeypatch.setenv('MILOCO_HOME',str(tmp_path))
    path=tmp_path/'miloco.db'
    owner=MiSession(tmp_path,clock=lambda:100,oauth_factory=lambda **kw:pytest.fail('unexpected refresh'))
    login=tmp_path/'miot-session.json'
    atomic(login,dict(oauth_uuid='client',cloud_server='cn',user_info={'uid':'7'},
                      access_token='previous',refresh_token='previous',expires_ts=200))
    with sqlite3.connect(path) as db:
        path.chmod(0o600)
        db.execute('create table kv (key text primary key,value text)')
        def update(token='first',uid=7,uuid='client',expiry=200,state='ok'):
            db.executemany('replace into kv values(?,?)',[
                ('DEVICE_UUID_KEY',uuid),('MIOT_AUTH_STATE_KEY',json.dumps(dict(state=state))),
                ('MIOT_TOKEN_INFO_KEY',json.dumps(dict(user_info=dict(uid=uid),expires_ts=expiry,
                                                      access_token=token,refresh_token='never-copy')))])
            db.commit()
        update(uid=8)
        with pytest.raises(ValueError):owner.bind_miloco()
        assert 'previous' in login.read_text()
        update()
        owner.bind_miloco()
        pointer=login.read_bytes()
        assert b'token' not in pointer and b'previous' not in pointer
        assert asyncio.run(owner.current())['access_token']=='first'
        with pytest.raises(ValueError):asyncio.run(owner.begin())
        update('next',expiry=120,state='degraded')
        assert asyncio.run(owner.current())==dict(access_token='next',cloud_server='cn',expires_ts=120)
        for change in [dict(uid=8),dict(uuid='new'),dict(expiry=100),dict(state='authorization_required')]:
            update(**change)
            with pytest.raises(ValueError):asyncio.run(owner.current())
        update('recovered')
        assert asyncio.run(owner.current())['access_token']=='recovered'
    path.unlink()
    with pytest.raises(ValueError):asyncio.run(owner.current())
    assert not path.exists() and login.read_bytes()==pointer


@pytest.mark.asyncio
async def test_capture_follows_existing_miloco_binding_and_stops_on_revocation(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    from homeplane.embodied import miot_session as auth

    session, calls, _, saved = rig(tmp_path)
    atomic(session.path, dict(provider="miloco", **{k: saved[k] for k in ("user_info", "cloud_server", "oauth_uuid")}))
    selected = dict(id="cam_0123456789", device=dict(did="simulated"))
    monkeypatch.setattr(auth, "camera", lambda key: selected)
    now = [1000.]
    session.clock = lambda: now[0]
    waits = []

    async def wait(seconds):
        waits.append(seconds)
        now[0] += seconds

    monkeypatch.setattr(auth, "asyncio", SimpleNamespace(sleep=wait, to_thread=auth.asyncio.to_thread))
    old = dict(access_token="old", expires_ts=1500)
    new = dict(access_token="new", expires_ts=1900)
    sequence = iter([old, old, ValueError("mijia_connection_unavailable"), new, new,
                     ValueError("mijia_authorization_required")])

    def read(binding, clock):
        item = next(sequence)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(auth, "access", read)
    owner = SimpleNamespace(update_access_token_async=AsyncMock())
    grant = auth.CaptureGrant(session, selected)
    assert await grant.load() == "old"
    with pytest.raises(ValueError, match="mijia_authorization_required"):
        await grant.follow(owner)
    owner.update_access_token_async.assert_awaited_once_with("new")
    assert waits == [60, 60, 5, 60, 60] and not calls


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["source", "provider", "account", "client", "region", "during_refresh"])
async def test_capture_grant_does_not_follow_replacement(tmp_path, monkeypatch, change):
    from homeplane.embodied import miot_session as auth

    session, calls, _, saved = rig(tmp_path)
    selected = dict(id="cam_0123456789", device=dict(did="simulated"))
    monkeypatch.setattr(auth, "camera", lambda key: selected)
    grant = auth.CaptureGrant(session, selected)
    if change == "source":
        selected["device"]["did"] = "another"
    elif change == "during_refresh":
        async def swap(**kwargs):
            atomic(session.path, dict(saved, oauth_uuid="another"))
            return saved
        monkeypatch.setattr(session, "current", swap)
    else:
        fields = {"provider": dict(provider="miloco"), "account": dict(user_info=dict(uid="another")),
                  "client": dict(oauth_uuid="another"), "region": dict(cloud_server="other")}
        atomic(session.path, dict(saved, **fields[change]))
    with pytest.raises(ValueError, match="mijia_session_changed"):
        await grant.load()
    assert not calls
