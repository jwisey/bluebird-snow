#!/usr/bin/env python3
"""
Bluebird piste baker - every ski run and lift in the Alps as a vector PMTiles layer.

WHY: the app's "Terrain & difficulty" section had a grey rectangle labelled "Piste map", and
the main map shows snow on terrain but no actual skiing. OpenStreetMap has the runs - mapped
as `piste:type=downhill` ways carrying `piste:difficulty` - and the lifts as `aerialway=*`.
That is the same data OpenSkiMap is built from, it is free, and it needs no key.

Output: alps-pistes.pmtiles with two vector layers
  pistes  - LineStrings, properties: difficulty (novice/easy/intermediate/advanced/expert/freeride),
            name, ref, gladed, lit
  lifts   - LineStrings, properties: kind (gondola/chair_lift/...), name

Zoom 9-14. Below z9 a piste is thinner than a pixel and the tiles are pure weight; above z14
MapLibre overzooms the z14 tile, which for line geometry is visually identical and free.

Env knobs:
  PISTE_MIN_ZOOM / PISTE_MAX_ZOOM   default 9 / 14
  PISTE_NO_TILES=1                  fetch and check, write the GeoJSON, stop before tippecanoe
  PISTE_SELFTEST=1                  synthetic geometry, no network - exercises the whole
                                    GeoJSON -> tippecanoe -> pmtiles path offline
"""
import datetime
import json, math, os, subprocess, sys, time, urllib.parse, urllib.request

BBOX = (5.8, 43.5, 13.0, 48.0)          # lon_min, lat_min, lon_max, lat_max - matches bake_snow
TILE = 0.5                              # degrees; the grid used to keep only areas near a resort
# Longitude strips, one Overpass query each. This replaced 57 small tile queries (28 Dec 2026):
# those took over two hours on a busy day and failed every monthly run from September on, while
# five wide ones answer in seconds. No cache: every bake reads today's OpenStreetMap or fails.
STRIPS = (5.8, 7.0, 9.0, 10.6, 11.8, 13.0)
MAX_DATA_AGE_DAYS = 7                   # a replica further behind than this is not used
MIN_RUNS, MIN_LIFTS = 25_000, 4_500     # far under today's counts; below them something broke
MIN_RUNS_PER_RESORT = 5                 # within NEAR_KM of every resort in the app
NEAR_KM = 10
MIN_ZOOM = int(os.environ.get("PISTE_MIN_ZOOM", "9"))
MAX_ZOOM = int(os.environ.get("PISTE_MAX_ZOOM", "14"))
SELFTEST = os.environ.get("PISTE_SELFTEST") == "1"
OUT = "alps-pistes.pmtiles"
UA = "bluebird-piste-baker/2.0"

# The main server answers a strip in seconds, so most tries go there. On 28 Dec 2026 the mirrors
# timed out on a strip this size and overpass.osm.ch returned a broken replica, so it is gone.
OVERPASS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
]

# The piste grades OSM uses, normalised. Anything unrecognised becomes "unknown" and is drawn
# grey rather than silently coloured as if we knew.
DIFFICULTIES = {"novice", "easy", "intermediate", "advanced", "expert", "freeride", "extreme"}
LIFT_TYPES = {
    "cable_car", "gondola", "mixed_lift", "chair_lift", "drag_lift", "t-bar", "j-bar",
    "platter", "rope_tow", "magic_carpet", "funicular",
}


def run(cmd):
    print("+", " ".join(cmd), flush=True)
    subprocess.run(cmd, check=True)


# How far outside a resort's own tile we still fetch. 0.25 degrees is about 28 km here, so a
# resort sitting near a tile edge still gets the neighbouring tile and its runs are not cut in
# half. Bigger buffers cost real time for terrain nobody in this app will look at.
NEAR_RESORT_DEG = 0.25


_TILES = None


def tiles():
    """Only the tiles that can contain a run we will ever draw. Computed once.

    The honest consequence: this layer covers the resorts the app knows about, not every
    piste in the Alps. Pan far enough from a resort and the runs stop.
    """
    global _TILES
    if _TILES is not None:
        return _TILES
    with open("resort_coords.json") as f:
        resorts = json.load(f)
    out, skipped = [], 0
    lat = math.floor(BBOX[1] / TILE) * TILE
    while lat < BBOX[3]:
        lon = math.floor(BBOX[0] / TILE) * TILE
        while lon < BBOX[2]:
            s_, w_ = round(lat, 2), round(lon, 2)
            n_, e_ = s_ + TILE, w_ + TILE
            b = NEAR_RESORT_DEG
            if any(s_ - b <= r["lat"] <= n_ + b and w_ - b <= r["lon"] <= e_ + b
                   for r in resorts):
                out.append((s_, w_))
            else:
                skipped += 1
            lon += TILE
        lat += TILE
    print(f"{len(out)} half-degree areas kept, {skipped} skipped as having no resort within "
          f"{NEAR_RESORT_DEG} degrees", flush=True)
    _TILES = out
    return out


