"""Durable, optional, checksum-verified source backups in dedicated draft releases."""
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time

import build_de as d
import source_checkpoint as checkpoint

CHUNK = 1024**3
MAX_BYTES = 7 * 1024**3
MAX_SECONDS = 600


class Store:
    def __init__(self):
        self.rows = None
        self.saved = False

    def call(self, *args, output=None, timeout=120):
        return subprocess.run(["gh", *map(str, args)], check=True,
                              stdout=output if output is not None else subprocess.PIPE,
                              timeout=timeout).stdout

    def tag(self, url):
        return "source-baseline-" + hashlib.sha256(url.encode()).hexdigest()

    def find(self, url):
        if self.rows is None:
            self.rows = d.releases()
        rows = [r for r in self.rows if r["tag_name"] == self.tag(url)]
        if len(rows) > 1 or (rows and not rows[0]["draft"]):
            raise ValueError("Invalid source backup release")
        return d.release_by_tag(rows[0]["tag_name"]) if rows else None

    def download(self, asset, target, timeout):
        with target.open("wb") as stream:
            self.call("api", f"repos/{d.REPO}/releases/assets/{int(asset['id'])}",
                      "-H", "Accept: application/octet-stream", output=stream, timeout=timeout)
        if target.stat().st_size != asset["size"] or "sha256:" + d.sha(target) != asset.get("digest"):
            raise ValueError("Source backup asset integrity failure")

    def manifests(self, release):
        if not release:
            return []
        rows = [a for a in release["assets"] if a.get("state") == "uploaded"]
        return sorted((a for a in rows if re.fullmatch(r"baseline-[0-9a-f]{64}\.json", a["name"])
                       and 0 < a["size"] <= 16384),
                      key=lambda a: a["created_at"], reverse=True)

    def metadata(self, url, release, folder):
        assets = {a["name"]: a for a in release["assets"] if a.get("state") == "uploaded"}
        for row in self.manifests(release):
            try:
                meta = folder / "baseline.json"
                self.download(row, meta, 30)
                m = json.loads(meta.read_text())
                if (m["url"] != url or not 0 <= time.time()-m["full_verified_at"] <= checkpoint.MAX_AGE
                        or not 0 < m["bytes"] <= MAX_BYTES or not re.fullmatch(r"[a-f0-9]{64}", m["sha256"])
                        or row["name"] != "baseline-" + m["sha256"] + ".json"):
                    continue
                names = ["baseline-" + m["sha256"] + f"-{i:03}.pbf" for i in range(len(m["parts"]))]
                if (not names or len(names) > 7 or m["parts"] != names
                        or sum(assets[n]["size"] for n in names) != m["bytes"]
                        or any(not 0 < assets[n]["size"] <= CHUNK or not re.fullmatch(r"sha256:[a-f0-9]{64}", assets[n].get("digest") or "") for n in names)):
                    continue
                return m, [assets[n] for n in names]
            except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
                continue
        return None

    def restore(self, url, target):
        release = self.find(url)
        if not release:
            return None
        deadline = time.monotonic() + MAX_SECONDS
        with tempfile.TemporaryDirectory(dir=target.parent) as temp:
            folder = Path(temp)
            found = self.metadata(url, release, folder)
            if not found:
                return None
            m, parts = found
            if shutil.disk_usage(target.parent).free < m["bytes"] * 2 + CHUNK:
                return None
            try:
                with target.open("wb") as result:
                    for part in parts:
                        p = folder / "chunk"
                        self.download(part, p, max(1, deadline-time.monotonic()))
                        with p.open("rb") as stream:
                            shutil.copyfileobj(stream, result, 4*1024**2)
                        p.unlink()
                if d.sha(target) != m["sha256"] or checkpoint.identity(url,target) != m["identity"]:
                    raise ValueError("Source backup identity mismatch")
                print("Verified durable source backup:", url, flush=True)
                return target, m
            except BaseException:
                target.unlink(missing_ok=True)
                raise

    def save(self, url, source, ident, verified_at):
        # Seed at most one backup per run. Optional storage must not consume
        # several hours of the routing runner or compete with graph disk space.
        if self.saved or source.stat().st_size > MAX_BYTES or shutil.disk_usage(source.parent).free < CHUNK*2:
            return
        with tempfile.TemporaryDirectory(dir=source.parent) as temp:
            folder = Path(temp)
            release = self.find(url)
            if release and self.metadata(url, release, folder):
                return
            self.saved = True
            deadline = time.monotonic() + MAX_SECONDS
            tag = self.tag(url)
            if not release:
                self.call("release","create",tag,"--repo",d.REPO,"--draft","--latest=false",
                          "--title","ChargePlan source backup","--notes","Verified Geofabrik replication baseline. Internal production cache.")
                self.rows = None
                release = self.find(url)
            if not release or not release["draft"]:
                raise RuntimeError("Backup requires a draft release")
            prefix = "baseline-" + d.sha(source)
            old_assets = {a["name"]: a for a in release["assets"]}
            records = []
            with source.open("rb") as stream:
                i = 0
                while data := stream.read(min(CHUNK,4*1024**2)):
                    p = folder / f"{prefix}-{i:03}.pbf"
                    with p.open("wb") as chunk:
                        chunk.write(data)
                        while chunk.tell() < CHUNK:
                            data = stream.read(min(4*1024**2, CHUNK-chunk.tell()))
                            if not data:
                                break
                            chunk.write(data)
                    self.upload(tag, p, old_assets, deadline)
                    records.append(d.asset_record(p,tag,"source","pbf"))
                    p.unlink()
                    i += 1
            m = dict(url=url,identity=ident,full_verified_at=verified_at,bytes=source.stat().st_size,
                     sha256=prefix.removeprefix("baseline-"),parts=[r["filename"] for r in records])
            manifest = folder / (prefix+".json")
            manifest.write_text(json.dumps(m))
            verified = d.release_by_tag(tag)
            for record in records:
                d.verified_asset(verified, record)
            self.upload(tag, manifest, old_assets, deadline)
            verified = d.release_by_tag(tag)
            d.verified_asset(verified, d.asset_record(manifest,tag,"source-metadata","json"))
            keep = set(m["parts"]) | {manifest.name}
            # Remove only this backup's own obsolete chunks after the new
            # manifest is committed and independently checked.
            for a in old_assets.values():
                if a["name"] not in keep and re.fullmatch(r"baseline-[a-f0-9]{64}(?:-\d{3}\.pbf|\.json)",a["name"]):
                    if time.monotonic() >= deadline:
                        break
                    try:
                        self.call("api","--method","DELETE",f"repos/{d.REPO}/releases/assets/{int(a['id'])}",timeout=30)
                    except (OSError,subprocess.SubprocessError):
                        pass
            print("Saved durable verified source backup:",url,flush=True)

    def upload(self, tag, path, old_assets, deadline):
        a = old_assets.get(path.name, {})
        if a.get("state") == "uploaded" and a.get("size") == path.stat().st_size and a.get("digest") == "sha256:" + d.sha(path):
            return
        args = ["release","upload",tag,str(path),"--repo",d.REPO]
        if a:
            args.append("--clobber")
        remaining = deadline-time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Optional source backup exceeded time budget")
        self.call(*args,timeout=remaining)
