"""Collect separate physically pinned field and reference sockets on the qualified PC."""
import argparse
import ctypes
import json
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

from field_bounds import Calibration
from home import run

from mobile_web_trace import analyse, calibration_parameters, field_route, observed_nr_mode


def observe(args, *, sample_nr=False):
    usb=field_route(args)
    if usb['index']==args.index or usb['ip']==args.addr: raise ValueError('Calibration shares USB adapter')
    if args.radio=='5G' and not sample_nr:
        return dict(usb=usb,route='CELLULAR',wifi_on=False)
    start=time.perf_counter_ns()
    text=subprocess.check_output([args.adb,'-s',args.serial,'shell','dumpsys','telephony.registry'],
                                 encoding='utf-8',errors='replace',timeout=6)
    if args.radio=='5G':
        try: mode=observed_nr_mode(text)
        except ValueError: mode='unconfirmed'
        return dict(usb=usb,route='CELLULAR',wifi_on=False,nr_mode=mode,at_ns=[start,time.perf_counter_ns()])
    radios=re.findall(r'mTelephonyDisplayInfo=.*?network=(\w+).*?overrideNetwork=(\w+)',text)
    if not radios or any(net!='LTE' or override not in ('NONE','LTE_CA','LTE_ADVANCED_PRO') for net,override in radios):
        raise ValueError('LTE radio changed')
    return dict(usb=usb,radio=radios,route='CELLULAR',wifi_on=False)


def save(path,value):
    with path.open('x',encoding='utf8') as f:json.dump(value,f,separators=(',',':'))


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    for key in ('host','addr','serial','adapter','adb'):parser.add_argument('--'+key,required=True)
    parser.add_argument('--radio',choices=('4G','5G'),default='4G')
    parser.add_argument('--index',required=True,type=int);parser.add_argument('output',type=Path)
    parser.add_argument('--profile', required=True, type=Path)
    args=parser.parse_args()
    profile=json.loads(args.profile.read_bytes())
    flight_ms, rate=calibration_parameters(profile)
    args.output.mkdir(parents=True,exist_ok=False)
    before=observe(args);save(args.output/'before.json',before)
    timer=ctypes.windll.winmm
    if timer.timeBeginPeriod(1):raise RuntimeError('High-resolution timer unavailable')
    try:
        start=Event()
        with ThreadPoolExecutor(max_workers=2) as pool:
            ref=pool.submit(run,args.host,args.addr,args.index,1550,.030,start)
            if not start.wait(12):raise RuntimeError('Home reference unavailable')
            time.sleep(3)
            usb=before['usb']
            live=pool.submit(run,args.host,usb['ip'],usb['index'],1200,.025)
            if args.radio=='5G':
                origin=time.monotonic();checks=[]
                for delay in (3,14,25):
                    time.sleep(max(0,origin+delay-time.monotonic()))
                    checks.append(observe(args,sample_nr=True))
                save(args.output/'nr-samples.json',checks)
                during=checks[1]
            else:
                time.sleep(14)
                during=observe(args)
            save(args.output/'during.json',during)
            rows=live.result(55);save(args.output/'probes.json',rows)
            after=observe(args);save(args.output/'after.json',after)
            anchors=ref.result(65);save(args.output/'anchors.json',anchors)
    finally:
        timer.timeEndPeriod(1)
    if any(x['usb']!=usb for x in (during,after)):raise ValueError('USB interface changed')
    if args.radio=='5G' and not all(x['usb']==usb and x['nr_mode'] in ('SA','NSA') and
            rows[0][0]<=x['at_ns'][0]<=x['at_ns'][1]<=rows[-1][3] for x in checks):
        raise ValueError('Could not confirm serving NR throughout the sampled interval; retained raw observations')
    raw=[[i,a//1_000_000,b,c,d//1_000_000] for i,(a,b,c,d) in enumerate(rows,1)]
    direct=analyse(raw,1200);cal=Calibration(anchors, flight_ms, rate);widths=[];mid=[];failures={}
    for a,b,c,d in rows:
        try:
            lower,upper=cal.pc_instant(c)
            lo,hi=d/1e6-upper,d/1e6-lower
            if max(lo,flight_ms)>min(hi,(d-a)/1e6-flight_ms+1):raise ValueError('Independent LTE RTT contradicted clock calibration')
            mid.append((lo+hi)/2);widths.append((hi-lo)/2)
        except ValueError as e:
            failures[str(e)]=failures.get(str(e),0)+1
    info=dict(rows=len(rows),matched=len(widths),failures=failures,over20=sum(w>20 for w in widths),
              worst_ms=max(widths,default=None),p95_radius_ms=sorted(widths)[(len(widths)*95-1)//100] if widths else None,
              delay_median_ms=sorted(mid)[len(mid)//2] if mid else None,
              delay_p95_ms=sorted(mid)[(len(mid)*95-1)//100] if mid else None,
              qualified=len(widths)==1200 and max(widths)<=20 and not failures,
              direct=direct,reference_host=args.host,home_index=args.index,scope=args.radio,profile=profile)
    save(args.output/'result.json',info)
    print(json.dumps(info))
