# Germany offline data

This pipeline produces all sixteen German states, one complete Germany download
manifest, and a compatible Denmark routing upgrade, with no second copy of the
complete Germany assets. Map and search packages are separate per state. The
whole-country download uses the Brandenburg and Lower Saxony extracts (which
include Berlin and Bremen) rather than downloading redundant city-state data.

Every release is a draft until the map/search jobs and common DE+DK graph have
passed validation. The final `de-all-*` release is the discovery marker for a
complete generation. Do not mix graph generations. Download shared routing
parts once, verifying SHA-256, and install to the same Valhalla tile directory.
Select complete generations by aggregate manifest, not by repository-wide
"latest release". Existing Denmark map/search packages remain independent.

## Updates

The build checks daily for the 14-day refresh interval. Cleanup is hourly and
only removes superseded published generations once the new aggregate and all
referenced manifests/assets are verified and the new generation is 24 hours old.
A failed build leaves the previous complete releases intact.

Offline routing is a fallback; the application remains responsible for choosing
online routing when it is available. App integration is not part of this repo.
