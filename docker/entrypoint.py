"""CPU 容器的启动、健康检查与正常停止；默认只运行隔离示例。"""
from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

ROOT=Path('/opt/friday')
sys.path.insert(0,str(ROOT))
PYTHON='/opt/runtime/bin/python'
ARL_STATE=Path(os.environ.get('XDG_STATE_HOME','/opt/friday/data/state'))/'arl'
URL_FILE=ARL_STATE/'linux-settings-url.txt'


def layout():
    os.umask(0o077)
    data=Path(os.environ['FRIDAY_EMBODIED_DATA'])
    data.mkdir(parents=True,exist_ok=True)
    mode=os.environ.get('FRIDAY_CAMERA_SDK','auto')
    if mode not in ('auto','disabled'):raise ValueError('unknown_camera_sdk_mode')
    runtime=Path('/opt/runtime')
    if mode=='auto':
        from camera_sdk import ensure
        runtime=ensure(ROOT/'data')
    for name,target in [('runtime',runtime),('vision-runtime',Path('/opt/vision'))]:
        link=data/name
        # 只迁移旧容器生成的固定链接；不覆盖操作者自己的环境目录。
        if name=='runtime' and link.is_symlink() and link.resolve()==Path('/opt/runtime') and target!=Path('/opt/runtime'):
            replacement=data/'.runtime-next'
            replacement.unlink(missing_ok=True)
            replacement.symlink_to(target,target_is_directory=True)
            replacement.replace(link)
        if not link.exists():link.symlink_to(target,target_is_directory=True)
        if link.resolve()!=Path(target):raise RuntimeError('runtime_path_conflict')
    cache=ROOT/'.artifacts/ktv-audio/separation';cache.mkdir(parents=True,exist_ok=True)
    link=cache/'cpu-runtime'
    if not link.exists():link.symlink_to('/opt/separation',target_is_directory=True)
    if link.resolve()!=Path('/opt/separation'):raise RuntimeError('separation_path_conflict')
    subprocess.run([PYTHON,'scripts/embodied/runtime.py','--build-portable'],check=True,stdout=subprocess.DEVNULL)
    subprocess.run([PYTHON,'scripts/embodied/runtime.py','--build-sound'],check=True,stdout=subprocess.DEVNULL)
    return str(runtime/'bin/python')


def settings():
    from arl.linux_settings import SettingsServer
    server=SettingsServer(ARL_STATE,18745)
    url=server.origin+'/#'+server.token
    # 私有访问链接不写容器日志；操作者使用 settings-url 子命令读取。
    URL_FILE.write_text(url+'\n');URL_FILE.chmod(0o600)
    def stop(*_):threading.Thread(target=server.shutdown,daemon=True).start()
    signal.signal(signal.SIGTERM,stop);signal.signal(signal.SIGINT,stop)
    try:server.serve_forever()
    finally:
        server.server_close();URL_FILE.unlink(missing_ok=True)


def web():
    import asyncio
    import sqlite3
    import uvicorn
    from homeplane.api import create_app
    from homeplane.simulator import Simulator
    async def run():
        profile=os.environ.get('FRIDAY_CONTAINER_PROFILE','simulator')
        if profile=='household':
            from homeplane.miloco_devices import MilocoDevices
            from homeplane.miloco_home import MilocoHome
            from homeplane.settings import SettingsService
            from homeplane.people import PeopleCatalog
            state=ROOT/'data/household'
            state.mkdir(mode=0o700, parents=True, exist_ok=True)
            settings_service=SettingsService(state/'settings.json', token_path=ROOT/'data/miloco/config.json')
            adapter=MilocoHome(MilocoDevices(settings_service))
            # 入口只接受当前选用的家庭，用户可以通过本机设置恢复米家登录。
            people=PeopleCatalog(sqlite3.connect(state/'people.sqlite',check_same_thread=False))
            app=create_app(adapter,db_path=state/'traces.sqlite',settings_service=settings_service,
                people_catalog=people,background_enabled=True,console_port=8740)
        elif profile=='simulator':app=create_app(Simulator(),console_port=8740)
        else:raise ValueError('unknown_container_profile')
        await uvicorn.Server(uvicorn.Config(app,host='127.0.0.1',port=8740,
            proxy_headers=False,access_log=False)).serve()
    asyncio.run(run())


