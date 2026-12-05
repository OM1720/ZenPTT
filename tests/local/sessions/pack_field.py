"""Export a qualified capture and verify the portable reader against raw evidence."""
import hashlib
import json
from pathlib import Path
import sys

from field_bounds import Calibration
from mobile_web_trace import calibrated_replay, calibration_parameters, fingerprint


if __name__=='__main__':
    path=Path(sys.argv[1])
    def load(name):return json.loads((path/name).read_bytes())
    result=load('result.json')
    if not result['qualified'] or result['matched']!=1200:raise ValueError('Unqualified field capture')
    checks=[load(n+'.json') for n in ('before','during','after')]
    reference=load('anchors.json');field=load('probes.json');index=result['home_index']
    scope=result.get('scope','4G')
    iface=dict(phone_route='CELLULAR',wifi_on=False,radio='LTE',index=checks[0]['usb']['index'])
    if scope=='5G':
        samples=load('nr-samples.json')
        if len(samples)!=3 or any(s['nr_mode'] not in ('SA','NSA') or not
                field[0][0]<=s['at_ns'][0]<=s['at_ns'][1]<=field[-1][3] for s in samples):
            raise ValueError('Missing in-stream serving NR observations')
        if not all(a['at_ns'][1]<b['at_ns'][0] for a,b in zip(samples,samples[1:])):
            raise ValueError('Duplicate or unordered NR observations')
        checks+=samples
        iface.update(radio='NR',nr_modes=[s['nr_mode'] for s in samples])
    elif scope!='4G' or any(not s['radio'] or not all(net=='LTE' and override in ('NONE','LTE_CA','LTE_ADVANCED_PRO')
               for net,override in s['radio']) for s in checks):raise ValueError('Unconfirmed LTE')
    if not all(s['usb']==checks[0]['usb'] and s['usb']['index']!=index and s['route']=='CELLULAR'
               and not s['wifi_on'] for s in checks):raise ValueError('Field route changed')
    number=lambda rs:[[i,*row] for i,row in enumerate(rs,1)]
    value=dict(schema=2,scope=scope,count=len(field),rows=number(field),interface=iface,
               calibration=dict(method='concurrent-reference-v1',index=index,rows=number(reference),
                                profile=result['profile']))
    value['sha256']=fingerprint(value)
    delays=calibrated_replay(value)
    cal=Calibration(reference, *calibration_parameters(result["profile"]))
    rad=[];ranges=[]
    for (_,a,b,c,d),(_,delay) in zip(value['rows'],delays):
        l,h=cal.pc_instant(c);lo,hi=d/1e6-h,d/1e6-l
        if abs((lo+hi)/2-delay)>.0001:raise ValueError('Independent readers disagree')
        rad.append((hi-lo)/2);ranges.append([lo,hi])
    assert abs(max(rad)-result['worst_ms'])<.0001
    assert len(ranges)==1200
    out=path/'fixture.json'
    with out.open('x') as f:json.dump(value,f,separators=(',',':'))
    print('Published',path.name,'SHA256',hashlib.sha256(out.read_bytes()).hexdigest(),
          'p95 downlink bounds ms',*[round(sorted(r[i] for r in ranges)[1139],2) for i in (0,1)])
