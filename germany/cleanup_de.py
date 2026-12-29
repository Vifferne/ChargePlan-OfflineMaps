"""Keep one verified complete generation; remove superseded releases after 24h."""
import hashlib
import json
import re
from datetime import timedelta
from build_de import REGIONS, STATES, REPO, releases, release_by_tag, gh, now, date, run, verified_asset, url

def record(r, name):
    raw=gh("release","download",r["tag_name"],"--repo",REPO,"--pattern",name,"--output","-").encode("utf-8")
    sha=hashlib.sha256(raw).hexdigest()
    verified_asset(r,{"filename":name,"bytes":len(raw),"sha256":sha})
    return json.loads(raw),sha

def main():
    all_releases=releases()
    published=[r for r in all_releases if not r["draft"] and not r["prerelease"] and r.get("published_at")]
    complete=[r for r in published if re.fullmatch(r"de-all-\d+-\d+",r["tag_name"])]
    if not complete:
        print("No complete Germany generation; retain everything.")
        return
    latest=max(complete,key=lambda r:date(r["published_at"]))
    if now()-date(latest["published_at"])<timedelta(hours=24):
        print("New generation is within its 24-hour grace period.")
        return
    a=release_by_tag(latest["tag_name"])
    m,_=record(a,"manifest.json")
    gen=m["generation"]
    if m["version"]!=a["tag_name"] or a["tag_name"]!="de-all-"+gen or not re.fullmatch(r"\d+-\d+",gen):
        raise RuntimeError("Manifest generation mismatch")
    if m.get("package_type")!="aggregate" or len(m["regions"])!=16 or {i["id"] for i in m["regions"]}!=set(STATES):
        raise RuntimeError("Incomplete state registry")
    index,sha=record(a,"routing-index.json")
    if sha!=m["routing_index"]["sha256"] or index["graph_id"]!=m["graph_id"] or set(index["regions"])!=set(REGIONS):
        raise RuntimeError("Routing index mismatch")
    validation,sha=record(a,"validation.json")
    if sha!=m["validation"]["sha256"] or validation["graph_id"]!=m["graph_id"] or set(validation["single_region"])!=set(REGIONS) or len(validation["combined"])<8:
        raise RuntimeError("Missing validation")
    keep={a["tag_name"]}
    files={}
    for entry in m["regions"]+[m["compatible_dk_routing"]]:
        rid=entry["id"]
        expected=("de-dk-routing" if rid=="dk" else rid)+"-"+gen
        if entry["release_tag"]!=expected or entry["manifest_url"]!=url(expected,"manifest.json"):
            raise RuntimeError("Invalid regional release reference")
        r=release_by_tag(expected)
        if r["draft"] or r["prerelease"] or not r.get("published_at"): raise RuntimeError("Region unpublished")
        rm,sha=record(r,"manifest.json")
        if sha!=entry["manifest_sha256"] or rm["graph_id"]!=m["graph_id"] or rm["region"]["id"]!=rid:
            raise RuntimeError("Regional manifest mismatch")
        if {f["role"] for f in rm["files"]}!=({"routing"} if rid=="dk" else {"routing","map","search"}):
            raise RuntimeError("Incomplete regional files")
        for f in rm["files"]:
            host=a if f["role"]=="routing" else r
            if f["url"]!=url(host["tag_name"],f["filename"]): raise RuntimeError("Unexpected asset URL")
            verified_asset(host,f)
            files[f["url"]]=f["sha256"]
        keep.add(expected)
    if any(files.get(f["url"])!=f["sha256"] for f in m["files"]): raise RuntimeError("Aggregate asset mismatch")
    # Keep any newer/unfinished generation and every unrelated release (including DK).
    stems="|".join(re.escape(s) for s in STATES+["de-all","de-dk-routing","eu-de-sh","routing-dk"])
    for r in published:
        t=r["tag_name"]
        if t in keep or not re.fullmatch(r"(?:"+stems+r")-\d+-\d+",t): continue
        if date(r["published_at"])>=date(latest["published_at"]): continue
        print("Removing superseded verified generation release:",t,flush=True)
        run("gh","release","delete",t,"--repo",REPO,"--yes","--cleanup-tag")
    print("Retained complete German generation",gen)
if __name__=="__main__":
    main()
