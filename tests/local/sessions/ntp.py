"""Read public NTP time against the actual application clock; never set a clock."""
import concurrent.futures
import json
import math
import secrets
import socket
import struct
import sys
import time


def clock():
    if sys.platform == 'linux':
        return time.clock_gettime_ns(time.CLOCK_BOOTTIME)
    return time.perf_counter_ns()


def timestamp(raw):
    sec, frac = struct.unpack('!II', raw)
    return (sec-2208988800)*10**9 + ((frac*10**9)>>32)


def sample(host, ip):
    req=bytearray(48)
    req[0]=0x23
    # Use a plausible transmit epoch and a randomized fractional field for exact echo matching.
    struct.pack_into('!II',req,40,int(time.time())+2208988800,secrets.randbits(32))
    with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as s:
        s.settimeout(2)
        if sys.platform=='win32' and len(sys.argv)>2:
            idx,addr=sys.argv[2:4]
            s.setsockopt(socket.IPPROTO_IP,31,int(idx).to_bytes(4,'big'))
            s.bind((addr,0))
        s.connect((ip,123))
        a=clock();s.send(req);resp=s.recv(2048);d=clock()
    assert len(resp)>=48 and resp[24:32]==req[40:48], 'mismatched reply'
    leap=resp[0]>>6;version=(resp[0]>>3)&7;mode=resp[0]&7;stratum=resp[1]
    if stratum==0: raise ValueError('kiss of death '+repr(resp[12:16]))
    assert mode==4 and version in (3,4) and leap==0 and 1<=stratum<=15, 'unusable server state'
    assert all(resp[i:i+8]!=bytes(8) for i in (16,32,40)), 'timestamp absent'
    b,c,ref=[timestamp(resp[x:x+8]) for x in (32,40,16)]
    assert b<=c and 0 <= c-ref < 86400*10**9, 'invalid reference time'
    root_delay,disp=struct.unpack('!iI',resp[4:12])
    prec=struct.unpack('!b',resp[3:4])[0]
    margin=math.ceil((max(0,root_delay)/131072+disp/65536+2.**prec)*1e9)+2
    lo=c-d-margin;hi=b-a+margin
    assert lo<=hi,'reversed interval'
    return dict(host=host,ip=ip,reference=resp[12:16].hex(),stratum=stratum,local=[a,d],
                receive_utc=b,send_utc=c,peer_error_ns=margin,lo=lo,hi=hi,
                radius_ms=(hi-lo)/2e6)


def probe(host):
    try:
        ip=socket.gethostbyname(host)
        return sample(host,ip)
    except Exception as e:
        return dict(host=host,error=type(e).__name__+': '+str(e))


if __name__=='__main__':
    hosts=sys.argv[1].split(',')
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        print(json.dumps(list(pool.map(probe,hosts))))
