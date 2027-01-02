"""One road graph for every planned country, built once and shared by all.

The country producer adopts a recent verified graph in minutes. When none is
usable it falls back to its original cumulative build, so this is never a new
single point of failure. Graph IDs are never mixed.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time

import build as b
import geofabrik
import monthly_source
import transport
from manifest import decoded_sha

d = b.d
ROOT = b.ROOT
PLAN = ROOT / "graph-plan" / "plan.json"
SOURCES = ROOT / "graph-sources"
PACK = ROOT / "graph-pack"
MAX_AGE = timedelta(days=40)
REFRESH = timedelta(days=30)  # One download and one calculation a month.
SHARD = 450  # GitHub allows at most 1000 assets in one release.
# Everything Valhalla reads for roads, ferries, restrictions and borders.
# Nodes and ways referenced by a match are always retained with their tags.
ROAD_FILTER = ("w/highway", "w/route=ferry,shuttle_train", "w/railway=platform", "w/public_transport=platform",
               "w/man_made=pier", "r/type=restriction,connectivity", "r/type=restriction:*", "r/restriction",
               "r/route=road,bicycle,mtb,ferry", "r/boundary=administrative,territorial")


def country_of(rid):
    return "dk" if rid == "dk" else ("de" if rid in b.GERMAN_REGIONS else rid.split("-")[0])


def parts_tag(gen, number=1):
    return "graph-eu-" + gen + ("" if number == 1 else "-p" + str(number))


def find(rows, now):
    """Newest complete public graph within its useful age."""
    fit = [r for r in rows if b.public(r) and re.fullmatch(r"graph-eu-\d+-\d+", r["tag_name"])
           and now - d.date(r["published_at"]) <= MAX_AGE
           and {"routing-index.json", "validation.json"} <= {a["name"] for a in r.get("assets", []) if a.get("state") == "uploaded"}]
    return max(fit, key=lambda r: d.date(r["published_at"])) if fit else None


def covered(row):
    """Countries whose every region passed the tests in this graph."""
    return {country_of(rid) for rid in b.checked_json(row["tag_name"], "validation.json")["single_region"]}


# --- Building the shared graph -------------------------------------------

def dated(url):
    """The exact dated extract behind a mutable latest URL."""
    last = None
    for delay, family in geofabrik.RETRIES:
        if delay:
            time.sleep(delay)
        try:
            out = geofabrik.transfer(url, None, family, head=True)
            if geofabrik.germany_latest(url) and out == geofabrik.GERMANY_MIRROR:
                with tempfile.TemporaryDirectory() as td:
                    out = geofabrik.canonical_germany(url, family, Path(td) / "state.txt")
            if not geofabrik.approved_extract(url, out) or not geofabrik.dated_extract(out):
                raise ValueError("No dated extract: " + out)
            return out
        except (subprocess.CalledProcessError, OSError, ValueError, KeyError) as err:
            last = err
            print("Retrying source date:", url, str(err), flush=True)
    raise RuntimeError("Source date unavailable: " + url) from last


def polygons():
    """Every border file is fetched in the plan, minutes before the long work.

    The calculation itself must never need the network: a single refusal there
    once threw away three hours of finished routes.
    """
    folder = PLAN.parent / "polygons"
    folder.mkdir(parents=True, exist_ok=True)
    left = [k for k in b.GERMAN_REGIONS if not (folder / (k + ".poly")).exists()]
    for pause in (0, 120, 300, 600):
        if not left:
            break
        time.sleep(pause)
        failed = []
        for k in left:
            target = folder / (k + ".poly")
            part = folder / (k + ".new")
            try:
                d.download(d.BASE + ("denmark.poly" if k == "dk" else "germany/" + b.GERMAN_REGIONS[k]["slug"] + ".poly"), part)
                if "END" not in part.read_text():
                    raise RuntimeError("Incomplete border file")
                part.replace(target)
            except (RuntimeError, OSError, subprocess.SubprocessError) as err:
                part.unlink(missing_ok=True)
                failed.append(k)
                print("Border file not available yet:", k, str(err)[:200], flush=True)
        left = failed
    if left:
        raise RuntimeError("Border files unavailable: " + ", ".join(left))


def planned_polygon(k):
    original = d.download
    try:
        d.download = lambda _, target: shutil.copyfile(PLAN.parent / "polygons" / (k + ".poly"), target)
        return d.get_polygon(k)
    finally:
        d.download = original


def stored_day(urls):
    """A month in progress keeps its day, so nothing is downloaded twice."""
    if not os.environ.get("MONTHLY_SOURCE"):
        return None
    rows = d.releases()
    days = {k: {c["day"] for c in monthly_source.copies(u, rows) if monthly_source.fresh(c)} for k, u in urls.items()}
    for day in sorted(set().union(*days.values()), reverse=True):
        try:
            for k, u in urls.items():
                if day not in days[k]:
                    want = re.sub(r"-latest\.osm\.pbf$", "-" + day + ".osm.pbf", u)
                    if not geofabrik.approved_extract(want, geofabrik.transfer(want, None, "", head=True)):
                        raise ValueError("Not available")
            return day
        except (subprocess.CalledProcessError, OSError, ValueError):
            continue
    return None


def same_day(urls):
    """Pin every country to one day, so that borders always fit together."""
    day = stored_day(urls)
    if day:
        print("Continuing with this month's map day:", day, flush=True)
        return day, {k: re.sub(r"-latest\.osm\.pbf$", "-" + day + ".osm.pbf", u) for k, u in urls.items()}
    with ThreadPoolExecutor(max_workers=4) as pool:
        found = dict(zip(urls, pool.map(dated, urls.values())))
    day = min(re.search(r"-(\d{6})\.osm\.pbf$", u)[1] for u in found.values())
    return day, {k: re.sub(r"-\d{6}\.osm\.pbf$", "-" + day + ".osm.pbf", u) for k, u in found.items()}


def plan():
    gen = os.environ["GITHUB_RUN_ID"] + "-1"
    only = [c for c in os.environ.get("GRAPH_ONLY", "").split(",") if c]
    if set(only) - set(b.COUNTRY):
        raise RuntimeError("Unknown country in graph test")
    if not only and os.environ.get("GITHUB_EVENT_NAME") == "schedule":
        current = find(d.releases(), d.now())
        if current and d.now() - d.date(current["published_at"]) < REFRESH:
            b.output(due="false", matrix="[]", generation=gen)
            print("Shared graph is current:", current["tag_name"], flush=True)
            return
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "index.json"
        d.download(b.INDEX, p)
        features = json.loads(p.read_text())["features"]
    nations, regions = {}, {}
    for c in only or b.ORDER:
        nations[c], found = b.country_regions(c, features)
        regions.update(found)
    urls = {} if only else {"de": d.BASE + "germany-latest.osm.pbf", "dk": d.BASE + "denmark-latest.osm.pbf"}
    for c, nation in nations.items():
        urls[c] = nation["source"]
        urls.update(nation.get("additional_sources", {}))
    day, sources = same_day({k: b.valid_source(u) for k, u in urls.items()})
    PLAN.parent.mkdir(parents=True, exist_ok=True)
    d.write(PLAN, dict(schema_version=1, generation=gen, day=day, base=not only, nations=nations,
                       regions=regions, sources=sources, latest=urls))
    if not only:
        polygons()
    b.output(due="true", matrix=json.dumps(sorted(sources), separators=(",", ":")), generation=gen)
    print("Shared graph:", len(nations), "countries,", len(regions), "regions, map day", day, flush=True)


def extend():
    """Add new countries to a finished plan: same map day, nothing else downloaded."""
    gen = os.environ["GITHUB_RUN_ID"] + "-1"
    p = json.loads(PLAN.read_text())
    missing = [c for c in b.ORDER if c not in p["nations"]]
    new = {}
    if missing:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "index.json"
            d.download(b.INDEX, path)
            features = json.loads(path.read_text())["features"]
        for c in missing:
            nation, regions = b.country_regions(c, features)
            p["nations"][c] = nation
            p["regions"].update(regions)
            new[c] = nation["source"]
            new.update(nation.get("additional_sources", {}))
        for key, url in new.items():
            url = b.valid_source(url)
            p["latest"][key] = url
            p["sources"][key] = re.sub(r"-latest\.osm\.pbf$", "-" + p["day"] + ".osm.pbf", url)
    p["generation"] = gen
    d.write(PLAN, p)
    if p["base"]:
        polygons()
    b.output(due="true", matrix=json.dumps(sorted(new), separators=(",", ":")), generation=gen)
    print("Extended plan:", len(p["nations"]), "countries, map day", p["day"], "new downloads:", sorted(new), flush=True)


def road_filter(source, target, stamp):
    d.run("osmium", "tags-filter", source, *ROAD_FILTER, "--output-header=osmosis_replication_timestamp=" + stamp,
          "-o", target)


def source(key):
    p = json.loads(PLAN.read_text())
    url = p["sources"][key]
    SOURCES.mkdir(parents=True, exist_ok=True)
    full = SOURCES / (key + ".full.osm.pbf")
    target = SOURCES / (key + ".osm.pbf")
    monthly_source.fetch(url, full, p["day"])
    shutil.rmtree(geofabrik.CACHE, ignore_errors=True)
    stamp = d.snapshot(full)
    size, digest = full.stat().st_size, d.sha(full)
    road_filter(full, target, stamp)
    full.unlink()
    d.write(SOURCES / (key + ".json"), dict(region=key, url=p["latest"][key], dated_url=url, snapshot=stamp, sha256=digest,
            source_mode="full", road_extract_sha256=d.sha(target), road_extract_bytes=target.stat().st_size))
    print(f"Roads only: {key} {size/1e6:.0f} MB -> {target.stat().st_size/1e6:.0f} MB", flush=True)


def validate(tiles, groups, p, polys):
    """Base routes must pass. Any other country is excluded, not hidden."""
    from shapely.geometry import shape
    combined, single, failed = [], {}, {}

    def attempt(countries, job):
        try:
            return job()
        except Exception as err:  # Valhalla raises several unrelated types.
            if not set(countries) - {"de", "dk"}:
                raise
            for c in set(countries) - {"de", "dk"}:
                failed.setdefault(c, []).append(str(err)[:600])
            print("COUNTRY EXCLUDED FROM SHARED GRAPH", countries, str(err)[:600], flush=True)
            return None

    have = set(p["nations"]) | ({"de", "dk"} if p["base"] else set())
    tests = [((), test) for test in (b.GERMAN_TESTS if p["base"] else [])]
    for c, nation in p["nations"].items():
        tests.append(((c,), ("Wien–Linz" if c == "at" else nation["name"], nation["route"])))
    tests += [((x, y), (name, points)) for x, y, name, points in b.CROSS if x in have and y in have]
    if "at" in have:
        tests += [(("at",), t) for t in b.AT_LOCAL_TESTS + (b.AT_CROSS_TESTS if p["base"] else [])]
    if "gb" in have:
        tests += [(("gb",), t) for t in b.GB_LOCAL_TESTS]
        if "fr" in have:  # A ferry or tunnel timetable must not exclude a country.
            try:
                combined += b.named_route_test(tiles, [b.CHANNEL_TEST])
            except Exception as err:
                print("CHANNEL CROSSING NOT AVAILABLE", str(err)[:600], flush=True)
    for countries, test in tests:
        combined += attempt(countries, lambda: b.named_route_test(tiles, [test])) or []
    for rid, cfg in d.REGIONS.items():
        c = country_of(rid)
        local = d.WORK / "test-region"
        local.mkdir()
        for members, files in groups.items():
            if rid in members:
                for f in files:
                    dest = local / f.relative_to(tiles)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    os.link(f, dest)
        if cfg.get("route"):
            checks = [("Wien–Linz" if rid == "at" else cfg["name"], cfg["route"])]
            checks += b.AT_LOCAL_TESTS if rid == "at" else []
            result = attempt((c,), lambda: b.named_route_test(local, checks))
        else:
            poly = shape(cfg["admin_geometry"]).buffer(0) if cfg.get("admin_geometry") else polys[rid]
            result = attempt((c,), lambda: b.sample_route(local, poly, cfg["name"]))
        shutil.rmtree(local)
        if result:
            single[rid] = result
    for rid in [r for r in single if country_of(r) in failed]:
        del single[rid]
    return dict(combined=combined, single_region=single, unavailable_countries=failed)


def pack(job, tiles, hashes, tag):
    members, files = job
    with tempfile.TemporaryDirectory(dir=PACK) as td:
        raw = Path(td) / "part.tar"
        transport.checked_tar(raw, tiles, files, hashes)
        raw_sha, raw_size = d.sha(raw), raw.stat().st_size
        installed = "routing-" + raw_sha + ".tar"
        packed = Path(td) / (installed + ".zst")
        subprocess.run(["zstd", "-q", "-8", "--long=25", "-T1", "-o", str(packed), str(raw)], check=True)
        if decoded_sha(packed) != (raw_sha, raw_size):
            raise RuntimeError("Lossless routing round-trip failed")
        if not 0 < packed.stat().st_size < 2 * 1024**3:
            raise RuntimeError("Invalid transport size")
        target = PACK / tag / packed.name
        target.parent.mkdir(parents=True, exist_ok=True)
        packed.replace(target)
    return dict(role="routing", format=transport.FORMAT, filename=target.name, bytes=target.stat().st_size,
                sha256=d.sha(target), compression="zstd", installed_filename=installed, installed_bytes=raw_size,
                installed_sha256=raw_sha, url=d.url(tag, target.name), regions=list(members), tile_count=len(files))


def watched(*cmd):
    """Log disk and memory, and stop cleanly before a full disk kills the runner."""
    print("+", " ".join(map(str, cmd)), flush=True)
    process = subprocess.Popen(list(map(str, cmd)), start_new_session=True)
    lowest, seconds = None, 0
    while True:
        try:
            code = process.wait(timeout=10)
            break
        except subprocess.TimeoutExpired:
            pass
        seconds += 10
        free = shutil.disk_usage(ROOT).free / 1e9
        lowest = free if lowest is None else min(lowest, free)
        if seconds % 120 == 0:
            info = dict(line.split(":") for line in Path("/proc/meminfo").read_text().splitlines())
            print(f"RESOURCES {seconds//60} min: disk free {free:.0f} GB, memory available "
                  f"{int(info['MemAvailable'].split()[0])/1e6:.1f} GB", flush=True)
        if free < 2:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
            raise RuntimeError("Stopped: the disk is almost full")
    if lowest is not None:
        print(f"LOWEST DISK SPACE: {lowest:.0f} GB", flush=True)
    if code:
        raise subprocess.CalledProcessError(code, cmd)


# (last stage, files no later stage reads). Without this, temporary files for
# the whole of Europe fill the disk long after they were last needed.
STAGES = (("initialize", "parsenodes", ("pbf",)),
          ("constructedges", "build", ("ways.bin", "way_nodes.bin", "nodes.bin", "edges.bin")),
          ("enhance", "cleanup", ()))


def graph_tiles(pbf, tiles, work, staged=False):
    from valhalla import get_config
    tiles.mkdir(parents=True)
    cfg = get_config(tile_dir=str(tiles.resolve()), tile_extract="")
    cfg["mjolnir"].update(admin=str((work / "admins.sqlite").resolve()), concurrency=os.cpu_count() or 2,
                          max_cache_size=500000000, tile_url="")
    conf = work / "valhalla.json"
    d.write(conf, cfg)
    jobs = [("valhalla_build_admins", (), ())]
    jobs += [("valhalla_build_tiles", ("-s", a, "-e", b), done) for a, b, done in STAGES] if staged else [("valhalla_build_tiles", (), ())]
    for tool, options, finished in jobs:
        started = time.monotonic()
        watched(sys.executable, "-m", "valhalla", tool, "-c", conf, *options, pbf)
        for name in finished:
            (pbf if name == "pbf" else tiles / name).unlink(missing_ok=True)
        print(f"TIME {tool} {' '.join(options)}: {(time.monotonic()-started)/60:.1f} min, "
              f"disk free {shutil.disk_usage(ROOT).free/1e9:.0f} GB", flush=True)


def stages_match(pbf):
    """Prove on Luxembourg, in two minutes, that stages give the same graph."""
    tests = [("Luxembourg–Ettelbruck", [[49.6116, 6.1319], [49.847, 6.099]]),
             ("Esch–Clervaux", [[49.4958, 5.9806], [50.0547, 6.0314]])]
    found = []
    try:
        for staged in (False, True):
            with tempfile.TemporaryDirectory(dir=d.WORK) as td:
                work = Path(td)
                copy = work / "lu.osm.pbf"
                shutil.copyfile(pbf, copy)
                graph_tiles(copy, work / "tiles", work, staged)
                files = {f.relative_to(work / "tiles").as_posix(): f.stat().st_size for f in (work / "tiles").rglob("*.gph")}
                routes = [(r["distance_km"], r["maneuvers"]) for r in b.named_route_test(work / "tiles", tests)]
                found.append((files, routes))
    except (subprocess.CalledProcessError, RuntimeError, OSError) as err:
        print("Staged calculation is not usable:", str(err)[:400], flush=True)
        return False
    (one, first), (two, second) = found
    same = bool(one) and set(one) == set(two) and first == second and abs(sum(one.values()) - sum(two.values())) <= sum(one.values()) / 1000
    print("STAGED CALCULATION VERIFIED" if same else "STAGED CALCULATION DIFFERS", len(one), sum(one.values()), sum(two.values()), first, second, flush=True)
    return same


def check_stages():
    """Fail within minutes, not hours, if a tool update changes the stages."""
    d.clean_dirs()
    if not stages_match(SOURCES / "lu.osm.pbf"):
        raise RuntimeError("The staged calculation must be corrected before building Europe")
    for folder in (d.WORK, d.DIST):  # build() requires a clean start.
        shutil.rmtree(folder)


def build():
    from shapely.geometry import shape
    p = json.loads(PLAN.read_text())
    gen = p["generation"]
    d.REGIONS = {**(b.GERMAN_REGIONS if p["base"] else {}), **p["regions"]}
    d.clean_dirs()
    polys = {k: planned_polygon(k) for k in b.GERMAN_REGIONS} if p["base"] else {}
    polys.update({k: shape(v["geometry"]).buffer(0) for k, v in p["regions"].items()})
    records, paths = [], []
    for key in p["sources"]:
        path = SOURCES / (key + ".osm.pbf")
        record = json.loads((SOURCES / (key + ".json")).read_text())
        if record["dated_url"] != p["sources"][key] or d.sha(path) != record["road_extract_sha256"]:
            raise RuntimeError("Road extract does not match the plan: " + key)
        records.append(record)
        paths.append(path)
    if len({r["snapshot"] for r in records}) != 1:
        raise RuntimeError("Mixed OSM snapshots in the shared graph")
    merged = d.WORK / "europe.osm.pbf"
    d.run("osmium", "merge", *paths, "-o", merged)
    info = json.loads(subprocess.check_output(["osmium", "fileinfo", "-e", "-j", str(merged)], text=True))["data"]
    if info["objects_ordered"] is not True or info.get("multiple_versions") is not False:
        raise RuntimeError("Merged graph input not ordered/unique")
    merged_sha = d.sha(merged)
    for path in paths:
        path.unlink()
    tiles = d.WORK / "tiles"
    graph_tiles(merged, tiles, d.WORK, staged=True)
    merged.unlink(missing_ok=True)
    groups, hashes, membership, graph = d.assign_tiles(tiles, polys)
    report = dict(graph_id=graph, **validate(tiles, groups, p, polys))
    shutil.rmtree(PACK, ignore_errors=True)
    PACK.mkdir()
    jobs = list(transport.batches(groups))
    started = time.monotonic()
    with ThreadPoolExecutor(max_workers=os.cpu_count() or 2) as pool:
        items = list(pool.map(lambda x: pack(x[1], tiles, hashes, parts_tag(gen, x[0] // SHARD + 1)), enumerate(jobs)))
    print(f"TIME packing {len(items)} parts: {(time.monotonic()-started)/60:.1f} min", flush=True)
    by_region = {k: [] for k in report["single_region"]}
    tile_part = {}
    for item, (members, files) in zip(items, jobs):
        item["graph_id"] = graph
        for rid in members:
            if rid in by_region:
                by_region[rid].append(item["filename"])
        for f in files:
            tile_part[f.relative_to(tiles).as_posix()] = item["filename"]
    if set(tile_part) != set(hashes) or not all(by_region.values()):
        raise RuntimeError("Incomplete routing partition")
    index = dict(schema_version=1, graph_id=graph, shared_graph=parts_tag(gen), regions=by_region, parts=items,
                 tiles={k: dict(sha256=hashes[k], part=tile_part[k], regions=list(membership[k])) for k in sorted(hashes)},
                 source=dict(sources=records, snapshot=records[0]["snapshot"], graph_input_sha256=merged_sha),
                 validation=report)
    d.write(PACK / "routing-index.json", index)
    d.write(PACK / "validation.json", report)
    print("SHARED GRAPH READY", len(hashes), "tiles", len(items), "parts",
          f"{sum(i['bytes'] for i in items)/1e9:.1f} GB, excluded:", sorted(report["unavailable_countries"]), flush=True)


def upload(release, path, present):
    """Upload once; on any doubt reconcile by exact size and digest."""
    size, digest = path.stat().st_size, d.sha(path)
    if transport.matching_asset(present.get(path.name, {}), path.name, size, digest):
        return
    last = None
    for delay in (0, 15, 60, 180, 600, 900, 1200):
        if delay:
            time.sleep(delay)
            present = {a["name"]: a for a in transport.assets_by_id(release)}
            if transport.matching_asset(present.get(path.name, {}), path.name, size, digest):
                return
        try:
            old = present.get(path.name)
            if old:  # An unfinished upload of this exact part in our own draft.
                d.gh("api", "--method", "DELETE", f"repos/{d.REPO}/releases/assets/{int(old['id'])}")
            if transport.matching_asset(transport.post_asset(release["id"], path), path.name, size, digest):
                return
            raise RuntimeError("Uploaded part did not verify")
        except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as err:
            last = err
            print("Upload retry:", path.name, str(err)[:300], flush=True)
    raise RuntimeError("Upload failed: " + path.name) from last


def publish():
    index = json.loads((PACK / "routing-index.json").read_text())
    tag = index["shared_graph"]
    hosts = {}
    for item in index["parts"]:
        hosts.setdefault(item["url"].split("/releases/download/", 1)[1].split("/", 1)[0], []).append(item)
    rows = {r["tag_name"]: r for r in d.releases()}
    if tag in rows and b.public(rows[tag]):
        print("Shared graph is already published:", tag, flush=True)
        return
    for t, items in hosts.items():
        b.create_draft(t, "Shared European road graph " + t)
        release = d.release_by_tag(t)
        if release["draft"]:
            transport.check_draft_id(release)
            present = {a["name"]: a for a in release["assets"]}
            files = [PACK / t / i["filename"] for i in items]
            with ThreadPoolExecutor(max_workers=4) as pool:
                for n, _ in enumerate(pool.map(lambda f: upload(release, f, present), files), 1):
                    if n % 25 == 0 or n == len(files):
                        print(f"{t}: {n}/{len(files)} parts uploaded", flush=True)
        verified = d.release_by_tag(t)
        for item in items:
            d.verified_asset(verified, item)
    release = d.release_by_tag(tag)
    present = {a["name"]: a for a in release["assets"]}
    for name in ("routing-index.json", "validation.json"):
        upload(release, PACK / name, present)
    # The release holding the index becomes visible last.
    for t in sorted(hosts, key=lambda t: t == tag):
        if d.release_by_tag(t)["draft"]:
            d.run("gh", "release", "edit", t, "--repo", d.REPO, "--target", "main", "--draft=false", "--latest=false")
    print("SHARED GRAPH PUBLISHED", tag, flush=True)


# --- Used by the ordinary country producer --------------------------------

def adopt(plan, c, gen):
    """Give one country its own verified copy of the parts it needs."""
    row = find(d.releases(), d.now())
    if row is None:
        print("No shared graph yet; building this country's graph directly", flush=True)
        return False
    tag = row["tag_name"]
    index = b.checked_json(tag, "routing-index.json")
    report = b.checked_json(tag, "validation.json")
    wanted = set(plan["regions"])
    if c in report["unavailable_countries"] or not wanted <= set(index["regions"]) or not wanted <= set(report["single_region"]):
        raise RuntimeError(f"Shared graph does not cover {c}: {report['unavailable_countries'].get(c)}")
    mine = [p for p in index["parts"] if wanted & set(p["regions"])]
    b.verify_parts(mine)
    target = d.tag("all")
    release = d.release_by_tag(target)
    transport.check_draft_id(release)
    hosts = {}
    for p in mine:
        t = p["url"].split("/releases/download/", 1)[1].split("/", 1)[0]
        hosts.setdefault(t, None)
    for t in hosts:
        hosts[t] = {a["name"]: a for a in d.release_by_tag(t)["assets"]}
    present = {a["name"]: a for a in release["assets"]}

    def copy(p):
        t = p["url"].split("/releases/download/", 1)[1].split("/", 1)[0]
        with tempfile.TemporaryDirectory(dir=ROOT) as td:
            path = Path(td) / p["filename"]
            if not transport.matching_asset(present.get(path.name, {}), path.name, p["bytes"], p["sha256"]):
                for delay in (0, 5, 20, 60, 120):
                    time.sleep(delay)
                    try:
                        with path.open("wb") as stream:
                            subprocess.run(["gh", "api", f"repos/{d.REPO}/releases/assets/{int(hosts[t][path.name]['id'])}",
                                            "-H", "Accept: application/octet-stream"], stdout=stream, check=True, timeout=900)
                        if path.stat().st_size == p["bytes"] and d.sha(path) == p["sha256"]:
                            break
                    except (OSError, subprocess.SubprocessError) as err:
                        print("Retrying shared part:", path.name, str(err), flush=True)
                else:
                    raise RuntimeError("Shared routing part unavailable: " + path.name)
                upload(release, path, present)
        p["url"] = d.url(target, p["filename"])

    with ThreadPoolExecutor(max_workers=4) as pool:
        for n, _ in enumerate(pool.map(copy, mine), 1):
            if n % 10 == 0 or n == len(mine):
                print(f"Routing transport: {n}/{len(mine)} verified parts", flush=True)
    b.verify_parts(mine)
    with tempfile.TemporaryDirectory(dir=ROOT) as td:
        for name, obj in (("routing-index.json", index), ("validation.json", report)):
            d.write(Path(td) / name, obj)
        d.upload(target, Path(td) / "validation.json", Path(td) / "routing-index.json")
    print("Adopted shared graph", tag, "for", c, len(mine), "parts", flush=True)
    return True


def fan_out():
    """Start independent map jobs for the next countries that need one."""
    rows, now = d.releases(), d.now()
    done, ready, busy = b.completed(rows), b.resumable(rows, now), b.active_preparations()
    current = os.environ.get("COUNTRY", "")
    graph = find(rows, now)
    room = (6 if graph else 2) - len(busy)
    if graph:
        busy |= set(b.ORDER) - covered(graph)  # Their files are fetched by the shared calculation first.
    for c in b.ORDER:
        if room <= 0:
            break
        if c in done or c in ready or c in busy or c == current:
            continue
        d.run("gh", "workflow", "run", "prepare-europe-country.yml", "--repo", d.REPO, "--ref", "main", "-f", "country=" + c)
        room -= 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("plan", "extend", "source", "check-stages", "build", "publish", "fan-out"))
    parser.add_argument("key", nargs="?")
    a = parser.parse_args()
    if a.mode == "source":
        source(a.key)
    else:
        {"plan": plan, "extend": extend, "check-stages": check_stages, "build": build, "publish": publish, "fan-out": fan_out}[a.mode]()
