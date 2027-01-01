"""One download a month: save, reuse, day pinning, waiting and corruption."""
import datetime as dt
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import build as b
import monthly_source as m
import transport

URL = "https://download.geofabrik.de/europe/germany-latest.osm.pbf"


class MonthlyTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.dir = Path(self.temp.name); self.rows = []; self.blobs = {}; self.downloads = 0; self.day = "2027-01-01"
        def create(*a):
            self.rows.append(dict(id=1, tag_name=a[3], draft=True, assets=[]))
        def upload(release, path):
            i = len(self.blobs)+1; self.blobs[i] = path.read_bytes()
            self.rows[0]["assets"].append(dict(id=i, name=path.name, state="uploaded", size=path.stat().st_size, digest="sha256:"+m.d.sha(path)))
        def gh(*a):
            i = int(a[-1].rsplit("/", 1)[1]); self.rows[0]["assets"] = [x for x in self.rows[0]["assets"] if x["id"] != i]; return ""
        def run(cmd, stdout, **_):
            stdout.write(self.blobs[int(cmd[2].rsplit("/", 1)[1])])
        def download(url, target):
            self.downloads += 1; Path(target).write_bytes(b"0123456789"*3)
        for o, n, v in ((m.d, "releases", lambda: self.rows), (m.d, "release_by_tag", lambda t: {**self.rows[0], "assets": list(self.rows[0]["assets"])}),
                        (m.d, "run", create), (m.d, "gh", gh), (m.d, "snapshot", lambda p: self.day+"T20:21:00Z"),
                        (m.d, "now", lambda: dt.datetime(2027, 1, 20, tzinfo=dt.timezone.utc)), (m.subprocess, "run", run),
                        (m.geofabrik, "download", download), (transport, "upload_verified", upload), (m.time, "sleep", lambda _: None), (m, "CHUNK", 7)):
            p = patch.object(o, n, v); p.start(); self.addCleanup(p.stop)

    def fetch(self, url=URL, day=None, role="download"):
        with patch.dict(os.environ, MONTHLY_SOURCE=role):
            m.fetch(url, self.dir/"out.osm.pbf", day)
        return (self.dir/"out.osm.pbf").read_bytes()

    def test_second_use_never_downloads(self):
        first = self.fetch()
        self.assertEqual(self.fetch("https://download.geofabrik.de/europe/germany/germany-270101.osm.pbf", "270101", "wait"), first)
        self.assertEqual(self.downloads, 1)

    def test_new_month_replaces_old_copy(self):
        self.day = "2026-12-01"; self.fetch(); self.day = "2027-01-19"; self.fetch()
        self.assertEqual(self.downloads, 2)
        self.assertEqual([c["day"] for c in m.copies(URL)], ["270119"])

    def test_corrupt_or_unfinished_copy_is_not_used(self):
        self.fetch(); self.blobs[2] = b"wrong!!"; self.fetch()
        self.assertEqual(self.downloads, 2)
        self.rows[0]["assets"] = [a for a in self.rows[0]["assets"] if not a["name"].endswith(".json")]
        self.assertEqual(m.copies(URL), [])

    def test_waiting_job_never_downloads_itself(self):
        with self.assertRaises(RuntimeError):
            self.fetch(role="wait")
        self.assertEqual(self.downloads, 0)

    def test_failed_download_releases_waiting_jobs(self):
        def refused(*_):
            self.downloads += 1
            raise RuntimeError("refused")
        with patch.object(m.geofabrik, "download", refused), self.assertRaises(RuntimeError):
            self.fetch()
        self.assertEqual(self.downloads, 4)
        pauses = []
        with patch.object(m.time, "sleep", pauses.append), self.assertRaisesRegex(RuntimeError, "national file failed"):
            self.fetch(role="wait")
        self.assertEqual(pauses, [60])
        self.fetch()  # The next attempt recovers and clears the note.
        self.assertFalse([a for a in self.rows[0]["assets"] if a["name"].startswith("failed")])

    def test_queue_waits_for_shared_graph(self):
        now = dt.datetime(2027, 1, 1, 16, tzinfo=dt.timezone.utc)
        row = lambda s, c: json.dumps(dict(workflow_runs=[dict(status=s, conclusion=c, updated_at="2027-01-01T15:00:00Z")]))
        for s, c, want in (("in_progress", None, True), ("completed", "failure", True), ("completed", "success", False)):
            with patch.object(b, "ORIGINAL_GH", lambda *_: row(s, c)):
                self.assertEqual(b.graph_pending(now), want)
                self.assertFalse(s == "completed" and b.graph_pending(now+dt.timedelta(days=3)))


if __name__ == "__main__":
    unittest.main()
