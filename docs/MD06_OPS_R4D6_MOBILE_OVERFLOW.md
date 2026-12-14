# MD06-OPS-R4D6-R2 — mobile portfolio overflow regression

Operating 1d176374, R4D4D5 deployment PASS. R4D6 desktop and existing
features passed. Local Chrome R4D6-R1 observed 59px page horizontal
overflow (390px viewport, client/content width 375px, document 434px);
the long top KIS warning exceeded its container. Network inspection was
unavailable, not an observed HTTP error.

The existing real-warning strong item had flex-shrink:0, and the real
portfolio used an implicit grid column with an automatic minimum.
Constrain the real page's grid track and allow the full warning text
to wrap; mobile warning rows, form tracks and action buttons can shrink
or wrap. No global overflow-x:hidden or text clipping. Desktop design,
business logic, authenticated API, approval gates, KIS and DB unchanged.

Extend existing production-shaped E2 Docker browser rehearsal rather than
create another workflow. Assert document/body width and visible warning
text bounds at 390px and 375px, read-only empty filtered state and conflict
detail; retain full mobile resolution path on synthetic data. Also capture
the actual UI-originated capability, summary and list GET response statuses
(200) without changing or mocking the API. Existing parser, desktop,
approval/restart, audit and cleanup checks remain. New markers:
- FOLIOSENTRY_MD06_R4D6_MOBILE_OVERFLOW_PASS
- FOLIOSENTRY_MD06_R4D6_BROWSER_CONFLICT_GET_PASS

These are isolated CI results, not live browser acceptance. After review,
separately approve a frontend-only candidate build/deploy, retaining current
backend/DB, scheduler pin, manifest, KIS state and backup policy. Retest
only operating mobile width and authenticated GET status; an empty ledger
may legitimately prevent detail comparison. Do not pause collection for
this frontend-only CSS change or perform a DB migration, backup or KIS call.
