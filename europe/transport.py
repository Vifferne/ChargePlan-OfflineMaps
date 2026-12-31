"""Lossless, restartable routing transport for an already validated graph."""
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
from pathlib import Path
import os
import shutil
import subprocess
import tarfile
import tempfile
import time

import build_de as d
from manifest import decoded_sha

LIMIT = 1400 * 1024**2
FORMAT = "valhalla-gph-directory-3.9.1"


def batches(groups):
    for members, paths in sorted(groups.items()):
        group = []
        size = 0
        for path in sorted(paths):
            overhead_size = path.stat().st_size + 1024
            if group and size + overhead_size > LIMIT:
                yield members, group
                group, size = [], 0
            group.append(path)
            size += overhead_size
        if group:
            yield members, group


def checked_tar(path, tiles, files, hashes):
    expected = {p.relative_to(tiles).as_posix(): hashes[p.relative_to(tiles).as_posix()] for p in files}
    with tarfile.open(path, "w", format=tarfile.USTAR_FORMAT) as archive:
        for p in files:
            entry = tarfile.TarInfo(p.relative_to(tiles).as_posix())
            entry.size = p.stat().st_size
            entry.mode = 0o644
            with p.open("rb") as stream:
                archive.addfile(entry, stream)
    with tarfile.open(path, "r:") as archive:
        for entry in archive:
            if not entry.isfile() or entry.name not in expected:
                raise RuntimeError("Unexpected routing tile in archive")
            with archive.extractfile(entry) as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != expected.pop(entry.name):
                    raise RuntimeError("Routing tile checksum mismatch")
    if expected:
        raise RuntimeError("Incomplete routing archive")


def restore(asset, target, raw_sha, raw_size):
    with target.open("wb") as stream:
        subprocess.run(["gh", "api", f"repos/{d.REPO}/releases/assets/{int(asset['id'])}",
                        "-H", "Accept: application/octet-stream"], stdout=stream, check=True, timeout=600)
    if (target.stat().st_size != asset["size"] or "sha256:" + d.sha(target) != asset.get("digest")
            or decoded_sha(target) != (raw_sha, raw_size)):
        raise ValueError("Stored part failed integrity checks")


def package_component(source, folder, tag, role, fmt):
    """Package verified map/search components without maximum compression."""
    raw_size = source.stat().st_size
    raw_sha = d.sha(source)
    raw_name = source.name
    target = folder / (raw_name + ".zst")
    started = time.monotonic()
    # PMTiles already compresses individual tiles. Use fast compression there;
    # fall back to a denser level only when the release asset limit requires it.
    level = "-3" if role == "map" else "-8"
    subprocess.run(["zstd", "-q", level, "--long=25", "-T2", "-o", str(target), str(source)], check=True)
    if target.stat().st_size >= 2 * 1024**3 and raw_size >= 2 * 1024**3:
        target.unlink()
        subprocess.run(["zstd", "-q", "--ultra", "-22", "--long=25", "-T2", "-o", str(target), str(source)], check=True)
    if decoded_sha(target) != (raw_sha, raw_size):
        raise RuntimeError("Lossless component round-trip failed: " + raw_name)
    compression = "zstd"
    if target.stat().st_size >= raw_size:
        target.unlink()
        target = folder / raw_name
        os.link(source, target)
        compression = "none"
    if not 0 < target.stat().st_size < 2 * 1024**3:
        raise RuntimeError("Transport file exceeds GitHub asset limit: " + raw_name)
    result = dict(role=role, format=fmt, filename=target.name, bytes=target.stat().st_size,
                  sha256=d.sha(target), compression=compression, installed_filename=raw_name,
                  installed_bytes=raw_size, installed_sha256=raw_sha, url=d.url(tag, target.name))
    print(json.dumps({**result, "elapsed_seconds":round(time.monotonic()-started,2)}),flush=True)
    return result


