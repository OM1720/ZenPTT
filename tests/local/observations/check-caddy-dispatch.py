"""Validate local wire capture and blocked-listener delivery."""

import base64
import hashlib
import json
import struct
import uuid
def unique(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("Duplicate JSON key: " + key)
        value[key] = item
    return value

def wire_rows(raw, receipt, identity, peers):
    if (receipt.get('identity')!=identity or receipt.get('execution_complete') is not True
            or receipt.get('observer_closed') is not True or receipt.get('dropped_records')!=0
            or receipt.get('peers')!=peers or receipt.get('wire_sha256')!=hashlib.sha256(raw).hexdigest()):
        raise ValueError('Native wire identity/completion differs')
    rows=[json.loads(line,object_pairs_hook=unique) for line in raw.splitlines()]
    if (not rows or receipt.get('records')!=len(rows) or [r.get('ordinal') for r in rows]!=list(range(1,len(rows)+1))
            or any(type(r.get('binary')) is not bool for r in rows)):
        raise ValueError('Native wire order differs')
    return rows

def assess_pressure_public(witness, wire_bytes, expected):
    """Validate complete ordinary pressure traffic without a final-socket claim."""
    if (witness.get('complete') is not True or witness.get('cleanup_complete') is not True
            or witness.get('primary_failure') is not None or witness.get('cleanup_failures') != []
            or witness.get('wire_sha256') != hashlib.sha256(wire_bytes).hexdigest()
            or any(witness.get(k) != expected.get(k) for k in ('job_id','source_sha256','discovery_sha256','candidate_sha256'))):
        raise ValueError('Public pressure execution/wire identity differs')
    rows=[json.loads(line,object_pairs_hook=unique) for line in wire_bytes.splitlines()]
    if not rows or [r.get('ordinal') for r in rows] != list(range(1,len(rows)+1)):
        raise ValueError('Pressure wire order differs')
    source={};healthy={}
    for row in rows:
        if not row.get('binary'):continue
        role=(row.get('role'),row.get('direction'))
        if role not in {('source','send'),('healthy','receive')}:continue
        packet=base64.b64decode(row['raw'],validate=True)
        if len(packet)<24:raise ValueError('Truncated pressure media')
        version,direction,burst,first,count=struct.unpack_from('!BB16sIH',packet)
        if version!=5 or direction!=(1 if role[0]=='source' else 2) or not 1<=count<=50:
            raise ValueError('Pressure media header differs')
        if str(uuid.UUID(bytes=burst))!=witness['source']['burst_id']:
            raise ValueError('Pressure burst identity differs')
        target=source if role[0]=='source' else healthy;offset=24
        for sequence in range(first,first+count):
            if offset+10>len(packet):raise ValueError('Truncated pressure entry')
            stamp,size=struct.unpack_from('!QH',packet,offset);offset+=10
            if sequence in target or not 1<=size<=1275 or offset+size>len(packet):
                raise ValueError('Duplicate or malformed pressure media')
            target[sequence]=(stamp,packet[offset:offset+size]);offset+=size
        if offset!=len(packet):raise ValueError('Pressure media suffix differs')
    total=expected['frames']
    if (not source or sorted(source)!=list(range(total)) or source!=healthy
            or witness['source'].get('result')!='complete' or witness['source'].get('final_next_sequence')!=total
            or witness['healthy'].get('result')!='complete' or witness['healthy'].get('frames')!=total):
        raise ValueError('Complete pressure source/healthy frames differ')
    return dict(frames=total, scenario='public-pressure',product_gate_pass=False)
