import asyncio
import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

spec = importlib.util.spec_from_file_location('stable_player', Path(__file__).resolve().parents[1] / 'device/player/stream_player.py')
P = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = P
spec.loader.exec_module(P)


def test_ipc_ignores_events_and_unrelated_replies_in_fragmented_messages(monkeypatch):
    monkeypatch.setattr(P.socket, 'AF_UNIX', 1, raising=False)
    requests = []
    class Socket:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def settimeout(self, value): pass
        def connect(self, address): pass
        def sendall(self, payload):
            req = json.loads(payload); requests.append(req['request_id'])
            data = (json.dumps({'event':'video-reconfig'})+'\n'+
                    json.dumps({'request_id':999,'error':'success','data':False})+'\n'+
                    json.dumps({'request_id':req['request_id'],'error':'success','data':42})+'\n').encode()
            self.chunks = iter([data[:11],data[11:45],data[45:]])
        def recv(self, size): return next(self.chunks, b'')
    monkeypatch.setattr(P.socket, 'socket', lambda *args: Socket())
    player = P.PersistentMpv(); player.process = SimpleNamespace(poll=lambda:None)
    assert player.get_property('time-pos') == 42
    assert player.get_property('time-pos') == 42
    assert requests == [1,2]


def test_ipc_closed_without_matching_response_is_not_success(monkeypatch):
    monkeypatch.setattr(P.socket, 'AF_UNIX', 1, raising=False)
    class Socket:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def settimeout(self, value): pass
        def connect(self, address): pass
        def sendall(self, payload): pass
        def recv(self, size): return b''
    monkeypatch.setattr(P.socket, 'socket', lambda *args: Socket())
    player=P.PersistentMpv();player.process=SimpleNamespace(poll=lambda:None)
    with pytest.raises(RuntimeError, match='closed'):
        player.get_property('time-pos')


@pytest.mark.parametrize('kind', ['ipc-transient','ipc-persistent','idle-transient','idle-startup'])
def test_watchdog_tolerates_transient_errors_but_detects_persistent_failure(monkeypatch, kind):
    P.STOP_REQUESTED.clear()
    clock=[0.0]; calls=[0]
    monkeypatch.setattr(P.time,'monotonic',lambda:clock[0])
    monkeypatch.setattr(P.STOP_REQUESTED,'wait',lambda seconds:clock.__setitem__(0,clock[0]+seconds) or False)
    def idle():
        calls[0]+=1
        if kind=='ipc-persistent' or (kind=='ipc-transient' and calls[0]==2):raise RuntimeError('transient IPC')
        return kind=='idle-startup' or (kind=='idle-transient' and calls[0]==2)
    player=SimpleNamespace(idle=idle,get_property=lambda name:clock[0]+1)
    result=P.wait_for_stream_duration(player,0 if kind in {'ipc-persistent','idle-startup'} else 5)
    expected={'ipc-transient':'duration','ipc-persistent':'unavailable','idle-transient':'duration','idle-startup':'idle'}
    assert result==expected[kind]
    if kind=='ipc-persistent':assert clock[0]>=P.PLAYBACK_STALL_SECONDS
    if kind=='idle-startup':assert clock[0]>=3


@pytest.mark.parametrize('output,expected',[(b'',False),(b'codec_name=h264\n',False),(b'video\n',True),(b'audio\n',True),(b'video,H.264 SEI\n',True)])
def test_takeover_requires_actual_frames_not_just_stream_metadata(monkeypatch,output,expected):
    calls=[]
    class Process:
        returncode=0
        async def communicate(self):return output,None
    async def create(*cmd,**kwargs):calls.append(cmd);return Process()
    monkeypatch.setattr(P.asyncio,'create_subprocess_exec',create)
    stream=P.StreamItem(id='priority',url='rtsp://source/live')
    assert asyncio.run(P.probe_media_frames(stream)) is expected
    assert 'frame=media_type' in calls[0]
    assert calls[0][calls[0].index('-read_intervals')+1]=='%+0.5'
    assert calls[0][calls[0].index('-rtsp_transport')+1]=='tcp'


@pytest.mark.parametrize('error',[asyncio.TimeoutError,asyncio.CancelledError])
def test_frame_probe_reaps_child_on_timeout_or_cancellation(monkeypatch,error):
    class Process:
        returncode=None
        killed=False
        reaped=False
        async def communicate(self):raise error()
        def kill(self):self.killed=True;self.returncode=-9
        async def wait(self):self.reaped=True
    proc=Process()
    async def create(*args,**kwargs):return proc
    monkeypatch.setattr(P.asyncio,'create_subprocess_exec',create)
    stream=P.StreamItem(id='one',url='rtmp://source/live')
    if error is asyncio.CancelledError:
        with pytest.raises(asyncio.CancelledError):asyncio.run(P.probe_media_frames(stream))
    else:assert not asyncio.run(P.probe_media_frames(stream))
    assert proc.killed and proc.reaped
