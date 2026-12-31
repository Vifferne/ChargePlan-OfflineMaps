"""Use small chunks and a simulated release to exercise the durable store."""
import json
from pathlib import Path
import shutil
import tempfile
import time
import unittest
from unittest.mock import patch

import build
import baseline_store as b


class BaselineTest(unittest.TestCase):
    def test_roundtrip_and_corruption(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            remote=root/"remote"; remote.mkdir()
            source=root/"source.pbf"; source.write_bytes(b"fixture"*1200)
            target=root/"restored.pbf"
            identity={"base":"test","sequence":1,"timestamp":"2026-12-31T12:00:00Z"}
            url="https://download.geofabrik.de/europe/test-latest.osm.pbf"
            assets={}
            def release(tag):
                return {"tag_name":tag,"draft":True,"id":1,"assets":list(assets.values())}
            class FixtureStore(b.Store):
                def find(self,url):
                    return release(self.tag(url))
                def upload(self,tag,p,old_assets,deadline):
                    shutil.copyfile(p,remote/p.name)
                    assets[p.name]={"name":p.name,"state":"uploaded","size":p.stat().st_size,
                                    "digest":"sha256:"+b.d.sha(p),"created_at":"2026-12-31T12:00:00Z"}
                def download(self,asset,path,timeout):
                    shutil.copyfile(remote/asset["name"],path)
                    if "sha256:"+b.d.sha(path)!=asset["digest"]:
                        raise ValueError("fixture corrupted")
            with patch.object(b,"CHUNK",4096),patch.object(b.d,"release_by_tag",side_effect=release), \
                 patch.object(b.checkpoint,"identity",return_value=identity):
                store=FixtureStore()
                store.save(url,source,identity,time.time())
                self.assertEqual(len(assets),4)
                restored=FixtureStore().restore(url,target)
                self.assertEqual(target.read_bytes(),source.read_bytes())
                self.assertEqual(restored[1]["identity"],identity)
                target.unlink()
                before=dict(assets)
                FixtureStore().save(url,source,identity,time.time())
                self.assertEqual(assets,before)
                first=next(n for n in assets if n.endswith(".pbf"))
                (remote/first).write_bytes(b"bad")
                with self.assertRaises(ValueError):
                    FixtureStore().restore(url,target)
                self.assertFalse(target.exists())


if __name__=="__main__":
    unittest.main()
