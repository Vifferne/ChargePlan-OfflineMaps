"""Resilient downloads from the public Geofabrik service, never a different extract."""
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
from urllib.parse import urlsplit

HOST = "download.geofabrik.de"
GERMANY_MIRROR = "https://ftp.gwdg.de/pub/misc/openstreetmap/download.geofabrik.de/germany-latest.osm.pbf"
GERMANY_STATE = "https://download.geofabrik.de/europe/germany/updates/state.txt"
RETRIES = ((0, ""), (3, "-4"), (8, ""), (20, "-4"), (45, "-6"), (90, ""))
MAX_CACHE_BYTES = 2 * 1024**3
PBF_MAX_AGE = 36 * 3600
META_MAX_AGE = 7 * 86400
CACHE = Path(os.environ.get("GEOFABRIK_CACHE_DIR", ".geofabrik-cache"))

def trusted(url):
    u = urlsplit(url)
    return u.scheme == "https" and u.netloc == HOST and not u.query and not u.fragment

def approved_extract(requested, resolved):
    """Allow only the same Geofabrik extract, including its canonical subdirectory."""
    if not trusted(requested) or not trusted(resolved):
        return False
    source = urlsplit(requested).path
    actual = urlsplit(resolved).path
    parent, name = source.rsplit("/", 1)
    match = re.fullmatch(r"([a-z0-9-]+)-(latest|[0-9]{6})\.osm\.pbf", name)
    if not match:
        return False
    slug, version = match.groups()
    parents = {parent}
    if parent.endswith("/" + slug):
        parents.add(parent.rsplit("/", 1)[0])
    else:
        parents.add(parent + "/" + slug)
    dest_parent, dest_name = actual.rsplit("/", 1)
    if dest_parent not in parents:
        return False
    if version != "latest":
        return dest_name == name
    return bool(re.fullmatch(re.escape(slug) + r"-(latest|[0-9]{6})\.osm\.pbf", dest_name))

def dated_extract(url):
    return bool(url and re.search(r"-[0-9]{6}\.osm\.pbf$", url))

def digest(path, algorithm="sha256"):
    with path.open("rb") as f:
        return hashlib.file_digest(f, algorithm).hexdigest()

def validate_metadata(path, url):
    if url.endswith(".json") or url.endswith(".geojson"):
        d = json.loads(path.read_text())
        if not isinstance(d, dict) or d.get("type") not in ("FeatureCollection", "Feature", "Polygon", "MultiPolygon"):
            raise ValueError("Invalid Geofabrik GeoJSON")
        if d["type"] == "FeatureCollection" and not d.get("features"):
            raise ValueError("Empty Geofabrik GeoJSON")
    elif url.endswith(".poly"):
        if not path.read_text().strip().endswith("END"):
            raise ValueError("Invalid Geofabrik polygon")
    else:
        raise ValueError("Unrecognized Geofabrik metadata")

def germany_latest(url):
    return url in ("https://download.geofabrik.de/europe/germany-latest.osm.pbf",
                   "https://download.geofabrik.de/europe/germany/germany-latest.osm.pbf")

def read_state(text):
    values = {}
    for line in text.splitlines():
        if line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        if key in values:
            raise ValueError("Duplicate replication state field")
        values[key] = value.strip().replace("\\:", ":")
    seq = int(values["sequenceNumber"])
    if not 0 <= seq < 10**9:
        raise ValueError("Invalid replication sequence")
    stamp = datetime.fromisoformat(values["timestamp"].replace("Z", "+00:00"))
    if stamp.tzinfo is None or stamp.utcoffset().total_seconds() != 0:
        raise ValueError("Replication timestamp must be UTC")
    return seq, stamp.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")

