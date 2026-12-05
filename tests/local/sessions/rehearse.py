"""Rehearse simultaneous home clock calibration and an independent WSS stream."""
from concurrent.futures import ThreadPoolExecutor
import ctypes
import json
from pathlib import Path
import sys
from threading import Event
import time

from field_bounds import Calibration
from home import run
from mobile_web_trace import calibration_parameters


if __name__=='__main__':
    host,addr,idx,profile_path,out=sys.argv[1:]
    profile = json.loads(Path(profile_path).read_bytes())
    flight_ms, rate = calibration_parameters(profile)
    with Path(out).open('x') as f:
        timer=ctypes.windll.winmm
        if timer.timeBeginPeriod(1)!=0:raise RuntimeError('Timer resolution unavailable')
        try:
            start=Event()
            with ThreadPoolExecutor(max_workers=1) as executor:
                ref=executor.submit(run,host,addr,int(idx),1550,.030,start)
                if not start.wait(12):raise RuntimeError('Calibration unavailable')
                time.sleep(3)
                field=run(host,addr,int(idx),1200,.025)
                anchors=ref.result(65)
        finally:
            timer.timeEndPeriod(1)
        json.dump(dict(scope='home-only simultaneous transport control',anchors=anchors,probes=field,profile=profile),f)
        f.flush()
        cal=Calibration(anchors, flight_ms, rate)
        errs=[]
        failures={}
        for a,b,c,d in field:
            arrival=d//1_000_000
            try:
                l,h=cal.delay(c,arrival)
            except ValueError as error:
                failures[str(error)]=failures.get(str(error),0)+1
                continue
            l2,h2=cal.delay(c,arrival+80)
            assert abs(l2-l-80)<1e-6 and abs(h2-h-80)<1e-6
            # An independent exchange supplies a physical lower bound and RTT ceiling.
            assert max(l,flight_ms)<=min(h,(d-a)/1e6-flight_ms+1)
            errs.append((h-l)/2)
        metrics=dict(records=len(errs),duration_ms=field[-1][2]-field[0][2],worst_ms=max(errs,default=None),
                     p95_ms=sorted(errs)[int(.95*(len(errs)-1))] if errs else None,
                     exceedances=sum(x>20 for x in errs),failures=failures)
        with Path(out).with_suffix('.metrics.json').open('x') as report:json.dump(metrics,report,indent=2)
        print(json.dumps(metrics))
