"""Suggest clips around actual audience observations; never interpolate gaps."""
import math
from collections import deque

from live_features import like_analytics, viewer_count
from recording_library import media_duration


def suggestions(record, length=60):
    duration = media_duration(record.get("duration_seconds"))
    if duration is None:
        return []
    interval = record.get("viewer_target_interval_seconds", 30)
    if type(interval) not in (int, float) or not math.isfinite(interval) or interval <= 0:
        interval = 30
    length = min(max(15, length), duration)
    samples = []
    for sample in record.get("viewer_samples", []):
        t, n = sample.get("seconds"), viewer_count(sample.get("viewers"))
        if type(t) in (int,float) and math.isfinite(t) and 0<=t<=duration and n is not None:
            samples.append((t,n,sample.get("room_id"),sample.get("source")))
    samples.sort(key=lambda s:s[0])
    peaks = [(n,t,"viewer_peak",n) for t,n,_,_ in samples if n>0]
    increases = [( (b[1]-a[1])*60/(b[0]-a[0]),b[0],"viewer_growth",b[1]-a[1])
                 for a,b in zip(samples,samples[1:]) if 0<b[0]-a[0]<=interval*2
                 and a[2:]==b[2:] and b[1]>a[1]]
    likes = [(w["per_minute"],(w["start"]+w["end"])/2,"like_rate",w["per_minute"])
             for w in like_analytics(record.get("like_samples",[]),interval)["windows"]
             if w["likes"]>0 and 0<=w["start"]<w["end"]<=duration]
    groups = [deque(sorted(g,key=lambda x:(-x[0],x[1]))) for g in (peaks,increases,likes)]
    selected=[]
    # Take the best non-overlapping candidate from each available metric in turn.
    # Scores with different units are never directly compared.
    while len(selected)<6 and any(groups):
        for group in groups:
            while group:
                _,moment,metric,value=group.popleft()
                start=max(0,min(moment-length/2,duration-length))
                end=min(duration,start+length)
                if any(start<r["end"] and end>r["start"] for r in selected):
                    continue
                selected.append({"start":round(start,3),"end":round(end,3),
                                 "moment":round(moment,3),"metric":metric,"value":round(value,2)})
                break
            if len(selected)>=6:
                break
    return sorted(selected,key=lambda x:x["start"])
