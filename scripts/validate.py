"""Gate publication on complete, readable and non-empty datasets."""
import argparse
import json
import sqlite3
import struct
import tarfile
from pathlib import Path

def main():
    p=argparse.ArgumentParser()
    p.add_argument("dist",type=Path)
    a=p.parse_args()
    with (a.dist/"dk-map.pmtiles").open("rb") as f:
        header=f.read(127)
        if len(header)!=127 or header[:8]!=b"PMTiles\x03":
            raise RuntimeError("Not PMTiles v3")
        root_off,root_len,meta_off,meta_len,leaf_off,leaf_len,tile_off,tile_len=struct.unpack_from("<8Q",header,8)
        f.seek(0,2)
        size=f.tell()
        if root_len==0 or tile_len==0 or any(off+length>size for off,length in ((root_off,root_len),(meta_off,meta_len),(leaf_off,leaf_len),(tile_off,tile_len))):
            raise RuntimeError("Invalid PMTiles sections")
    with tarfile.open(a.dist/"dk-routing.tar","r:") as t:
        tiles=sum(1 for i in t if i.isfile() and i.name.endswith(".gph") and i.size>0)
        if tiles<100:
            raise RuntimeError("Insufficient routing tiles")
    db=sqlite3.connect(f"file:{(a.dist/'dk-search.sqlite').resolve()}?mode=ro",uri=True)
    try:
        assert db.execute("PRAGMA integrity_check").fetchone()[0]=="ok"
        counts=dict(db.execute("SELECT kind,COUNT(*) FROM features GROUP BY kind"))
        for k in ("address","street","poi","locality"):
            if counts.get(k,0)<100:
                raise RuntimeError("Missing "+k)
        if not db.execute("SELECT rowid FROM search WHERE search MATCH ? LIMIT 1",('"Odense"',)).fetchone():
            raise RuntimeError("No searchable Odense")
        if not db.execute("SELECT f.name FROM search s JOIN features f ON f.id=s.rowid WHERE search MATCH ? LIMIT 1",('"Rema" AND "1000"',)).fetchone():
            raise RuntimeError("No searchable Rema 1000 in source")
        if not db.execute("SELECT f.id FROM fuzzy JOIN features f ON f.text_id=fuzzy.rowid WHERE fuzzy MATCH ? LIMIT 1",('"Ode"',)).fetchone():
            raise RuntimeError("Trigram index empty")
        if db.execute("SELECT count(*) FROM geo").fetchone()[0]!=db.execute("SELECT count(*) FROM features").fetchone()[0]:
            raise RuntimeError("Missing geographic index rows")
        if db.execute("PRAGMA foreign_key_check").fetchone():
            raise RuntimeError("Invalid feature foreign keys")
        if db.execute("SELECT count(*) FROM feature_core").fetchone()[0]!=db.execute("SELECT count(*) FROM features").fetchone()[0]:
            raise RuntimeError("Lost features during normalization")
        print(json.dumps({"routing_tiles":tiles,"feature_counts":counts,"unique_text_groups":db.execute("SELECT count(*) FROM text_groups").fetchone()[0],"pmtiles_bytes":size},indent=2))
    finally:
        db.close()
    for path in a.dist.iterdir():
        if path.is_file() and not 0<path.stat().st_size:
            raise RuntimeError(f"Empty data file: {path}")
if __name__=="__main__":
    main()
