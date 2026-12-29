# Regional offline packages

The pilot keeps Schleswig-Holstein and Denmark as separate downloads and releases:
- `eu-de-sh-*`: Schleswig-Holstein vector map, search database and routing tiles.
- `routing-dk-*`: Denmark routing-only companion. The existing Denmark map and search files do not need to be downloaded again.
- Both releases declare the same graph_id and reference the other manifest. They are never advertised as the repository-wide latest Denmark release.

Routing tiles are produced from the same timestamped OSM data snapshot and single Valhalla graph, then partitioned. Shared boundary/upper-level tiles are byte-identical and listed in the routing index. Both single-region installs and the union are tested from archives, including Agedrup–Flensburg, Flensburg–Odense, a multi-stop border route, and Flensburg–Kiel. A mismatch fails the build.

Client integration: a region is a map + a search database + a compatible routing tile set. Keep files for each region independent, but assemble a common routing directory for a matching graph_id, deduplicating by path and SHA-256. Never mix tiles from independently built graphs. Keep existing versions until the new set is verified, then switch the routing directory atomically. Use a map source and search index for each installed region. This is a data producer only; the app has not been integrated.

The scope is Schleswig-Holstein, not all of Germany. Additional states require graph compatibility and route validation before they can be advertised as seamless. The production workflow checks daily for the 14-day refresh interval. Source replication timestamps must match; it intentionally fails instead of mixing unsynchronized source snapshots.
