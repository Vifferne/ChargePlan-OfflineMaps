"""Losslessly compress and verify transport files; publish a versioned manifest."""
import argparse
import hashlib
import json
import os
import shutil
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

ASSET_LIMIT=2*1024**3

def sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f,"sha256").hexdigest()

def decoded_sha(path):
    h=hashlib.sha256()
    size=0
    with subprocess.Popen(["zstd","-q","-d","-c",str(path)],stdout=subprocess.PIPE) as p:
        while chunk:=p.stdout.read(1024*1024):
            h.update(chunk)
            size+=len(chunk)
        if p.wait():
            raise RuntimeError(f"Zstandard decompression failed: {path}")
    return h.hexdigest(),size

def package(source,publish):
    raw_size=source.stat().st_size
    raw_sha=sha(source)
    raw_name=source.name
    target=publish/(raw_name+".zst")
    started=time.monotonic()
    # Highest standard Zstandard compression, two workers; 32 MiB long-distance
    # window bounds the streaming decoder memory needed on a phone.
    subprocess.run(["zstd","-q","--ultra","-22","--long=25","-T2","-o",str(target),str(source)],check=True)
    got_sha,got_size=decoded_sha(target)
    if got_sha!=raw_sha or got_size!=raw_size:
        raise RuntimeError(f"Lossless round-trip validation failed: {source}")
    if target.stat().st_size>=raw_size:
        target.unlink()
        target=publish/raw_name
        os.link(source,target)
        compression="none"
    else:
        compression="zstd"
    if not 0<target.stat().st_size<ASSET_LIMIT:
        raise RuntimeError(f"Transport file exceeds GitHub asset limit: {target}")
    result={"filename":target.name,"bytes":target.stat().st_size,"sha256":sha(target),
            "compression":compression,"installed_filename":raw_name,
            "installed_bytes":raw_size,"installed_sha256":raw_sha}
    print(json.dumps({**result,"elapsed_seconds":round(time.monotonic()-started,2),
                      "saving_pct":round((1-result["bytes"]/raw_size)*100,2)}),flush=True)
    return result

def main():
    p=argparse.ArgumentParser()
    p.add_argument("--dist",type=Path,required=True)
    p.add_argument("--pbf",type=Path,required=True)
    p.add_argument("--tag",required=True)
    p.add_argument("--repo",required=True)
    a=p.parse_args()
    base=f"https://github.com/{a.repo}/releases/download/{a.tag}/"
    publish=a.dist/"publish"
    publish.mkdir()
    artifacts=[]
    for role, filename, fmt in [
        ("map","dk-map.pmtiles","pmtiles-v3"),
        ("routing","dk-routing.tar","valhalla-gph-3.9.1"),
        ("search","dk-search.sqlite","sqlite-fts5-schema-2")]:
        result=package(a.dist/filename,publish)
        artifacts.append({"role":role,"format":fmt,**result,"url":base+result["filename"]})
    metrics_path=a.dist/"build-metrics.json"
    metrics=json.loads(metrics_path.read_text())
    metrics["transport"]=[{k:v for k,v in x.items() if k not in ("url",)} for x in artifacts]
    metrics["download_bytes"]=sum(x["bytes"] for x in artifacts)
    metrics["installed_bytes"]=sum(x["installed_bytes"] for x in artifacts)
    metrics["zstd_version"]=subprocess.check_output(["zstd","--version"],text=True).strip()
    metrics_path.write_text(json.dumps(metrics,indent=2)+"\n")
    for role,filename,fmt in [("notice","NOTICE.md","markdown"),("metrics","build-metrics.json","json")]:
        path=a.dist/filename
        shutil.copyfile(path,publish/filename)
        size=path.stat().st_size
        checksum=sha(path)
        artifacts.append({"role":role,"filename":filename,"format":fmt,"bytes":size,"sha256":checksum,
                          "compression":"none","installed_filename":filename,"installed_bytes":size,
                          "installed_sha256":checksum,"url":base+filename})
    manifest={"schema_version":2,"region":{"id":"dk","name":"Denmark","country_code":"DK","bounds":[7.7,54.4,15.4,58.0]},
      "version":a.tag,"built_at":datetime.now(timezone.utc).isoformat(),
      "source":{"url":"https://download.geofabrik.de/europe/denmark-latest.osm.pbf","sha256":sha(a.pbf),"license":"ODbL-1.0"},
      "tools":{"planetiler":"0.11.2","valhalla":"3.9.1","osmium":"4.2.0","zstd":metrics["zstd_version"]},
      "download_bytes":metrics["download_bytes"],"installed_bytes":metrics["installed_bytes"],
      "routing_coverage":"Denmark extract only: cross-border interoperability not yet validated",
      "attribution":"© OpenMapTiles © OpenStreetMap contributors; Geofabrik extract; see NOTICE.md",
      "files":artifacts}
    (publish/"manifest.json").write_text(json.dumps(manifest,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    print("Combined download/installed bytes:",manifest["download_bytes"],manifest["installed_bytes"])
if __name__=="__main__":
    main()
