import argparse
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

def sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f,"sha256").hexdigest()

def main():
    p=argparse.ArgumentParser()
    p.add_argument("--dist",type=Path,required=True)
    p.add_argument("--pbf",type=Path,required=True)
    p.add_argument("--tag",required=True)
    p.add_argument("--repo",required=True)
    a=p.parse_args()
    base=f"https://github.com/{a.repo}/releases/download/{a.tag}/"
    artifacts=[]
    for role, filename, fmt in [
        ("map","dk-map.pmtiles","pmtiles-v3"),
        ("routing","dk-routing.tar","valhalla-gph-3.9.1"),
        ("search","dk-search.sqlite","sqlite-fts5-schema-1"),
        ("notice","NOTICE.md","markdown"),
        ("metrics","build-metrics.json","json")]:
        path=a.dist/filename
        artifacts.append({"role":role,"filename":filename,"format":fmt,"bytes":path.stat().st_size,"sha256":sha(path),"url":base+filename})
    manifest={"schema_version":1,"region":{"id":"dk","name":"Denmark","country_code":"DK","bounds":[7.7,54.4,15.4,58.0]},
      "version":a.tag,"built_at":datetime.now(timezone.utc).isoformat(),
      "source":{"url":"https://download.geofabrik.de/europe/denmark-latest.osm.pbf","sha256":sha(a.pbf),"license":"ODbL-1.0"},
      "tools":{"planetiler":"0.11.2","valhalla":"3.9.1","osmium":"4.2.0"},
      "routing_coverage":"Denmark extract only: cross-border interoperability not yet validated",
      "attribution":"© OpenStreetMap contributors; Geofabrik extract; see NOTICE.md",
      "files":artifacts}
    (a.dist/"manifest.json").write_text(json.dumps(manifest,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
if __name__=="__main__":
    main()
