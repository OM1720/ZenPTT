"""Measure same-clock WebSocket causal intervals on the pinned home interface."""
import argparse
import json
from pathlib import Path
import socket
import statistics
import time
import threading
import uuid

from websockets.sync.client import connect


def bounds(rows):
    return [max(t1-s2-1 for t1, s2, s3, t4 in rows),
            min(t4-s3+1 for t1, s2, s3, t4 in rows)]


def run(host, local, index, size, period=.03, ready=None):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(7)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.setsockopt(socket.IPPROTO_IP, 31, index.to_bytes(4, 'big'))
        sock.bind((local, 0))
        sock.connect((host, 443))
        assert sock.getsockname()[0] == local
        with connect(f'wss://{host}/ws', sock=sock, proxy=None, subprotocols=['zenptt.v5'],
                     open_timeout=6, close_timeout=2, compression=None, ping_interval=None) as ws:
            room='TRACE.'+uuid.uuid4().hex.upper()
            ws.send(json.dumps(dict(type='join',channel=room)))
            snap=json.loads(ws.recv(timeout=5))
            assert ws.subprotocol=='zenptt.v5' and snap.get('type')=='snapshot' and snap['channel']==room
            if ready is not None:
                ready.set()
            rows=[]
            sent={}
            def transmit():
                for i in range(1,size+1):
                    sent[i]=time.perf_counter_ns()
                    ws.send(json.dumps(dict(type='ping',id=i,client_send_ms=sent[i]//1_000_000)))
                    time.sleep(period)
            writer=threading.Thread(target=transmit,daemon=True)
            writer.start()
            for i in range(1,size+1):
                while True:
                    raw=ws.recv(timeout=4)
                    t4=time.perf_counter_ns()
                    data=json.loads(raw)
                    if data['type']!='channel_state':
                        break
                t1=sent[i]
                assert data['type']=='pong' and data['id']==i and data['client_send_ms']==t1//1_000_000
                s2,s3=data['server_receive_ms'],data['server_send_ms']
                assert s2<=s3 and t1<=t4
                rows.append([t1,s2,s3,t4])
            writer.join(5)
            assert not writer.is_alive()
            return rows


if __name__=='__main__':
    p=argparse.ArgumentParser()
    p.add_argument('host');p.add_argument('local');p.add_argument('index',type=int);p.add_argument('out',type=Path)
    args=p.parse_args()
    assert bounds([[100,110,111,121]])==[-11,11]
    out=args.out
    with out.open('x') as file:
        rows=[run(args.host,args.local,args.index,1200) for _ in range(2)]
        groups=[]
        for r in rows:
            lo,hi=bounds([[a//1_000_000,b,c,d//1_000_000] for a,b,c,d in r])
            assert hi>=lo
            groups.append(dict(radius_ms=(hi-lo)/2,bounds_ms=[lo,hi],
                               median_rtt_ms=statistics.median((d-a)/1e6-(c-b) for a,b,c,d in r),rows=r))
        value=dict(host=args.host,adapter_index=args.index,method='Pinned TLS WS, PC ns and server ms',groups=groups)
        json.dump(value,file,indent=2)
    print([(g['radius_ms'],g['median_rtt_ms']) for g in groups])
