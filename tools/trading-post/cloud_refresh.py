"""Refresh the data in the verified public app bundle. Preserve the guide UI and translations."""
from datetime import date, datetime, timedelta, timezone
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys

from sync import ROOT, SITE, WORK, read_json, write

PUBLIC = ROOT / "public"
DATA = PUBLIC / "assets/trading-post/data"
RECORDS = ROOT / "observations"
NOW = datetime.now(timezone.utc).date()


def site_id(page):
    ids = re.findall(r'data-set="([0-9a-f]{24})"', page.read_text(encoding="utf-8"))
    if len(ids) != 1:
        raise ValueError("Missing or ambiguous public snapshot")
    return ids[0]


def published_summary():
    return read_json(SITE / "snapshot.json")


def published_bucket(bucket):
    index = read_json(SITE / "long" / f"{bucket}.json")
    packs = []
    for _, digest, size in index["years"]:
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("Invalid historical digest")
        raw = (DATA / "archive" / (digest + ".bin")).read_bytes()
        if len(raw) != size or hashlib.sha256(raw).hexdigest() != digest:
            raise ValueError("Corrupt baseline history pack")
        packs.append(raw)

    def read_item(item):
        result = []
        if str(item) not in index["items"]:
            return result
        for data, (start, length) in zip(packs, index["items"][str(item)], strict=True):
            if length:
                result.extend(json.loads(gzip.decompress(data[start:start + length])))
        return result
    return read_item


def prepare():
    old = site_id(PUBLIC / "index.html")
    if old != site_id(PUBLIC / "en/index.html"):
        raise ValueError("Language pages point to different snapshots")
    source = DATA / old
    if hashlib.sha256((source / "snapshot.json").read_bytes()).hexdigest()[:24] != old:
        raise ValueError("Published snapshot does not match its content address")
    SITE.mkdir(parents=True)
    for name in ["catalog.json", "snapshot.json", "prices.json"]:
        shutil.copyfile(source / name, SITE / name)
    shutil.copytree(source / "long", SITE / "long")
    (SITE / "icons").symlink_to(DATA / "icons", target_is_directory=True)
    (WORK / "long-history-cache").mkdir()
    for file in sorted(RECORDS.glob("????-??-??.json.gz")):
        day = date.fromisoformat(file.name[:10])
        if day > NOW:
            raise ValueError("Observation is in the future")
        if day >= NOW - timedelta(days=5 * 366):
            write(WORK / "observations" / (str(day) + ".json"), gzip.decompress(file.read_bytes()))
    saved = WORK / "observations" / (published_summary()["at"][:10]+".json")
    if saved.exists():
        shutil.copyfile(saved,SITE/"prices.json")


def publish():
    old = site_id(PUBLIC / "index.html")
    previous = read_json(DATA / old / "snapshot.json")
    meta = published_summary()
    stamp = datetime.fromisoformat(meta["at"])
    if stamp <= datetime.fromisoformat(previous["at"]) or abs((datetime.now(timezone.utc)-stamp).total_seconds()) > 4*3600:
        raise ValueError("Refusing a stale GW2 observation")
    if not .97 * previous["rows"] <= meta["rows"] or meta["orderBooks"] != meta["rows"]:
        raise ValueError("Incomplete market data")
    ids = {row[0] for row in read_json(SITE / "catalog.json")}
    remaining = ids.copy()
    for shard in range(meta["shards"]):
        for key in read_json(SITE / "orders" / f"{shard}.json"):
            item = int(key)
            if item % meta["shards"] != shard or item not in remaining:
                raise ValueError("Order book assigned to the wrong item or shard")
            remaining.remove(item)
    if remaining or meta["longHistory"]["retentionYears"] != 5:
        raise ValueError("Snapshot has missing order books or history")
    name = hashlib.sha256((SITE / "snapshot.json").read_bytes()).hexdigest()[:24]
    target = DATA / name
    target.mkdir()
    for item in SITE.iterdir():
        if item.name == "icons":
            for icon in item.glob("*/*.png"):
                dest = DATA / "icons" / icon.relative_to(item)
                if not dest.exists():
                    dest.parent.mkdir(exist_ok=True)
                    os.link(icon, dest)
        elif item.name == "long":
            (target / "long").mkdir()
            referenced = set()
            for index in item.glob("*.json"):
                for _, digest, size in read_json(index)["years"]:
                    pack=item / (digest+".bin")
                    if digest not in referenced:
                        if pack.stat().st_size != size or hashlib.sha256(pack.read_bytes()).hexdigest() != digest:
                            raise ValueError("Invalid generated history pack")
                        os.replace(pack, DATA/"archive"/pack.name)
                        referenced.add(digest)
                shutil.copyfile(index,target/"long"/index.name)
            for pack in (DATA / "archive").glob("*.bin"):
                if pack.stem not in referenced:
                    pack.unlink()
        else:
            item.rename(target / item.name)
    for entry in [PUBLIC / "index.html", PUBLIC / "en/index.html"]:
        if site_id(entry) != old:
            raise ValueError("App snapshot changed during refresh")
        entry.write_text(entry.read_text(encoding="utf-8").replace('data-set="'+old+'"','data-set="'+name+'"'), encoding="utf-8")
    shutil.rmtree(DATA / old)
    if sum(f.stat().st_size for f in PUBLIC.rglob("*") if f.is_file()) > 1_000_000_000:
        raise ValueError("Site exceeds the GitHub Pages size limit")
    RECORDS.mkdir(exist_ok=True)
    # Persist both the last seed observation and today's. On the same UTC date the newest value wins.
    for day in {previous["at"][:10], meta["at"][:10]}:
        raw = (WORK / "observations" / (day + ".json")).read_bytes()
        dest = RECORDS / (day + ".json.gz")
        if day == meta["at"][:10] or not dest.exists():
            write(dest,gzip.compress(raw,compresslevel=6,mtime=0))
    print(f"Verified {meta['rows']} items, both locales and five years of history at {meta['at']}", flush=True)


if __name__ == "__main__":
    {"prepare": prepare, "publish": publish}[sys.argv[1]]()