def make_part(job, tiles, hashes, folder, tag, existing, previous):
    members, files = job
    with tempfile.TemporaryDirectory(dir=folder) as temp:
        raw = Path(temp) / "part.tar"
        checked_tar(raw, tiles, files, hashes)
        raw_sha, raw_size = d.sha(raw), raw.stat().st_size
        installed = "routing-" + raw_sha + ".tar"
        packed = raw.with_name(installed + ".zst")
        candidate = existing.get(packed.name) or previous.get(packed.name)
        if candidate and candidate.get("state") != "uploaded":
            candidate = None
        restored = False
        if candidate:
            try:
                restore(candidate, packed, raw_sha, raw_size)
                restored = True
            except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as err:
                print("Repacking unverifiable part", packed.name, str(err), flush=True)
                packed.unlink(missing_ok=True)
        if not restored:
            subprocess.run(["zstd", "-q", "-8", "--long=25", "-T1", "-o", str(packed), str(raw)], check=True)
            if decoded_sha(packed) != (raw_sha, raw_size):
                raise RuntimeError("Lossless routing round-trip failed")
        if not 0 < packed.stat().st_size < 2 * 1024**3:
            raise RuntimeError("Invalid transport size")
        if not (restored and candidate is existing.get(packed.name)):
            # The workflow has a single publisher which depends on this job.
            args = ["gh", "release", "upload", tag, str(packed), "--repo", d.REPO]
            if packed.name in existing:
                args.append("--clobber")
            d.run(*args)
        return dict(role="routing", format=FORMAT, filename=packed.name, bytes=packed.stat().st_size,
                    sha256=d.sha(packed), compression="zstd", installed_filename=installed,
                    installed_bytes=raw_size, installed_sha256=raw_sha, url=d.url(tag, packed.name),
                    regions=list(members), tile_count=len(files))


def assets(row):
    return {a["name"]: a for a in row["assets"] if a.get("state") == "uploaded"}


def create_chunks(tiles, groups, hashes, memberships, graph_id, folder, tag):
    current = d.release_by_tag(tag)
    if not current["draft"]:
        raise RuntimeError("Routing uploads require a draft release")
    existing = {a["name"]: a for a in current["assets"]}
    previous = {}
    recent = sorted((r for r in d.releases() if r.get("published_at") and not r.get("draft") and not r.get("prerelease") and r["tag_name"].startswith("eu-")
                     and "-all-" in r["tag_name"]), key=lambda r: r["published_at"], reverse=True)
    if recent:
        previous = assets(d.release_by_tag(recent[0]["tag_name"]))
    jobs = list(batches(groups))
    items = [None] * len(jobs)
    workers = 2 if shutil.disk_usage(folder).free > 8 * 1024**3 else 1
    completed = 0
    last_report = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(make_part, job, tiles, hashes, folder, tag, existing, previous): i
                   for i, job in enumerate(jobs)}
        try:
            for future in as_completed(futures):
                items[futures[future]] = future.result()
                completed += 1
                print(f"Routing transport: {completed}/{len(jobs)} verified parts", flush=True)
                if time.monotonic() - last_report >= 60 or completed == len(jobs):
                    run_id = os.environ.get("GITHUB_RUN_ID")
                    if run_id:
                        note = current.get("body") or ""
                        note = note.split("<!-- cp-progress ")[0].rstrip()
                        data = dict(run=run_id, attempt=os.environ.get("GITHUB_RUN_ATTEMPT","1"),
                                    done=completed, total=len(jobs))
                        note += "\n\n<!-- cp-progress " + json.dumps(data) + " -->"
                        try:
                            subprocess.run(["gh","api","--method","PATCH",f"repos/{d.REPO}/releases/{current['id']}",
                                            "-f","body="+note],stdout=subprocess.DEVNULL,check=False,timeout=30)
                        except (OSError, subprocess.SubprocessError) as err:
                            print("Optional progress update unavailable:", err, flush=True)
                    last_report = time.monotonic()
        except BaseException:
            for future in futures:
                future.cancel()
            raise
    verified = d.release_by_tag(tag)
    by_region = {k: [] for k in d.REGIONS}
    tile_part = {}
    for item, (members, paths) in zip(items, jobs):
        d.verified_asset(verified, item)
        item["graph_id"] = graph_id
        for region in members:
            by_region[region].append(item["filename"])
        for path in paths:
            name = path.relative_to(tiles).as_posix()
            if name in tile_part:
                raise RuntimeError("Duplicate routing tile")
            tile_part[name] = item["filename"]
    if set(tile_part) != set(hashes):
        raise RuntimeError("Incomplete routing partition")
    return dict(schema_version=1, graph_id=graph_id, regions=by_region, parts=items,
                tiles={k:dict(sha256=hashes[k], part=tile_part[k], regions=list(memberships[k])) for k in sorted(hashes)})
