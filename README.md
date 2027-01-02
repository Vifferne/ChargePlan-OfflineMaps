# ChargePlan Offline Maps

Independent, reusable offline navigation data for ChargePlan and AA ChargePlan. No app source or API secrets belong here. No dependencies.

## Monthly refresh and continuous production

Denmark has its own independent calendar-month production (Europe/Copenhagen), checked daily beginning on the first of each month, regardless of other countries' status. The remaining 26 EU countries and Norway update on a rolling 30-day interval after successful publication. Missing countries are always produced first in the existing order, without waiting 30 days. Daily age checks, automatic queue continuation and the retry watchdog remain active; a check does not rebuild current maps. Production is not triggered by code pushes. Manual workflow dispatch and cockpit preparation remain available. Once initial coverage is complete, explicit verified map-preparation requests can refresh a country before its next scheduled deadline. Routing and publication remain serialized, and older validated releases are retained until their replacement has been verified for 24 hours.

## Map list

`catalog-index.yml` collects every published map in `index.json.gz` on the pre-release `kortliste` within about half an hour after a country has been published, or once a day. The app reads that single file instead of the rate-limited GitHub API. It never changes maps or other releases.

## Shared road graph

`build-europe-graph.yml` downloads each country once, keeps only road data and calculates one compatible graph for every planned country. Country releases copy the parts they need from it, so they no longer recalculate all earlier countries. Map and search packages are prepared for several countries at the same time, and the first country that is ready is published first. Without a recent shared graph the country producer uses its original cumulative build in the fixed order.

Great Britain is offered as England, Scotland and Wales, or together. Northern Ireland is part of the Irish package. A newly added country waits for the next shared calculation; start `build-europe-graph.yml` with `sources_run` to reuse the road data of an earlier run.
