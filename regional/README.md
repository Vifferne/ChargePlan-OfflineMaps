# Regional offline packages

The pilot keeps Schleswig-Holstein and Denmark as separate downloads and releases:
- `eu-de-sh-*`: Schleswig-Holstein vector map, search database and routing tiles.
- `routing-dk-*`: Denmark routing-only companion. The existing Denmark map and search files do not need to be downloaded again.
- Both releases declare the same graph_id and reference the other manifest. They are never advertised as the repository-wide latest Denmark release.