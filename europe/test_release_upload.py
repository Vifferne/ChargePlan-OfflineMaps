"""Regression: draft by-tag upload failed after successful routing tests."""
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import build
import transport as t


class ReleaseUploadTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "routing-test.tar.zst"
        self.path.write_bytes(b"verified routing fixture")
        self.release = {"id": 123, "tag_name": "eu-se-all-42-1", "draft": True, "assets": []}
        self.assets = {}
        self.posts = 0
        self.deletes = []
        self.failure = None
        self.published = False
        for obj, attr, mock in ((t.d, "gh", self.api), (t, "post_asset", self.post),
                                (t.time, "sleep", lambda _: None)):
            p = patch.object(obj, attr, side_effect=mock)
            p.start()
            self.addCleanup(p.stop)

    def api(self, *args):
        path = args[-1]
        if path.endswith("/123"):
            return json.dumps({**self.release, "draft": not self.published})
        if path.endswith("/123/assets?per_page=100"):
            return json.dumps([list(self.assets.values())])
        if "DELETE" in args:
            ident = int(path.rsplit("/", 1)[1])
            self.deletes.append(ident)
            del self.assets[ident]
            return ""
        raise AssertionError(args)

    def record(self, ident):
        return {"id": ident, "name": self.path.name, "state": "uploaded",
                "size": self.path.stat().st_size, "digest": "sha256:"+t.d.sha(self.path)}

    def post(self, rid, path):
        self.assertEqual(rid, 123)
        self.assertEqual(path, self.path)
        self.posts += 1
        if self.posts == 1 and self.failure == "before":
            raise RuntimeError("Upload response HTTP 502")
        asset = self.record(100+self.posts)
        self.assets[asset["id"]] = asset
        if self.posts == 1 and self.failure == "after":
            raise RuntimeError("Connection lost after server accepted bytes")
        return asset

    def test_transient_upload_failure_retry(self):
        self.failure = "before"
        self.assertEqual(t.upload_verified(self.release, self.path)["id"], 102)
        self.assertEqual(self.posts, 2)

    def test_lost_response_does_not_duplicate_upload(self):
        self.failure = "after"
        self.assertEqual(t.upload_verified(self.release, self.path)["id"], 101)
        self.assertEqual(self.posts, 1)
        self.assertFalse(self.deletes)

    def test_reuse_verified_part(self):
        a = self.record(9)
        self.release["assets"] = [a]
        self.assets[9] = a
        self.assertEqual(t.upload_verified(self.release,self.path)["id"], 9)
        self.assertEqual(self.posts,0)

    def test_replace_corrupt_part_only(self):
        a = self.record(9)
        self.assets[9] = a
        self.release["assets"] = [a]
        self.assertEqual(t.upload_verified(self.release,self.path,replace_existing=True)["id"],101)
        self.assertEqual(self.deletes,[9])

    def test_published_release_never_modified(self):
        self.published = True
        with self.assertRaises(ValueError):
            t.upload_verified(self.release, self.path)
        self.assertEqual(self.posts,0)
        self.assertFalse(self.deletes)


class DirectEndpointTest(unittest.TestCase):
    def test_uses_numeric_id_and_no_token_in_command(self):
        path = Path("/tmp/fixture file.zst")
        with patch.dict(t.os.environ, {"GH_TOKEN":"test-token"}), patch.object(t.subprocess,"run") as call:
            call.return_value = subprocess.CompletedProcess([],0,stdout='{"id":42}\n201',stderr='')
            self.assertEqual(t.post_asset(123,path),{"id":42})
            args, kw = call.call_args
            argv = args[0]
            self.assertTrue(argv[-1].endswith("/releases/123/assets?name=fixture%20file.zst"))
            self.assertIn("--upload-file",argv)
            self.assertNotIn("test-token", " ".join(argv))
            self.assertIn("Authorization: Bearer test-token",kw["input"])


if __name__ == "__main__":
    unittest.main()
