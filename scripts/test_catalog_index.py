from datetime import datetime, timedelta, timezone
import gzip, hashlib, json, unittest
import catalog_index as c

NOW = datetime(2027, 1, 2, 9, tzinfo=timezone.utc)
RAW = '{"version":"dk-1-1","navn":"Sjælland"}'.encode()


def asset(name, raw, **kw):
    return {"name": name, "state": "uploaded", "size": len(raw), "digest": "sha256:" + hashlib.sha256(raw).hexdigest(), "uploader": {}, **kw}


def release(tag, assets, **kw):
    return {"tag_name": tag, "published_at": "2027-01-01T00:00:00Z", "draft": False, "prerelease": False, "assets": assets, **kw}


class CatalogIndex(unittest.TestCase):
    def test_only_published_maps(self):
        rows = [release("dk-1-1", [asset("manifest.json", RAW), asset("a.zst", b"x")]), release("graph-1", [asset("b", b"y")]),
                release("draft", [], draft=True), release("kortliste", [], prerelease=True), release("new", [], published_at=None)]
        index = json.loads(gzip.decompress(c.pack(c.build(rows, lambda tag: RAW, NOW))))
        self.assertEqual([r["tag_name"] for r in index["releases"]], ["dk-1-1", "graph-1"])
        self.assertEqual(index["manifests"]["dk-1-1"].encode(), RAW)
        self.assertEqual(set(index["releases"][0]["assets"][0]), {"name", "state", "size", "digest"})

    def test_wrong_or_missing_manifest_stops(self):
        with self.assertRaises(RuntimeError):
            c.build([release("dk-1-1", [asset("manifest.json", RAW)])], lambda tag: RAW + b" ", NOW)
        with self.assertRaises(RuntimeError):
            c.build([], None, NOW)

    def test_publish_only_when_needed(self):
        a = c.build([release("dk-1-1", [asset("manifest.json", RAW)])], lambda tag: RAW, NOW)
        b = c.build([release("dk-1-1", [asset("manifest.json", RAW), asset("a", b"1")])], lambda tag: RAW, NOW)
        self.assertTrue(c.needed(a, None, NOW)); self.assertTrue(c.needed(b, a, NOW))
        self.assertFalse(c.needed(a, a, NOW + timedelta(hours=19))); self.assertTrue(c.needed(a, a, NOW + timedelta(hours=20)))


if __name__ == "__main__":
    unittest.main()
