# ChargePlan Offline Maps

Independent, reusable offline navigation data for ChargePlan and AA ChargePlan. No app source or API secrets belong here. No dependencies.

## Monthly refresh and continuous production

Denmark has its own independent calendar-month production (Europe/Copenhagen), checked daily beginning on the first of each month, regardless of other countries' status. The remaining 26 EU countries and Norway update on a rolling 30-day interval after successful publication. Missing countries are always produced first in the existing order, without waiting 30 days. Daily age checks, automatic queue continuation and the retry watchdog remain active; a check does not rebuild current maps. Production is not triggered by code pushes. Manual workflow dispatch and cockpit preparation remain available. Once initial coverage is complete, explicit verified map-preparation requests can refresh a country before its next scheduled deadline. Routing and publication remain serialized, and older validated releases are retained until their replacement has been verified for 24 hours.
