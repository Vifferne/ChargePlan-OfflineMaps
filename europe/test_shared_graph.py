"""Queue independence and shared graph adoption without network access."""
import copy
import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import build as b
import importlib.util
import shared_graph as s

NOW = dt.datetime(2027, 1, 5, tzinfo=dt.timezone.utc)
iso = lambda hours: (NOW-dt.timedelta(hours=hours)).isoformat()


def asset(name, size=3, digest="a"*64):
    return dict(id=abs(hash(name)) % 10**6, name=name, size=size, state="uploaded", digest="sha256:"+digest)


class SharedGraphTest(unittest.TestCase):
    def graph(self, tag, hours, names=("routing-index.json", "validation.json")):
        return dict(tag_name=tag, draft=False, prerelease=False, published_at=iso(hours), assets=[asset(n) for n in names])

    def test_newest_complete_recent_graph(self):
        rows = [self.graph("graph-eu-1-1", 50), self.graph("graph-eu-2-1", 5), self.graph("graph-eu-3-1", 1, ()),
                self.graph("graph-eu-4-1-p2", 1)]
        self.assertEqual(s.find(rows, NOW)["tag_name"], "graph-eu-2-1")
        self.assertIsNone(s.find([self.graph("graph-eu-1-1", 24*41)], NOW))

    def test_ready_country_first_and_busy_skipped(self):
        self.assertEqual(b.choose({}, NOW), "at")
        self.assertEqual(b.choose({}, NOW, ready={"fi"}), "fi")
        self.assertEqual(b.choose({}, NOW, busy={"at", "it"}), "no")
        self.assertIsNone(b.choose({}, NOW, busy=set(b.ORDER)))

    def test_resumable_is_fresh_draft_only(self):
        def row(c, hours, names, draft=True):
            return dict(tag_name=f"eu-{c}-all-9-1", draft=draft, created_at=iso(hours), assets=[asset(n) for n in names])
        rows = [row("fi", 2, ["map-preparation-ready.json"]), row("es", 24*8, ["map-preparation-ready.json"]),
                row("pt", 2, ["map-preparation-plan.json"]), row("se", 2, [b.PLAN_NAME, "map-search.json"]),
                row("nl", 2, ["map-preparation-ready.json"], False)]
        self.assertEqual(b.resumable(rows, NOW), {"fi", "se"})

    def adopt(self, unavailable=None):
        def part(n, regions):
            f = f"routing-{n}.tar.zst"
            return dict(filename=f, bytes=3, sha256="a"*64, regions=regions, graph_id="g", url=b.d.url("graph-eu-7-1", f))
        index = dict(graph_id="g", shared_graph="graph-eu-7-1", regions=dict(se=["routing-1.tar.zst"], no=["routing-2.tar.zst"]),
                     parts=[part(1, ["no", "se"]), part(2, ["no"])])
        report = dict(graph_id="g", single_region=dict(se=[1], no=[1]), unavailable_countries=unavailable or {})
        source = {**self.graph("graph-eu-7-1", 1), "id": 1}
        source["assets"] += [asset("routing-1.tar.zst"), asset("routing-2.tar.zst")]
        draft = dict(id=2, tag_name="eu-se-all-5-1", draft=True, assets=[])
        written = {}

        def upload(release, path, present):
            draft["assets"].append(asset(path.name))

        def put(tag, *paths):
            for p in paths:
                written[p.name] = json.loads(p.read_text())

        def fetch(cmd, stdout, **_):
            stdout.write(b"abc")
        old = b.d.tag
        with (patch.object(b.d, "releases", lambda: [source]), patch.object(b.d, "now", lambda: NOW),
              patch.object(b.d, "release_by_tag", lambda t: source if t.startswith("graph") else draft),
              patch.object(b, "checked_json", lambda t, n: copy.deepcopy(index if "index" in n else report)),
              patch.object(s.transport, "check_draft_id", lambda r: 2), patch.object(s, "upload", upload),
              patch.object(b.d, "upload", put), patch.object(s.subprocess, "run", fetch),
              patch.object(b.d, "sha", lambda p: "a"*64), patch.object(b.d, "tag", lambda r: "eu-se-all-5-1")):
            ok = s.adopt(dict(regions=dict(se={})), "se", "5-1")
            if ok:
                b.check_graph(written["routing-index.json"], written["validation.json"], dict(regions=dict(se={})))
                b.verify_parts(written["routing-index.json"]["parts"])
        return ok, written, draft

    def test_country_gets_only_its_own_parts(self):
        ok, written, draft = self.adopt()
        self.assertTrue(ok)
        self.assertEqual([a["name"] for a in draft["assets"]], ["routing-1.tar.zst"])
        urls = [p["url"] for p in written["routing-index.json"]["parts"]]
        self.assertIn("/eu-se-all-5-1/", urls[0])
        self.assertIn("/graph-eu-7-1/", urls[1])

    def test_failed_country_is_never_adopted(self):
        with self.assertRaisesRegex(RuntimeError, "does not cover se"):
            self.adopt(dict(se=["Invalid route"]))

    def test_borders_are_planned_and_never_fetched_during_calculation(self):
        calls = []
        def download(url, target):
            calls.append(url)
            if len(calls) == 3:
                raise RuntimeError("refused")
            Path(target).write_text("x\n1\n 1 1\n 2 1\n 2 2\nEND\nEND\n")
        with tempfile.TemporaryDirectory() as td, patch.object(s, "PLAN", Path(td) / "plan.json"), patch.object(s.time, "sleep", lambda _: None):
            with patch.object(b.d, "download", download):
                s.polygons()
                self.assertEqual(len(calls), len(b.GERMAN_REGIONS) + 1)
                s.polygons()
                self.assertEqual(len(calls), len(b.GERMAN_REGIONS) + 1)
            def copied(k):
                target = Path(td) / "copy"
                b.d.download("https://download.geofabrik.de/never", target)
                return target.read_text()
            with patch.object(b.d, "get_polygon", copied):
                self.assertIn("END", s.planned_polygon("dk"))
        source = Path(s.__file__).read_text()
        calculation = source[source.index("\ndef build():"):source.index("\ndef upload(")]
        for forbidden in ("d.download(", "get_polygon(", "geofabrik.", "country_regions("):
            self.assertNotIn(forbidden, calculation)

    def british(self):
        def feature(fid, parent, box):
            x0, y0, x1, y1 = box
            path = "europe/" + ("united-kingdom/" if parent == "united-kingdom" else "") + fid
            return dict(type="Feature", properties=dict(id=fid, parent=parent, name=fid, urls=dict(pbf=f"https://download.geofabrik.de/{path}-latest.osm.pbf")),
                        geometry=dict(type="Polygon", coordinates=[[[x0, y0], [x1, y0], [x1, y1], [x0, y1], [x0, y0]]]))
        return [feature("united-kingdom", "europe", (-9, 49, 2, 61)), feature("england", "united-kingdom", (-6, 49, 2, 55.5)),
                feature("scotland", "united-kingdom", (-9, 55, 0, 61)), feature("wales", "united-kingdom", (-5.5, 51, -2.7, 53.5)),
                feature("falklands", "united-kingdom", (-62, -53, -57, -50))]

    @unittest.skipUnless(importlib.util.find_spec("shapely"), "shapely is installed in the region check")
    def test_great_britain_has_three_regions_and_three_downloads(self):
        nation, regions = b.country_regions("gb", self.british())
        self.assertEqual(sorted(regions), ["gb-england", "gb-scotland", "gb-wales"])
        self.assertEqual({nation["source"], *nation["additional_sources"].values()}, {r["source"] for r in regions.values()})
        self.assertEqual([g["regions"] for g in b.region_batches(regions)], [["gb-england"], ["gb-scotland"], ["gb-wales"]])
        self.assertEqual({s.country_of(r) for r in regions}, {"gb"})

    @unittest.skipUnless(importlib.util.find_spec("shapely"), "shapely is installed in the region check")
    def test_extended_plan_keeps_day_and_downloads_only_new(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "plan.json"
            others = [c for c in b.ORDER if c != "gb"]
            path.write_text(json.dumps(dict(generation="1-1", base=False, day="261231", nations={c: {} for c in others}, regions={}, sources={"fr": "x"}, latest={})))
            out = {}
            with (patch.object(s, "PLAN", path), patch.object(b.d, "download", lambda u, p: p.write_text(json.dumps(dict(features=self.british())))),
                  patch.object(b, "output", lambda **k: out.update(k)), patch.dict("os.environ", GITHUB_RUN_ID="9")):
                s.extend()
            plan = json.loads(path.read_text())
        self.assertEqual(json.loads(out["matrix"]), ["gb", "gb-scotland", "gb-wales"])
        self.assertEqual((plan["generation"], plan["day"], plan["sources"]["fr"]), ("9-1", "261231", "x"))
        self.assertTrue(plan["sources"]["gb"].endswith("/england-261231.osm.pbf"))

    def test_new_draft_follows_current_main(self):
        calls = []
        with (patch.object(b.d, "releases", lambda: []), patch.object(b.d, "run", lambda *a: calls.append(a)),
              patch.object(b, "wait_release", lambda t: None), patch.dict("os.environ", GITHUB_SHA="0"*40)):
            b.create_draft("eu-fi-all-1-1", "x")
        self.assertEqual(calls[0][calls[0].index("--target")+1], "main")

    def test_drafts_are_never_edited_during_production(self):
        # Five Sweden builds were lost because a progress note renamed the draft.
        for f in Path(b.__file__).parent.glob("*.py"):
            if not f.name.startswith("test_"):
                self.assertNotIn("PATCH", f.read_text(), f.name)

    def test_coverage_check_is_strict(self):
        with self.assertRaises(RuntimeError):
            b.check_graph(dict(graph_id="g", shared_graph="x", regions={"no": []}),
                          dict(graph_id="g", single_region={"no": []}), dict(regions={"se": {}}))


if __name__ == "__main__":
    unittest.main()
