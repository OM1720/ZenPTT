"""Validate device playback spans and packet credit."""

import re


def android_playback(trace,count,*,multiple_tracks=False):
    """Actual AudioTrack settings and callback head, never enqueue/write counters."""
    rows=trace['events']
    if (trace.get('observer_closed') is not True or trace.get('dropped_events')!=0
            or trace.get('media_protocol')!='zenptt.v5'
            or [r.get('ordinal') for r in rows]!=list(range(1,len(rows)+1))):
        raise ValueError('Android playback original trace incomplete')
    starts=[i for i,r in enumerate(rows) if r['event']=='playback_track']
    if multiple_tracks and len(starts)>1:
        sections=[rows[first:last] for first,last in zip(starts,starts[1:]+[len(rows)])]
        counts=[sum(r['event']=='playback_packet_submitted' for r in section) for section in sections]
        if sum(counts)!=count or not all(counts):
            raise ValueError('Android multi-track packet count differs')
        tracks=[_android_playback_track(section,size) for section,size in zip(sections,counts)]
        return dict(frames=count,tracks=tracks,rate=48000,speed=1)
    return _android_playback_track(rows,count)

def _android_playback_track(rows,count):
    """Validate one original track after the enclosing trace's global closure/order check."""
    tracks=[r for r in rows if r['event']=='playback_track'];drains=[r for r in rows if r['event']=='playback_drain_head']
    if (len(tracks)!=1 or not drains or any([r.get(k) for k in ('sample_rate','playback_rate','speed','pitch')]!=[48000,48000,1,1]
            for r in tracks+drains) or any(r.get('completed') is not True or r.get('head',-1)<r.get('frames_written',0)
                for r in drains) or drains[-1]['frames_written']!=count*960):
        raise ValueError('Android actual 1x playback/final device head differs')
    submitted=[r for r in rows if r['event']=='playback_packet_submitted']
    consumed=[r for r in rows if r['event']=='device_consumed_callback']
    if len(submitted)!=count or len(consumed)!=count:raise ValueError('Android actual consumed credit count differs')
    for n,(sent,callback) in enumerate(zip(submitted,consumed),1):
        if (sent.get('boundary')!=n*960 or callback.get('boundary')!=sent['boundary']
                or callback.get('burst_id')!=sent.get('burst_id') or callback.get('packet_sha256')!=sent.get('packet_sha256')
                or not re.fullmatch('[a-f0-9]{64}',str(sent.get('packet_sha256')))
                or callback.get('head',-1)<sent['boundary'] or callback['ordinal']<=sent['ordinal']):
            raise ValueError('Android credit returned before actual device consumption')
    return dict(frames=count,device_head=drains[-1]['head'],rate=48000,speed=1)
