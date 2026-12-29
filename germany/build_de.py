"""One generation, 16 independent state packages, one coordinated DE+DK graph."""
import argparse
from collections import defaultdict
from datetime import datetime, timezone, timedelta
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
import struct
import subprocess
import sys
import tarfile
import time

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"scripts"))
from manifest import package, sha

REGIONS=json.loads((ROOT/"germany"/"regions.json").read_text())
STATES=sorted(k for k in REGIONS if k!="dk")
BASE="https://download.geofabrik.de/europe/"
WORK=ROOT/"work"
DIST=ROOT/"dist"
REPO=os.environ.get("GITHUB_REPOSITORY","Vifferne/ChargePlan-OfflineMaps")
GEN=os.environ.get("GENERATION","")
METRICS=[]
ATTRIBUTION="© OpenMapTiles © OpenStreetMap contributors; Geofabrik extracts; see NOTICE.md"
CROSS=[
    ("Agedrup–Flensburg–Hamburg–Hannover",[(55.4308,10.4731),(54.7819,9.4368),(53.5511,9.9937),(52.3759,9.7320)]),
    ("Agedrup–München",[(55.4308,10.4731),(48.1374,11.5755)]),
    ("Berlin–München",[(52.5200,13.4050),(48.1374,11.5755)]),
    ("Düsseldorf–Dresden",[(51.2277,6.7735),(51.0504,13.7373)]),
    ("Kiel–Saarbrücken",[(54.3233,10.1394),(49.2402,6.9969)]),
    ("Berlin–Potsdam",[(52.5200,13.4050),(52.3906,13.0645)]),
    ("Bremen–Oldenburg",[(53.0793,8.8017),(53.1435,8.2146)]),
    ("Flensburg–Odense",[(54.7819,9.4368),(55.4000,10.3900)]),
]
def now():
    return datetime.now(timezone.utc)
def date(s):
    return datetime.fromisoformat(s.replace("Z","+00:00"))
def tag(region):
    assert re.fullmatch(r"\d+-\d+",GEN),GEN
    return {"dk":"de-dk-routing","all":"de-all"}.get(region,region)+"-"+GEN
def url(t,filename):
    return f"https://github.com/{REPO}/releases/download/{t}/{filename}"
