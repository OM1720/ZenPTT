"""Simultaneous independent time checks with separate operators and app clocks."""
import concurrent.futures
import json
import re
from pathlib import Path
import subprocess
import sys
import time

p=Path(__file__).parent
host,fp,container,idx,addr,pc_hosts,server_hosts,out=sys.argv[1:]
if not all(re.fullmatch(r'[A-Za-z0-9._,-]+', value) for value in (container, pc_hosts, server_hosts)):
    raise ValueError('Specify a container name and comma-separated time server names')


def remote():
    cmd=['plink','-batch','-agent','-hostkey',fp,'-ssh','root@'+host,
         'docker exec -i '+container+' python -B - '+server_hosts]
    return json.loads(subprocess.run(cmd,input=(p/'ntp.py').read_bytes(),stdout=subprocess.PIPE,
                                     timeout=12,check=True).stdout)

def pc():
    return json.loads(subprocess.check_output([sys.executable,'-B',str(p/'ntp.py'),pc_hosts,idx,addr],timeout=8))

with Path(out).open('x') as file:
    results=[]
    for i in range(3):
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            back=pool.submit(remote)
            time.sleep(1)
            here=pool.submit(pc)
            results.append(dict(server=back.result(),pc=here.result()))
        if i<2:time.sleep(16)
    json.dump(results,file,indent=2)
    for group in results:
        for end,samples in group.items():
            print(end,[(r['host'],round(r['radius_ms'],2)) for r in samples if 'lo' in r])
