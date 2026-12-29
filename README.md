# ChargePlan Offline Maps

Independent, reusable offline navigation data for ChargePlan and AA ChargePlan. No app source or API secrets belong here. No dependency on Vela or its services.

## First production target: Denmark (dk)

The GitHub Actions workflow downloads a single Geofabrik OSM extract, builds:
- `dk-map.pmtiles`: OpenMapTiles-compatible vector basemap (Planetiler).
- `dk-routing.tar`: Valhalla 3.9.1 routing graph, uncompressed tile extract.
- `dk-search.sqlite`: OpenStreetMap addresses, named streets, localities, POIs and relevant road features; FTS5, normalized trigram search and R-tree indexes. Repeated names/street/locality/alias groups and category pairs are stored only once; the features view retains the original information.
- `manifest.json`: immutable release URLs, byte sizes, SHA-256, source checksum, build tool versions and coverage.
- `build-metrics.json`: per-stage elapsed time, memory and disk samples, output sizes.
- `NOTICE.md`: data attribution.

Each build is a candidate until all three packages pass structural and smoke tests. Published releases are immutable by convention: a new tag is created each time. The previous working release is retained; the newest complete release is marked latest. No incomplete candidate is advertised as latest.

## Running

Go to **Actions → Build Denmark offline package → Run workflow** on main. The workflow also runs on relevant changes and checks daily whether at least 14 days have passed since the last successful publication. It can take substantial time and resources. A scheduled check may be delayed or disabled by GitHub. All three builds run from the same downloaded PBF. The workflow publishes only if every stage passes. Transport assets use lossless Zstandard level 22 (32 MiB window), unless the original is smaller. Each compressed asset is decompressed in CI and checked against the installed SHA-256 and byte count before publication. Manifest schema v2 lists separate transport and installed names, formats, sizes and checksums. Individual download assets must be smaller than 2 GiB; larger regions will need a separate partitioning strategy.

Public distribution entry point: `https://github.com/Vifferne/ChargePlan-OfflineMaps/releases/latest/download/manifest.json`.

## Important integration boundaries

This repository is a **data builder**, not the AA ChargePlan application. The first Denmark production run is an integration experiment. Android/AAOS/Android Auto performance and the MapLibre Native style/source compatibility must be tested separately. The app must bundle its compatible styles, sprites, and legally redistributable fonts; this package does not provide those. Offline navigation uses Valhalla only when the configured online providers (Google/TomTom) are unavailable. Live traffic, live charger availability and satellite imagery cannot be provided by this offline dataset.

The schema v2 fuzzy index returns text_groups IDs: join on features.text_id (not features.id). Exact FTS still returns features.id. The future client should download to a temporary file, verify transport SHA-256, decode Zstandard in a streaming manner to a temporary installed file, verify raw size and SHA-256, then activate atomically. Keep the existing working data until a replacement is verified. The Denmark graph does not claim seamless cross-border coverage. For future adjacent regions, generate a shared graph from a coordinated source snapshot, partition compatible tiles and test border crossings; independently built overlapping graphs must not simply be overwritten/merged. Future search improvements include verified Danish address/post-town data and locality resolution for incomplete OSM tags. Search results represent only the coverage and tagging available in the input; no special business-chain registry is used.

GitHub Actions has published-resource limits; the first real run measures whether the standard runner fits the job. No paid runner, external storage service or paid API is configured. See [NOTICE](NOTICE.md).
