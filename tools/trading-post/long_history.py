"""Extend the published five-year chart history with observed market snapshots."""
from bisect import bisect_left
from contextlib import closing
from datetime import date, timedelta
import gzip
import hashlib
import json
import sqlite3

from sync import WORK, SHARDS, json_bytes, read_json, write

EPOCH = date(1970, 1, 1)
BUCKETS = 64
HISTORY_YEARS = 5
CACHE = WORK / "long-history-cache"


def years_before(day, years):
    try:
        return day.replace(year=day.year-years)
    except ValueError:  # Feb 29
        return day.replace(year=day.year-years, day=28)


def day_number(day):
    return (day - EPOCH).days




def extend_history(db, start, stop):
    """Index committed guide observations for closed UTC days. Today stays in the candidate."""
    db.executescript("""
        CREATE TABLE IF NOT EXISTS guide_days(day INTEGER PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS guide_observations(item INTEGER, day INTEGER, value TEXT NOT NULL,
            PRIMARY KEY(item,day)) WITHOUT ROWID;
    """)
    known = {day for day, in db.execute("SELECT day FROM guide_days")}
    for file in sorted((WORK/"observations").glob("????-??-??.json")):
        day = date.fromisoformat(file.stem)
        ordinal = day_number(day)
        if not start <= day < stop or ordinal in known:
            continue
        values = read_json(file)
        with db:
            db.executemany("INSERT INTO guide_observations VALUES (?,?,?)",
                           ((int(key),ordinal,json.dumps(value,separators=(",",":"))) for key,value in values.items()))
            db.execute("INSERT INTO guide_days VALUES (?)",(ordinal,))


def merge_observations(points, saved, today, quote):
    del points[bisect_left(points,[today]):]
    # A new app release can lack hosted observations. Keep its other archive values.
    for day, value in saved:
        pos = bisect_left(points,[day])
        record = [day,*json.loads(value)]
        if pos < len(points) and points[pos][0] == day:
            points[pos] = record
        else:
            points.insert(pos,record)
    if quote is not None:
        points.append([today,*quote])


def write_archive(ids, today, quotes, output, offline):
    from cloud_refresh import published_bucket, published_summary
    seed = published_summary()
    baseline = date.fromisoformat(seed["at"][:10])
    if today < baseline:
        raise ValueError("The new prices predate the published seed")
    stop = today+timedelta(days=1)
    start = years_before(stop,HISTORY_YEARS)
    first, last = day_number(start), day_number(stop)
    years = list(range(start.year,(stop-timedelta(days=1)).year+1))
    bounds = [min(day_number(date(year+1,1,1)),last) for year in years]
    target = output / "long"
    target.mkdir(parents=True)
    members = [[] for _ in range(BUCKETS)]
    for key in sorted(ids):
        members[key % BUCKETS].append(key)
    total = 0
    with closing(sqlite3.connect(CACHE / "updates.sqlite3")) as db:
        extend_history(db,start,today)
        for bucket, keys in enumerate(members):
            previous = published_bucket(bucket)
            packs = [bytearray() for _ in years]
            index = {}
            recent = {shard:{} for shard in range(bucket,SHARDS,BUCKETS)}
            for key in keys:
                points = previous(key)
                saved = db.execute("SELECT day,value FROM guide_observations WHERE item=? AND day>=? AND day<? ORDER BY day",
                                   (key,first,last-1))
                merge_observations(points,saved,last-1,quotes.get(key))
                days = points[bisect_left(points,[last-30]):]
                if days:
                    recent[key%SHARDS][key] = [[p[0]-(last-30),*p[1:]] for p in days]
                ranges = []
                offset = bisect_left(points,[first])
                for i,limit in enumerate(bounds):
                    begin = offset
                    offset = bisect_left(points,[limit],lo=begin)
                    payload = gzip.compress(json_bytes(points[begin:offset]),compresslevel=4,mtime=0) if begin<offset else b""
                    ranges.append([len(packs[i]), len(payload)])
                    packs[i].extend(payload)
                    total += offset-begin
                index[key] = ranges
            assets = []
            for year,pack in zip(years,packs):
                if len(pack)>25*1024*1024:
                    raise ValueError(f"Historical asset exceeds Pages file size limit for {year}/{bucket}")
                digest = hashlib.sha256(pack).hexdigest()
                assets.append([year,digest,len(pack)])
                file = target / f"{digest}.bin"
                if not file.exists():
                    write(file,pack)
            write(target / f"{bucket}.json",json_bytes({"years":assets,"items":index}))
            for shard,values in recent.items():
                write(output/"history"/f"{shard}.json",json_bytes(values))
            if bucket%8==7:
                print(f"Archived history {bucket+1}/{BUCKETS} buckets",flush=True)
    return {"buckets":BUCKETS,"start":str(start),"end":str(today),"itemDays":total,"guideStart":seed["guideHistoryStart"],
            "quantityBounds":1,"retentionYears":HISTORY_YEARS}


