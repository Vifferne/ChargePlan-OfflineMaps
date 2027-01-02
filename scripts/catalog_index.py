"""Collect every published map in one file, so that the app needs a single plain download.

The app otherwise asks the GitHub API (60 requests an hour per IP address) and
then downloads each manifest. Maps, manifests and releases are never changed here.
"""
from datetime import datetime, timedelta, timezone
import gzip, hashlib, json, os, subprocess, sys, tempfile

TAG = "kortliste"
NAME = "index.json.gz"
REFRESH = timedelta(hours=20)


def gh(*args, **kw):
    return subprocess.run(["gh", *args], check=True, capture_output=True, timeout=180, **kw).stdout


def build(releases, read_manifest, now):
    """Same facts the app reads from the API, for published releases only."""
    rows, manifests = [], {}
    for r in sorted(releases, key=lambda x: x["tag_name"]):
        if r.get("draft") or r.get("prerelease") or not r.get("published_at"):
            continue
        assets = [{"name": a["name"], "state": a["state"], "size": a["size"], "digest": a.get("digest") or ""}
                  for a in sorted(r["assets"], key=lambda x: x["name"])]
        manifest = next((a for a in assets if a["name"] == "manifest.json" and a["state"] == "uploaded"), None)
        if manifest:
            raw = read_manifest(r["tag_name"])
            if len(raw) != manifest["size"] or "sha256:" + hashlib.sha256(raw).hexdigest() != manifest["digest"]:
                raise RuntimeError("Manifest does not match its release: " + r["tag_name"])
            manifests[r["tag_name"]] = raw.decode("utf-8")
        rows.append({"tag_name": r["tag_name"], "published_at": r["published_at"], "assets": assets})
    if not manifests:
        raise RuntimeError("No published maps found")
    return {"schema_version": 1, "generated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "releases": rows, "manifests": manifests}


def pack(index):
    return gzip.compress(json.dumps(index, ensure_ascii=False, separators=(",", ":")).encode(), 9, mtime=0)


def needed(new, old, now):
    """Publish on any change, and regularly, so the app can see that the list is alive."""
    if not old or {k: v for k, v in new.items() if k != "generated_at"} != {k: v for k, v in old.items() if k != "generated_at"}:
        return True
    return now - datetime.fromisoformat(old["generated_at"].replace("Z", "+00:00")) >= REFRESH


def main():
    repo = os.environ["GITHUB_REPOSITORY"]
    base = f"repos/{repo}/releases"
    now = datetime.now(timezone.utc)
    releases = [r for page in json.loads(gh("api", "--paginate", "--slurp", base + "?per_page=100")) for r in page]
    for r in releases:
        if len(r["assets"]) >= 100:
            r["assets"] = [a for page in json.loads(gh("api", "--paginate", "--slurp", f"{base}/{r['id']}/assets?per_page=100")) for a in page]
    try:
        old = json.loads(gzip.decompress(gh("release", "download", TAG, "--repo", repo, "--pattern", NAME, "--output", "-")))
    except (subprocess.CalledProcessError, OSError, ValueError, EOFError):
        old = None
    known = (old or {}).get("manifests", {})
    digests = {r["tag_name"]: a.get("digest") for r in releases for a in r["assets"] if a["name"] == "manifest.json"}

    def read_manifest(tag):
        raw = known.get(tag, "").encode()
        if raw and "sha256:" + hashlib.sha256(raw).hexdigest() == digests[tag]:
            return raw
        return gh("release", "download", tag, "--repo", repo, "--pattern", "manifest.json", "--output", "-")

    index = build(releases, read_manifest, now)
    if not needed(index, old, now):
        print("Unchanged:", len(index["manifests"]), "maps")
        return
    if not any(r["tag_name"] == TAG for r in releases):
        # A pre-release is never "latest", and older app versions skip it.
        gh("release", "create", TAG, "--repo", repo, "--prerelease", "--latest=false", "--title", "Kortliste",
           "--notes", "Samlet kortliste til ChargePlan. Opdateres automatisk; indeholder ingen kort.")
    with tempfile.TemporaryDirectory() as folder:
        path = os.path.join(folder, NAME)
        with open(path, "wb") as f:
            f.write(pack(index))
        print("Publishing", len(index["manifests"]), "maps,", os.path.getsize(path), "bytes", flush=True)
        gh("release", "upload", TAG, path, "--repo", repo, "--clobber")


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as e:
        sys.exit((e.stderr or b"").decode(errors="replace") or str(e))