def health():
    from arl.client import Client
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open('http://127.0.0.1:8740/api/doctor',timeout=4) as response:
        if response.status!=200:raise RuntimeError('friday_unavailable')
        doctor=json.loads(response.read(32768))
        expected='miloco' if os.environ.get('FRIDAY_CONTAINER_PROFILE')=='household' else 'simulator'
        if doctor.get('mode')!=expected:raise RuntimeError('unexpected_friday_mode')
        if expected=='miloco' and (doctor.get('miloco_ingress') or {}).get('transport')!='online':
            raise RuntimeError('miloco_offline')
    url=URL_FILE.read_text().strip();base,token=url.split('/#',1)
    request=urllib.request.Request(base+'/api/status',headers={'Authorization':'Bearer '+token})
    with opener.open(request,timeout=4) as response:
        value=json.loads(response.read(32768))
        if not value['apple'] or any(item['state']!='unsupported' for item in value['apple']):raise RuntimeError('apple_boundary_changed')
    result=Client(ARL_STATE,'settings').rpc('health',{})
    if result.get('live') is not True or result.get('ready') is not True:raise RuntimeError('arl_not_ready')
    print(json.dumps({'healthy':True,'friday':expected,'arl_socket':True,'settings':'ready','hardware_verified':False}))


def supervise():
    runtime_python=layout();children=[];stopping=threading.Event();failure=False
    def stop(*_):stopping.set()
    signal.signal(signal.SIGTERM,stop);signal.signal(signal.SIGINT,stop)
    try:
        # 持久卷代码只在不可变基础解释器完成完整校验后交给应用进程。
        for command in ([runtime_python,'-B','-m','arl.linux_host','serve'],[runtime_python,'-B',__file__,'settings'],[runtime_python,'-B',__file__,'web']):
            children.append(subprocess.Popen(command,cwd=ROOT,start_new_session=True))
        # 应用仍只监听回环；独立容器网络的转发保留原始 Host/Origin，不信任代理头。
        address=socket.gethostbyname(socket.gethostname())
        if address.startswith('127.'):raise RuntimeError('container_interface_missing')
        for port in (8740,18745):
            children.append(subprocess.Popen(['socat',f'TCP4-LISTEN:{port},bind={address},reuseaddr,fork,max-children=16',
                f'TCP4:127.0.0.1:{port}'],start_new_session=True))
        print(json.dumps({'started':True,'profile':os.environ.get('FRIDAY_CONTAINER_PROFILE','simulator'),'settings_url_command':'settings-url'}),flush=True)
        while not stopping.wait(.5):
            if any(p.poll() is not None for p in children):failure=True;break
    finally:
        for process in reversed(children):
            if process.poll() is None:
                try:os.killpg(process.pid,signal.SIGTERM)
                except ProcessLookupError:pass
        deadline=time.monotonic()+45
        for process in reversed(children):
            try:process.wait(timeout=max(.1,deadline-time.monotonic()))
            except subprocess.TimeoutExpired:
                os.killpg(process.pid,signal.SIGKILL);process.wait();failure=True
    return int(failure)


if __name__=='__main__':
    command=sys.argv[1] if len(sys.argv)>1 else 'serve'
    try:
        if command=='serve':raise SystemExit(supervise())
        elif command=='health':health()
        elif command=='settings':settings()
        elif command=='web':web()
        elif command=='settings-url':print(URL_FILE.read_text().strip())
        elif command=='camera-sdk-status':
            from camera_sdk import HERE, validate
            lock=json.loads((HERE/'camera-sdk-lock.json').read_text())
            folder=ROOT/'data/camera-sdk'/lock['version']
            validate(folder,lock)
            print(json.dumps({'camera_sdk':'verified','version':lock['version'],'directory':str(folder),'hardware_verified':False}))
        else:raise ValueError('unknown_container_command')
    except Exception as error:
        # 安装错误使用固定代码，禁止打印供应商响应、账号或带签名的下载链接。
        reason=str(error) if isinstance(error,ValueError) and str(error).startswith('camera_sdk_') else type(error).__name__
        print(json.dumps({'error':reason}),file=sys.stderr);raise SystemExit(1)