def healthy(d):
    """True if this is a real Overpass answer rather than a broken replica.

    A mirror serving an uninitialised database answers HTTP 200, with well-formed JSON and
    ZERO elements, stamping `timestamp_osm_base` with a bare sequence number ("116149")
    instead of an ISO date. No exception is raised, so no retry fires and the empty answer
    is treated as truth. In the terrain run this silently erased the pistes of Cortina,
    Alpe d'Huez, Zell am See, Kaprun and Saalbach. Here it would punch holes in the map.
    """
    stamp = (d.get("osm3s") or {}).get("timestamp_osm_base") or ""
    try:
        at = datetime.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return False
    if at.tzinfo is None:
        return False
    return datetime.datetime.now(datetime.timezone.utc) - at < datetime.timedelta(days=MAX_DATA_AGE_DAYS)


def fetch_strip(w, e, tries=6):
    """Every run and lift between two longitudes. Raises if no server gives a good answer: a
    missing strip would publish resorts with no runs, which looks like resorts that have none."""
    s, n = BBOX[1], BBOX[3]
    q = f"""
[out:json][timeout:150][maxsize:1000000000];
(
  way["piste:type"="downhill"]({s},{w},{n},{e});
  way["aerialway"]({s},{w},{n},{e});
  way["railway"="funicular"]({s},{w},{n},{e});
);
out geom tags;
"""
    last = None
    for attempt in range(tries):
        url = OVERPASS[attempt % len(OVERPASS)]
        try:
            req = urllib.request.Request(
                url, data=urllib.parse.urlencode({"data": q}).encode(),
                headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=180) as r:
                d = json.loads(r.read().decode())
            if not healthy(d):
                raise RuntimeError(f"broken or out-of-date replica: {d.get('osm3s')}")
            # Overpass reports running out of time or memory in "remark", with HTTP 200 and
            # whatever it had so far.
            if d.get("remark"):
                raise RuntimeError(f"incomplete answer: {d['remark']}")
            if not d.get("elements"):
                raise RuntimeError("no elements")
            return d["elements"]
        except Exception as ex:                                  # noqa: BLE001
            last = ex
            wait = 20 * 2 ** attempt                             # 20 s up to about 10 min
            print(f"    {url}: {type(ex).__name__}: {ex} - waiting {wait}s", flush=True)
            if attempt < tries - 1:
                time.sleep(wait)
    raise SystemExit(f"No good answer for longitudes {w} to {e} after {tries} tries ({last}). "
                     "Nothing published; the live map stays as it was.")


def normalise_difficulty(tags):
    d = (tags.get("piste:difficulty") or "").strip().lower()
    # freeride / extreme are NOT "expert": they are ungroomed, ungraded terrain. They used to be
    # folded into expert and so drew black like a groomed black run. Both now ship as "freeride";
    # the app draws it grey and dashed, labelled "Freeride / ungraded".
    if d in ("freeride", "extreme"):
        return "freeride"
    return d if d in DIFFICULTIES else "unknown"


def lift_kind(tags):
    """aerialway=* or railway=funicular (Metro Alpin, Les Arcs' Express: underground funiculars carry
    skiers to the upper lifts and are not tagged aerialway). None = not a lift."""
    if tags.get("aerialway") in LIFT_TYPES:
        return tags["aerialway"]
    if tags.get("railway") == "funicular":
        return "funicular"
    return None


# Lifts OSM carries but whose own name says they no longer run, or are only planned.
GONE_WORDS = ("stillgelegt", "abandoned", "disused", "außer betrieb", "progetto")


def collect():
    """-> (piste features, lift features). Deduped by OSM way id across strips."""
    if SELFTEST:
        return synthetic()
    keep = set(tiles())
    pistes, lifts, seen = [], [], set()
    for w, e in zip(STRIPS, STRIPS[1:]):
        t0 = time.monotonic()
        els = fetch_strip(w, e)
        for el in els:
            geom = [p for p in el.get("geometry") or [] if p]
            if el["id"] in seen or len(geom) < 2:
                continue
            seen.add(el["id"])
            if not any((math.floor(p["lat"] / TILE) * TILE, math.floor(p["lon"] / TILE) * TILE) in keep for p in geom):
                continue
            tags = el.get("tags", {})
            coords = [[round(p["lon"], 5), round(p["lat"], 5)] for p in geom]
            kind = lift_kind(tags)
            if kind:
                if any(g in tags.get("name", "").lower() for g in GONE_WORDS):
                    continue
                lifts.append({
                    "type": "Feature",
                    "geometry": {"type": "LineString", "coordinates": coords},
                    "properties": {"kind": kind, "name": tags.get("name", "")},
                })
            elif tags.get("piste:type") == "downhill":
                pistes.append({
                    "type": "Feature",
                    "geometry": {"type": "LineString", "coordinates": coords},
                    "properties": {
                        "difficulty": normalise_difficulty(tags),
                        "name": tags.get("piste:name") or tags.get("name", ""),
                        "ref": tags.get("piste:ref") or tags.get("ref", ""),
                        "gladed": 1 if tags.get("gladed") == "yes" else 0,
                        "lit": 1 if tags.get("lit") == "yes" else 0,
                    },
                })
        print(f"{w} to {e}: {len(els)} ways in {time.monotonic() - t0:.0f}s "
              f"(running {len(pistes)} runs, {len(lifts)} lifts)", flush=True)
        time.sleep(3)
    check(pistes, lifts)
    return pistes, lifts


