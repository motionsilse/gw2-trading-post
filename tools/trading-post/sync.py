"""Build a static Trading Post snapshot from the public GW2 API and the patch's item names."""

import argparse
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
import csv
import gzip
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import tempfile
import time
import zlib
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


ROOT = Path(__file__).resolve().parents[2]
WORK = ROOT / ".gw2-sync" / "trading-post"
CACHE = WORK / "cache"
SITE = WORK / "site"
SHARDS = 512
GW2 = "https://api.guildwars2.com/v2"
ICON_URL = re.compile(r"https://render\.guildwars2\.com/file/[A-Fa-f0-9]+/(\d+)\.png")
STARTER_IDS = [19721, 19976, 19699, 19718, 19743, 19700, 19697, 19702, 19722, 19745, 19720, 24615, 30684]


def json_bytes(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_bytes(value)
    temporary.replace(path)


def request(url, max_bytes=32 * 1024 * 1024):
    for attempt in range(4):
        try:
            headers = {"User-Agent": "GW2GuideTradingPost/1.0 (+https://guide.guildwar.win/)",
                       "Accept-Encoding": "gzip"}
            with urlopen(Request(url, headers=headers), timeout=25) as response:
                result = response.read(max_bytes + 1)
                if len(result) > max_bytes:
                    raise ValueError(f"Response exceeds size limit for {url}")
                if response.headers.get("Content-Encoding") == "gzip":
                    result = gzip.decompress(result)
                    if len(result) > max_bytes:
                        raise ValueError(f"Uncompressed response exceeds size limit for {url}")
                return result
        except (HTTPError, URLError, TimeoutError) as error:
            if isinstance(error, HTTPError) and error.code not in (429, 500, 502, 503, 504):
                raise
            if attempt == 3:
                raise
            retry_after = error.headers.get("Retry-After") if isinstance(error, HTTPError) else None
            time.sleep(min(60, int(retry_after)) if retry_after and retry_after.isdecimal() else 2 ** attempt)


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def cache_file(endpoint):
    # Older caches only retained ten order levels, even for an unchanged API URL.
    key = "full-book:" + endpoint if endpoint.startswith("commerce/listings?") else endpoint
    return CACHE / (hashlib.sha256(key.encode()).hexdigest() + ".json")


def fetch_json(endpoint, max_age=0):
    path = cache_file(endpoint)
    cached = path.exists() and time.time() - path.stat().st_mtime < max_age
    if max_age == float("inf") and not cached:
        raise FileNotFoundError(f"Missing cached response for {endpoint}")
    if cached:
        return read_json(path)
    data = json.loads(request(f"{GW2}/{endpoint}"))
    write(path, json_bytes(data))
    return data


def batches(ids, size):
    for offset in range(0, len(ids), size):
        yield ",".join(map(str, ids[offset:offset + size]))


def fetch_batch(endpoint, group, max_age):
    try:
        return fetch_json(f"{endpoint}?ids={group}", max_age)
    except HTTPError as error:
        if error.code == 404:
            if max_age != float("inf"):
                write(cache_file(f"{endpoint}?ids={group}"), b"[]")
            return []
        raise
    except (TimeoutError, URLError, ValueError):
        if endpoint != "commerce/listings" or "," not in group or max_age == float("inf"):
            raise
        parts = group.split(",")
        middle = len(parts) // 2
        rows = fetch_batch(endpoint, ",".join(parts[:middle]), max_age)
        rows += fetch_batch(endpoint, ",".join(parts[middle:]), max_age)
        write(cache_file(f"{endpoint}?ids={group}"), json_bytes(rows))
        return rows


def bulk(executor, endpoint, ids, max_age, size=200):
    results = executor.map(lambda group: fetch_batch(endpoint, group, max_age), batches(ids, size))
    return {row["id"]: row for group in results for row in group}




def official_name(record):
    name = record.get("name")
    return name.strip() if isinstance(name, str) and name.strip() != "ENCRYPTED_STRING" else ""


def catalog_metadata(executor, ids, offline):
    max_age = float("inf") if offline else 7 * 86400
    current = {key: row for key, row in bulk(executor, "items", ids, max_age).items() if official_name(row)}
    archive = {row["id"]: row for row in read_json(Path(__file__).with_name("legacy-items.json"))["items"]}
    missing = sorted(set(ids) - current.keys() - archive.keys())
    # A valid 206 response can omit a newly listed item. Retry those IDs independently of the week-long batch cache.
    def retry(group):
        endpoint = f"items?ids={group}&lang=en"
        if offline and not cache_file(endpoint).exists():
            return []
        try:
            return fetch_json(endpoint, float("inf") if offline else 300)
        except HTTPError as error:
            if error.code != 404:
                raise
            write(cache_file(endpoint), b"[]")
            return []
    for batch in executor.map(retry, batches(missing, 200)):
        current.update((item["id"], item) for item in batch if official_name(item))
    last_path = WORK / "last-known-items.json.gz"
    known = {}
    if last_path.is_file():
        with gzip.open(last_path, "rt", encoding="utf-8") as saved:
            known = {int(key): row for key, row in json.load(saved).items()}
    if any(known.get(key) != row for key, row in current.items()):
        known.update(current)
        write(last_path, gzip.compress(json_bytes(known), compresslevel=1, mtime=0))
    return {key: current.get(key) or known.get(key) or archive.get(key) or {} for key in ids}


def catalog_names(item_id, item, aliases, translations, previous):
    alias = official_name({"name": aliases.get(item_id)})
    english = official_name(item) or alias or (previous[1] if previous else "") or f"Item #{item_id}"
    korean = translations.get(english, "")
    if not translations and previous and previous[1] == english:
        korean = previous[2]
    if not aliases and previous and previous[1] == english:
        alias = previous[8]
    return english, korean, alias if alias != english else ""


def classification(item, skins):
    kind = item.get("type", "")
    detail = item.get("details") or {}
    subtype = detail.get("type", "")
    if kind == "Armor":
        return kind, subtype
    if kind == "Back":
        return "Armor", "Back"
    if kind == "Trinket":
        return "Armor", subtype
    if kind == "Weapon":
        return kind, subtype
    if kind == "UpgradeComponent":
        if "Infusion" in detail.get("flags", []) or detail.get("infusion_upgrade_flags"):
            return kind, "Infusion"
        return kind, subtype if subtype in ("Rune", "Sigil") else "Misc"
    if kind == "Relic":
        return "UpgradeComponent", kind
    if kind == "Consumable" and subtype == "Transmutation":
        types = {skins.get(key, {}).get("type") for key in detail.get("skins") or []}
        if not types or None in types:
            return "Skin", ""
        if types == {"Weapon"}:
            return "Skin", "WeaponSkin"
        if types and types <= {"Armor", "Back"}:
            return "Skin", "ArmorSkin"
        return "Skin", "Misc"
    if kind == "Bag":
        return "Bag", ""
    if kind == "CraftingMaterial":
        return "CraftingMaterial", "Materials"
    if kind == "Trophy":
        return "CraftingMaterial", "" if "NoSalvage" in item.get("flags", []) else "Salvage"
    if kind == "Consumable" and detail.get("unlock_type") == "CraftingRecipe":
        return "CraftingMaterial", "Recipe"
    if kind == "PowerCore":
        return "JadeBot", kind
    if kind == "JadeTechModule":
        # Slot types are absent from /v2/items. IDs checked against the two module tables on the wiki.
        if item["id"] in {95904, 95923, 96758, 96871, 97572}:
            return "JadeBot", "ServiceChip"
        if item["id"] in {95582, 95800, 95801, 95948, 96450, 96477, 96590, 96618, 96992, 97289, 97535, 97656, 97686}:
            return "JadeBot", "SensoryArray"
        return "JadeBot", "JadeTechModule"
    if kind == "Consumable":
        if subtype in ("Booze","Food"):
            return "Other", "Food"
        if subtype == "Utility":
            return "Other", subtype
        if subtype == "Unlock":
            return "Other", "Dye" if detail.get("unlock_type") == "Dye" else ""
        if subtype == "Generic":
            return "Other", "Misc"
    if kind == "Gizmo" and subtype == "Default":
        return "Other", "Misc"
    if kind in ("Container", "MiniPet"):
        return "Other", kind
    return "", ""


def icon_parts(item):
    url = item.get("icon") or ""
    match = ICON_URL.fullmatch(url)
    if not match:
        return None
    # Include the signature so a changed source image receives a different cache key.
    return f"{match[1]}-{url.split('/')[-2][:12].lower()}", url


def valid_icon(data):
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        return False
    offset = 8
    pixels = False
    while offset + 12 <= len(data):
        length = int.from_bytes(data[offset:offset + 4], "big")
        kind = data[offset + 4:offset + 8]
        end = offset + 8 + length
        if end + 4 > len(data) or (offset == 8 and (kind != b"IHDR" or length != 13)):
            return False
        if zlib.crc32(data[offset + 4:end]) != int.from_bytes(data[end:end + 4], "big"):
            return False
        if kind == b"IDAT" and length:
            pixels = True
        if kind == b"IEND":
            return pixels and length == 0 and end + 4 == len(data)
        offset = end + 4
    return False


def sync_icon(pair, output):
    key, url = pair
    relative = Path("icons", key[:2], f"{key}.png")
    file = output / relative
    for snapshot in (SITE, SITE.with_name(SITE.name + ".previous")):
        previous = snapshot / relative
        if not previous.is_file() or not valid_icon(previous.read_bytes()):
            continue
        file.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.link(previous, file)
        except OSError:
            shutil.copyfile(previous, file)
        return
    try:
        data = request(url, 512 * 1024)
    except HTTPError as error:
        if error.code in (403, 404):
            return key
        raise
    if not valid_icon(data):
        raise ValueError(f"Invalid icon {key}")
    write(file, data)


def quote(price):
    buys, sells = price.get("buys", {}), price.get("sells", {})
    return [buys.get("unit_price", 0), sells.get("unit_price", 0),
            buys.get("quantity", 0), sells.get("quantity", 0)]


def filter_sources(executor, items, max_age):
    professions = fetch_json("professions?ids=all", max_age)
    stats = {row["id"]: row for row in fetch_json("itemstats?ids=all", max_age)}
    recipes = bulk(executor, "recipes", sorted(fetch_json("recipes", max_age)), max_age)
    used_by = {}
    for recipe in recipes.values():
        for ingredient in recipe.get("ingredients", []):
            if ingredient.get("item_id") not in items:
                continue
            ratings = used_by.setdefault(ingredient["item_id"], {})
            for discipline in recipe["disciplines"]:
                ratings[discipline] = min(recipe["min_rating"], ratings.get(discipline, recipe["min_rating"]))
    skin_ids = {key for item in items.values() for key in (item.get("details") or {}).get("skins", [])}
    skins = bulk(executor, "skins", sorted(skin_ids), max_age)
    return professions, stats, recipes, used_by, skins


def item_facets(item, category, stats, recipes, used_by):
    detail = item.get("details") or {}
    result = {}
    if weight := detail.get("weight_class"):
        result["weight"] = weight
    if item.get("restrictions"):
        result["restrictions"] = item["restrictions"]
    if size := detail.get("size"):
        result["slots"] = size
    if category in ("Armor", "Weapon"):
        fixed = detail.get("infix_upgrade", {})
        # Keep each selectable prefix separate: two attributes must coexist on the same choice.
        choices = []
        if fixed.get("attributes"):
            attrs = {a["attribute"]: a["modifier"] for a in fixed["attributes"]}
            choices.append([stats.get(fixed["id"], {}).get("name", ""), attrs])
        for stat_id in detail.get("stat_choices", []):
            stat = stats.get(stat_id, {})
            attrs = {a["attribute"]: math.floor(.5 + a["value"] + detail.get("attribute_adjustment", 0) * a["multiplier"])
                     for a in stat.get("attributes", [])}
            if attrs:
                choices.append([stat.get("name", ""), attrs])
        if choices:
            result["stats"] = choices
        base = {label: detail[key] for key, label in (("min_power","AttackPowerMin"),("max_power","AttackPowerMax"),("defense","Defense"))
                if detail.get(key)}
        if base:
            result["base"] = base
    if category == "CraftingMaterial":
        ratings = dict(used_by.get(item.get("id"), {}))
        for key in [detail.get("recipe_id"), *detail.get("extra_recipe_ids", [])]:
            if recipe := recipes.get(key):
                for discipline in recipe["disciplines"]:
                    ratings[discipline] = min(recipe["min_rating"], ratings.get(discipline, recipe["min_rating"]))
        if ratings:
            result["craft"] = ratings
    return result


def order_levels(entries, reverse=False):
    # The API already groups by unit price. Keep the last aggregate if a price repeats.
    by_price = {entry["unit_price"]: entry for entry in entries}
    return [[price, by_price[price]["quantity"], by_price[price]["listings"]]
            for price in sorted(by_price, reverse=reverse)]


def catalog_rarities(rows):
    standard = ("Junk", "Basic", "Fine", "Masterwork", "Rare", "Exotic", "Ascended", "Legendary")
    observed = {row[5] for row in rows if row[5]}
    return [key for key in standard if key in observed] + sorted(observed.difference(standard))


def save_shards(kind, entries, output):
    shards = [{} for _ in range(SHARDS)]
    for item_id, row in entries.items():
        shards[item_id % SHARDS][item_id] = row
    for index, data in enumerate(shards):
        write(output / kind / f"{index}.json", json_bytes(data))


def save_history(now, quotes, output, guide_start=None, download_days=0):
    today = now.date()
    start = today - timedelta(days=29)
    if guide_start is None:
        guide_start = min((p.stem for p in (WORK/"observations").glob("????-??-??.json")), default=str(today))
    history = {item_id: [] for item_id in quotes}
    for offset in range(30):
        day = start+timedelta(days=offset)
        if day == today:
            values = quotes
        elif str(day) < guide_start:
            values = historical_day(day, offset >= 29-download_days)
        else:
            file = WORK/"observations"/f"{day}.json"
            values = read_json(file) if file.is_file() else {}
        for key,row in values.items():
            if int(key) in history:
                history[int(key)].append([offset,*row])
    save_shards("history", history, output)
    return str(start)


def historical_day(day, fetch_missing):
    target = WORK/"daily-averages"/f"{day}.json"
    fields = ("buy_price_avg", "sell_price_avg", "buy_quantity_avg", "sell_quantity_avg",
              "buy_price_min", "buy_price_max", "sell_price_min", "sell_price_max")
    if not target.exists() and fetch_missing:
        url = f"https://api.datawars2.ie/gw2/v2/history/day/json?date={day}&fields=itemID,date," + ",".join(fields)
        rows = json.loads(request(url))
        values = {}
        for record in rows:
            if record["date"][:10] != str(day) or record["itemID"] in values:
                raise ValueError(f"Invalid DataWars2 daily record on {day}")
            points = [record[key] for key in fields]
            # Empty sides use signed 64-bit extrema in the upstream daily range fields.
            for index in range(4, 8):
                if points[index] in (-(2**63), 2**63 - 1) or points[index] == 0:
                    points[index] = None
            if any(value is not None and (type(value) not in (int,float) or value < 0 or not math.isfinite(value)) for value in points):
                raise ValueError(f"Invalid DataWars2 daily values on {day}")
            values[record["itemID"]] = points
        if values:
            write(target, json_bytes(values))
            print(f"DataWars2 {day}: {len(values)} items", flush=True)
    return read_json(target) if target.exists() else {}


def finish_snapshot(executor, rows, prices, icons, order_limit, order_age, observed_at, facets, professions, download_days, output,
                    long_history=False, offline=False):
    quotes = {key: quote(value) for key, value in prices.items()}
    active = sorted(quotes, key=lambda key: min(quotes[key][2:]), reverse=True)
    order_ids = sorted(set(STARTER_IDS).union(active[:order_limit] if order_limit else active))
    with ThreadPoolExecutor(max_workers=16) as icon_pool:
        downloads = icon_pool.map(lambda pair: sync_icon(pair, output), icons.items())
        books = bulk(executor, "commerce/listings", order_ids, order_age, size=120)
        book_times = {int(key): int(cache_file(f"commerce/listings?ids={group}").stat().st_mtime)
                      for group in batches(order_ids, 120) for key in group.split(",")}
        orders = {key: [order_levels(val["buys"], True), order_levels(val["sells"]), book_times[key]]
                  for key, val in books.items()}
        save_shards("orders", orders, output)
        print(f"Order books: {len(orders)}", flush=True)
        missing_icons = []
        for index, missing in enumerate(downloads, 1):
            if missing:
                missing_icons.append(missing)
            if index % 500 == 0:
                print(f"Icons processed: {index}/{len(icons)}", flush=True)
    missing_icons = set(missing_icons)
    for row in rows:
        if row[7] in missing_icons:
            row[7] = ""
    by_id = {row[0]: row for row in rows}
    categories = {}
    for row in rows:
        values = categories.setdefault(row[3], set())
        if row[4]:
            values.add(row[4])
    starter_ids = [key for key in STARTER_IDS if key in by_id]
    write(output / "catalog.json", json_bytes(rows))
    write(output / "prices.json", json_bytes(quotes))
    write(output / "facets.json", json_bytes(facets))
    archive = None
    history_start = str(observed_at.date()-timedelta(days=29))
    if long_history:
        from long_history import write_archive
        archive = write_archive(by_id, observed_at.date(), quotes, output, offline)
        guide_start = archive["guideStart"]
    else:
        previous = read_json(SITE/"snapshot.json") if (SITE/"snapshot.json").is_file() else {}
        guide_start = previous.get("guideHistoryStart") or previous.get("at",observed_at.isoformat())[:10]
        save_history(observed_at, quotes, output, guide_start, download_days)
    digest = hashlib.sha256()
    for file in [output / "catalog.json", output / "prices.json", output / "facets.json",
                 *sorted((output / "orders").glob("*.json")), *sorted((output / "history").glob("*.json")),
                   *sorted((output / "long").glob("*.json"))]:
        digest.update(hashlib.sha256(file.read_bytes()).digest())
    summary = {
        "dataVersion": digest.hexdigest(),
        "guideHistoryStart": guide_start,
        "at": observed_at.isoformat(), "rows": len(rows), "orderBooks": len(orders),
        "icons": len(icons) - len(missing_icons), "missingIcons": len(missing_icons),
        "historyStart": history_start, "shards": SHARDS,
        "professions": {p["id"]: sorted(p["weapons"]) for p in professions},
        "prefixes": sorted({name for f in facets for name, _ in f.get("stats", []) if name}),
        "attributes": sorted({key for f in facets for _, attrs in f.get("stats", []) for key in attrs}
                             | {key for f in facets for key in f.get("base", {})}),
        "disciplines": ["Armorsmith", "Artificer", "Chef", "Huntsman", "Jeweler", "Leatherworker", "Scribe", "Tailor", "Weaponsmith"],
        "rarities": catalog_rarities(rows),
        "categories": {key: sorted(values) for key, values in categories.items()},
        "starter": [by_id[key] for key in starter_ids],
        "quotes": {key: quotes[key] for key in starter_ids if key in quotes},
    }
    if archive:
        summary["longHistory"] = archive
    write(output / "snapshot.json", json_bytes(summary))
    return summary


def prepare_catalog(executor, offline):
    cached = float("inf") if offline else 0
    ids = sorted(fetch_json("commerce/prices", cached or 1800))
    if not ids or len(ids) != len(set(ids)):
        raise RuntimeError("Invalid Trading Post item ID list")
    items = catalog_metadata(executor, ids, offline)
    prices = bulk(executor, "commerce/prices", ids, cached or 300)
    if len(prices) < len(ids) * 0.98:
        raise RuntimeError("The GW2 API returned an incomplete snapshot")
    names, korean = {}, {}
    previous_path = SITE / "catalog.json"
    previous = {row[0]: row for row in read_json(previous_path)} if previous_path.exists() else {}
    professions, stats, recipes, used_by, skins = filter_sources(executor, items, cached or 7 * 86400)
    rows = []
    icons = {}
    facets = []
    facet_ids = {}
    for item_id in ids:
        item = items.get(item_id, {})
        english, ko, alias = catalog_names(item_id, item, names, korean, previous.get(item_id))
        category, subtype = classification(item, skins)
        facet = item_facets(item, category, stats, recipes, used_by)
        signature = json.dumps(facet, sort_keys=True)
        if signature not in facet_ids:
            facet_ids[signature] = len(facets)
            facets.append(facet)
        icon = icon_parts(item)
        if icon:
            icons[icon[0]] = icon[1]
        rows.append([item_id, english, ko, category, subtype, item.get("rarity", ""),
                     item.get("level", 0), icon[0] if icon else "", alias, facet_ids[signature], item.get("vendor_value", 0)])
    print(f"Catalog: {len(rows)}/{len(ids)} items, {len(icons)} unique icons", flush=True)
    unnamed = [row[0] for row in rows if row[1] == f"Item #{row[0]}"]
    if unnamed:
        print("Waiting for English item metadata:", *unnamed, flush=True)
    seen = [cache_file(f"commerce/prices?ids={group}").stat().st_mtime for group in batches(ids, 200)]
    observed_at = datetime.fromtimestamp(min(seen), timezone.utc)
    return rows, prices, icons, observed_at, facets, professions


def record_published_observation():
    """Reconcile the daily archive from the last committed UTC price observation."""
    header = SITE / "snapshot.json"
    if not header.exists():
        return
    observed = datetime.fromisoformat(read_json(header)["at"]).astimezone(timezone.utc)
    observation = WORK / "observations" / f"{observed.date()}.json"
    quotes = (SITE / "prices.json").read_bytes()
    if not observation.exists() or observation.read_bytes() != quotes:
        write(observation, quotes)


@contextmanager
def sync_writer():
    """One collector owns both the mutable API cache and the snapshot handoff."""
    WORK.mkdir(parents=True, exist_ok=True)
    with (WORK / "sync.lock").open("a+b") as lock:
        lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise RuntimeError("Another Trading Post sync is running or the writer lock is unavailable") from error
        previous = SITE.with_name(SITE.name + ".previous")
        if not SITE.exists() and previous.is_dir():
            previous.rename(SITE)
        record_published_observation()
        yield


def publish_snapshot(candidate, temporary):
    previous = SITE.with_name(SITE.name + ".previous")
    if not (candidate / "snapshot.json").is_file():
        raise RuntimeError("Cannot publish an unfinished Trading Post snapshot")
    if (SITE/"snapshot.json").is_file():
        prior_at = read_json(SITE/"snapshot.json").get("at")
        next_at = read_json(candidate/"snapshot.json").get("at")
        if prior_at and next_at and datetime.fromisoformat(next_at)<datetime.fromisoformat(prior_at):
            raise ValueError("A newer Trading Post observation is already stored")
    if previous.exists():
        if not (previous / "snapshot.json").is_file():
            raise RuntimeError(f"Unexpected previous snapshot at {previous}")
        previous.rename(temporary / "retired")
    if SITE.exists():
        SITE.rename(previous)
    try:
        candidate.rename(SITE)
    except OSError:
        if previous.exists():
            previous.rename(SITE)
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--catalog-only", action="store_true", help="Cache item metadata and report coverage")
    parser.add_argument("--order-limit", type=int, default=0, help="Collect most stocked items first; 0 collects all")
    parser.add_argument("--cached", action="store_true", help="Reuse stored GW2 API responses")
    parser.add_argument("--long-history", action="store_true", help="Enable five calendar years of local Trading Post history")
    parser.add_argument("--history-days", type=int, choices=range(31), default=0, metavar="0..30",
                        help="Fetch missing completed DataWars2 days, one request per date. Cached days are always used.")
    parser.add_argument("--resume-orders", action="store_true", help="Resume order collection using today's cached batches")
    options = parser.parse_args()
    if options.order_limit < 0:
        parser.error("--order-limit must be nonnegative")
    with sync_writer(), ThreadPoolExecutor(max_workers=8) as executor:
        rows, prices, icons, observed_at, facets, professions = prepare_catalog(executor, options.cached)
        if options.catalog_only:
            return
        order_age = float("inf") if options.cached else 86400 if options.resume_orders else 900
        with tempfile.TemporaryDirectory(prefix=".sync-", dir=WORK) as staging:
            temporary = Path(staging)
            output = temporary / "candidate"
            (output / "icons").mkdir(parents=True)
            long_history = options.long_history or (SITE / "long").is_dir()
            download_days = 0 if options.cached else options.history_days
            summary = finish_snapshot(executor, rows, prices, icons, options.order_limit, order_age, observed_at,
                                      facets, professions, download_days, output, long_history, options.cached)
            publish_snapshot(output, temporary)
        record_published_observation()
        print(f"Snapshot ready: {summary['rows']} items, {summary['icons']} local icons, "
              f"{summary['missingIcons']} unavailable icons", flush=True)


if __name__ == "__main__":
    main()
