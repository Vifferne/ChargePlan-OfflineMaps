"""Build the independent regional offline search database from OSM PBF."""
import argparse
import json
import sqlite3
import unicodedata
from pathlib import Path
import osmium

CATEGORIES = ("shop", "amenity", "tourism", "office", "leisure", "craft", "healthcare",
              "public_transport", "railway", "aeroway", "historic", "man_made", "emergency")
ROAD_KEYS = ("traffic_signals", "stop", "give_way", "crossing", "speed_camera", "motorway_junction")
ROAD_ATTR = ("maxspeed", "lanes", "turn:lanes", "oneway", "ref", "junction",
             "traffic_calming", "surface", "access", "opening_hours", "brand", "operator",
             "socket:type2", "socket:ccs", "socket:chademo", "capacity", "wheelchair")
PLACE_KEYS = ("city", "town", "village", "hamlet", "suburb", "neighbourhood", "locality")
SCHEMA = """
CREATE TABLE features(
 id INTEGER PRIMARY KEY,
 osm_type TEXT NOT NULL, osm_id INTEGER NOT NULL,
 kind TEXT NOT NULL, category TEXT NOT NULL, name TEXT NOT NULL,
 street TEXT NOT NULL, housenumber TEXT NOT NULL, postcode TEXT NOT NULL,
 locality TEXT NOT NULL, lat REAL NOT NULL, lon REAL NOT NULL,
 aliases TEXT NOT NULL, tags_json TEXT NOT NULL,
 UNIQUE(osm_type,osm_id));
CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE INDEX feature_kind ON features(kind);
CREATE INDEX feature_address ON features(street,housenumber,postcode);
CREATE VIRTUAL TABLE geo USING rtree(id,min_lon,max_lon,min_lat,max_lat);
CREATE VIRTUAL TABLE search USING fts5(name,street,housenumber,postcode,locality,aliases,category,
 content='features',content_rowid='id',tokenize='unicode61 remove_diacritics 2');
CREATE VIRTUAL TABLE fuzzy USING fts5(name,street,locality,aliases,
 content='features',content_rowid='id',tokenize='trigram');
"""
INSERT = """INSERT OR IGNORE INTO features(osm_type,osm_id,kind,category,name,street,housenumber,
 postcode,locality,lat,lon,aliases,tags_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)"""

def classify(t):
    address = bool(t.get("addr:housenumber") or t.get("addr:street") or t.get("addr:place"))
    poi = next((f"{k}:{t[k]}" for k in CATEGORIES if t.get(k) and t[k] != "no"), "")
    if poi:
        return "poi", poi
    if t.get("place") in PLACE_KEYS and t.get("name"):
        return "locality", "place:" + t["place"]
    if address:
        return "address", "address"
    if t.get("highway") in ROAD_KEYS or t.get("traffic_calming") or t.get("enforcement") == "maxspeed":
        return "road_feature", "highway:" + t.get("highway", "other")
    if t.get("highway") and (t.get("name") or t.get("ref")):
        return "street", "highway:" + t["highway"]
    return None

def norm(s):
    return "".join(c for c in unicodedata.normalize("NFKC",s).strip() if c.isprintable())

class Builder(osmium.SimpleHandler):
    def __init__(self, conn):
        super().__init__()
        self.conn = conn
        self.rows = []
        self.seen = 0

    def add(self, obj, typ, oid, coords):
        tags = {t.k: t.v for t in obj.tags}
        kind = classify(tags)
        if not kind or not coords:
            return
        lat,lon = coords
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            return
        name = norm(tags.get("name", "") or tags.get("brand", "") or tags.get("operator", "") or tags.get("ref",""))
        street = norm(tags.get("addr:street","") or tags.get("addr:place","") or (name if kind[0]=="street" else ""))
        locality = norm(tags.get("addr:city","") or tags.get("addr:town","") or tags.get("addr:suburb","") or (name if kind[0]=="locality" else ""))
        aliases = " ".join(dict.fromkeys(norm(v) for k,v in tags.items() if k.startswith("name:") or k in ("alt_name","official_name","short_name","brand","operator","ref")))
        evidence = {k:v for k,v in tags.items() if k in ROAD_ATTR or k in CATEGORIES or k.startswith("addr:") or k in ("place","highway","enforcement","name")}
        self.rows.append((typ,oid,*kind,name,street,norm(tags.get("addr:housenumber","")),norm(tags.get("addr:postcode","")),locality,lat,lon,aliases,json.dumps(evidence,ensure_ascii=False,separators=(",",":"))))
        self.seen += 1
        if len(self.rows) >= 5000:
            self.flush()

    def flush(self):
        if self.rows:
            self.conn.executemany(INSERT,self.rows)
            self.conn.commit()
            self.rows.clear()

    def node(self, n):
        if n.location.valid():
            self.add(n,"n",n.id,(n.location.lat,n.location.lon))

    def way(self, w):
        if not classify({t.k:t.v for t in w.tags}):
            return
        coords = [(n.location.lat,n.location.lon) for n in w.nodes if n.location.valid()]
        if coords:
            # Choose an actual vertex nearest the mean for a routable, approximate location.
            lat=sum(x[0] for x in coords)/len(coords)
            lon=sum(x[1] for x in coords)/len(coords)
            point=min(coords,key=lambda x:(x[0]-lat)**2+(x[1]-lon)**2)
            self.add(w,"w",w.id,point)

    def area(self,a):
        if a.from_way() or not classify({t.k:t.v for t in a.tags}):
            return
        coords=[(n.location.lat,n.location.lon) for ring in a.outer_rings() for n in ring if n.location.valid()]
        if coords:
            lat=sum(x[0] for x in coords)/len(coords)
            lon=sum(x[1] for x in coords)/len(coords)
            point=min(coords,key=lambda x:(x[0]-lat)**2+(x[1]-lon)**2)
            self.add(a,"r",a.orig_id(),point)

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("pbf",type=Path)
    parser.add_argument("output",type=Path)
    args=parser.parse_args()
    if args.output.exists():
        raise SystemExit("Refusing to overwrite existing database")
    db=sqlite3.connect(args.output)
    try:
        db.execute("PRAGMA journal_mode=OFF")
        db.execute("PRAGMA synchronous=OFF")
        db.executescript(SCHEMA)
        handler=Builder(db)
        handler.apply_file(str(args.pbf),locations=True,idx="flex_mem")
        handler.flush()
        db.execute("INSERT INTO geo SELECT id,lon,lon,lat,lat FROM features")
        db.execute("INSERT INTO search(search) VALUES('rebuild')")
        db.execute("INSERT INTO fuzzy(fuzzy) VALUES('rebuild')")
        db.executemany("INSERT INTO metadata VALUES(?,?)",[("schema_version","1"),("source","OpenStreetMap via Geofabrik"),("license","ODbL-1.0")])
        db.commit()
        db.execute("PRAGMA optimize")
        count=db.execute("SELECT COUNT(*) FROM features").fetchone()[0]
        print("Indexed features:",count)
        if count==0:
            raise RuntimeError("Empty search database")
    finally:
        db.close()

if __name__=="__main__":
    main()
