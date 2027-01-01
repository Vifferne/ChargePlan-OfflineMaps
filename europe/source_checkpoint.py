"""Bounded, verified Geofabrik replication checkpoints for routing inputs.

This is an acceleration cache, never a substitute for source validation. A
missing, expired, corrupt, incompatible or incomplete checkpoint falls back
to the existing checksum-verified full downloader.
"""
from datetime import datetime, timezone
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
from urllib.parse import urlsplit
import geofabrik as g

CACHE = Path(os.environ.get("CHARGEPLAN_SOURCE_CACHE", ".chargeplan-source-cache"))
MAX_BYTES = 7 * 1024**3
MAX_AGE = 30 * 86400
MAX_DIFFS = 31
MAX_DIFF_BYTES = 256 * 1024**2

def update_bases(url):
    if not g.trusted(url):
        raise ValueError("Untrusted extract")
    parent, fn = urlsplit(url).path.rsplit("/", 1)
    m = re.fullmatch(r"([a-z0-9-]+)-latest\.osm\.pbf", fn)
    if not m:
        raise ValueError("Only named latest extracts support replication")
    slug = m.group(1)
    if parent.endswith("/"+slug):
        parent = parent.rsplit("/", 1)[0]
    host = "https://"+g.HOST
    return (host+parent+"/"+slug+"/updates", host+parent+"/"+slug+"-updates")

def canonical_base(url, base):
    base = base.replace("http://", "https://", 1).rstrip("/")
    if base not in update_bases(url):
        raise ValueError("Replication server does not match the extract: "+base)
    return update_bases(url)[0]

def get(url, suffix, target):
    """Retry only an exact replication file on an approved Geofabrik path."""
    bases = update_bases(url)
    last = None
    for i,(delay,family) in enumerate(g.RETRIES):
        if delay:
            time.sleep(delay)
        try:
            target.unlink(missing_ok=True)
            effective = g.transfer(bases[i % len(bases)]+"/"+suffix, target, family)
            if effective not in {base+"/"+suffix for base in bases}:
                raise ValueError("Wrong replication file redirect: "+effective)
            if target.stat().st_size <= 0:
                raise ValueError("Empty replication file")
            return
        except (OSError,ValueError,subprocess.CalledProcessError) as err:
            last = err
    raise RuntimeError("Replication file unavailable: "+suffix) from last

def header(path, name):
    return subprocess.check_output(
        ["osmium","fileinfo","-g","header.option."+name,str(path)], text=True
    ).strip()

