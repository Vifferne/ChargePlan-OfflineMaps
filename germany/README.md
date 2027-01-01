# Germany offline data

This pipeline produces all sixteen German states, one complete Germany download.

The build checks daily for the 30-day refresh interval. Cleanup is hourly and
only removes superseded published generations once the new aggregate and all
referenced manifests/assets are verified and the new generation is 24 hours old.
A failed build leaves the previous complete releases intact.

Offline routing is a fallback; the application remains responsible for choosing
online routing when it is available. App integration is not part of this repo.
