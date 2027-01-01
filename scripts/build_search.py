"""Build the independent regional offline search database from OSM PBF."""
import argparse
import json
from functools import lru_cache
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
# An object without any of these keys can never be classified below. Let Osmium
# drop it natively instead of calling Python for every untagged road vertex.
CLASSIFY_KEYS = CATEGORIES + ("addr:housenumber", "addr:street", "addr:place", "place",
                              "highway", "traffic_calming", "enforcement")
PLACE_KEYS = ("city", "town", "village", "hamlet", "suburb", "neighbourhood", "locality")
SCHEMA = """
CREATE TABLE text_groups(
 id INTEGER PRIMARY KEY,
 name TEXT NOT NULL, street TEXT NOT NULL, locality TEXT NOT NULL, aliases TEXT NOT NULL,
 UNIQUE(name,street,locality,aliases));
CREATE TABLE feature_types(
 id INTEGER PRIMARY KEY, kind TEXT NOT NULL, category TEXT NOT NULL,
 UNIQUE(kind,category));
CREATE TABLE feature_core(
 id INTEGER PRIMARY KEY,
 osm_type TEXT NOT NULL, osm_id INTEGER NOT NULL,
 type_id INTEGER NOT NULL REFERENCES feature_types(id),
 text_id INTEGER NOT NULL REFERENCES text_groups(id),
 housenumber TEXT NOT NULL, postcode TEXT NOT NULL,
 lat REAL NOT NULL, lon REAL NOT NULL, tags_json TEXT NOT NULL,
 UNIQUE(osm_type,osm_id));
CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE VIEW features AS SELECT
 f.id,f.osm_type,f.osm_id,t.kind,t.category,g.name,g.street,f.housenumber,f.postcode,
 g.locality,f.lat,f.lon,g.aliases,f.tags_json,f.text_id
 FROM feature_core f JOIN text_groups g ON g.id=f.text_id JOIN feature_types t ON t.id=f.type_id;
CREATE VIRTUAL TABLE geo USING rtree(id,min_lon,max_lon,min_lat,max_lat);
CREATE VIRTUAL TABLE search USING fts5(name,street,housenumber,postcode,locality,aliases,category,
 content='features',content_rowid='id',tokenize='unicode61 remove_diacritics 2');
CREATE VIRTUAL TABLE fuzzy USING fts5(name,street,locality,aliases,
 content='text_groups',content_rowid='id',tokenize='trigram');
"""
INSERT = """INSERT OR IGNORE INTO feature_core(osm_type,osm_id,type_id,text_id,housenumber,
 postcode,lat,lon,tags_json) VALUES(?,?,?,?,?,?,?,?,?)"""
INDEXES = """
CREATE INDEX core_type ON feature_core(type_id);
CREATE INDEX core_address ON feature_core(text_id,housenumber,postcode);
CREATE INDEX group_street ON text_groups(street);
"""

def get_text_id(db,name,street,locality,aliases):
    values=(name,street,locality,aliases)
    row=db.execute("SELECT id FROM text_groups WHERE name=? AND street=? AND locality=? AND aliases=?",values).fetchone()
    if row:
        return row[0]
    return db.execute("INSERT INTO text_groups(name,street,locality,aliases) VALUES(?,?,?,?)",values).lastrowid

def get_type_id(db,kind,category):
    row=db.execute("SELECT id FROM feature_types WHERE kind=? AND category=?",(kind,category)).fetchone()
    if row:
        return row[0]
    return db.execute("INSERT INTO feature_types(kind,category) VALUES(?,?)",(kind,category)).lastrowid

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
        self.text_id = lru_cache(maxsize=131072)(lambda *x: get_text_id(self.conn,*x))
        self.type_id = lru_cache(maxsize=10000)(lambda *x: get_type_id(self.conn,*x))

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
        self.rows.append((typ,oid,self.type_id(*kind),self.text_id(name,street,locality,aliases),norm(tags.get("addr:housenumber","")),norm(tags.get("addr:postcode","")),lat,lon,json.dumps(evidence,ensure_ascii=False,separators=(",",":"),sort_keys=True)))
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
        db.execute("PRAGMA temp_store=FILE")
        db.execute("PRAGMA cache_size=-131072")
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA synchronous=OFF")
        db.executescript(SCHEMA)
        handler=Builder(db)
        # Filters affect callbacks only: way locations and areas stay complete.
        handler.apply_file(str(args.pbf),locations=True,idx="flex_mem",
                           filters=[osmium.filter.KeyFilter(*CLASSIFY_KEYS)])
        handler.flush()
        db.executescript(INDEXES)
        db.execute("INSERT INTO geo SELECT id,lon,lon,lat,lat FROM feature_core")
        db.execute("INSERT INTO search(search) VALUES('rebuild')")
        db.execute("INSERT INTO fuzzy(fuzzy) VALUES('rebuild')")
        db.execute("INSERT INTO search(search) VALUES(\'optimize\')")
        db.execute("INSERT INTO fuzzy(fuzzy) VALUES(\'optimize\')")
        db.executemany("INSERT INTO metadata VALUES(?,?)",[("schema_version","2"),("source","OpenStreetMap via Geofabrik"),("license","ODbL-1.0")])
        db.commit()
        db.execute("VACUUM")
        db.execute("PRAGMA optimize")
        print("Unique text groups:",db.execute("SELECT COUNT(*) FROM text_groups").fetchone()[0])
        print("Database page utilization:",db.execute("PRAGMA page_count").fetchone()[0],db.execute("PRAGMA freelist_count").fetchone()[0])
        try:
            print("Largest SQLite objects:",db.execute("SELECT name,SUM(pgsize) AS bytes FROM dbstat GROUP BY name ORDER BY bytes DESC LIMIT 12").fetchall())
        except sqlite3.OperationalError:
            print("SQLite dbstat is not available")
        count=db.execute("SELECT COUNT(*) FROM features").fetchone()[0]
        print("Indexed features:",count)
        if count==0:
            raise RuntimeError("Empty search database")
    finally:
        db.close()

if __name__=="__main__":
    main()
