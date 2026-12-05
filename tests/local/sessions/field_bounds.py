"""Bounds for field application timestamps using simultaneous reference echoes."""
from bisect import bisect_left
import json
import math
import statistics
import sys
from pathlib import Path


MAX_BRACKET_MS = 250


class LowerEnvelope:
    """Maximum of offset - RATE * distance over all observed anchor times."""
    def __init__(self, anchors, rate):
        self.rate = rate
        self.epoch=anchors[0][0]
        self.times=[t-self.epoch for t,_ in anchors]
        self.left=[]
        best=-math.inf
        for t,(_,offset) in zip(self.times,anchors):
            best=max(best,offset+rate*t)
            self.left.append(best)
        best=-math.inf
        self.right=[]
        for t,(_,offset) in zip(reversed(self.times),reversed(anchors)):
            best=max(best,offset-rate*t)
            self.right.append(best)
        self.right.reverse()

    def at(self, stamp):
        t=stamp-self.epoch
        i=bisect_left(self.times,t)
        left=self.left[i-1]-self.rate*t if i else -math.inf
        right=self.right[i]+RATE*t if i<len(self.times) else -math.inf
        return max(left,right)


class Calibration:
    def __init__(self, rows, flight_ms, rate):
        if len(rows)<4 or any(a>d or b>c for a,b,c,d in rows):
            raise ValueError('Invalid echo')
        if any(a2<=a or b2<b or c2<c or d2<d for (a,b,c,d),(a2,b2,c2,d2) in zip(rows,rows[1:])):
            raise ValueError('Echo ordering changed')
        self.rows=rows
        self.stamps=[r[2] for r in rows]
        self.lower=LowerEnvelope([(b+1, a/1e6-(b+1)+flight_ms) for a,b,c,d in rows], rate)
        self.neg_upper=LowerEnvelope([(c, c-d/1e6+flight_ms) for a,b,c,d in rows], rate)

    def pc_instant(self, s):
        j=bisect_left(self.stamps,s)
        if j==0 or j==len(self.rows):
            raise ValueError('Outside simultaneous calibration period')
        if self.stamps[j]-self.stamps[j-1]>MAX_BRACKET_MS:
            raise ValueError(f'Calibration gap of {self.stamps[j]-self.stamps[j-1]} ms')
        # s2, s3 and s are truncated server timestamps; a,d retain PC nanoseconds.
        lo=s+self.lower.at(s)
        hi=s+1-self.neg_upper.at(s+1)
        if hi<lo: raise ValueError('Inconsistent hardware clocks or route')
        return lo,hi

    def delay(self,s,t4):
        lo,hi=self.pc_instant(s)
        return t4-hi,t4+1-lo


def assess(rows, flight_ms, rate):
    cal=Calibration(rows, flight_ms, rate)
    # Check every possible integer server send time in a continuous 31-second trace.
    start=rows[0][2]+2000
    errors=[]
    for s in range(start,start+31000):
        lo,hi=cal.delay(s,0)
        errors.append((hi-lo)/2)
    return dict(first_server_ms=start,last_server_ms=start+30999,windows_ms=len(errors),
                worst_ms=max(errors),median_ms=statistics.median(errors),
                p95_ms=sorted(errors)[math.ceil(.95*len(errors))-1],
                exceedances=sum(v>20 for v in errors))


if __name__=='__main__':
    p=Path(sys.argv[1])
    from mobile_web_trace import calibration_parameters
    capture = json.loads(p.read_bytes())
    for group in capture['groups']:
        print(json.dumps(assess(group['rows'], *calibration_parameters(capture['profile']))))
