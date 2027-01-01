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
from urllib.parse import quote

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


def matching_asset(asset, filename, size, digest):
    return (asset.get("name") == filename and asset.get("state") == "uploaded"
            and asset.get("size") == size and asset.get("digest") == "sha256:" + digest)


def check_draft_id(release):
    # A tag lookup is unreliable for draft releases. Once found, address the
    # immutable numeric release ID and never modify a published release.
    rid = int(release["id"])
    row = json.loads(d.gh("api", f"repos/{d.REPO}/releases/{rid}"))
    if int(row["id"]) != rid or row.get("tag_name") != release["tag_name"] or row.get("draft") is not True:
        raise ValueError("Release identity changed or is no longer a draft")
    return rid


def assets_by_id(release):
    rid = check_draft_id(release)
    return [asset for page in json.loads(d.gh("api", "--paginate", "--slurp",
                f"repos/{d.REPO}/releases/{rid}/assets?per_page=100")) for asset in page]


def post_asset(release_id, path):
    # GitHub's upload endpoint is keyed by numeric release ID. Do not use
    # gh release upload (which resolves the draft by its tag for each file).
    # Pass the token in curl config on stdin, not a command line or log.
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if not token or any(x in token for x in ('"', "\n", "\r", chr(92))):
        raise ValueError("Missing or invalid workflow upload credential")
    endpoint = (f"https://uploads.github.com/repos/{d.REPO}/releases/"
                f"{int(release_id)}/assets?name={quote(path.name, safe='')}")
    result = subprocess.run(["curl", "--config", "-", "--silent", "--show-error",
                             "--connect-timeout", "30", "--max-time", "600",
                             "--request", "POST", "--upload-file", str(path),
                             "--write-out", "\n%{http_code}", endpoint],
                            input='header = "Authorization: Bearer ' + token + '"\n'
                                  'header = "Accept: application/vnd.github+json"\n'
                                  'header = "Content-Type: application/octet-stream"\n',
                            text=True, capture_output=True, timeout=620)
    body, _, code = result.stdout.rpartition("\n")
    if result.returncode or code != "201":
        # The response may be lost even after the upload succeeded. The
        # caller will explicitly reconcile the asset using ID, digest, size.
        raise RuntimeError(f"Upload response HTTP {code or '?'} (curl {result.returncode})")
    return json.loads(body)


def upload_verified(release, path, replace_existing=False):
    """Retry a single asset without rebuilding an already validated graph."""
    path = Path(path)
    size, digest = path.stat().st_size, d.sha(path)
    if not 0 < size < 2 * 1024**3:
        raise ValueError("Invalid release asset size")
    # Keep successful parts. Reconcile any ambiguous response before retrying,
    # including HTTP 422/502, an interrupted upload, or an unfinished starter.
    rows = release.get("assets", [])
    replace_ids = {a["id"] for a in rows if a.get("name") == path.name} if replace_existing else set()
    last = None
    for attempt, delay in enumerate((0, 3, 10, 25, 45, 90), 1):
        if delay:
            time.sleep(delay)
        try:
            rid = check_draft_id(release)
            if attempt > 1:
                rows = assets_by_id(release)
            existing = [a for a in rows if a.get("name") == path.name]
            if len(existing) > 1:
                raise ValueError("Duplicate named release asset")
            if existing and existing[0]["id"] not in replace_ids and matching_asset(existing[0], path.name, size, digest):
                return existing[0]
            if existing:
                # Only this exact named asset in this same draft is replaced;
                # no release, published asset or other successful part is removed.
                check_draft_id(release)
                d.gh("api", "--method", "DELETE", f"repos/{d.REPO}/releases/assets/{int(existing[0]['id'])}")
            uploaded = post_asset(rid, path)
            if not matching_asset(uploaded, path.name, size, digest):
                raise RuntimeError("Uploaded asset metadata did not verify")
            return uploaded
        except (RuntimeError, subprocess.SubprocessError, OSError, json.JSONDecodeError) as err:
            last = err
            print(f"Retrying verified asset {path.name} ({attempt}/6): {err}", flush=True)
    raise RuntimeError("Verified asset upload failed: " + path.name) from last


def upload_draft(tag, *paths):
    release = d.release_by_tag(tag)
    for path in paths:
        upload_verified(release, path)


def make_part(job, tiles, hashes, folder, tag, existing, previous, current):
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
            upload_verified(current, packed, replace_existing=bool(candidate and candidate is existing.get(packed.name) and not restored))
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
        futures = {pool.submit(make_part, job, tiles, hashes, folder, tag, existing, previous, current): i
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
