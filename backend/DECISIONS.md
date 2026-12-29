# Backend decisions • 28 December 2026

## Runtime and trust

- Use Python 3.11, the pinned Django 5.2 LTS stack, PostgreSQL and Django's database sessions. The same application serves the API, read-only operations admin and collected static assets. The frontend build is undecided.
- Django User is internal. A Profile provides a public UUID and synthetic alias. Login requires an active, configured, seeded non-staff student with demo mode enabled. A student can perform either role. The seeder refuses to adopt existing unrelated accounts or change passwords.
- Bootstrap CSRF through the session endpoint. Enforce it on anonymous and authenticated POSTs, rotate on login and logout, and revoke sessions on logout. The same-user login case explicitly cycles the session key. The admin and student API share a cookie jar, so use separate browser profiles for staff.
- PostgreSQL row locks serialize rolling five-attempt login windows per immediate peer address and normalized username. The stored identifiers are scoped keyed digests. Attempt times older than 60 seconds stop counting. Arbitrary forwarded addresses are ignored. A shared proxy can share the IP budget. Confirm trusted client-address handling before a larger trial and plan cleanup of dormant window rows.
- API responses are no-store with UTC timestamps. Local Swagger assets come from the pinned sidecar. Both documentation routes are absent when debug is off. Only enable forwarded HTTPS behind a trusted edge. Behind that proxy a direct health probe reaches PostgreSQL even over HTTP.

## Integrity boundary

|Enforced in PostgreSQL by `core.0001_initial`|Enforce in Phase 2 transactions|
|---|---|
|User–profile one-to-one, unique location names, protected record links, UUID domain keys|Eligible actors, enabled locations, same location across records, no self-assignment|
|Run enums, end timestamps, positive lifetime, capacity 1–5, one OPEN or LOCKED run per runner|Duration choices, unresolved prior assignments, expiry reconciliation and capacity while holding row locks|
|Quest enums, synthetic label format, permission and prepaid flags, valid lifetime, unique live requester and live label|Server-set deadlines, permission recheck at collection and applicable dispute rules|
|HELD requires a run and bounded deadline. ACCEPTED, COLLECTED and COMPLETED retain run linkage. Other states clear links.|Hold cutoff at run expiry, active assignment existence and run equality, valid transitions and release exactly once|
|One active assignment per quest, collection before completion, release reason and timestamp together, no ordinary release after collection|Order Run → Quest → Assignment locks, recheck deadlines, persist events, notices and replay outcomes together|

## Read semantics and deferred work

`GET /locations` returns up to 100 newest enabled locations. Counts are global per location, including the caller's run. `openRuns` counts unexpired OPEN runs with capacity remaining. `openSlots` sums those free slots. A valid HELD quest consumes one until a deadline, ACCEPTED and COLLECTED consume one regardless of the quest deadline. The two-query read filters stale holds without writing or granting reservations. Workflow writes recompute under the run lock.

Assignment chat reads require current, undisputed membership and exact matching identifiers. Completed and released assignments are invisible. Collected work survives run expiry. Comms persistence remains pending. No worker or external deployment has been started.

## Phase 2A • shared transactions

- `core.0002_mutation_replay` adds Replay only. A unique actor, HTTP method, path and UUID key serialize competing inserts using `select_for_update().get_or_create()` and its insert savepoint. The fingerprint is a domain-separated HMAC-SHA256 of canonical parsed JSON using Django's secret. Object order and transport whitespace are immaterial. Values and types matter. No request or response bodies, codes or credentials enter Replay.
- A committed effect retains its UUID and 200/201 status for 24 hours. A changed body yields `409 KEY_REUSED`. Reauthorize and serialize the current resource on every matching retry, with fresh `serverTime`. The replay transaction rolls back any reader writes. At deadline equality the key is reusable, even before cleanup. `manage.py purge_replays` deletes expired metadata in batches and skips locked rows. No schedule is installed.
- One outer transaction locks Replay, the current User and demo Profile, then the database session. Recheck student eligibility and session identity, expiry and auth hash. The account lock serializes the indexed count of committed chat sends across sessions and paths. Allow 20 in a rolling minute. Replays consume no additional sends. Excess returns `429 LIMITED` and `Retry-After`.
- Discover visible rows first. Lock all affected Runs, then Quests, then Assignments in ascending UUID order per table. Re-read permissions, links, status, dispute and applicable deadlines after waits. A changed link, deadlock or serialization failure restarts the transaction at most twice with jitter, then returns 503. Known uniqueness races map to contract conflicts after rollback. New writes, side effects in the same database and replay metadata roll back together on errors.
- For core `@mutation("workflow", status=201)` uses the same view interface as [comms](TEAMMATE_HANDOFF.md), plus mandatory `authorize_mutation(self, *, user, data, resource_id, **url_kwargs)`. Return an authorized model or raise. `resource_id` is `None` on first execution and the prior UUID on replay. Check current visibility on replay, without repeating creation preconditions. Use `owned_run(user=user, run_id=r, for_write=True)` or `owned_quest(user=user, quest_id=q, for_write=True)`. Omitting `for_write` gives an owner-scoped read.
- For multi-row writes, instead call `core.access.lock_workflow(user=user, run_ids=..., quest_ids=..., assignment_ids=...)` once with discovered UUIDs. This locks only. Re-read and check ownership, linkage and business rules before writing. Raise `core.access.LinkChanged` if discovery is stale. Each mutation permits one lock set. The write helpers require the bound request actor inside mutation dispatch.
- These interfaces support public UUID resource outcomes. Ordinary exceptions roll back. Only the dedicated Phase 3A scopes below can return a one-time secret or commit a failed verification.