def identity(url,path):
    base = canonical_base(url,header(path,"osmosis_replication_base_url"))
    seq = int(header(path,"osmosis_replication_sequence_number"))
    ts = datetime.fromisoformat(header(path,"osmosis_replication_timestamp").replace("Z","+00:00"))
    if not 0 <= seq < 10**9 or ts.tzinfo is None or ts.utcoffset().total_seconds() != 0:
        raise ValueError("Invalid source replication identity")
    return dict(base=base,sequence=seq,timestamp=ts.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00","Z"))

def validate(path):
    info=json.loads(subprocess.check_output(["osmium","fileinfo","-e","-j",str(path)],text=True))["data"]
    if info.get("objects_ordered") is not True or info.get("multiple_versions") is not False:
        raise RuntimeError("Replication result not ordered and unique")

def paths(url):
    key=hashlib.sha256(url.encode()).hexdigest()
    return CACHE/(key+".pbf"),CACHE/(key+".json")

def checkpoint(url):
    data,meta=paths(url)
    try:
        m=json.loads(meta.read_text())
        if m["url"]!=url or not 0 <= time.time()-m["full_verified_at"] <= MAX_AGE:
            return None
        if data.stat().st_size!=m["bytes"] or g.digest(data)!=m["sha256"]:
            return None
        if identity(url,data)!=m["identity"]:
            return None
        return data,m
    except (OSError,KeyError,ValueError,TypeError,subprocess.CalledProcessError):
        return None

def remember(url,path,ident,full_verified_at,method):
    if path.stat().st_size>MAX_BYTES:
        print("Replication checkpoint too large for bounded cache:",url,flush=True)
        return
    CACHE.mkdir(parents=True,exist_ok=True)
    data,meta=paths(url)
    # Germany is needed by every cumulative graph, so keep its expensive
    # baseline preferentially instead of rotating it out for later countries.
    def german(path):
        try: return g.germany_latest(json.loads(path.with_suffix(".json").read_text())["url"])
        except (OSError,ValueError,KeyError): return False
    others=[p for p in CACHE.glob("*.pbf") if p!=data]
    total=sum(p.stat().st_size for p in others)
    evictable=sorted((p for p in others if not german(p)),key=lambda p:p.stat().st_mtime)
    if total+path.stat().st_size-sum(p.stat().st_size for p in evictable)>MAX_BYTES:
        print("Checkpoint budget reserved for Germany; skipping:",url,flush=True)
        return
    for old in evictable:
        if total+path.stat().st_size<=MAX_BYTES:
            break
        total-=old.stat().st_size
        old.unlink()
        old.with_suffix(".json").unlink(missing_ok=True)
    tmp=data.with_suffix(".pbf.tmp"); mt=meta.with_suffix(".json.tmp")
    tmp.unlink(missing_ok=True); mt.unlink(missing_ok=True)
    try:
        g.link_or_copy(path,tmp)
        mt.write_text(json.dumps(dict(url=url,identity=ident,bytes=path.stat().st_size,
              sha256=g.digest(path),full_verified_at=full_verified_at,method=method)))
        tmp.replace(data); mt.replace(meta)
        os.utime(data,None)
    finally:
        tmp.unlink(missing_ok=True); mt.unlink(missing_ok=True)

def trim_for_graph(folder, reserve=24*1024**3):
    """Never allow optional cache bytes to crowd out graph construction."""
    for old in sorted(CACHE.glob("*.pbf"),key=lambda p:p.stat().st_mtime):
        if shutil.disk_usage(folder).free>=reserve:
            break
        print("Removing optional source checkpoint to preserve build disk space:",old.name,flush=True)
        old.unlink(missing_ok=True)
        old.with_suffix(".json").unlink(missing_ok=True)

def sequence_path(seq):
    s=f"{seq:09d}"
    return s[:3]+"/"+s[3:6]+"/"+s[6:]

def update(url,old,meta,target):
    # No diff application without an exact, verified base and a complete
    # contiguous sequence of source-specific states and compressed diffs.
    before=meta["identity"]
    with tempfile.TemporaryDirectory(prefix="replication-",dir=target.parent) as td:
        folder=Path(td)
        state=folder/"state.txt"
        get(url,"state.txt",state)
        final_id,final_time=g.read_state(state.read_text())
        n=final_id-before["sequence"]
        if n<0 or n>MAX_DIFFS or final_time<before["timestamp"]:
            raise ValueError("Replication gap, rollback, or too many changes")
        if n==0:
            if final_time!=before["timestamp"]:
                raise ValueError("Same sequence has a different timestamp")
            g.link_or_copy(old,target)
            print("Reusing verified unchanged source:",url,flush=True)
            return before,"unchanged"
        if shutil.disk_usage(target.parent).free<old.stat().st_size*2:
            raise OSError("Insufficient space to safely apply replication")
        diffs=[]; prev=before["timestamp"]; total=0
        for seq in range(before["sequence"]+1,final_id+1):
            suffix=sequence_path(seq)
            get(url,suffix+".state.txt",state)
            sid,stamp=g.read_state(state.read_text())
            if sid!=seq or stamp<=prev or stamp>final_time:
                raise ValueError("Non-contiguous or inconsistent replication states")
            prev=stamp
            diff=folder/f"{seq:09d}.osc.gz"
            get(url,suffix+".osc.gz",diff)
            total+=diff.stat().st_size
            if total>MAX_DIFF_BYTES:
                raise ValueError("Diff volume exceeds safe checkpoint limit")
            # Verify gzip integrity before feeding the XML to Osmium.
            with gzip.open(diff,"rb") as f:
                while f.read(1024*1024): pass
            diffs.append(diff)
        if prev!=final_time:
            raise ValueError("Final replication state disagrees")
        result=dict(base=before["base"],sequence=final_id,timestamp=final_time)
        partial=folder/"updated.osm.pbf"
        subprocess.run(["osmium","apply-changes",str(old),*map(str,diffs),
            "--output-header=osmosis_replication_base_url="+result["base"],
            "--output-header=osmosis_replication_sequence_number="+str(final_id),
            "--output-header=osmosis_replication_timestamp="+final_time,
            "-o",str(partial)],check=True)
        validate(partial)
        if identity(url,partial)!=result:
            raise RuntimeError("Updated source replication header mismatch")
        partial.replace(target)
        print(f"Incremental source update: {url}, {n} diffs, {total} compressed bytes",flush=True)
        return result,"incremental"

def recent_backup(url, old, meta, target):
    """Use a verified checkpoint only within the source freshness window.

    Never reset its full-download verification date. The routing producer
    additionally requires all countries to share the exact same snapshot.
    """
    stamp = datetime.fromisoformat(meta["identity"]["timestamp"].replace("Z", "+00:00"))
    if not 0 <= time.time()-stamp.timestamp() <= g.PBF_MAX_AGE:
        return False
    if not 0 <= time.time()-meta["full_verified_at"] <= MAX_AGE:
        return False
    if old.stat().st_size != meta["bytes"] or g.digest(old) != meta["sha256"]:
        return False
    if identity(url,old) != meta["identity"]:
        return False
    g.link_or_copy(old,target)
    try:
        validate(target)
    except BaseException:
        target.unlink(missing_ok=True)
        raise
    print("Geofabrik unavailable: using verified replication backup:",url,
          meta["identity"]["timestamp"],flush=True)
    return True


def acquire(url,target,store=None):
    """Return one valid PBF, plus auditable source mode for graph metadata."""
    target=Path(target); target.parent.mkdir(parents=True,exist_ok=True)
    restored=checkpoint(url)
    remote=target.with_suffix(".baseline.pbf")
    if restored is None and store:
        try:
            restored=store.restore(url,remote)
        except (OSError,ValueError,RuntimeError,KeyError,TypeError,subprocess.SubprocessError) as err:
            print("Durable source backup unavailable:",url,str(err),flush=True)
    try:
        if restored:
            old,m=restored
            try:
                ident,mode=update(url,old,m,target)
            except (OSError,ValueError,RuntimeError,KeyError,EOFError,subprocess.CalledProcessError) as err:
                print("Incremental source fallback:",url,str(err),flush=True)
                target.unlink(missing_ok=True)
            else:
                try:
                    if mode=="unchanged" and old!=remote: os.utime(old,None)
                    else: remember(url,target,ident,m["full_verified_at"],mode)
                except OSError as err:
                    print("Checkpoint persistence unavailable:",err,flush=True)
                if store and old!=remote:
                    save_backup(store,url,target,ident,m["full_verified_at"])
                return mode
        try:
            g.download(url,target)
        except RuntimeError as err:
            # Previously a perfectly valid Germany checkpoint was discarded
            # when both replication and the full download were unreachable.
            # Keep the verified bytes, but fail closed on stale/mixed data.
            if restored:
                old,m=restored
                try:
                    target.unlink(missing_ok=True)
                    if recent_backup(url,old,m,target):
                        return "verified-backup"
                except (OSError,ValueError,RuntimeError,KeyError,TypeError,subprocess.SubprocessError) as backup_err:
                    print("Verified backup rejected:",url,str(backup_err),flush=True)
            raise err
        try:
            ident=identity(url,target)
            validate(target)
            verified_at=time.time()
            remember(url,target,ident,verified_at,"full")
            if store:
                save_backup(store,url,target,ident,verified_at)
        except (OSError,ValueError,RuntimeError,subprocess.CalledProcessError) as err:
            # A checksum-verified full extract can still be used by the original
            # producer. It is not eligible as a replication baseline.
            print("Full download verified; replication checkpoint unavailable:",url,str(err),flush=True)
        return "full"
    finally:
        remote.unlink(missing_ok=True)


def save_backup(store,url,path,ident,verified_at):
    try:
        store.save(url,path,ident,verified_at)
    except (OSError,ValueError,RuntimeError,KeyError,TypeError,subprocess.SubprocessError) as err:
        print("Optional durable backup unavailable:",url,str(err),flush=True)

