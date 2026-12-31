"""Exercise deterministic transport, integrity checks, and interruption recovery."""
import hashlib
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import build
import transport as t


class TransportTest(unittest.TestCase):
    def test_resume_and_changed_part(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            tiles=root/"tiles"; tiles.mkdir()
            folder=root/"work"; folder.mkdir()
            storage=root/"remote"; storage.mkdir()
            files=[tiles/f"{i}.gph" for i in range(3)]
            for i,p in enumerate(files):
                p.write_bytes(bytes([65+i])*16384)
            groups={("a",):files[:2],("b",):files[2:]}
            membership={p.name:k for k,paths in groups.items() for p in paths}
            assets={}; ids={}; uploads=[]
            def current(tag):
                return {"tag_name":tag,"draft":True,"id":1,"assets":list(assets.values())}
            def run(*args):
                p=Path(args[4]); dest=storage/p.name
                shutil.copyfile(p,dest)
                i=len(ids)+1; ids[i]=dest
                assets[p.name]={"id":i,"name":p.name,"state":"uploaded","size":p.stat().st_size,
                                "digest":"sha256:"+t.d.sha(p)}
                uploads.append(p.name)
            original=subprocess.run
            def command(args,**kw):
                if args[:2]==["gh","api"]:
                    asset_id=int(args[2].rsplit("/",1)[1])
                    kw["stdout"].write(ids[asset_id].read_bytes())
                    return subprocess.CompletedProcess(args,0)
                return original(args,**kw)
            def process():
                hashes={p.name:t.d.sha(p) for p in files}
                return t.create_chunks(tiles,groups,hashes,membership,"graph",folder,"draft")
            with patch.object(t.d,"REGIONS",{"a":{},"b":{}}),patch.object(t.d,"releases",return_value=[]), \
                 patch.object(t.d,"release_by_tag",side_effect=current),patch.object(t.d,"run",side_effect=run), \
                 patch.object(t.subprocess,"run",side_effect=command),patch.dict(t.os.environ,{"GITHUB_RUN_ID":""}):
                first=process()
                self.assertEqual(len(uploads),2)
                second=process()
                self.assertEqual(first,second)
                self.assertEqual(len(uploads),2)
                # Interruptions can leave one verified upload and a missing part.
                missing=first["parts"][0]["filename"]
                del assets[missing]
                self.assertEqual(process(),first)
                self.assertEqual(uploads[-1],missing)
                self.assertEqual(len(uploads),3)
                # Corrupt downloaded bytes must be repacked.
                (storage/missing).write_bytes(b"corrupt")
                self.assertEqual(process(),first)
                self.assertEqual(len(uploads),4)
                # Only a genuinely changed part is regenerated.
                files[-1].write_bytes(b"updated")
                new=process()
                self.assertEqual(len(uploads),5)
                self.assertEqual(first["regions"]["a"],new["regions"]["a"])
                self.assertNotEqual(first["regions"]["b"],new["regions"]["b"])


if __name__=="__main__":
    unittest.main()
