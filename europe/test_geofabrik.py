"""Deterministic tests: simulate outages, corrupt payloads, and expired backups."""
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch
import geofabrik as g

BASE = "https://download.geofabrik.de/europe/austria-latest.osm.pbf"
DATED = BASE.replace("-latest", "-261230")
DATA = b"example complete OSM payload"
MD5 = hashlib.md5(DATA).hexdigest()
META = "https://download.geofabrik.de/index-v1.json"
GEO = b'{"type":"FeatureCollection","features":[{"type":"Feature"}]}'

class Recovery(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.target = self.root / "work" / "data"
        for name,value in [("CACHE",self.root/"backup"),("RETRIES",((0,""),(0,"-4"),(0,"-6")))]:
            p = patch.object(g,name,value); p.start(); self.addCleanup(p.stop)

    def simulate(self, download, *, fail=False):
        def transfer(url,target,family="",head=False,resume=False,large=False):
            if fail:
                raise subprocess.CalledProcessError(7, ["curl", url])
            if head:
                return DATED
            if url.endswith(".md5"):
                target.write_text(MD5 + "  austria-261230.osm.pbf\n")
                return url
            return download(url,target,family,resume)
        return transfer

    def test_pbf_resume_and_verified_offline_backup(self):
        calls = []
        def payload(url,target,family,resume):
            calls.append((url,family,resume))
            if len(calls)==1:
                target.write_bytes(DATA[:5])
                raise subprocess.CalledProcessError(18,["curl",url])
            self.assertTrue(resume)
            with target.open("ab") as f: f.write(DATA[5:])
            return url
        with patch.object(g,"transfer",self.simulate(payload)):
            g.download(BASE,self.target)
        self.assertEqual(self.target.read_bytes(),DATA)
        self.assertEqual(calls,[(DATED,"",False),(DATED,"-4",True)])
        self.target.unlink()
        with patch.object(g,"transfer",self.simulate(None,fail=True)):
            g.download(BASE,self.target)
        self.assertEqual(self.target.read_bytes(),DATA)

    def test_canonical_nested_extract_and_wrong_directory(self):
        nested = BASE.replace('/austria-', '/austria/austria-')
        dated = nested.replace('-latest','-261230')
        self.assertTrue(g.approved_extract(BASE,dated))
        self.assertTrue(g.approved_extract(nested,DATED))
        self.assertTrue(g.approved_extract(BASE,nested))
        self.assertFalse(g.approved_extract(BASE,dated.replace('/austria/','/italy/')))
        self.assertFalse(g.approved_extract(BASE,dated.replace('download.geofabrik.de','other.example')))
        self.assertFalse(g.approved_extract(DATED,dated.replace('261230','261231')))
        def fetch(url,target,family="",head=False,resume=False,large=False):
            if head: return dated
            if url.endswith(".md5"): target.write_text(MD5+"  source.osm.pbf")
            else: target.write_bytes(DATA)
            return url
        with patch.object(g,"transfer",fetch):
            g.download(BASE,self.target)
        self.assertEqual(self.target.read_bytes(),DATA)

    def test_mutable_canonical_alias_not_resumed(self):
        alias=BASE.replace('/austria-', '/austria/austria-')
        payloads=[]
        def fetch(url,target,family="",head=False,resume=False,large=False):
            if head: return alias
            if url.endswith(".md5"): target.write_text(MD5+"  source.osm.pbf")
            else:
                payloads.append(resume)
                if len(payloads)==1:
                    target.write_bytes(DATA[:5])
                    raise subprocess.CalledProcessError(18,["curl",url])
                target.write_bytes(DATA)
            return url
        with patch.object(g,"transfer",fetch): g.download(BASE,self.target)
        self.assertEqual(payloads,[False,False])
        self.assertEqual(self.target.read_bytes(),DATA)

    def test_germany_redirect_uses_official_dated_checksum(self):
        base="https://download.geofabrik.de/europe/germany-latest.osm.pbf"
        dated="https://download.geofabrik.de/europe/germany/germany-261230.osm.pbf"
        calls=[]
        def fetch(url,target,family="",head=False,resume=False,large=False):
            calls.append(url)
            if url==base and head: return g.GERMANY_MIRROR
            if url==g.GERMANY_STATE: target.write_text("sequenceNumber=1234\ntimestamp=2026-12-30T21:00:00Z\n")
            elif url==dated and head: pass
            elif url==dated+".md5": target.write_text(MD5+"  germany-261230.osm.pbf")
            elif url==dated: target.write_bytes(DATA)
            else: self.fail("Unexpected source: "+url)
            return url
        with patch.object(g,"transfer",fetch): g.download(base,self.target)
        self.assertEqual(self.target.read_bytes(),DATA)
        self.assertEqual(calls,[base,g.GERMANY_STATE,dated,dated+".md5",dated])

    def test_wrong_payload_is_not_published_or_cached(self):
        def corrupt(url,target,family,resume):
            target.write_bytes(DATA+b"wrong")
            return url
        with patch.object(g,"transfer",self.simulate(corrupt)):
            with self.assertRaises(RuntimeError): g.download(BASE,self.target)
        self.assertFalse(self.target.exists())
        self.assertIsNone(g.cached(BASE))

    def test_wrong_country_redirect_rejected(self):
        with patch.object(g,"transfer",return_value=DATED.replace("austria","italy")):
            with self.assertRaises(RuntimeError): g.download(BASE,self.target)
        self.assertFalse(self.target.exists())

    def test_metadata_recovery_and_stale_or_corrupt_backup_rejected(self):
        def good(url,target,family,resume):
            target.write_bytes(GEO)
            return url
        with patch.object(g,"transfer",self.simulate(good)):
            g.download(META,self.target)
        data,meta=g.paths(META)
        self.target.unlink()
        with patch.object(g,"transfer",self.simulate(None,fail=True)):
            g.download(META,self.target)
        self.assertEqual(self.target.read_bytes(),GEO)
        self.target.unlink()
        m=json.loads(meta.read_text())
        m["verified_at"]=time.time()-g.META_MAX_AGE-60
        meta.write_text(json.dumps(m))
        with patch.object(g,"transfer",self.simulate(None,fail=True)):
            with self.assertRaises(RuntimeError): g.download(META,self.target)
        m["verified_at"]=time.time()
        meta.write_text(json.dumps(m))
        data.write_bytes(b"broken")
        with patch.object(g,"transfer",self.simulate(None,fail=True)):
            with self.assertRaises(RuntimeError): g.download(META,self.target)

    def test_cache_reused_only_for_exact_checked_snapshot(self):
        def good(url,target,family,resume):
            target.write_bytes(DATA)
            return url
        with patch.object(g,"transfer",self.simulate(good)):
            g.download(BASE,self.target)
        self.target.unlink()
        def unexpected(*args):
            self.fail("Identical checked snapshot downloaded twice")
        with patch.object(g,"transfer",self.simulate(unexpected)):
            g.download(BASE,self.target)
        self.assertEqual(self.target.read_bytes(),DATA)
        self.assertIsNone(g.cached(BASE,DATED.replace("261230","261231"),MD5))

    def test_no_cache_fallback_for_different_resolved_snapshot(self):
        def good(url,target,family,resume):
            target.write_bytes(DATA)
            return url
        with patch.object(g,"transfer",self.simulate(good)):
            g.download(BASE,self.target)
        self.target.unlink()
        def other(url,target,family="",head=False,resume=False,large=False):
            if head: return DATED.replace("261230","261231")
            if url.endswith(".md5"):
                target.write_text("0"*32+"  updated.osm.pbf")
                return url
            raise subprocess.CalledProcessError(7, ["curl",url])
        with patch.object(g,"transfer",other):
            with self.assertRaises(RuntimeError): g.download(BASE,self.target)
        self.assertFalse(self.target.exists())

if __name__=="__main__":
    unittest.main()
