"""Schleswig-Holstein pilot; a single coordinated DK+DE-SH routing graph."""
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import struct
import subprocess
import sys
import tarfile
import time

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"scripts"))
from build import stage, WORK, DIST, METRICS
from manifest import package, sha

REGION="de-sh"
BASE="https://download.geofabrik.de/europe/"
SOURCES={
    "dk":BASE+"denmark-latest.osm.pbf",
    "de-sh":BASE+"germany/schleswig-holstein-latest.osm.pbf",
}
MAP="de-sh-map.pmtiles"
SEARCH="de-sh-search.sqlite"
ROUTING="dk-de-sh-graph.tar"
DK_ROUTING="dk-routing-tiles.tar"
SH_ROUTING="de-sh-routing-tiles.tar"
BOUNDS={"dk":(7.7,54.4,15.4,58.0),"de-sh":(7.8,53.35,11.4,55.15)}
ROUTES=[
    ("Agedrup to Flensburg",[(55.4308,10.4731),(54.7819,9.4368)],100,350),
    ("Flensburg to Odense",[(54.7819,9.4368),(55.4000,10.3900)],100,350),
    ("Agedrup to Flensburg via Kolding and Padborg",[(55.4308,10.4731),(55.4904,9.4722),(54.8263,9.3620),(54.7819,9.4368)],100,400),
    ("Flensburg to Kiel",[(54.7819,9.4368),(54.3233,10.1394)],40,170),
]
def value(pbf,key,extended=False):
    return subprocess.check_output(["osmium","fileinfo",*(["-e"] if extended else []),"-g",key,str(pbf)],text=True).strip()

def validate_pbf(pbf):
    data=json.loads(subprocess.check_output(["osmium","fileinfo","-e","-j",str(pbf)],text=True))["data"]
    if data["objects_ordered"] is not True or data.get("multiple_versions") is not False:
        raise RuntimeError("OSM input is unordered or contains multiple object versions: "+str(pbf))
    if data["count"]["nodes"]<100000 or data["count"]["ways"]<10000:
        raise RuntimeError("Incomplete OSM input: "+str(pbf))

def download():
    entries=[]
    for region,url in SOURCES.items():
        pbf=WORK/(region+".osm.pbf")
        stage("download_"+region,"curl","--fail","--location","--retry","8","--retry-all-errors",
              "--connect-timeout","40","--retry-max-time","600","--output",pbf,url)
        stamp=value(pbf,"header.option.osmosis_replication_timestamp")
        # Must have an identical source snapshot before merging non-history extracts.
        if not stamp:
            raise RuntimeError("Missing OSM snapshot timestamp for "+region)
        datetime.fromisoformat(stamp.replace("Z","+00:00"))
        entries.append({"region":region,"url":url,"sha256":sha(pbf),"snapshot":stamp})
    if len({x["snapshot"] for x in entries})!=1:
        raise RuntimeError("Different OSM snapshot timestamps: "+str(entries))
    combined=WORK/"dk-de-sh.osm.pbf"
    stage("merge_snapshots","osmium","merge",WORK/"dk.osm.pbf",WORK/"de-sh.osm.pbf","-o",combined)
    stage("validate_merged_snapshot",sys.executable,__file__,"validate-pbf",combined)
    return entries,combined

def validate_routes(tile_dir,routes):
    from valhalla import Actor,get_config
    info=[]
    # No tiles, remote endpoint or external route provider: read the exported graph only.
    cfg=get_config(tile_dir=str(tile_dir.resolve()),tile_extract="")
    cfg["mjolnir"]["tile_url"]=""
    actor=Actor(cfg)
    for name,points,min_km,max_km in routes:
        route=actor.route({"locations":[{"lat":lat,"lon":lon,"type":"break"} for lat,lon in points],
                           "costing":"auto","language":"da-DK","units":"kilometers"})
        if isinstance(route,str):
            route=json.loads(route)
        trip=route["trip"]
        km=trip["summary"]["length"]
        if not min_km<=km<=max_km or len(trip["legs"])!=len(points)-1:
            raise RuntimeError(f"Invalid offline route {name}: {km} km")
        if any(not leg.get("maneuvers") for leg in trip["legs"]):
            raise RuntimeError("Missing maneuvers: "+name)
        info.append({"name":name,"distance_km":km,"legs":len(trip["legs"]),
                     "maneuvers":sum(len(leg["maneuvers"]) for leg in trip["legs"])})
        print(json.dumps(info[-1]),flush=True)
    return info