## Phase 2B • pickup workflows

- `ask` and `ping` each charge five attempts per account per rolling minute using separate keyed LoginWindow rows. Validated domain rejections count. Malformed submissions, replay hits and rolled back server failures consume no attempts. Add uses the shared replay guard without a creation quota.
- Acquire the full ordered lock set with `include_linked=True`, including holds, accepted quests and active assignments. Check the discovered links again and lock the pickup location for new work. Reconcile against fresh server time. The nested action savepoint lets a 4xx preserve due transitions and attempt counts while discarding partial actions and new replay claims. A replay reader cannot commit writes. A released runner loses detail and acceptance replay access.
- `core.expiry` handles request-time checks and `manage.py reconcile_expiry`. Equality is expired. Due holds and uncollected assignments release to PENDING or EXPIRED at the request cutoff. Frozen and collected work stays linked. Candidate previews exclude per-run skips.
- Core writes an Event and calls the [notification hook](TEAMMATE_HANDOFF.md) inside the same transaction when a recipient exists. Only debug mode with the exact Phase 1 sentinel and no registered Notice model permits a warning and `NOTICE_PENDING` on the event when no explicit audit reason exists. This records the gap without queuing delivery. Storage errors roll back the mutation. Remove this temporary handling at comms integration.

## Phase 3A • custody and receipt confirmation

- Scope collection and verification to the exact linked assignment and runner, issuance to the requester. Lock Run → Quest → Assignment → Handover. The locked assignment serializes first issuance. Collection needs a timely OPEN or LOCKED run. Collected work survives expiry and abort. Completion releases capacity, keeps the historical link and closes a LOCKED run only when empty.
- One Handover row per assignment holds an HMAC-SHA256 digest over the assignment and generation UUID bytes followed by six ASCII digits, keyed by `HANDOVER_SECRET`. Each issue uses `secrets` and a new generation. Expiry is five minutes, cooldown 30 seconds. Comparisons use `compare_digest`. Consumption clears the digest. Migration 0004 also clears it immediately on a dispute hold or changed custody links, even for bulk updates. Lifting a hold cannot revive a code.
- The fifth mismatch returns `429 LIMITED` and blocks checks for ten minutes. Reissue preserves counts and the block. A new check at the deadline is allowed. The attempt count restarts on the next mismatch after the block. Replaying a recorded denial returns the original status and remaining wait, zero once elapsed.
- `code` replay rechecks ownership and always refuses redisclosure. `verify` uses an intent-specific keyed fingerprint and commits 409 CODE_INVALID, 410 CODE_EXPIRED or 429 outcomes with any counter changes before raising the API error. Only the status, resource ID and applicable retry deadline supplement existing replay metadata. Neither events nor notifications carry secret material.

## Phase 3B • lifecycle and expiry

- Add and Skip share locked candidate validation. A dismissal is unique per run and quest. Only a held skip changes the quest or releases capacity. A retry cannot expose a subsequent assignment to another runner.
- Lock releases ordinary holds and stops intake. A locked run closes when there is no remaining work, including immediately after locking or after the last cancellation or handover. Abort releases ordinary holds and uncollected work to PENDING or EXPIRED at the quest cutoff. Collected and frozen work stays linked. Aborted and expired runs retain their end state.
- Cancellation clears the current link and closes an accepted assignment with release reason CANCELLED. Only that assignment grants cancelled runner history. The shared release check rejects missing, mismatched or collected assignments before any capacity is returned.
- Expiry scans by UUID in bounded pages. Lock the parent runs and their affected children in the existing order, read time again and recompute due transitions. Overlapping workers safely observe prior releases. Read paths and scheduled batches share bounded transaction retries. See [command setup](CURRENT_STATE.md#expiry-scheduling).

## Phase 3C • reports and staff actions

- A report is bound to the exact assignment and its opening state. A PostgreSQL partial unique constraint permits one unresolved report per quest. The locked actor and indexed successful replay records enforce three reports per rolling hour, including resolved cases. Repeated intents return the same open receipt. A resolved receipt cannot reopen the case. It yields INVALID_STATE if still visible or NOT_FOUND after loss of access.
- Preserve the quest state and set `on_hold` in the report transaction. The existing trigger clears the handover digest. Reads, chat and mutations honor the hold. Expiry and abort still end intake. They leave the protected assignment and custody in place.
- Staff actions recheck permissions after locks, then check the open report, assignment and state. Dismissal removes the hold and runs deadline reconciliation without restoring old codes. Verified uncollected cancellation uses the ordinary assignment release guard. A documented return records `returned_at` and CANCELLED history while retaining collection. Documented delivery records `completed_at` and COMPLETED. Neither action fabricates code verification. Completed history is immutable.
- The report retains resolution, operator, time, reason and applicable confirmation or evidence reference. The STAFF_RESOLVED event links back through the report UUID and records the outcome. Account deactivation records actor, profile and reason without deleting or transferring any work. No public administrative endpoint exists.

## Phase 4 • core hardening

- Require a UTF-8 JSON object on core POSTs, including `{}` for empty actions. Reject duplicate members before replay hashing, unknown filters and unexpected fields. Invalid choices use fixed messages. Django request, security, server and SQL error logs retain status, route name and exception type without request values or exception text.
- List queries project public profile fields and omit parcel references. Candidate previews have no assignment by definition. Report creation reuses the locked assignment and checks for release if reconciliation changed anything. A disputed collection or early code request can end a due run even when the action is refused.
- Keep the existing constraints and indexes. Measured savings came from reducing redundant queries and columns. No schema change was needed. See [deployment gates](DEPLOYMENT.md) for explicit seeding and the hosted demo guard.