def canonical_germany(url, family, statefile):
    # The observed GWDG redirect is a mutable mirror. Never assume that it
    # contains the same day as other countries. Pin the official dated file
    # from the official replication state and check its official MD5.
    outcome = transfer(GERMANY_STATE, statefile, family)
    if outcome not in (GERMANY_STATE, "https://download.geofabrik.de/europe/germany-updates/state.txt"):
        raise ValueError("Unexpected Germany replication state redirect")
    _, stamp = read_state(statefile.read_text())
    date = datetime.fromisoformat(stamp.replace("Z", "+00:00")).strftime("%y%m%d")
    dated = "https://download.geofabrik.de/europe/germany/germany-"+date+".osm.pbf"
    result = transfer(dated, None, family, head=True)
    if not approved_extract(dated, result):
        raise ValueError("Official Germany dated extract not available")
    print("Geofabrik mirror redirect: using official dated extract", result, flush=True)
    return result

def transfer(url, target, family="", head=False, resume=False, large=False):
    args = ["curl", "--fail", "--silent", "--show-error", "--location",
            "--proto", "=https", "--proto-redir", "=https", "--max-redirs", "5",
            "--connect-timeout", "25", "--speed-limit", "1024", "--speed-time", "90",
            "--max-time", "3600" if large else "90",
            "--write-out", "%{url_effective}"]
    if family:
        args.append(family)
    if head:
        args.extend(["--head", "--output", os.devnull])
    else:
        if resume:
            args.extend(["--continue-at", "-"])
        args.extend(["--output", str(target)])
    out = subprocess.check_output(args + [url], text=True).strip()
    if not trusted(out) and not (head and germany_latest(url) and out == GERMANY_MIRROR):
        raise ValueError("Unexpected Geofabrik redirect: " + out)
    return out

def paths(url):
    key = hashlib.sha256(url.encode()).hexdigest()
    folder = CACHE / ("pbf" if url.endswith(".osm.pbf") else "metadata")
    return folder / (key + ".data"), folder / (key + ".json")

def cached(url, pinned=None, md5=None):
    data, meta = paths(url)
    try:
        m = json.loads(meta.read_text())
        age = time.time() - m["verified_at"]
        if not 0 <= age <= (PBF_MAX_AGE if url.endswith(".osm.pbf") else META_MAX_AGE):
            return None
        if m["url"] != url or not trusted(m["resolved_url"]) or data.stat().st_size != m["bytes"]:
            return None
        if url.endswith(".osm.pbf") and not approved_extract(url, m["resolved_url"]):
            return None
        if pinned is not None and m["resolved_url"] != pinned:
            return None
        if digest(data) != m["sha256"]:
            return None
        if url.endswith(".osm.pbf"):
            if not re.fullmatch(r"[a-f0-9]{32}", m["md5"]) or digest(data, "md5") != m["md5"]:
                return None
            if md5 is not None and md5 != m["md5"]:
                return None
        else:
            validate_metadata(data, url)
        return data
    except (OSError, ValueError, KeyError, TypeError):
        return None

def link_or_copy(src, dst):
    try:
        os.link(src, dst)
    except OSError:
        shutil.copyfile(src, dst)

def remember(src, url, resolved, md5):
    data, meta = paths(url)
    if src.stat().st_size > MAX_CACHE_BYTES:
        print("Geofabrik backup skipped: extract exceeds bounded cache", flush=True)
        return
    data.parent.mkdir(parents=True, exist_ok=True)
    total = sum(p.stat().st_size for p in (CACHE / "pbf").glob("*.data") if p != data)
    if url.endswith(".osm.pbf"):
        for old in sorted((p for p in data.parent.glob("*.data") if p != data), key=lambda p:p.stat().st_mtime):
            if total + src.stat().st_size <= MAX_CACHE_BYTES:
                break
            total -= old.stat().st_size
            old.unlink()
            old.with_suffix(".json").unlink(missing_ok=True)
    m = {"url": url, "resolved_url": resolved, "verified_at": time.time(),
         "bytes": src.stat().st_size, "sha256": digest(src), "md5": md5}
    dt, mt = data.with_name(data.name+".tmp"), meta.with_name(meta.name+".tmp")
    try:
        dt.unlink(missing_ok=True); mt.unlink(missing_ok=True)
        link_or_copy(src, dt)
        mt.write_text(json.dumps(m))
        dt.replace(data)
        mt.replace(meta)
    finally:
        dt.unlink(missing_ok=True); mt.unlink(missing_ok=True)