def tile_bbox(path):
    parts=path.parts
    level=int(parts[0])
    size={0:4.0,1:1.0,2:0.25}[level]
    number=int("".join(parts[1:])[:-4])
    cols=int(360/size)
    x=-180+(number%cols)*size; y=-90+(number//cols)*size
    if number<0 or y>=90:
        raise RuntimeError("Bad Valhalla tile ID "+str(path))
    return (x,y,x+size,y+size)

def overlaps(a,b):
    # Small margin for road geometries which extend beyond the extract boundary.
    pad=.25
    return a[0]<=b[2]+pad and a[2]>=b[0]-pad and a[1]<=b[3]+pad and a[3]>=b[1]-pad

def split_graph():
    # Keep tiles from a single graph generation. Shared tiles are identical.
    # This intentionally stores shared boundary tiles in both standalone packs.
    source=WORK/"routing"/"tiles"
    manifest={"dk":{},"de-sh":{}}
    union=WORK/"union-tiles"
    for path in sorted(source.rglob("*.gph")):
        name=path.relative_to(source)
        bbox=tile_bbox(name)
        regions=[key for key,box in BOUNDS.items() if overlaps(bbox,box)]
        if not regions: regions=list(BOUNDS)
        digest=sha(path)
        for key in regions:
            dest=WORK/(key+"-tiles")/name
            dest.parent.mkdir(parents=True,exist_ok=True)
            os.link(path,dest)
            manifest[key][name.as_posix()]=digest
        dest=union/name
        dest.parent.mkdir(parents=True,exist_ok=True)
        os.link(path,dest)
    if not all(manifest.values()):
        raise RuntimeError("Empty regional graph partition")
    for key,filename in [("dk",DK_ROUTING),("de-sh",SH_ROUTING)]:
        with tarfile.open(DIST/filename,"w") as archive:
            for name in sorted(manifest[key]):
                archive.add(WORK/(key+"-tiles")/name,arcname=name,recursive=False)
        # Verify the archive actually restores every expected graph tile.
        installed=WORK/("installed-"+key)
        installed.mkdir()
        with tarfile.open(DIST/filename,"r:") as archive:
            archive.extractall(installed,filter="data")
        for name,digest in manifest[key].items():
            if sha(installed/name)!=digest:
                raise RuntimeError("Regional tile checksum mismatch")
    # Construct the exact union that the future app will use; reject unequal
    # duplicates and missing files instead of silently overwriting.
    app=WORK/"installed-union"; app.mkdir()
    for key in BOUNDS:
        for name,digest in manifest[key].items():
            dest=app/name
            if dest.exists():
                if sha(dest)!=digest: raise RuntimeError("Conflicting shared graph tiles")
            else:
                dest.parent.mkdir(parents=True,exist_ok=True)
                os.link(WORK/("installed-"+key)/name,dest)
    if set(x.relative_to(app).as_posix() for x in app.rglob("*.gph"))!=set(x.relative_to(union).as_posix() for x in union.rglob("*.gph")):
        raise RuntimeError("Regional union is missing graph tiles")
    graph_id=hashlib.sha256(json.dumps(manifest,sort_keys=True,separators=(",",":")).encode()).hexdigest()
    report={"graph_id":graph_id,"regions":list(BOUNDS),"tile_count":{k:len(v) for k,v in manifest.items()},
            "shared_tiles":len(set(manifest["dk"])&set(manifest["de-sh"])),
            "tile_sha256":manifest}
    (DIST/"routing-index.json").write_text(json.dumps(report,separators=(",",":"))+"\n")
    print("Graph compatibility",graph_id,report["tile_count"],"shared",report["shared_tiles"],flush=True)

def validate():
    with (DIST/MAP).open("rb") as f:
        h=f.read(127)
        if len(h)!=127 or h[:8]!=b"PMTiles\x03":
            raise RuntimeError("Not PMTiles v3")
        sections=struct.unpack_from("<8Q",h,8)
        f.seek(0,2); size=f.tell()
        if not sections[1] or not sections[7] or any(a+b>size for a,b in zip(sections[::2],sections[1::2])):
            raise RuntimeError("Invalid PMTiles sections")
    with tarfile.open(DIST/ROUTING,"r:") as t:
        tiles=sum(1 for i in t if i.isfile() and i.name.endswith(".gph") and i.size>0)
        if tiles<100:
            raise RuntimeError("Insufficient routing tiles")
    db=sqlite3.connect(f"file:{(DIST/SEARCH).resolve()}?mode=ro",uri=True)
    try:
        if db.execute("PRAGMA integrity_check").fetchone()[0]!="ok" or db.execute("PRAGMA foreign_key_check").fetchone():
            raise RuntimeError("Search database integrity failed")
        counts=dict(db.execute("SELECT kind,COUNT(*) FROM features GROUP BY kind"))
        for k in ("address","street","poi","locality"):
            if counts.get(k,0)<100:
                raise RuntimeError("Missing "+k)
        for q in ('"Flensburg"','"Kiel"'):
            if not db.execute("SELECT rowid FROM search WHERE search MATCH ? LIMIT 1",(q,)).fetchone():
                raise RuntimeError("Missing city search: "+q)
        if not db.execute("SELECT f.id FROM fuzzy JOIN features f ON f.text_id=fuzzy.rowid WHERE fuzzy MATCH ? LIMIT 1",('"Flens"',)).fetchone():
            raise RuntimeError("Missing fuzzy search")
        count=db.execute("SELECT count(*) FROM features").fetchone()[0]
        if db.execute("SELECT count(*) FROM geo").fetchone()[0]!=count or db.execute("SELECT count(*) FROM feature_core").fetchone()[0]!=count:
            raise RuntimeError("Lost index rows")
    finally:
        db.close()
    report={"feature_counts":counts,"routing_tiles":tiles,
            "dk_standalone":validate_routes(WORK/"installed-dk",[("Odense to Middelfart",[(55.4000,10.3900),(55.4973,9.7442)],20,100)]),
            "de_sh_standalone":validate_routes(WORK/"installed-de-sh",[ROUTES[-1]]),
            "combined_routes":validate_routes(WORK/"installed-union",ROUTES)}
    print(json.dumps(report,indent=2),flush=True)
    (DIST/"validation.json").write_text(json.dumps(report,indent=2)+"\n")

def build():
    if WORK.exists() or DIST.exists():
        raise SystemExit("Require clean work/ and dist/")
    WORK.mkdir(); DIST.mkdir()
    mapwork=WORK/"mapwork"; mapwork.mkdir()
    try:
        sources,combined=download()
        metadata={"sources":sources,"graph_input_sha256":sha(combined),"snapshot":sources[0]["snapshot"]}
        (DIST/"sources.json").write_text(json.dumps(metadata,indent=2)+"\n")
        jar=WORK/"planetiler.jar"
        stage("download_planetiler","curl","--fail","--location","--retry","5","--retry-all-errors",
              "--output",jar,"https://github.com/onthegomap/planetiler/releases/download/v0.11.2/planetiler.jar")
        if sha(jar)!="ef972d7ce4688c182fe05399dbebc877cb23ea38467f91454f61c9d95fb32248":
            raise RuntimeError("Unexpected Planetiler jar SHA-256")
        state=WORK/"de-sh.osm.pbf"
        stage("planetiler", "java","-Xmx6g","-jar",jar,f"--osm-path={state}",f"--output={DIST/MAP}",cwd=mapwork)
        shutil.rmtree(mapwork); jar.unlink()
        stage("routing",sys.executable,ROOT/"scripts/build_routing.py",combined,DIST/ROUTING,WORK/"routing")
        stage("split_graph",sys.executable,__file__,"split")
        shutil.rmtree(WORK/"routing")
        stage("search",sys.executable,ROOT/"scripts/build_search.py",state,DIST/SEARCH)
        shutil.copyfile(ROOT/"NOTICE.md",DIST/"NOTICE.md")
        stage("validate",sys.executable,__file__,"validate")
    finally:
        metrics={"stages":METRICS,"sizes_bytes":{p.name:p.stat().st_size for p in DIST.iterdir() if p.is_file()}}
        (DIST/"build-metrics.json").write_text(json.dumps(metrics,indent=2)+"\n")

def publish():
    target=DIST/"publish"; target.mkdir()
    graph=json.loads((DIST/"routing-index.json").read_text())
    tag=os.environ["REGION_TAG"]; repo=os.environ["GITHUB_REPOSITORY"]
    dk_tag=os.environ["DK_ROUTING_TAG"]
    metrics=json.loads((DIST/"build-metrics.json").read_text())
    sources=json.loads((DIST/"sources.json").read_text())
    zstd_version=subprocess.check_output(["zstd","--version"],text=True).strip()
    def release(region,release_tag,inputs,extra):
        folder=target/region; folder.mkdir()
        base=f"https://github.com/{repo}/releases/download/{release_tag}/"
        files=[]
        for role,filename,fmt in inputs:
            result=package(DIST/filename,folder)
            files.append({"role":role,"format":fmt,**result,"url":base+result["filename"],"coverage":[region]})
        downloads=sum(a["bytes"] for a in files); installed=sum(a["installed_bytes"] for a in files)
        report={**metrics,"transport":files.copy(),"download_bytes":downloads,"installed_bytes":installed,"zstd_version":zstd_version}
        (folder/"build-metrics.json").write_text(json.dumps(report,indent=2)+"\n")
        for role,filename,fmt in [("notice","NOTICE.md","markdown"),("metrics","build-metrics.json","json"),("validation","validation.json","json"),("sources","sources.json","json"),("routing_index","routing-index.json","json")]:
            p=folder/filename
            if not p.exists(): shutil.copyfile(DIST/filename,p)
            length=p.stat().st_size; checksum=sha(p)
            files.append({"role":role,"filename":filename,"format":fmt,"bytes":length,"sha256":checksum,
                          "compression":"none","installed_filename":filename,"installed_bytes":length,
                          "installed_sha256":checksum,"url":base+filename})
        manifest={"schema_version":2,"region":{"id":region,"name":"Schleswig-Holstein" if region=="de-sh" else "Denmark (coordinated routing update)",
                    "country_code":"DE" if region=="de-sh" else "DK","bounds":BOUNDS[region]},
                  "version":release_tag,"built_at":datetime.now(timezone.utc).isoformat(),
                  "source":sources,"graph_id":graph["graph_id"],
                  "tools":{"planetiler":"0.11.2","valhalla":"3.9.1","osmium_python":"4.2.0","zstd":zstd_version},
                  "download_bytes":downloads,"installed_bytes":installed,
                  "routing_coverage":{"region":region,"compatible_regions":["dk","de-sh"],
                    "graph":"coordinated-partition","archive_format":"valhalla-gph-directory-tar",
                    "installation":"Extract graph tiles to a new directory. Union only matching graph_id; verify equal SHA-256 for shared tiles. Never mix with legacy extracts.",
                    "companion_manifest":extra},
                  "attribution":"© OpenMapTiles © OpenStreetMap contributors; Geofabrik extracts; see NOTICE.md","files":files}
        (folder/"manifest.json").write_text(json.dumps(manifest,ensure_ascii=False,indent=2)+"\n")
        print(region,"download/installed bytes:",downloads,installed,flush=True)
    release("de-sh",tag,[("map",MAP,"pmtiles-v3"),("search",SEARCH,"sqlite-fts5-schema-2"),("routing",SH_ROUTING,"valhalla-gph-directory-3.9.1")],
            f"https://github.com/{repo}/releases/download/{dk_tag}/manifest.json")
    release("dk",dk_tag,[("routing",DK_ROUTING,"valhalla-gph-directory-3.9.1")],
            f"https://github.com/{repo}/releases/download/{tag}/manifest.json")
if __name__=="__main__":
    mode=sys.argv[1]
    if mode=="build": build()
    elif mode=="validate": validate()
    elif mode=="split": split_graph()
    elif mode=="validate-pbf": validate_pbf(Path(sys.argv[2]))
    elif mode=="publish": publish()
    else: raise SystemExit("Unknown mode")
