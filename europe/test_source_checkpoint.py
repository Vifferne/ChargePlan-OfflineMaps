"""Replication tests: no network or multi-GB test files needed."""
import datetime
import gzip
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch
import source_checkpoint as s

URL="https://download.geofabrik.de/europe/italy-latest.osm.pbf"
BASE="https://download.geofabrik.de/europe/italy/updates"
T0="2026-12-29T21:00:00Z"; T1="2026-12-30T21:00:00Z"
IDENT=dict(base=BASE,sequence=100,timestamp=T0)
NEW=dict(base=BASE,sequence=101,timestamp=T1)

def state_text(seq,stamp):
    return "sequenceNumber="+str(seq)+"\ntimestamp="+stamp.replace(":","\\:")+"\n"

class Replication(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.dest=self.root/"out.osm.pbf"
        self.p=patch.object(s,"CACHE",self.root/"cache"); self.p.start(); self.addCleanup(self.p.stop)
        self.old=self.root/"old.osm.pbf"; self.old.write_bytes(b"verified baseline")
        self.meta={"identity":IDENT,"full_verified_at":time.time()}

    def test_exact_source_identity_and_state(self):
        self.assertEqual(s.canonical_base(URL,"http://download.geofabrik.de/europe/italy-updates"),BASE)
        self.assertEqual(s.g.read_state(state_text(101,T1)),(101,T1))
        self.assertEqual(s.sequence_path(1000002),"001/000/002")
        for bad in ["https://download.geofabrik.de/europe/france/updates","https://example.com/europe/italy/updates",BASE+"?q=1"]:
            with self.assertRaises(ValueError): s.canonical_base(URL,bad)

    def test_canonical_replication_redirect_checked(self):
        def wrong(url,target,family): target.write_text("bad"); return BASE+"/other.txt"
        with patch.object(s.g,"RETRIES",((0,""),)),patch.object(s.g,"transfer",wrong):
            with self.assertRaises(RuntimeError): s.get(URL,"state.txt",self.dest)

    def test_checkpoint_hash_and_age_verified(self):
        with patch.object(s,"identity",return_value=IDENT):
            s.remember(URL,self.old,IDENT,self.meta["full_verified_at"],"full")
            self.assertIsNotNone(s.checkpoint(URL))
            data,meta=s.paths(URL)
            m=json.loads(meta.read_text()); m["full_verified_at"]=time.time()-s.MAX_AGE-10;meta.write_text(json.dumps(m))
            self.assertIsNone(s.checkpoint(URL))
            m["full_verified_at"]=time.time(); meta.write_text(json.dumps(m))
            data.write_bytes(b"corrupt")
            self.assertIsNone(s.checkpoint(URL))

    def test_no_change_reuses_without_full_get(self):
        def fetch(url,suffix,target): target.write_text(state_text(100,T0))
        with patch.object(s,"get",fetch):
            ident,mode=s.update(URL,self.old,self.meta,self.dest)
        self.assertEqual((ident,mode),(IDENT,"unchanged"))
        self.assertEqual(self.dest.read_bytes(),self.old.read_bytes())

    def test_verified_incremental_and_order(self):
        calls=[]
        def fetch(url,suffix,target):
            calls.append(suffix)
            if suffix.endswith("state.txt"): target.write_text(state_text(101,T1))
            else: target.write_bytes(gzip.compress(b"<osmChange version='0.6'/>"))
        def run(args,check):
            Path(args[-1]).write_bytes(b"updated baseline")
        with patch.object(s,"get",fetch),patch.object(s.subprocess,"run",run),patch.object(s,"validate"),patch.object(s,"identity",return_value=NEW):
            ident,mode=s.update(URL,self.old,self.meta,self.dest)
        self.assertEqual((ident,mode),(NEW,"incremental"))
        self.assertEqual(calls,["state.txt","000/000/101.state.txt","000/000/101.osc.gz"])
        self.assertEqual(self.dest.read_bytes(),b"updated baseline")

    def test_bad_chain_cannot_be_applied_and_falls_back_full(self):
        def fetch(url,suffix,target):
            target.write_text(state_text(101 if suffix=="state.txt" else 102,T1))
        def full(url,path): path.write_bytes(b"fresh full")
        with patch.object(s,"checkpoint",return_value=(self.old,self.meta)),patch.object(s,"get",fetch),patch.object(s.g,"download",side_effect=full) as download,patch.object(s,"identity",return_value=NEW),patch.object(s,"validate"),patch.object(s,"remember"),patch.object(s.subprocess,"run") as apply:
            self.assertEqual(s.acquire(URL,self.dest),"full")
        self.assertEqual(download.call_count,1); apply.assert_not_called()
        self.assertEqual(self.dest.read_bytes(),b"fresh full")

    def test_outage_reuses_recent_verified_checkpoint(self):
        stamp=datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds").replace("+00:00","Z")
        ident=dict(IDENT,timestamp=stamp)
        meta=dict(self.meta,identity=ident,bytes=self.old.stat().st_size,sha256=s.g.digest(self.old))
        with patch.object(s,"checkpoint",return_value=(self.old,meta)),patch.object(s,"update",side_effect=RuntimeError("replication offline")),patch.object(s.g,"download",side_effect=RuntimeError("source offline")),patch.object(s,"identity",return_value=ident),patch.object(s,"validate") as verify,patch.object(s,"remember") as remember:
            self.assertEqual(s.acquire(URL,self.dest),"verified-backup")
            verify.assert_called_once_with(self.dest)
            remember.assert_not_called()
        self.assertEqual(self.dest.read_bytes(),self.old.read_bytes())

    def test_outage_rejects_old_or_corrupt_backup(self):
        now=datetime.datetime.now(datetime.timezone.utc)
        for age,sha in ((s.g.PBF_MAX_AGE+60,s.g.digest(self.old)),(0,"0"*64)):
            with self.subTest(age=age,sha=sha):
                stamp=(now-datetime.timedelta(seconds=age)).isoformat(timespec="seconds").replace("+00:00","Z")
                ident=dict(IDENT,timestamp=stamp)
                meta=dict(self.meta,identity=ident,bytes=self.old.stat().st_size,sha256=sha)
                with patch.object(s,"checkpoint",return_value=(self.old,meta)),patch.object(s,"update",side_effect=RuntimeError("replication offline")),patch.object(s.g,"download",side_effect=RuntimeError("source offline")),patch.object(s,"identity",return_value=ident),patch.object(s,"validate"):
                    with self.assertRaisesRegex(RuntimeError,"source offline"): s.acquire(URL,self.dest)
                self.assertFalse(self.dest.exists())

    def test_restored_remote_checkpoint_survives_until_fallback(self):
        from unittest.mock import Mock
        stamp=datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds").replace("+00:00","Z")
        ident=dict(IDENT,timestamp=stamp)
        meta=dict(self.meta,identity=ident,bytes=self.old.stat().st_size,sha256=s.g.digest(self.old))
        store=Mock()
        def restore(url,remote):
            shutil.copyfile(self.old,remote)
            return remote,meta
        store.restore.side_effect=restore
        with patch.object(s,"checkpoint",return_value=None),patch.object(s,"update",side_effect=RuntimeError("replication offline")),patch.object(s.g,"download",side_effect=RuntimeError("source offline")),patch.object(s,"identity",return_value=ident),patch.object(s,"validate"):
            self.assertEqual(s.acquire(URL,self.dest,store),"verified-backup")
        self.assertEqual(self.dest.read_bytes(),self.old.read_bytes())
        self.assertFalse(self.dest.with_suffix(".baseline.pbf").exists())

    @unittest.skipUnless(shutil.which("osmium"),"Osmium integration runs on production runner")
    def test_real_osmium_diff(self):
        xml=self.root/"old.osm"
        xml.write_text('<osm version="0.6" generator="test"><node id="1" version="1" lat="55" lon="10"/><node id="2" version="1" lat="55" lon="11"/></osm>')
        self.old.unlink()
        subprocess.run(["osmium","cat",str(xml),"-o",str(self.old),
            "--output-header=osmosis_replication_base_url="+BASE,
            "--output-header=osmosis_replication_sequence_number=100",
            "--output-header=osmosis_replication_timestamp="+T0],check=True)
        self.assertEqual(s.identity(URL,self.old),IDENT)
        change=b'<osmChange version="0.6" generator="test"><create><node id="3" version="1" lat="55" lon="12"/></create><modify><node id="1" version="2" lat="56" lon="10"/></modify><delete><node id="2" version="2" visible="false"/></delete></osmChange>'
        def fetch(url,suffix,target):
            if suffix.endswith("state.txt"): target.write_text(state_text(101,T1))
            else: target.write_bytes(gzip.compress(change))
        with patch.object(s,"get",fetch):
            self.assertEqual(s.update(URL,self.old,self.meta,self.dest),(NEW,"incremental"))
        out=subprocess.check_output(["osmium","cat",str(self.dest),"-f","opl"],text=True)
        self.assertIn("n1 v2",out);self.assertIn("n3 v1",out);self.assertNotIn("n2 ",out)

if __name__=="__main__": unittest.main()