def download(url, target):
    if not trusted(url):
        raise ValueError("Not a public Geofabrik URL: " + url)
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(target.name + ".part")
    checksum = target.with_name(target.name + ".md5.part")
    large = url.endswith(".osm.pbf")
    pinned = expected = None
    last = None
    partial.unlink(missing_ok=True)
    try:
        for i, (delay, family) in enumerate(RETRIES, 1):
            if delay:
                time.sleep(delay)
            try:
                if large and not dated_extract(pinned):
                    # Geofabrik publishes dated files, and redirects latest to them.
                    # Resume only a dated, checksum-verified identity.
                    resolved = transfer(url, None, family, head=True)
                    if germany_latest(url) and resolved == GERMANY_MIRROR:
                        resolved = canonical_germany(url, family, checksum)
                    if not approved_extract(url, resolved):
                        raise ValueError("Unrecognized Geofabrik extract redirect: " + url + " -> " + resolved)
                    print("Geofabrik resolved extract:", url, "->", resolved, flush=True)
                    checksum_url = transfer(resolved + ".md5", checksum, family)
                    if not checksum_url.endswith(".md5") or not approved_extract(resolved, checksum_url.removesuffix(".md5")):
                        raise ValueError("Geofabrik checksum redirect points to another extract")
                    token = checksum.read_text().split()[0].lower()
                    if not re.fullmatch(r"[a-f0-9]{32}", token):
                        raise ValueError("Invalid Geofabrik checksum")
                    pinned, expected = resolved, token
                    hit = cached(url, pinned, expected)
                    if hit is not None:
                        link_or_copy(hit, partial)
                        partial.replace(target)
                        print("Geofabrik verified cached snapshot:", url, flush=True)
                        return
                resume = bool(large and dated_extract(pinned) and partial.exists() and partial.stat().st_size)
                if not resume:
                    partial.unlink(missing_ok=True)
                resolved = transfer(pinned or url, partial, family, resume=resume, large=large)
                if large:
                    if resolved != pinned or digest(partial, "md5") != expected:
                        partial.unlink(missing_ok=True)
                        pinned = expected = None
                        raise ValueError("Geofabrik PBF checksum or identity mismatch")
                else:
                    validate_metadata(partial, url)
                partial.replace(target)
                try:
                    remember(target, url, resolved, expected)
                except OSError as err:
                    print("Geofabrik backup unavailable:", err, flush=True)
                return
            except (subprocess.CalledProcessError, OSError, ValueError, IndexError, KeyError) as err:
                last = err
                # A server ignoring Range or reporting completion must be retried
                # from zero unless the entire pinned payload verifies.
                if (large and partial.exists() and expected and isinstance(err, subprocess.CalledProcessError)
                    and err.returncode in (22, 33, 36) and digest(partial, "md5") == expected):
                    partial.replace(target)
                    try:
                        remember(target, url, pinned, expected)
                    except OSError as cache_err:
                        print("Geofabrik backup unavailable:", cache_err, flush=True)
                    return
                if isinstance(err, subprocess.CalledProcessError) and err.returncode in (22, 33, 36):
                    partial.unlink(missing_ok=True)
                    if err.returncode == 22:
                        pinned = expected = None
                print(f"Geofabrik attempt {i}/{len(RETRIES)} failed: {err}", flush=True)
        # No unverified mirror, stale bytes, or silent change of country.
        hit = cached(url, pinned, expected) if pinned else cached(url)
        if hit is None:
            raise RuntimeError("Geofabrik unavailable, no verified recent backup: " + url) from last
        partial.unlink(missing_ok=True)
        link_or_copy(hit, partial)
        partial.replace(target)
        print("Geofabrik unavailable: using verified backup", url, flush=True)
    finally:
        partial.unlink(missing_ok=True)
        checksum.unlink(missing_ok=True)