def check(pistes, lifts):
    """Refuse to publish a map that has lost a lot, or any one resort."""
    bad = []
    if len(pistes) < MIN_RUNS:
        bad.append(f"only {len(pistes)} runs (expected {MIN_RUNS} or more)")
    if len(lifts) < MIN_LIFTS:
        bad.append(f"only {len(lifts)} lifts (expected {MIN_LIFTS} or more)")
    starts = [p["geometry"]["coordinates"][0] for p in pistes]
    with open("resort_coords.json") as f:
        for r in json.load(f):
            kx, ky = 111.32 * math.cos(math.radians(r["lat"])), 111.13
            n = sum(1 for lon, lat in starts
                    if math.hypot((lon - r["lon"]) * kx, (lat - r["lat"]) * ky) <= NEAR_KM)
            if n < MIN_RUNS_PER_RESORT:
                bad.append(f"{r.get('id') or r.get('name')}: {n} runs within {NEAR_KM} km")
    if bad:
        raise SystemExit("Not publishing, the map looks wrong:\n  " + "\n  ".join(bad))


def synthetic():
    """Offline stand-in so the tiling path can be exercised without Overpass."""
    print("PISTE_SELFTEST: synthetic geometry, no network")
    pistes, lifts = [], []
    grades = ["novice", "easy", "intermediate", "advanced", "expert"]
    for i in range(400):
        lat = 45.9 + (i % 20) * 0.05
        lon = 6.8 + (i // 20) * 0.05
        pistes.append({
            "type": "Feature",
            "geometry": {"type": "LineString",
                         "coordinates": [[lon, lat], [lon + 0.01, lat + 0.008],
                                         [lon + 0.018, lat + 0.02]]},
            "properties": {"difficulty": grades[i % 5], "name": f"Run {i}",
                           "ref": str(i), "gladed": 0, "lit": 0},
        })
        if i % 4 == 0:
            lifts.append({
                "type": "Feature",
                "geometry": {"type": "LineString",
                             "coordinates": [[lon, lat], [lon + 0.018, lat + 0.02]]},
                "properties": {"kind": "gondola", "name": f"Lift {i}"},
            })
    return pistes, lifts


def write_geojson(path, features):
    with open(path, "w") as f:
        f.write('{"type":"FeatureCollection","features":[\n')
        for i, feat in enumerate(features):
            f.write(json.dumps(feat, separators=(",", ":")))
            f.write(",\n" if i < len(features) - 1 else "\n")
        f.write("]}\n")
    print(f"  {path}: {len(features)} features, {os.path.getsize(path) / 1e6:.1f} MB")


def main():
    pistes, lifts = collect()
    if not pistes:
        raise SystemExit("No pistes collected - refusing to publish an empty layer.")

    by_grade = {}
    for p in pistes:
        g = p["properties"]["difficulty"]
        by_grade[g] = by_grade.get(g, 0) + 1
    print(f"\n{len(pistes)} pistes, {len(lifts)} lifts")
    print("  by difficulty: " + ", ".join(f"{k} {v}" for k, v in sorted(by_grade.items())))
    unknown = by_grade.get("unknown", 0)
    print(f"  {100.0 * unknown / len(pistes):.0f}% of runs carry no difficulty tag "
          f"- those are drawn grey, not guessed")

    write_geojson("pistes.geojson", pistes)
    write_geojson("lifts.geojson", lifts)
    if os.environ.get("PISTE_NO_TILES") == "1":     # check the data without tippecanoe
        return

    if os.path.exists(OUT):
        os.remove(OUT)
    # --no-tile-size-limit / --no-feature-limit: a dense resort like the 3 Vallees blows
    # tippecanoe's default 500KB tile budget, and its default response is to DROP features.
    # Silently losing runs in exactly the resorts people care about most is worse than a
    # bigger tile. Line geometry compresses well, so the cost is modest.
    run(["tippecanoe", "-o", OUT,
         "-Z", str(MIN_ZOOM), "-z", str(MAX_ZOOM),
         "--no-feature-limit", "--no-tile-size-limit",
         "--simplification=2",
         "-L", "pistes:pistes.geojson",
         "-L", "lifts:lifts.geojson",
         "--force"])
    print(f"Done -> {OUT} ({os.path.getsize(OUT) / 1e6:.1f} MB)")


if __name__ == "__main__":
    main()
