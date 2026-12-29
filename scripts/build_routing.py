"""Produce a version-pinned Valhalla graph and validate routes from its tar alone."""
import argparse
import json
import subprocess
import sys
from pathlib import Path
from valhalla import Actor, get_config

def run(*args):
    print("+",*map(str,args),flush=True)
    subprocess.run([str(x) for x in args],check=True)

def main():
    p=argparse.ArgumentParser()
    p.add_argument("pbf",type=Path)
    p.add_argument("output",type=Path)
    p.add_argument("work",type=Path)
    a=p.parse_args()
    a.work.mkdir(parents=True,exist_ok=True)
    (a.work/"tiles").mkdir(parents=True,exist_ok=True)
    cfg=get_config(tile_dir=str((a.work/"tiles").resolve()),tile_extract="")
    cfg["mjolnir"]["tile_extract"]=str(a.output.resolve())
    cfg["mjolnir"]["admin"]=str((a.work/"admins.sqlite").resolve())
    cfg["mjolnir"]["concurrency"]=4
    config_path=a.work/"valhalla.json"
    config_path.write_text(json.dumps(cfg),encoding="utf-8")
    run(sys.executable,"-m","valhalla","valhalla_build_admins","-c",config_path,a.pbf)
    run(sys.executable,"-m","valhalla","valhalla_build_tiles","-c",config_path,a.pbf)
    run("valhalla_build_extract","-c",config_path)
    # Force the test to read the exported archive rather than the build directory.
    cfg["mjolnir"]["tile_dir"]=str((a.work/"not-installed").resolve())
    cfg["mjolnir"]["tile_url"]=""
    actor=Actor(cfg)
    # Coordinates are representative public roads near Danish towns; no online requests.
    for label,points in [
        ("Odense to Middelfart",[(55.4000,10.3900),(55.4973,9.7442)]),
        ("Agedrup – Odense – Middelfart",[(55.4308,10.4731),(55.4000,10.3900),(55.4973,9.7442)])]:
        reply=actor.route({"locations":[{"lat":lat,"lon":lon,"type":"break"} for lat,lon in points],
                           "costing":"auto","language":"da-DK","units":"kilometers"})
        if isinstance(reply,str):
            reply=json.loads(reply)
        trip=reply["trip"]
        if trip["summary"]["length"]<=0 or len(trip["legs"])!=len(points)-1:
            raise RuntimeError("Invalid route "+label)
        if any(not leg.get("maneuvers") for leg in trip["legs"]):
            raise RuntimeError("Missing turn instructions "+label)
        print(label,trip["summary"])
if __name__=="__main__":
    main()