def write(path,obj):
    path.write_text(json.dumps(obj,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
def gh(*args):
    return subprocess.check_output(["gh",*args],text=True)
def run(*args,cwd=ROOT):
    print("+",*map(str,args),flush=True)
    t=time.monotonic()
    subprocess.run([str(x) for x in args],cwd=cwd,check=True)
    METRICS.append({"command":str(args[0]),"elapsed_s":round(time.monotonic()-t,2)})
def releases():
    return [r for p in json.loads(gh("api","--paginate","--slurp",f"repos/{REPO}/releases?per_page=100")) for r in p]
def release_by_tag(t):
    # Draft releases are visible to the workflow token.
    matches=[r for r in releases() if r["tag_name"]==t]
    if len(matches)!=1: raise RuntimeError("Missing or duplicate release "+t)
    r=matches[0]
    r["assets"]=[a for page in json.loads(gh("api","--paginate","--slurp",f"repos/{REPO}/releases/{r['id']}/assets?per_page=100")) for a in page]
    return r
def ensure_draft(t):
    if not release_by_tag(t).get("draft"):
        raise RuntimeError("Refusing to overwrite published release "+t)
def upload(t,*paths):
    ensure_draft(t)
    for p in paths:
        run("gh","release","upload",t,str(p),"--repo",REPO,"--clobber")
def get_json(t,name):
    return json.loads(gh("release","download",t,"--repo",REPO,"--pattern",name,"--output","-"))
def asset_record(p,t,role,fmt):
    return {"role":role,"filename":p.name,"format":fmt,"bytes":p.stat().st_size,"sha256":sha(p),
            "compression":"none","installed_filename":p.name,"installed_bytes":p.stat().st_size,"installed_sha256":sha(p),"url":url(t,p.name)}
def verified_asset(release,file):
    assets={a["name"]:a for a in release["assets"] if a.get("state")=="uploaded" and a.get("size",0)>0}
    a=assets.get(file["filename"])
    if not a or a["size"]!=file["bytes"] or a.get("digest")!="sha256:"+file["sha256"]:
        raise RuntimeError(f"Asset verification failed: {release['tag_name']}/{file['filename']}")
def prepare():
    global GEN
    GEN=os.environ["GITHUB_RUN_ID"]+"-"+os.environ["GITHUB_RUN_ATTEMPT"]
    event=os.environ["GITHUB_EVENT_NAME"]
    current=releases()
    complete=[r for r in current if re.fullmatch(r"de-all-\d+-\d+",r["tag_name"]) and not r["draft"] and not r["prerelease"] and r["published_at"]]
    due=event!="schedule" or not complete or now()-max(date(r["published_at"]) for r in complete)>=timedelta(days=14)
    with open(os.environ["GITHUB_OUTPUT"],"a") as out:
        print("due="+str(due).lower(),file=out)
        print("generation="+GEN,file=out)
        print("matrix="+json.dumps(STATES,separators=(",",":")),file=out)
    if not due: return
    existing={r["tag_name"]:r for r in current}
    for reg in STATES+["dk","all"]:
        t=tag(reg)
        if t in existing:
            if not existing[t]["draft"]: raise RuntimeError("Generation already published "+t)
            continue
        name="Deutschland – alle 16 Bundesländer" if reg=="all" else ("Danmark – kompatible rutedata" if reg=="dk" else REGIONS[reg]["name"]+" – Offline Maps")
        run("gh","release","create",t,"--repo",REPO,"--target",os.environ["GITHUB_SHA"],"--draft","--latest=false","--title",name+" "+GEN,"--notes","Validated regional offline data. The all-Germany manifest is published last and identifies the complete compatible generation.")

def download(url_,p):
    run("curl","--fail","--location","--retry","8","--retry-all-errors","--connect-timeout","40","--retry-max-time","1200","--output",p,url_)
def snapshot(p):
    v=subprocess.check_output(["osmium","fileinfo","-g","header.option.osmosis_replication_timestamp",str(p)],text=True).strip()
    if not v: raise RuntimeError("OSM source timestamp missing")
    date(v)
    return v
def source(reg):
    return BASE+("denmark-latest.osm.pbf" if reg=="dk" else "germany/"+REGIONS[reg]["slug"]+"-latest.osm.pbf")
def clean_dirs():
    WORK.mkdir(exist_ok=False)
    DIST.mkdir(exist_ok=False)
def compressed(p,folder,t,role,fmt):
    result=package(p,folder)
    return {"role":role,"format":fmt,**result,"url":url(t,result["filename"])}
def map_check(p):
    with p.open("rb") as f:
        h=f.read(127)
        if len(h)!=127 or h[:8]!=b"PMTiles\x03": raise RuntimeError("Invalid PMTiles v3")
        sect=struct.unpack_from("<8Q",h,8)
        f.seek(0,2); size=f.tell()
        if not sect[1] or not sect[7] or any(a+b>size for a,b in zip(sect[::2],sect[1::2])):
            raise RuntimeError("Invalid PMTiles sections")
def search_check(p,city):
    db=sqlite3.connect(f"file:{p.resolve()}?mode=ro",uri=True)
    try:
        if db.execute("PRAGMA integrity_check").fetchone()[0]!="ok" or db.execute("PRAGMA foreign_key_check").fetchone():
            raise RuntimeError("Search database integrity")
        counts=dict(db.execute("SELECT kind,COUNT(*) FROM features GROUP BY kind"))
        if counts.get("locality",0)<1 or any(counts.get(k,0)<10 for k in ("address","street","poi")):
            raise RuntimeError("Missing search categories "+str(counts))
        query='"'+city+'"'
        if not db.execute("SELECT rowid FROM search WHERE search MATCH ? LIMIT 1",(query,)).fetchone():
            raise RuntimeError("Missing city exact search "+city)
        if not db.execute("SELECT f.id FROM fuzzy JOIN features f ON f.text_id=fuzzy.rowid WHERE fuzzy MATCH ? LIMIT 1",('"'+city[:3]+'"',)).fetchone():
            raise RuntimeError("Missing fuzzy city search "+city)
        count=db.execute("SELECT count(*) FROM features").fetchone()[0]
        if db.execute("SELECT count(*) FROM geo").fetchone()[0]!=count or db.execute("SELECT count(*) FROM feature_core").fetchone()[0]!=count:
            raise RuntimeError("Lost index rows")
        return counts
    finally:
        db.close()

def build_state(reg):
    assert reg in STATES
    clean_dirs()
    t=tag(reg); cfg=REGIONS[reg]
    pbf=WORK/(reg+".osm.pbf")
    download(source(reg),pbf)
    metadata={"url":source(reg),"sha256":sha(pbf),"snapshot":snapshot(pbf)}
    jar=WORK/"planetiler.jar"
    download("https://github.com/onthegomap/planetiler/releases/download/v0.11.2/planetiler.jar",jar)
    if sha(jar)!="ef972d7ce4688c182fe05399dbebc877cb23ea38467f91454f61c9d95fb32248":
        raise RuntimeError("Unexpected Planetiler jar SHA-256")
    mapwork=WORK/"mapwork"; mapwork.mkdir()
    m=DIST/(reg+"-map.pmtiles"); db=DIST/(reg+"-search.sqlite")
    run("java","-Xmx8g","-jar",jar,f"--osm-path={pbf}",f"--output={m}",cwd=mapwork)
    shutil.rmtree(mapwork); jar.unlink()
    run(sys.executable,ROOT/"scripts"/"build_search.py",pbf,db)
    map_check(m)
    counts=search_check(db,cfg["city"])
    pack=DIST/"publish"; pack.mkdir()
    files=[compressed(m,pack,t,"map","pmtiles-v3"),compressed(db,pack,t,"search","sqlite-fts5-schema-2")]
    component={"region":reg,"generation":GEN,"source":metadata,"feature_counts":counts,"files":files,"metrics":METRICS}
    write(pack/"map-search.json",component)
    upload(t,*(pack/f["filename"] for f in files),pack/"map-search.json")
    print("State map/search validated",reg,counts,flush=True)

def get_polygon(reg):
    from shapely.geometry import Polygon
    from shapely.ops import unary_union
    cfg=REGIONS[reg]
    u=BASE+("denmark.poly" if reg=="dk" else "germany/"+cfg["slug"]+".poly")
    p=WORK/(reg+".poly"); download(u,p)
    lines=p.read_text().splitlines(); outer=[]; holes=[]; points=None; hole=False
    for line in lines[1:]:
        line=line.strip()
        if not line: continue
        if line=="END":
            if points is None: break
            if len(points)<3: raise RuntimeError("Invalid .poly ring")
            (holes if hole else outer).append(Polygon(points))
            points=None
        elif points is None:
            hole=line.startswith("!"); points=[]
        else:
            x,y=map(float,line.split())
            points.append((x,y))
    if not outer: raise RuntimeError("Missing region geometry "+reg)
    poly=unary_union([x.buffer(0) for x in outer])
    for h in holes: poly=poly.difference(h.buffer(0))
    if poly.is_empty or not poly.is_valid: raise RuntimeError("Invalid region geometry "+reg)
    return poly

def tile_bbox(path):
    parts=path.parts
    level=int(parts[0])
    size={0:4.,1:1.,2:.25}[level]
    number=int("".join(parts[1:])[:-4]); cols=int(360/size)
    x=-180+(number%cols)*size; y=-90+(number//cols)*size
    if number<0 or y>=90: raise RuntimeError("Invalid tile id "+str(path))
    return (x,y,x+size,y+size)

def assign_tiles(tiles,polys):
    from shapely.geometry import box
    buffered={k:v.buffer(.25) for k,v in polys.items()}
    groups=defaultdict(list); hashes={}; memberships={}
    for p in sorted(tiles.rglob("*.gph")):
        name=p.relative_to(tiles); cell=box(*tile_bbox(name)); key=name.as_posix()
        members=tuple(sorted(k for k,poly in buffered.items() if poly.intersects(cell)))
        if not members:
            # Complete-way/ferry edges can extend beyond extract polygons.
            members=(min(polys,key=lambda k:polys[k].distance(cell)),)
        groups[members].append(p); hashes[key]=sha(p); memberships[key]=members
    if not hashes or set().union(*(set(k) for k in groups))!=set(REGIONS):
        raise RuntimeError("Graph not covering all requested regions")
    graph_id=hashlib.sha256(json.dumps(hashes,sort_keys=True,separators=(",",":")).encode()).hexdigest()
    return groups,hashes,memberships,graph_id

def distance(a,b):
    # Haversine in km, only used for broad sanity checks.
    la,lo,lb,lp=map(math.radians,(*a,*b))
    h=math.sin((lb-la)/2)**2+math.cos(la)*math.cos(lb)*math.sin((lp-lo)/2)**2
    return 6371*2*math.asin(math.sqrt(min(1,h)))
def route_test(tiles,tests):
    from valhalla import Actor,get_config
    config=get_config(tile_dir=str(tiles.resolve()),tile_extract="")
    config["mjolnir"]["tile_url"]=""
    config["mjolnir"]["max_cache_size"]=250000000
    actor=Actor(config); results=[]
    for name,points in tests:
        reply=actor.route({"locations":[{"lat":lat,"lon":lon,"type":"break"} for lat,lon in points],
                           "costing":"auto","language":"da-DK","units":"kilometers"})
        if isinstance(reply,str): reply=json.loads(reply)
        trip=reply["trip"]; km=trip["summary"]["length"]
        straight=sum(distance(a,b) for a,b in zip(points,points[1:]))
        if not max(.1,straight*.8)<=km<=straight*3+30 or len(trip["legs"])!=len(points)-1 or any(not leg.get("maneuvers") for leg in trip["legs"]):
            raise RuntimeError("Invalid route "+name+": "+str(km))
        result={"name":name,"distance_km":km,"legs":len(trip["legs"]),"maneuvers":sum(len(l["maneuvers"]) for l in trip["legs"])}
        results.append(result); print(json.dumps(result),flush=True)
    return results

def create_chunks(tiles,groups,hashes,memberships,graph_id,folder,release):
    # Each tile is in exactly one transport part. Shared parts are referenced
    # by every relevant regional manifest but downloaded only once per device.
    chunks=[]; by_region={k:[] for k in REGIONS}; tile_part={}
    for members,paths in sorted(groups.items()):
        batch=[]; length=0; batches=[]
        for p in paths:
            n=p.stat().st_size+1024
            if batch and length+n>1400*1024**2:
                batches.append(batch); batch=[]; length=0
            batch.append(p); length+=n
        if batch: batches.append(batch)
        for group in batches:
            key=hashlib.sha256(("\n".join(p.relative_to(tiles).as_posix() for p in group)).encode()).hexdigest()[:20]
            raw=DIST/("routing-"+key+".tar")
            with tarfile.open(raw,"w",format=tarfile.PAX_FORMAT) as tar:
                for p in group: tar.add(p,arcname=p.relative_to(tiles).as_posix(),recursive=False)
            with tarfile.open(raw,"r:") as tar:
                names=set()
                for member in tar:
                    if not member.isfile() or member.name not in hashes or member.name in names:
                        raise RuntimeError("Invalid routing tar member")
                    with tar.extractfile(member) as f:
                        if hashlib.file_digest(f,"sha256").hexdigest()!=hashes[member.name]:
                            raise RuntimeError("Routing tar checksum mismatch")
                    names.add(member.name)
                if names!={p.relative_to(tiles).as_posix() for p in group}: raise RuntimeError("Missing routing tile")
            item=compressed(raw,folder,release,"routing","valhalla-gph-directory-3.9.1")
            item.update(regions=list(members),graph_id=graph_id,tile_count=len(group))
            for p in group:
                name=p.relative_to(tiles).as_posix()
                if name in tile_part: raise RuntimeError("Duplicate routing tile")
                tile_part[name]=item["filename"]
            for k in members: by_region[k].append(item["filename"])
            chunks.append(item); raw.unlink()
            upload(release,folder/item["filename"])
            (folder/item["filename"]).unlink()
    if set(tile_part)!=set(hashes): raise RuntimeError("Incomplete partition")
    return {"schema_version":1,"graph_id":graph_id,"regions":by_region,"parts":chunks,
            "tiles":{k:{"sha256":hashes[k],"part":tile_part[k],"regions":list(memberships[k])} for k in sorted(hashes)}}

def build_routing():
    clean_dirs(); release=tag("all")
    from valhalla import get_config
    sources=[]
    for k,u in [("de",BASE+"germany-latest.osm.pbf"),("dk",source("dk"))]:
        p=WORK/(k+".osm.pbf"); download(u,p)
        sources.append({"region":k,"url":u,"sha256":sha(p),"snapshot":snapshot(p)})
    if len({s["snapshot"] for s in sources})!=1: raise RuntimeError("Countries from different OSM snapshots")
    combined=WORK/"de-dk.osm.pbf"
    run("osmium","merge",WORK/"de.osm.pbf",WORK/"dk.osm.pbf","-o",combined)
    info=json.loads(subprocess.check_output(["osmium","fileinfo","-e","-j",str(combined)],text=True))["data"]
    if info["objects_ordered"] is not True or info.get("multiple_versions") is not False:
        raise RuntimeError("Merged OSM graph input not ordered/unique")
    merged_sha=sha(combined)
    (WORK/"de.osm.pbf").unlink(); (WORK/"dk.osm.pbf").unlink()
    tiles=WORK/"tiles"; tiles.mkdir()
    cfg=get_config(tile_dir=str(tiles.resolve()),tile_extract="")
    cfg["mjolnir"]["admin"]=str((WORK/"admins.sqlite").resolve())
    cfg["mjolnir"]["concurrency"]=2
    cfg["mjolnir"]["max_cache_size"]=500000000
    cfg["mjolnir"]["tile_url"]=""
    conf=WORK/"valhalla.json"; write(conf,cfg)
    run(sys.executable,"-m","valhalla","valhalla_build_admins","-c",conf,combined)
    run(sys.executable,"-m","valhalla","valhalla_build_tiles","-c",conf,combined)
    combined.unlink()
    polys={k:get_polygon(k) for k in REGIONS}
    groups,hashes,membership,graph_id=assign_tiles(tiles,polys)
    report={"single_region":{},"combined":route_test(tiles,CROSS),"graph_id":graph_id}
    for reg in REGIONS:
        local=WORK/"test-region"; local.mkdir()
        for members,paths in groups.items():
            if reg not in members: continue
            for p in paths:
                to=local/p.relative_to(tiles); to.parent.mkdir(parents=True,exist_ok=True); os.link(p,to)
        report["single_region"][reg]=route_test(local,[(REGIONS[reg]["name"],REGIONS[reg]["route"])])
        shutil.rmtree(local)
    folder=DIST/"publish"; folder.mkdir()
    index=create_chunks(tiles,groups,hashes,membership,graph_id,folder,release)
    index.update(source={"sources":sources,"graph_input_sha256":merged_sha,"snapshot":sources[0]["snapshot"]},
                 validation=report)
    write(folder/"routing-index.json",index); write(folder/"validation.json",report)
    upload(release,folder/"routing-index.json",folder/"validation.json")
    print("All routing validated",len(hashes),"tiles",len(index["parts"]),"unique chunks",flush=True)

def publish():
    DIST.mkdir(exist_ok=True)
    alltag=tag("all"); allrelease=release_by_tag(alltag)
    index=get_json(alltag,"routing-index.json")
    if set(index["regions"])!=set(REGIONS) or set(index["validation"]["single_region"])!=set(REGIONS):
        raise RuntimeError("Graph not tested in every region")
    graph=index["graph_id"]
    parts={p["filename"]:p for p in index["parts"]}
    for p in parts.values(): verified_asset(allrelease,p)
    # Verify routing index and test report against uploaded bytes; fetch
    # manifests as raw exact text so their advertised SHA is not reserialized.
    for name in ("routing-index.json","validation.json"):
        raw=gh("release","download",alltag,"--repo",REPO,"--pattern",name,"--output","-")
        p=DIST/name; p.write_text(raw,encoding="utf-8")
        verified_asset(allrelease,asset_record(p,alltag,"metadata","json"))
    index_asset=asset_record(DIST/"routing-index.json",alltag,"routing_index","json")
    validation_asset=asset_record(DIST/"validation.json",alltag,"validation","json")
    regional=[]; all_files={}
    for reg in STATES+["dk"]:
        t=tag(reg); r=release_by_tag(t); files=[]
        meta={}
        if reg!="dk":
            meta=get_json(t,"map-search.json")
            if meta["region"]!=reg or meta["generation"]!=GEN or {f["role"] for f in meta["files"]}!={"map","search"}:
                raise RuntimeError("State component mismatch "+reg)
            for f in meta["files"]: verified_asset(r,f)
            files.extend(meta["files"])
        routing=[parts[x] for x in index["regions"][reg]]
        if not routing or any(reg not in f["regions"] or f["graph_id"]!=graph for f in routing):
            raise RuntimeError("Missing regional routing "+reg)
        files.extend(routing)
        total=sum(f["bytes"] for f in files); installed=sum(f["installed_bytes"] for f in files)
        m={"schema_version":3,"region":{"id":reg,"name":REGIONS[reg]["name"],"country_code":"DK" if reg=="dk" else "DE","bounds":REGIONS[reg]["bounds"]},
            "version":t,"generation":GEN,"graph_id":graph,"built_at":now().isoformat(),
            "source":meta.get("source",index["source"]),"routing_source":index["source"],
            "routing_coverage":{"compatible_regions":list(REGIONS),"graph":"coordinated-shared-chunks","aggregate_manifest":url(alltag,"manifest.json"),"index":index_asset},
            "validation":index["validation"]["single_region"][reg],"feature_counts":meta.get("feature_counts",{}),
            "files":files,"download_bytes":total,"installed_bytes":installed,"attribution":ATTRIBUTION}
        if REGIONS[reg].get("map_search_covered_by"): m["map_search_covered_by"]=REGIONS[reg]["map_search_covered_by"]
        folder=DIST/reg; folder.mkdir(exist_ok=True)
        p=folder/"manifest.json"; write(p,m)
        notice=ROOT/"NOTICE.md"
        upload(t,p,notice)
        verified_asset(release_by_tag(t),asset_record(p,t,"manifest","json"))
        regional.append({"id":reg,"name":REGIONS[reg]["name"],"manifest_url":url(t,"manifest.json"),"manifest_sha256":sha(p),
                         "release_tag":t,"download_bytes":total,"installed_bytes":installed,
                         **({"map_search_covered_by":m["map_search_covered_by"]} if "map_search_covered_by" in m else {})})
        if reg!="dk":
            for f in files:
                # A complete Germany install uses the larger parent extract for
                # Berlin/Bremen, while individual city-state downloads remain available.
                if f["role"]!="routing" and m.get("map_search_covered_by"): continue
                all_files[f["url"]]=f
    # All 16 public state manifests and the compatible Denmark routing upgrade.
    full=list(all_files.values())
    manifest={"schema_version":3,"region":{"id":"de","name":"Deutschland","country_code":"DE","bounds":[5.8,47.2,15.1,55.15]},
        "version":alltag,"generation":GEN,"built_at":now().isoformat(),"graph_id":graph,
        "package_type":"aggregate","regions":[r for r in regional if r["id"]!="dk"],
        "compatible_dk_routing":next(r for r in regional if r["id"]=="dk"),
        "routing_index":index_asset,"validation":validation_asset,"source":index["source"],
        "files":full,"download_bytes":sum(f["bytes"] for f in full),"installed_bytes":sum(f["installed_bytes"] for f in full),
        "attribution":ATTRIBUTION,"download_plan":"Deduplicate by immutable URL and SHA-256; Berlin and Bremen map/search are already included in their parent extracts."}
    p=DIST/"manifest.json"; write(p,manifest); upload(alltag,p,ROOT/"NOTICE.md")
    verified_asset(release_by_tag(alltag),asset_record(p,alltag,"manifest","json"))
    # Re-check all manifests, publish the aggregate last. Only the complete
    # aggregate is a discovery marker; incomplete generations are not selectable.
    for r in regional:
        run("gh","release","edit",r["release_tag"],"--repo",REPO,"--draft=false","--latest=false")
    run("gh","release","edit",alltag,"--repo",REPO,"--draft=false","--latest=false")
    print("COMPLETE Germany",GEN,"download/installed",manifest["download_bytes"],manifest["installed_bytes"],flush=True)

if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("mode",choices=("prepare","state","routing","publish"))
    p.add_argument("region",nargs="?")
    a=p.parse_args()
    if a.mode=="prepare": prepare()
    elif a.mode=="state": build_state(a.region)
    elif a.mode=="routing": build_routing()
    else: publish()
