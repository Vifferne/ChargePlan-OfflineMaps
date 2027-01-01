"""Each Geofabrik file is downloaded once a month and then reused from GitHub.

Copies live in internal draft releases. The manifest is uploaded last, so an
interrupted save is never visible as a usable copy.
"""
from datetime import timedelta
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
from urllib.parse import urlsplit

import build_de as d
import geofabrik

CHUNK = 1024**3
MAX_AGE = timedelta(days=32)
PREFIX = "osm-monthly-"


def name(url):
    """One identity for every address of the same extract."""
    path = re.sub(r"-(latest|\d{6})\.osm\.pbf$", "", urlsplit(url).path)
    parent, slug = path.rsplit("/", 1)
    if parent.endswith("/" + slug):
        parent = parent.rsplit("/", 1)[0]
    return PREFIX + (parent.strip("/") + "/" + slug).replace("/", "-")


def copies(url, rows=None):
    """Complete stored copies, newest first."""
    found = []
    for row in rows if rows is not None else d.releases():
        if row["tag_name"] != name(url) or not row.get("draft"):
            continue
        assets = {a["name"]: a for a in row.get("assets", []) if a.get("state") == "uploaded"}
        for n, a in assets.items():
            m = re.fullmatch(r"copy-(\d{6})-(\d+)\.json", n)
            if not m:
                continue
            parts = [assets.get(f"copy-{m[1]}-{i:03}.part") for i in range(int(m[2]))]
            if parts and all(parts):
                found.append(dict(day=m[1], manifest=a, parts=parts, release=row))
    return sorted(found, key=lambda c: c["day"], reverse=True)


def fresh(copy):
    stamp = d.date("20" + copy["day"][:2] + "-" + copy["day"][2:4] + "-" + copy["day"][4:] + "T00:00:00+00:00")
    return d.now() - stamp <= MAX_AGE


def read(asset, target):
    last = None
    for delay in (0, 5, 20, 60, 120):
        time.sleep(delay)
        try:
            with target.open("wb") as stream:
                subprocess.run(["gh", "api", f"repos/{d.REPO}/releases/assets/{int(asset['id'])}",
                                "-H", "Accept: application/octet-stream"], stdout=stream, check=True, timeout=1200)
            if target.stat().st_size == asset["size"] and "sha256:" + d.sha(target) == asset.get("digest"):
                return
            raise RuntimeError("Stored copy does not verify")
        except (OSError, RuntimeError, subprocess.SubprocessError) as err:
            last = err
    raise RuntimeError("Stored copy unavailable") from last


def restore(url, target, day=None):
    target = Path(target)
    for copy in copies(url):
        if not fresh(copy) or (day and copy["day"] != day):
            continue
        try:
            with tempfile.TemporaryDirectory(dir=target.parent) as td:
                part = Path(td) / "part"
                read(copy["manifest"], part)
                meta = json.loads(part.read_text())
                whole = Path(td) / "whole"
                with whole.open("wb") as out:
                    for asset in copy["parts"]:
                        read(asset, part)
                        with part.open("rb") as stream:
                            while data := stream.read(4 * 1024**2):
                                out.write(data)
                if whole.stat().st_size != meta["bytes"] or d.sha(whole) != meta["sha256"]:
                    raise RuntimeError("Stored copy does not verify")
                whole.replace(target)
            print("Reusing this month's copy, no Geofabrik download:", name(url), copy["day"], flush=True)
            return True
        except (RuntimeError, ValueError, KeyError) as err:
            print("Stored copy rejected:", name(url), str(err), flush=True)
    return False


def save(url, path):
    """Optional: a failed save never fails production."""
    import transport
    path = Path(path)
    day = d.date(d.snapshot(path)).strftime("%y%m%d")
    try:
        if any(c["day"] == day for c in copies(url)):
            return
        release = draft(url)
        old = list(release["assets"])
        count = 0
        with tempfile.TemporaryDirectory(dir=path.parent) as td, path.open("rb") as stream:
            while True:
                part = Path(td) / f"copy-{day}-{count:03}.part"
                with part.open("wb") as out:
                    while out.tell() < CHUNK and (data := stream.read(min(4 * 1024**2, CHUNK - out.tell()))):
                        out.write(data)
                if not part.stat().st_size:
                    break
                transport.upload_verified(release, part)
                part.unlink()
                count += 1
            manifest = Path(td) / f"copy-{day}-{count}.json"
            d.write(manifest, dict(url=url, day=day, bytes=path.stat().st_size, sha256=d.sha(path)))
            transport.upload_verified(release, manifest)
        for a in old:
            # Only this source's own superseded internal copy.
            if re.fullmatch(r"copy-\d{6}-\d+\.(part|json)|failed-\d+-\d+\.txt", a["name"]) and not a["name"].startswith("copy-" + day):
                d.gh("api", "--method", "DELETE", f"repos/{d.REPO}/releases/assets/{int(a['id'])}")
        print("Saved for the rest of the month:", name(url), day, flush=True)
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as err:
        print("Monthly copy not saved:", name(url), str(err)[:300], flush=True)


def failure():
    return f"failed-{os.environ.get('GITHUB_RUN_ID', '0')}-{os.environ.get('GITHUB_RUN_ATTEMPT', '1')}.txt"


def draft(url):
    if not any(r["tag_name"] == name(url) and r.get("draft") for r in d.releases()):
        d.run("gh", "release", "create", name(url), "--repo", d.REPO, "--target", "main", "--draft", "--latest=false",
              "--title", "Monthly source copy", "--notes", "Internal: reused instead of downloading again.")
    return d.release_by_tag(name(url))


def report_failure(url, folder):
    """Release the waiting jobs at once; they are retried together."""
    import transport
    try:
        with tempfile.TemporaryDirectory(dir=folder) as td:
            note = Path(td) / failure()
            note.write_text("Geofabrik unavailable\n")
            transport.upload_verified(draft(url), note)
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as err:
        print("Could not notify waiting jobs:", str(err)[:200], flush=True)


def fetch(url, target, day=None):
    """This month's copy, or exactly one download by the responsible job."""
    if not os.environ.get("MONTHLY_SOURCE"):
        geofabrik.download(url, target)
        return
    if restore(url, target, day):
        return
    if os.environ["MONTHLY_SOURCE"] == "wait":
        # Another job of this country downloads the same national file.
        for _ in range(180):
            time.sleep(60)
            if any(a["name"] == failure() for r in d.releases() if r["tag_name"] == name(url) for a in r.get("assets", [])):
                raise RuntimeError("The job downloading this national file failed: " + url)
            if any(fresh(c) for c in copies(url)) and restore(url, target, day):
                return
        raise RuntimeError("The shared national download is not ready: " + url)
    last = None
    for pause in (0, 300, 900, 1800):
        # A refusal is usually short. Wait calmly instead of failing every job.
        if pause:
            print(f"Geofabrik unavailable; waiting {pause//60} minutes", flush=True)
            time.sleep(pause)
        try:
            geofabrik.download(url, target)
            break
        except RuntimeError as err:
            last = err
    else:
        report_failure(url, Path(target).parent)
        raise last
    save(url, target)
