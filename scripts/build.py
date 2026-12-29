"""Sequential Denmark build with resource measurements and fail-closed validation."""
import hashlib
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
WORK=ROOT/"work"
DIST=ROOT/"dist"
PBF=WORK/"denmark.osm.pbf"
JAR=WORK/"planetiler.jar"
METRICS=[]
PY=sys.executable

def stage(name,*args,cwd=ROOT):
    print(f"\n=== {name} ===",flush=True)
    stats=WORK/f"{name}.time"
    used_start=shutil.disk_usage(WORK).used
    peak=used_start
    started=time.monotonic()
    process=subprocess.Popen(["/usr/bin/time","-o",str(stats),"-f","%e %M %x",*map(str,args)],cwd=cwd)
    while process.poll() is None:
        peak=max(peak,shutil.disk_usage(WORK).used)
        time.sleep(2)
    peak=max(peak,shutil.disk_usage(WORK).used)
    results=stats.read_text().split() if stats.exists() else []
    entry={"stage":name,"elapsed_seconds":round(time.monotonic()-started,2),
           "peak_rss_kib":int(results[-2]) if len(results)>=3 and results[-2].isdigit() else None,
           "peak_extra_disk_bytes_sampled":max(0,peak-used_start),"exit_code":process.returncode}
    METRICS.append(entry)
    print(json.dumps(entry),flush=True)
    if process.returncode:
        raise subprocess.CalledProcessError(process.returncode,args)

def main():
    if WORK.exists() or DIST.exists():
        raise SystemExit("Remove or archive existing work/ and dist/ before rebuilding")
    WORK.mkdir()
    DIST.mkdir()
    mapwork=WORK/"mapwork"
    mapwork.mkdir()
    try:
        stage("download_pbf","curl","--fail","--location","--retry","5","--retry-all-errors",
              "--output",PBF,"https://download.geofabrik.de/europe/denmark-latest.osm.pbf")
        stage("download_planetiler","curl","--fail","--location","--retry","5","--retry-all-errors",
              "--output",JAR,"https://github.com/onthegomap/planetiler/releases/download/v0.11.2/planetiler.jar")
        with JAR.open("rb") as file:
            if hashlib.file_digest(file,"sha256").hexdigest()!="ef972d7ce4688c182fe05399dbebc877cb23ea38467f91454f61c9d95fb32248":
                raise RuntimeError("Unexpected Planetiler jar SHA-256")
        stage("planetiler","java","-Xmx6g","-jar",JAR,f"--osm-path={PBF}",f"--output={DIST/'dk-map.pmtiles'}",cwd=mapwork)
        shutil.rmtree(mapwork)
        JAR.unlink()
        stage("routing",PY,ROOT/"scripts/build_routing.py",PBF,DIST/"dk-routing.tar",WORK/"routing")
        shutil.rmtree(WORK/"routing")
        stage("search",PY,ROOT/"scripts/build_search.py",PBF,DIST/"dk-search.sqlite")
        shutil.copyfile(ROOT/"NOTICE.md",DIST/"NOTICE.md")
        stage("validate",PY,ROOT/"scripts/validate.py",DIST)
    finally:
        report={"stages":METRICS,"sizes_bytes":{p.name:p.stat().st_size for p in DIST.iterdir() if p.is_file()},
                "disk_sampling_note":"Filesystem usage sampled every two seconds; includes other activity on runner. Peak RSS from GNU time, not aggregate process-tree RAM."}
        (DIST/"build-metrics.json").write_text(json.dumps(report,indent=2)+"\n")
        print(json.dumps(report,indent=2))
if __name__=="__main__":
    main()
